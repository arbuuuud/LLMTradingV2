"""Stage 3 Wave 1 (Kage Bunshin): Pure Zone Physics sequential sweep & Placebo MC (R12, R15, R19.1, R21, R25)."""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, Iterable, Sequence

import polars as pl

from src.engine2.indicators import build_candles_from_polars, resample_m1_to_tf
from src.engine2.models import (
    Candle,
    CloselyFiboRule,
    ClusterRule,
    ControlBoundaryRule,
    Engine2Config,
    FiboFilterRule,
    JalurARule,
    LayerShiftRule,
    NearMissRule,
    ResetRule,
    WickRule,
)
from src.engine2.simulator import (
    Wave1ControlStats,
    evaluate_wave1_zone_physics,
    run_placebo_mc_controls,
)

OOS_SEALED_START_UTC = datetime(2026, 1, 1, tzinfo=timezone.utc)
DEFAULT_PARQUET_PATH = Path("data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet")
DEFAULT_REPORT_PATH = Path("reports/engine2/wave1_results.json")

_WORKER_SLICES: dict[str, list[Candle]] = {}


def _init_worker(slices: dict[str, list[Candle]]) -> None:
    global _WORKER_SLICES
    _WORKER_SLICES = slices


def _assert_anti_leakage(start_dt: datetime, end_dt: datetime) -> None:
    """Enforce R21 hard seal on OOS 2026+ data during Waves 1-3 optimization."""
    s = start_dt if start_dt.tzinfo is not None else start_dt.replace(tzinfo=timezone.utc)
    e = end_dt if end_dt.tzinfo is not None else end_dt.replace(tzinfo=timezone.utc)
    if s >= OOS_SEALED_START_UTC or e > OOS_SEALED_START_UTC:
        raise ValueError(
            f"ANTI_LEAKAGE_VIOLATION: Requested range [{s.isoformat()}, {e.isoformat()}] "
            f"touches sealed OOS >= {OOS_SEALED_START_UTC.isoformat()}."
        )


def load_wave1_candle_slices(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    timeframe: str = "M15",
    include_full_is_train: bool = False,
) -> dict[str, list[Candle]]:
    """Load strictly non-OOS M1 slices and resample deterministically to `timeframe` (R20.3, R21)."""
    if not parquet_path.exists():
        raise FileNotFoundError(f"M1 Parquet not found: {parquet_path}")

    ranges: dict[str, tuple[datetime, datetime]] = {
        "is_train_a": (
            datetime(2018, 1, 1, tzinfo=timezone.utc),
            datetime(2021, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
        ),
        "is_train_b": (
            datetime(2022, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
        ),
        "is_val": (
            datetime(2025, 1, 1, tzinfo=timezone.utc),
            datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
        ),
    }
    if include_full_is_train:
        ranges["is_train_full"] = (
            datetime(2003, 5, 5, tzinfo=timezone.utc),
            datetime(2024, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
        )

    for s_dt, e_dt in ranges.values():
        _assert_anti_leakage(s_dt, e_dt)

    lf = pl.scan_parquet(str(parquet_path))
    slices: dict[str, list[Candle]] = {}
    for name, (s_dt, e_dt) in ranges.items():
        # Strip tzinfo if parquet column is naive UTC, or compare safely
        schema_dtype = lf.collect_schema()["timestamp"]
        if getattr(schema_dtype, "time_zone", None) is None:
            s_cmp = s_dt.replace(tzinfo=None)
            e_cmp = e_dt.replace(tzinfo=None)
        else:
            s_cmp = s_dt
            e_cmp = e_dt
        df_sub = lf.filter(
            (pl.col("timestamp") >= pl.lit(s_cmp)) & (pl.col("timestamp") <= pl.lit(e_cmp))
        ).collect()
        df_tf = resample_m1_to_tf(df_sub, timeframe)
        slices[name] = build_candles_from_polars(df_tf)
    return slices


@dataclass(slots=True)
class CandidateSpec:
    label: str
    complexity_rank: int
    cfg_dict: dict[str, Any]


@dataclass(slots=True)
class RegimeMetric:
    total_controls: int
    proven_controls: int
    total_touches_evaluated: int
    hold_rate_1b: float
    hold_rate_1a: float
    candidate_touches: int
    candidate_hold_rate_1b: float
    proven_touches: int
    proven_hold_rate_1b: float
    proven_hold_rate_1a: float
    selected_layer0_touches: int
    selected_layer0_hold_rate_1b: float
    selected_layer0_hold_rate_1a: float
    touch_survival_by_num: dict[int, float]
    touch_counts_by_num: dict[int, int]


def _stats_to_regime_metric(s: Wave1ControlStats) -> RegimeMetric:
    return RegimeMetric(
        total_controls=s.total_controls,
        proven_controls=s.proven_controls,
        total_touches_evaluated=s.total_touches_evaluated,
        hold_rate_1b=round(s.hold_rate_1b, 6),
        hold_rate_1a=round(s.hold_rate_1a, 6),
        candidate_touches=s.candidate_touches,
        candidate_hold_rate_1b=round(s.candidate_hold_rate_1b, 6),
        proven_touches=s.proven_touches,
        proven_hold_rate_1b=round(s.proven_hold_rate_1b, 6),
        proven_hold_rate_1a=round(s.proven_hold_rate_1a, 6),
        selected_layer0_touches=s.selected_layer0_touches,
        selected_layer0_hold_rate_1b=round(s.selected_layer0_hold_rate_1b, 6),
        selected_layer0_hold_rate_1a=round(s.selected_layer0_hold_rate_1a, 6),
        touch_survival_by_num={k: round(v, 6) for k, v in s.touch_survival_by_num.items()},
        touch_counts_by_num=dict(s.touch_counts_by_num),
    )


def _eval_candidate_task(task: tuple[CandidateSpec, int]) -> dict[str, Any]:
    spec, max_horizon_bars = task
    cfg = Engine2Config.model_validate(spec.cfg_dict)
    regimes: dict[str, dict[str, Any]] = {}
    for reg_name in ("is_train_a", "is_train_b", "is_val"):
        candles = _WORKER_SLICES[reg_name]
        stats = evaluate_wave1_zone_physics(candles, cfg, max_horizon_bars=max_horizon_bars)
        regimes[reg_name] = asdict(_stats_to_regime_metric(stats))
    return {
        "label": spec.label,
        "complexity_rank": spec.complexity_rank,
        "cfg": spec.cfg_dict,
        "regimes": regimes,
    }


def eval_specs_in_slices(
    specs: Sequence[CandidateSpec],
    slices: dict[str, list[Candle]],
    max_horizon_bars: int = 240,
    max_workers: int | None = None,
) -> list[dict[str, Any]]:
    """Evaluate candidate Wave 1 specs across IS-Train-A, IS-Train-B, and IS-Val."""
    workers = max_workers if max_workers is not None else min(len(specs), max(1, (os.cpu_count() or 2) - 1))
    tasks = [(s, max_horizon_bars) for s in specs]
    if workers <= 1 or len(tasks) <= 1:
        _init_worker(slices)
        return [_eval_candidate_task(t) for t in tasks]

    with ProcessPoolExecutor(
        max_workers=workers, initializer=_init_worker, initargs=(slices,)
    ) as pool:
        return list(pool.map(_eval_candidate_task, tasks))


def _stability_and_score(
    res: dict[str, Any],
    metric_key: str,
    count_key: str,
    min_samples_per_regime: int = 30,
) -> tuple[bool, float, float, float]:
    """Compute (passes_stability, val_score, mean_train_score, max_regime_spread)."""
    regs = res["regimes"]
    ra = regs["is_train_a"]
    rb = regs["is_train_b"]
    rv = regs["is_val"]
    min_cnt = min(ra[count_key], rb[count_key], rv[count_key])
    scores = [ra[metric_key], rb[metric_key], rv[metric_key]]
    mean_train = 0.5 * (ra[metric_key] + rb[metric_key])
    spread = max(scores) - min(scores)
    # Must have sufficient samples in every regime and avoid collapsing (> 0.15 dispersion tolerated across 8 yrs)
    passes = (min_cnt >= min_samples_per_regime) and (min(scores) > 0.0) and (spread <= 0.20)
    return passes, rv[metric_key], mean_train, spread


def select_occam_winner(
    results: list[dict[str, Any]],
    metric_key: str,
    count_key: str,
    occam_delta: float = 0.02,
    min_samples_per_regime: int = 30,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Rank candidates via Stability Gate + IS-Val / IS-Train score + Occam simplicity (<2% delta -> simpler)."""
    scored: list[dict[str, Any]] = []
    for r in results:
        stable, val_s, train_s, spread = _stability_and_score(
            r, metric_key, count_key, min_samples_per_regime=min_samples_per_regime
        )
        # Blended score heavily anchored to IS-Val + Train mean minus instability penalty
        combined = 0.5 * val_s + 0.5 * train_s
        enriched = dict(r)
        enriched["summary"] = {
            "metric": metric_key,
            "count_key": count_key,
            "stable": stable,
            "is_val_score": round(val_s, 6),
            "is_train_mean": round(train_s, 6),
            "combined_score": round(combined, 6),
            "regime_spread": round(spread, 6),
        }
        scored.append(enriched)

    # Prefer stable candidates first; fallback to all if none pass sample threshold
    pool = [x for x in scored if x["summary"]["stable"]]
    if not pool:
        pool = scored

    pool.sort(
        key=lambda x: (
            -x["summary"]["combined_score"],
            x["complexity_rank"],
            x["summary"]["regime_spread"],
        )
    )
    best_score = pool[0]["summary"]["combined_score"]
    near_ties = [
        x for x in pool if (best_score - x["summary"]["combined_score"]) < occam_delta
    ]
    near_ties.sort(
        key=lambda x: (x["complexity_rank"], -x["summary"]["combined_score"])
    )
    winner = near_ties[0]
    return winner, scored


def _build_step1a_q2_specs(base_cfg: Engine2Config) -> list[CandidateSpec]:
    """Step 1A: Q2 Control Geometry & Leg-Out focused sweep."""
    base = base_cfg.model_dump()
    specs: list[CandidateSpec] = []
    seen_keys: set[str] = set()

    def add_spec(label: str, rank: int, **overrides: Any) -> None:
        d = dict(base)
        d.update(overrides)
        key = json.dumps(d, sort_keys=True, default=str)
        if key in seen_keys:
            return
        seen_keys.add(key)
        specs.append(CandidateSpec(label=label, complexity_rank=rank, cfg_dict=d))

    # Baseline default
    add_spec("q2_baseline", 0)

    # Axis 1: min_leg_out_atr (0.50 .. 1.50)
    for leg in (0.50, 0.80, 1.00, 1.25, 1.50):
        add_spec(f"q2_leg_{leg:.2f}", 1, min_leg_out_atr=leg)

    # Axis 2: dominant_body_ratio & dominant_wick_ratio
    for br in (0.55, 0.60, 0.70):
        for wr in (0.55, 0.60, 0.70):
            if br == wr or br == 0.60:
                add_spec(f"q2_body_{br:.2f}_wick_{wr:.2f}", 2, dominant_body_ratio=br, dominant_wick_ratio=wr)

    # Axis 3: Base candles count range
    for mn, mx in ((1, 1), (1, 2), (1, 3), (2, 3)):
        add_spec(f"q2_base_{mn}_{mx}", 1 if (mn, mx) == (1, 3) else 2, min_base_candles=mn, max_base_candles=mx)

    # Axis 4: Boundary rule & leg_out break leg_in
    add_spec("q2_boundary_plus_legout", 2, control_boundary_rule=ControlBoundaryRule.BASE_PLUS_LEGOUT_DISTAL.value)
    add_spec("q2_break_leg_in", 2, require_leg_out_break_leg_in=True)
    add_spec(
        "q2_strict_combo_leg1.0_break",
        3,
        min_leg_out_atr=1.00,
        dominant_body_ratio=0.70,
        require_leg_out_break_leg_in=True,
    )
    add_spec(
        "q2_strict_combo_leg1.25_base1_2",
        3,
        min_leg_out_atr=1.25,
        min_base_candles=1,
        max_base_candles=2,
        require_leg_out_break_leg_in=True,
    )
    return specs


def _build_step1b_q1_specs(q2_cfg: dict[str, Any]) -> list[CandidateSpec]:
    """Step 1B: Q1 Pivot detection (Jalur A/B, R3 dominant body, min departure)."""
    specs: list[CandidateSpec] = []
    for jalur in (JalurARule.A_STRICT, JalurARule.A_INTERLEAVED):
        for dom_body in (True, False):
            for dep in (0.0, 0.5, 1.0, 1.5):
                d = dict(q2_cfg)
                d["jalur_a_rule"] = jalur.value
                d["r3_require_dominant_body"] = dom_body
                d["min_departure_atr"] = dep
                rank = 0 if (jalur == JalurARule.A_STRICT and dom_body and dep == 0.0) else (
                    1 if dep <= 0.5 else 2
                )
                label = f"q1_{jalur.value}_dom{int(dom_body)}_dep{dep:.1f}"
                specs.append(CandidateSpec(label=label, complexity_rank=rank, cfg_dict=d))
    return specs


def _build_step1c_q3_specs(q1_cfg: dict[str, Any]) -> list[CandidateSpec]:
    """Step 1C: Q3 Reset rules, Max Touch, and Wick rules."""
    specs: list[CandidateSpec] = []
    for rr in (ResetRule.R1, ResetRule.R2, ResetRule.R3, ResetRule.R4):
        for mt in (1, 2, 3):
            for wr in (WickRule.W_LOOSE, WickRule.W_STRICT):
                d = dict(q1_cfg)
                d["reset_rule"] = rr.value
                d["max_touch"] = mt
                d["wick_rule"] = wr.value
                rank = (0 if rr == ResetRule.R1 else 1) + (0 if wr == WickRule.W_LOOSE else 1) + (0 if mt == 3 else 1)
                label = f"q3_{rr.value}_mt{mt}_{wr.value}"
                specs.append(CandidateSpec(label=label, complexity_rank=rank, cfg_dict=d))
    return specs


def _build_step1d_q4_specs(q3_cfg: dict[str, Any]) -> list[CandidateSpec]:
    """Step 1D: Q4 Lookback/Near-Miss, Fibo, Cluster, Dynamic Point, Layer Shift, 2+2, Closely."""
    specs: list[CandidateSpec] = []
    seen_keys: set[str] = set()

    def add_spec(label: str, rank: int, **overrides: Any) -> None:
        d = dict(q3_cfg)
        d.update(overrides)
        key = json.dumps(d, sort_keys=True, default=str)
        if key in seen_keys:
            return
        seen_keys.add(key)
        specs.append(CandidateSpec(label=label, complexity_rank=rank, cfg_dict=d))

    add_spec("q4_baseline", 0)

    # Near-Miss M1 / M2 / M3
    add_spec("q4_nm_M2_half_base", 1, near_miss_rule=NearMissRule.M2_HALF_BASE.value)
    add_spec("q4_nm_M3_atr_0.25", 1, near_miss_rule=NearMissRule.M3_ATR.value, near_miss_atr_k=0.25)
    add_spec("q4_nm_M3_atr_0.50", 2, near_miss_rule=NearMissRule.M3_ATR.value, near_miss_atr_k=0.50)

    # Fibo filter
    for fr in (
        FiboFilterRule.F_382_618,
        FiboFilterRule.F_618_ONLY,
        FiboFilterRule.F_382_ONLY,
        FiboFilterRule.F_618_PREF,
    ):
        add_spec(f"q4_fibo_{fr.value}", 2, fibo_filter_rule=fr.value)

    # Cluster rules
    for cr in (ClusterRule.C2_DEEPEST, ClusterRule.C3_MERGE):
        add_spec(f"q4_cluster_{cr.value}", 1, cluster_rule=cr.value)

    # Layer shift rules
    for lr in (LayerShiftRule.K4_D2_ANCHOR, LayerShiftRule.K4_D3_DISTANCE_GATED):
        add_spec(f"q4_shift_{lr.value}", 1, layer_shift_rule=lr.value)

    # Dynamic point, 2+2, Closely
    add_spec("q4_dyn_point", 1, dynamic_point_update=True)
    add_spec("q4_require_2_plus_2", 1, require_2_plus_2=True)
    for cf in (CloselyFiboRule.K4_F0_OFF, CloselyFiboRule.K4_F20_236, CloselyFiboRule.K4_F38_382):
        add_spec(f"q4_closely_{cf.value}", 2, enable_closely=True, closely_fibo_rule=cf.value)

    return specs


def run_wave1_kage_bunshin(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    timeframe: str = "M15",
    max_horizon_bars: int = 240,
    n_placebo_mc: int = 100,
    max_workers: int | None = None,
    report_path: Path = DEFAULT_REPORT_PATH,
    min_samples_per_regime: int = 30,
) -> dict[str, Any]:
    """Execute complete sequential Stage 3 Wave 1 Kage Bunshin & Placebo MC validation."""
    slices = load_wave1_candle_slices(parquet_path=parquet_path, timeframe=timeframe)
    base_cfg = Engine2Config(timeframe=timeframe)

    # Step 1A: Q2 Control Geometry
    q2_specs = _build_step1a_q2_specs(base_cfg)
    print(f"[Wave1] Step 1A (Q2): {len(q2_specs)} candidates...", flush=True)
    q2_results = eval_specs_in_slices(q2_specs, slices, max_horizon_bars, max_workers)
    q2_winner, q2_ranked = select_occam_winner(
        q2_results, "hold_rate_1b", "total_touches_evaluated", min_samples_per_regime=min_samples_per_regime
    )
    print(f"[Wave1] Step 1A winner: {q2_winner['label']} ({q2_winner['summary']})", flush=True)

    # Step 1B: Q1 Pivot Detection -> Top-3 Q1 (ranked on PROVEN hold rate 1b)
    q1_specs = _build_step1b_q1_specs(q2_winner["cfg"])
    print(f"[Wave1] Step 1B (Q1): {len(q1_specs)} candidates...", flush=True)
    q1_results = eval_specs_in_slices(q1_specs, slices, max_horizon_bars, max_workers)
    q1_winner, q1_ranked = select_occam_winner(
        q1_results, "proven_hold_rate_1b", "proven_touches", min_samples_per_regime=min_samples_per_regime
    )
    q1_sorted_top = sorted(
        q1_ranked,
        key=lambda x: (-int(x["summary"]["stable"]), -x["summary"]["combined_score"], x["complexity_rank"]),
    )
    top3_q1 = q1_sorted_top[:3]
    print(f"[Wave1] Step 1B winner: {q1_winner['label']} ({q1_winner['summary']})", flush=True)

    # Step 1C: Q3 Touch Lifecycle, Reset & Wick + Re-check Top-3 Q1
    q3_specs = _build_step1c_q3_specs(q1_winner["cfg"])
    print(f"[Wave1] Step 1C (Q3): {len(q3_specs)} candidates...", flush=True)
    q3_results = eval_specs_in_slices(q3_specs, slices, max_horizon_bars, max_workers)
    q3_winner, q3_ranked = select_occam_winner(
        q3_results, "proven_hold_rate_1b", "proven_touches", min_samples_per_regime=min_samples_per_regime
    )
    print(f"[Wave1] Step 1C winner: {q3_winner['label']} ({q3_winner['summary']})", flush=True)

    # Re-check Top-3 Q1 on winning Q3 rules
    recheck_specs: list[CandidateSpec] = []
    for idx, q1_item in enumerate(top3_q1):
        d = dict(q1_item["cfg"])
        d["reset_rule"] = q3_winner["cfg"]["reset_rule"]
        d["max_touch"] = q3_winner["cfg"]["max_touch"]
        d["wick_rule"] = q3_winner["cfg"]["wick_rule"]
        recheck_specs.append(
            CandidateSpec(
                label=f"recheck_top{idx + 1}_{q1_item['label']}",
                complexity_rank=q1_item["complexity_rank"],
                cfg_dict=d,
            )
        )
    recheck_results = eval_specs_in_slices(recheck_specs, slices, max_horizon_bars, max_workers)
    q1_q3_winner, q1_q3_ranked = select_occam_winner(
        recheck_results, "proven_hold_rate_1b", "proven_touches", min_samples_per_regime=min_samples_per_regime
    )

    # Step 1D: Q4 Lookback/Fibo/Cluster/Layer/Closely
    q4_specs = _build_step1d_q4_specs(q1_q3_winner["cfg"])
    print(f"[Wave1] Step 1D (Q4): {len(q4_specs)} candidates...", flush=True)
    q4_results = eval_specs_in_slices(q4_specs, slices, max_horizon_bars, max_workers)
    q4_winner, q4_ranked = select_occam_winner(
        q4_results,
        "selected_layer0_hold_rate_1b",
        "selected_layer0_touches",
        min_samples_per_regime=min_samples_per_regime,
    )
    print(f"[Wave1] Step 1D winner: {q4_winner['label']} ({q4_winner['summary']})", flush=True)

    # Combined Q4 sanity check if multiple axes beat baseline
    baseline_q4 = next(x for x in q4_ranked if x["label"] == "q4_baseline")
    base_score = baseline_q4["summary"]["combined_score"]
    combined_cfg = dict(q1_q3_winner["cfg"])
    q4_overrides: dict[str, Any] = {}
    for axis_prefix, keys in (
        ("q4_nm_", ("near_miss_rule", "near_miss_atr_k")),
        ("q4_fibo_", ("fibo_filter_rule",)),
        ("q4_cluster_", ("cluster_rule",)),
        ("q4_shift_", ("layer_shift_rule",)),
        ("q4_dyn_", ("dynamic_point_update",)),
        ("q4_require_2_plus_2", ("require_2_plus_2",)),
        ("q4_closely_", ("enable_closely", "closely_fibo_rule")),
    ):
        axis_cands = [x for x in q4_ranked if x["label"].startswith(axis_prefix) and x["summary"]["stable"]]
        if axis_cands:
            axis_cands.sort(key=lambda x: (-x["summary"]["combined_score"], x["complexity_rank"]))
            best_axis = axis_cands[0]
            if best_axis["summary"]["combined_score"] - base_score >= 0.02:
                for k in keys:
                    q4_overrides[k] = best_axis["cfg"][k]
    if q4_overrides:
        combined_cfg.update(q4_overrides)
        combo_spec = CandidateSpec(label="q4_combined_improvements", complexity_rank=3, cfg_dict=combined_cfg)
        combo_res = eval_specs_in_slices([combo_spec], slices, max_horizon_bars, max_workers=1)
        final_winner, _ = select_occam_winner(
            [baseline_q4, q4_winner, combo_res[0]],
            "selected_layer0_hold_rate_1b",
            "selected_layer0_touches",
            min_samples_per_regime=min_samples_per_regime,
        )
    else:
        final_winner = q4_winner

    # Placebo Monte Carlo P95 Validation (R19.1) on winning config (all 3 regimes)
    win_cfg = Engine2Config.model_validate(final_winner["cfg"])
    uses_widened_point = bool(win_cfg.enable_closely or win_cfg.dynamic_point_update)
    placebo_report: dict[str, Any] = {}
    for reg_name in ("is_train_a", "is_train_b", "is_val"):
        candles = slices[reg_name]
        w1_stats = evaluate_wave1_zone_physics(candles, win_cfg, max_horizon_bars=max_horizon_bars)
        p95_dist = run_placebo_mc_controls(
            candles,
            w1_stats.reference_controls,
            n_mc=n_placebo_mc,
            seed=42,
            max_horizon_bars=max_horizon_bars,
            use_point=False,
        )
        p95_pt = (
            run_placebo_mc_controls(
                candles,
                w1_stats.reference_controls,
                n_mc=n_placebo_mc,
                seed=42,
                max_horizon_bars=max_horizon_bars,
                use_point=True,
            )
            if uses_widened_point
            else p95_dist
        )
        placebo_report[reg_name] = {
            "placebo_p95": round(p95_dist, 6),
            "placebo_p95_point": round(p95_pt, 6),
            "hold_rate_1b": round(w1_stats.hold_rate_1b, 6),
            "proven_hold_rate_1b": round(w1_stats.proven_hold_rate_1b, 6),
            "selected_layer0_hold_rate_1b": round(w1_stats.selected_layer0_hold_rate_1b, 6),
            "beats_p95_candidate": w1_stats.hold_rate_1b > p95_dist,
            "beats_p95_proven": w1_stats.proven_hold_rate_1b > p95_dist,
            "beats_p95_selected_layer0": w1_stats.selected_layer0_hold_rate_1b > p95_pt,
        }

    # Verify M5 IS-Val sanity check on winner if sweep ran on another TF
    m5_val_check: dict[str, Any] = {}
    if timeframe.upper() != "M5":
        m5_slices = load_wave1_candle_slices(parquet_path=parquet_path, timeframe="M5")
        m5_cfg = win_cfg.model_copy(update={"timeframe": "M5"})
        m5_stats = evaluate_wave1_zone_physics(m5_slices["is_val"], m5_cfg, max_horizon_bars=max_horizon_bars)
        m5_p95_dist = run_placebo_mc_controls(
            m5_slices["is_val"],
            m5_stats.reference_controls,
            n_mc=n_placebo_mc,
            seed=42,
            max_horizon_bars=max_horizon_bars,
            use_point=False,
        )
        m5_p95_pt = (
            run_placebo_mc_controls(
                m5_slices["is_val"],
                m5_stats.reference_controls,
                n_mc=n_placebo_mc,
                seed=42,
                max_horizon_bars=max_horizon_bars,
                use_point=True,
            )
            if uses_widened_point
            else m5_p95_dist
        )
        m5_val_check = {
            "timeframe": "M5",
            "is_val": asdict(_stats_to_regime_metric(m5_stats)),
            "placebo_p95": round(m5_p95_dist, 6),
            "placebo_p95_point": round(m5_p95_pt, 6),
            "beats_p95_candidate": m5_stats.hold_rate_1b > m5_p95_dist,
            "beats_p95_proven": m5_stats.proven_hold_rate_1b > m5_p95_dist,
            "beats_p95_selected_layer0": m5_stats.selected_layer0_hold_rate_1b > m5_p95_pt,
        }

    report = {
        "stage": "Stage 3 Wave 1 (Pure Zone Physics)",
        "timeframe": timeframe,
        "oos_sealed_start_utc": OOS_SEALED_START_UTC.isoformat(),
        "bar_counts": {k: len(v) for k, v in slices.items()},
        "step_1a_q2": {"winner": q2_winner, "all": q2_ranked},
        "step_1b_q1": {"winner": q1_winner, "top3": top3_q1, "all": q1_ranked},
        "step_1c_q3": {
            "winner": q3_winner,
            "top3_q1_recheck_winner": q1_q3_winner,
            "top3_q1_recheck": q1_q3_ranked,
            "all": q3_ranked,
        },
        "step_1d_q4": {"winner": final_winner, "all": q4_ranked},
        "placebo_mc_p95": placebo_report,
        "m5_is_val_cross_check": m5_val_check,
        "wave1_locked_config": final_winner["cfg"],
    }

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Engine 2 Stage 3 Wave 1 Kage Bunshin Runner")
    parser.add_argument("--parquet", type=Path, default=DEFAULT_PARQUET_PATH)
    parser.add_argument("--tf", type=str, default="M15")
    parser.add_argument("--horizon", type=int, default=240)
    parser.add_argument("--mc", type=int, default=100)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--out", type=Path, default=DEFAULT_REPORT_PATH)
    args = parser.parse_args(argv)

    rep = run_wave1_kage_bunshin(
        parquet_path=args.parquet,
        timeframe=args.tf,
        max_horizon_bars=args.horizon,
        n_placebo_mc=args.mc,
        max_workers=args.workers,
        report_path=args.out,
    )
    win = rep["step_1d_q4"]["winner"]
    print(
        json.dumps(
            {
                "winner": win["label"],
                "summary": win["summary"],
                "placebo_mc_p95": rep["placebo_mc_p95"],
                "m5_cross_check": {
                    k: rep["m5_is_val_cross_check"].get(k)
                    for k in (
                        "placebo_p95",
                        "placebo_p95_point",
                        "beats_p95_candidate",
                        "beats_p95_proven",
                        "beats_p95_selected_layer0",
                    )
                },
                "report": str(args.out),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
