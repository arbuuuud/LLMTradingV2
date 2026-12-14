"""Stage 3 Wave 2 (Kage Bunshin): Q5 Entry, Virgin Area, CL, Hard SL & Fixed-Risk 1R (R6, R10, R15, R18-R20, R24-R30)."""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Sequence

import polars as pl

from src.engine2.indicators import build_candles_from_polars, resample_m1_to_tf
from src.engine2.kage_bunshin_wave1 import (
    CandidateSpec,
    DEFAULT_DASHBOARD_KB_PATH,
    DEFAULT_PARQUET_PATH,
    OOS_SEALED_START_UTC,
    _assert_anti_leakage,
)
from src.engine2.models import (
    CLRule,
    Candle,
    CloselyFiboRule,
    Direction,
    Engine2Config,
    EntryMode,
    EntryTiming,
    HardSLRule,
    OppActionRule,
    OppFilterRule,
    R10Rule,
    ReversalGuardRule,
    RunnerTrailRule,
    TPMode,
    VirginRule,
)
from src.engine2.simulator import Engine2Simulator, SimulationResult

DEFAULT_WAVE2_REPORT_PATH = Path("reports/engine2/wave2_results.json")

# Orthogonal 3-Benchmark TP suite (R27 + R19.7 uncapped runner, layer-count neutral)
BENCHMARK_TPS: dict[str, dict[str, str]] = {
    "bench1_tp50_opp_close": {
        "tp_mode": TPMode.TP_50.value,
        "opp_filter_rule": OppFilterRule.O1_PROVEN.value,
        "opp_action_rule": OppActionRule.P1_CLOSE_ALL.value,
        "runner_trail_rule": RunnerTrailRule.T_NONE.value,
        "reversal_guard_rule": ReversalGuardRule.N_NONE.value,
    },
    "bench2_runner_tpivot": {
        "tp_mode": TPMode.TP_50_RUNNER.value,
        "opp_filter_rule": OppFilterRule.O_NONE.value,
        "opp_action_rule": OppActionRule.P0_IGNORE.value,
        "runner_trail_rule": RunnerTrailRule.T_PIVOT.value,
        "reversal_guard_rule": ReversalGuardRule.N_NONE.value,
    },
    "bench3_tp75_pure": {
        "tp_mode": TPMode.TP_75.value,
        "opp_filter_rule": OppFilterRule.O_NONE.value,
        "opp_action_rule": OppActionRule.P0_IGNORE.value,
        "runner_trail_rule": RunnerTrailRule.T_NONE.value,
        "reversal_guard_rule": ReversalGuardRule.N_NONE.value,
    },
}

IS_TRAIN_REGIMES: tuple[str, ...] = ("train_m5", "train_m3", "train_m1")

_WAVE2_RANGE_DEFS: dict[str, tuple[str, datetime, datetime]] = {
    "train_m5": (
        "M5",
        datetime(2016, 1, 1, tzinfo=timezone.utc),
        datetime(2024, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    ),
    "train_m3": (
        "M3",
        datetime(2020, 1, 1, tzinfo=timezone.utc),
        datetime(2024, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    ),
    "train_m1": (
        "M1",
        datetime(2024, 1, 1, tzinfo=timezone.utc),
        datetime(2024, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    ),
    "train_m15": (
        "M15",
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        datetime(2024, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    ),
    "val_m5": (
        "M5",
        datetime(2025, 1, 1, tzinfo=timezone.utc),
        datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    ),
    "val_m1": (
        "M1",
        datetime(2025, 1, 1, tzinfo=timezone.utc),
        datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    ),
    "val_m15": (
        "M15",
        datetime(2025, 1, 1, tzinfo=timezone.utc),
        datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    ),
    "fractal_m30_2016_2019": (
        "M30",
        datetime(2016, 1, 1, tzinfo=timezone.utc),
        datetime(2019, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    ),
    "compat_m1_2020_2023": (
        "M1",
        datetime(2020, 1, 1, tzinfo=timezone.utc),
        datetime(2023, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    ),
}

_WORKER_SLICES: dict[str, list[Candle]] = {}


def _init_worker(slices: dict[str, list[Candle]]) -> None:
    global _WORKER_SLICES
    _WORKER_SLICES = slices


def _safe_float(val: float, cap: float = 999.0) -> float:
    if not math.isfinite(val):
        return cap if val > 0 else -cap
    return round(val, 6)


def load_wave2_candle_slices(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    keys: Sequence[str] | None = None,
) -> dict[str, list[Candle]]:
    """Load strictly non-OOS M1 Parquet slices and resample deterministically (R20.1, R20.3, R21)."""
    if not parquet_path.exists():
        raise FileNotFoundError(f"M1 Parquet not found: {parquet_path}")

    req_keys = list(keys) if keys is not None else list(_WAVE2_RANGE_DEFS.keys())
    for k in req_keys:
        if k not in _WAVE2_RANGE_DEFS:
            raise KeyError(f"Unknown Wave 2 slice key: {k!r}")
        _, s_dt, e_dt = _WAVE2_RANGE_DEFS[k]
        _assert_anti_leakage(s_dt, e_dt)

    lf = pl.scan_parquet(str(parquet_path))
    schema_dtype = lf.collect_schema()["timestamp"]
    tz_aware = getattr(schema_dtype, "time_zone", None) is not None

    slices: dict[str, list[Candle]] = {}
    for k in req_keys:
        tf, s_dt, e_dt = _WAVE2_RANGE_DEFS[k]
        s_cmp = s_dt if tz_aware else s_dt.replace(tzinfo=None)
        e_cmp = e_dt if tz_aware else e_dt.replace(tzinfo=None)
        df_sub = lf.filter(
            (pl.col("timestamp") >= pl.lit(s_cmp)) & (pl.col("timestamp") <= pl.lit(e_cmp))
        ).collect()
        df_tf = resample_m1_to_tf(df_sub, tf)
        slices[k] = build_candles_from_polars(df_tf)
    return slices


def compute_regime_trade_metrics(
    res: SimulationResult,
    candles: Sequence[Candle],
) -> dict[str, Any]:
    """Compute cycle-level, yearly, directional, and Q5 guardrail metrics from SimulationResult."""
    cycle_pnl: dict[int, float] = {}
    cycle_risk: dict[int, float] = {}
    cycle_year: dict[int, int] = {}
    cycle_touch: dict[int, int] = {}
    cycle_cl_hit: dict[int, bool] = {}

    for tr in res.trades:
        cid = tr.cycle_id
        cycle_pnl[cid] = cycle_pnl.get(cid, 0.0) + tr.pnl_r
        cycle_risk[cid] = cycle_risk.get(cid, 0.0) + tr.risk_deployed_r
        if cid not in cycle_year:
            yr = datetime.fromtimestamp(candles[tr.entry_bar].timestamp_ns / 1e9, tz=timezone.utc).year
            cycle_year[cid] = yr
            cycle_touch[cid] = tr.touch_number
            cycle_cl_hit[cid] = False
        if "CL" in tr.exit_reason or "HARD_SL" in tr.exit_reason:
            cycle_cl_hit[cid] = True

    yearly_cycles: dict[int, list[float]] = {}
    for cid, pnl in cycle_pnl.items():
        yr = cycle_year[cid]
        yearly_cycles.setdefault(yr, []).append(pnl)

    yearly_stats: dict[str, dict[str, Any]] = {}
    for yr in sorted(yearly_cycles.keys()):
        pnls = yearly_cycles[yr]
        gw = sum(x for x in pnls if x > 0.0)
        gl = abs(sum(x for x in pnls if x < 0.0))
        yr_pf = (gw / gl) if gl > 0.0 else (999.0 if gw > 0.0 else 0.0)
        n_c = len(pnls)
        net = sum(pnls)
        yearly_stats[str(yr)] = {
            "cycles": n_c,
            "net_r": round(net, 6),
            "expectancy_r": round(net / n_c, 6) if n_c > 0 else 0.0,
            "profit_factor": _safe_float(yr_pf),
        }

    # Touch #3+ CL Hit Rate (K5-VIR guardrail) & Save-and-Recover Rate (K5-CL guardrail)
    t3_cids = [cid for cid, tnum in cycle_touch.items() if tnum >= 3]
    t3_cl_hits = sum(1 for cid in t3_cids if cycle_cl_hit[cid])
    touch3_cl_hit_rate = (t3_cl_hits / len(t3_cids)) if t3_cids else 0.0

    closed_cnt = len(cycle_pnl)
    save_recover_cnt = sum(
        1 for cid, pnl in cycle_pnl.items() if pnl > 0.0 and not cycle_cl_hit[cid]
    )
    save_and_recover_rate = (save_recover_cnt / closed_cnt) if closed_cnt > 0 else 0.0
    cl_exit_rate = (sum(1 for hit in cycle_cl_hit.values() if hit) / closed_cnt) if closed_cnt > 0 else 0.0

    # Fractal 2016-2019 aggregate if present (for M5 2016-2024 reuse without double-sim)
    pnls_16_19 = [pnl for cid, pnl in cycle_pnl.items() if 2016 <= cycle_year[cid] <= 2019]
    f16_19_exp = (sum(pnls_16_19) / len(pnls_16_19)) if pnls_16_19 else 0.0
    gw_16_19 = sum(x for x in pnls_16_19 if x > 0.0)
    gl_16_19 = abs(sum(x for x in pnls_16_19 if x < 0.0))
    f16_19_pf = (gw_16_19 / gl_16_19) if gl_16_19 > 0.0 else (999.0 if gw_16_19 > 0.0 else 0.0)

    # Quiet 2020-2024 aggregate (for Occam R20.4)
    pnls_20_24 = [pnl for cid, pnl in cycle_pnl.items() if 2020 <= cycle_year[cid] <= 2024]
    exp_20_24 = (sum(pnls_20_24) / len(pnls_20_24)) if pnls_20_24 else 0.0

    return {
        "total_cycles": res.total_cycles,
        "closed_cycles": closed_cnt,
        "total_trades": res.total_trades,
        "net_pnl_r": round(res.net_pnl_r, 6),
        "total_risk_deployed_r": round(res.total_risk_deployed_r, 6),
        "expectancy_per_cycle_r": round(res.expectancy_per_cycle_r, 6),
        "expectancy_per_1r_deployed": round(res.expectancy_per_1r_deployed, 6),
        "profit_factor": _safe_float(res.profit_factor),
        "max_dd_r": round(res.max_dd_r, 6),
        "return_to_dd": _safe_float(res.return_to_dd),
        "worst_cycle_loss_r": round(res.worst_cycle_loss_r, 6),
        "buy_cycles": res.buy_cycles,
        "sell_cycles": res.sell_cycles,
        "buy_net_r": round(res.buy_net_r, 6),
        "sell_net_r": round(res.sell_net_r, 6),
        "buy_expectancy_r": round(res.buy_expectancy_r, 6),
        "sell_expectancy_r": round(res.sell_expectancy_r, 6),
        "cl_exit_rate": round(cl_exit_rate, 6),
        "save_and_recover_rate": round(save_and_recover_rate, 6),
        "touch3_cycles": len(t3_cids),
        "touch3_cl_hit_rate": round(touch3_cl_hit_rate, 6),
        "win_rate_cycles": round((res.win_cycles / closed_cnt), 6) if closed_cnt > 0 else 0.0,
        "fractal_2016_2019_cycles": len(pnls_16_19),
        "fractal_2016_2019_exp_r": round(f16_19_exp, 6),
        "fractal_2016_2019_pf": _safe_float(f16_19_pf),
        "quiet_2020_2024_exp_r": round(exp_20_24, 6),
        "yearly": yearly_stats,
    }


def _eval_sim_task(task: tuple[str, str, dict[str, Any], str]) -> tuple[str, str, str, dict[str, Any]]:
    label, bench_name, cfg_dict, slice_key = task
    candles = _WORKER_SLICES[slice_key]
    tf = _WAVE2_RANGE_DEFS[slice_key][0]
    run_dict = dict(cfg_dict)
    run_dict["timeframe"] = tf
    run_dict.update(BENCHMARK_TPS[bench_name])
    cfg = Engine2Config.model_validate(run_dict)
    res = Engine2Simulator(cfg).run(candles)
    metrics = compute_regime_trade_metrics(res, candles)
    return label, bench_name, slice_key, metrics


def run_specs_across_benchmarks_and_regimes(
    specs: Sequence[CandidateSpec],
    slices: dict[str, list[Candle]],
    slice_keys: Sequence[str] = IS_TRAIN_REGIMES,
    benchmarks: Sequence[str] = tuple(BENCHMARK_TPS.keys()),
    max_workers: int | None = None,
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    """Run all (spec, benchmark, slice_key) simulations in parallel and return nested metrics dict."""
    tasks: list[tuple[str, str, dict[str, Any], str]] = []
    for sp in specs:
        for bname in benchmarks:
            for sk in slice_keys:
                tasks.append((sp.label, bname, sp.cfg_dict, sk))

    workers = max_workers if max_workers is not None else min(len(tasks), max(1, (os.cpu_count() or 2) - 1))
    out: dict[str, dict[str, dict[str, dict[str, Any]]]] = {
        sp.label: {b: {} for b in benchmarks} for sp in specs
    }

    if workers <= 1 or len(tasks) <= 1:
        _init_worker(slices)
        results = [_eval_sim_task(t) for t in tasks]
    else:
        sub_slices = {k: slices[k] for k in slice_keys}
        with ProcessPoolExecutor(
            max_workers=workers, initializer=_init_worker, initargs=(sub_slices,)
        ) as pool:
            results = list(pool.map(_eval_sim_task, tasks))

    for label, bname, sk, metrics in results:
        out[label][bname][sk] = metrics
    return out


def _year_gate(
    yearly: dict[str, dict[str, Any]],
    years: Sequence[int],
    min_pos_years: int,
    worst_yr_floor: float = -0.05,
    min_yr_cycles: int = 30,
) -> dict[str, Any]:
    exps: list[float] = []
    cycs: list[int] = []
    pos = 0
    for y in years:
        ys = yearly.get(str(y))
        if ys is None:
            exps.append(-999.0)
            cycs.append(0)
            continue
        e = float(ys["expectancy_r"])
        c = int(ys["cycles"])
        exps.append(e)
        cycs.append(c)
        if e > 0.0:
            pos += 1
    worst_exp = min(exps) if exps else -999.0
    min_cyc = min(cycs) if cycs else 0
    passed = (pos >= min_pos_years) and (worst_exp >= worst_yr_floor) and (min_cyc >= min_yr_cycles)
    return {
        "passed": passed,
        "pos_years": pos,
        "total_years": len(years),
        "worst_year_exp_r": round(worst_exp, 6),
        "min_year_cycles": min_cyc,
    }


def evaluate_is_train_candidate(
    spec: CandidateSpec,
    bench_metrics: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Compute Equal-Regime Weighting (R26.2) & IS-Train Stability Gate (R20.2, R27.1) across 3 benchmarks."""
    bench_summaries: dict[str, dict[str, Any]] = {}
    for bname, regs in bench_metrics.items():
        m5 = regs["train_m5"]
        m3 = regs["train_m3"]
        m1 = regs["train_m1"]

        eq_exp = (m5["expectancy_per_cycle_r"] + m3["expectancy_per_cycle_r"] + m1["expectancy_per_cycle_r"]) / 3.0
        eq_exp_1r = (
            m5["expectancy_per_1r_deployed"] + m3["expectancy_per_1r_deployed"] + m1["expectancy_per_1r_deployed"]
        ) / 3.0
        eq_ret_dd = (m5["return_to_dd"] + m3["return_to_dd"] + m1["return_to_dd"]) / 3.0
        eq_max_dd = (m5["max_dd_r"] + m3["max_dd_r"] + m1["max_dd_r"]) / 3.0
        worst_loss = min(m5["worst_cycle_loss_r"], m3["worst_cycle_loss_r"], m1["worst_cycle_loss_r"])

        m5_gate = _year_gate(m5["yearly"], range(2016, 2025), min_pos_years=7)
        m3_gate = _year_gate(m3["yearly"], range(2020, 2025), min_pos_years=4)
        m1_ok = m1["closed_cycles"] >= 30 and m1["expectancy_per_cycle_r"] > 0.0
        sym_ok = (
            m5["buy_expectancy_r"] >= 0.0
            and m5["sell_expectancy_r"] >= 0.0
            and m3["buy_expectancy_r"] >= 0.0
            and m3["sell_expectancy_r"] >= 0.0
            and m1["buy_expectancy_r"] >= 0.0
            and m1["sell_expectancy_r"] >= 0.0
        )
        m5_frac_ok = m5["fractal_2016_2019_exp_r"] > 0.0 and m5["fractal_2016_2019_pf"] >= 1.05
        stability_ok = bool(m5_gate["passed"] and m3_gate["passed"] and m1_ok and sym_ok and m5_frac_ok)

        bench_summaries[bname] = {
            "equal_regime_exp_r": round(eq_exp, 6),
            "equal_regime_exp_1r": round(eq_exp_1r, 6),
            "equal_regime_ret_dd": round(eq_ret_dd, 6),
            "equal_regime_max_dd_r": round(eq_max_dd, 6),
            "worst_cycle_loss_r": round(worst_loss, 6),
            "m1_standalone_exp_r": m1["expectancy_per_cycle_r"],
            "m5_stability": m5_gate,
            "m3_stability": m3_gate,
            "m1_ok": m1_ok,
            "symmetry_ok": sym_ok,
            "m5_fractal_16_19_ok": m5_frac_ok,
            "stability_ok": stability_ok,
            "positive": eq_exp > 0.0 and m1_ok,
        }

    b_vals = list(bench_summaries.values())
    n_pos = sum(1 for b in b_vals if b["positive"])
    n_stab = sum(1 for b in b_vals if b["stability_ok"])
    mean_exp = sum(b["equal_regime_exp_r"] for b in b_vals) / len(b_vals)
    mean_exp_1r = sum(b["equal_regime_exp_1r"] for b in b_vals) / len(b_vals)
    mean_ret_dd = sum(b["equal_regime_ret_dd"] for b in b_vals) / len(b_vals)
    mean_max_dd = sum(b["equal_regime_max_dd_r"] for b in b_vals) / len(b_vals)
    worst_loss_all = min(b["worst_cycle_loss_r"] for b in b_vals)

    return {
        "label": spec.label,
        "complexity_rank": spec.complexity_rank,
        "cfg": spec.cfg_dict,
        "benchmarks": bench_metrics,
        "bench_summaries": bench_summaries,
        "summary": {
            "mean_eq_exp_r": round(mean_exp, 6),
            "mean_eq_exp_1r": round(mean_exp_1r, 6),
            "mean_eq_ret_dd": round(mean_ret_dd, 6),
            "mean_eq_max_dd_r": round(mean_max_dd, 6),
            "worst_cycle_loss_r": round(worst_loss_all, 6),
            "benchmarks_positive": n_pos,
            "benchmarks_stable": n_stab,
            "passes_bench_gate": n_pos >= 2,
            "passes_stability_gate": n_stab >= 2,
        },
    }


def rank_and_select_wave2(
    evaluated: list[dict[str, Any]],
    occam_delta_r: float = 0.01,
    guard_max_dd: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Select winner via Stability Gate, >=2/3 Benchmark Gate, Primary Objective (Net Exp R), & Occam."""
    ranked = sorted(
        evaluated,
        key=lambda x: (
            -int(x["summary"]["passes_stability_gate"]),
            -int(x["summary"]["passes_bench_gate"]),
            -x["summary"]["benchmarks_positive"],
            -x["summary"]["mean_eq_exp_r"],
            x["summary"]["mean_eq_max_dd_r"] if guard_max_dd else 0.0,
            x["complexity_rank"],
        ),
    )

    best = ranked[0]
    best_sm = best["summary"]
    near_ties = [
        x
        for x in ranked
        if x["summary"]["passes_stability_gate"] == best_sm["passes_stability_gate"]
        and x["summary"]["passes_bench_gate"] == best_sm["passes_bench_gate"]
        and (best_sm["mean_eq_exp_r"] - x["summary"]["mean_eq_exp_r"]) < occam_delta_r
        and x["summary"]["mean_eq_max_dd_r"] <= best_sm["mean_eq_max_dd_r"] * 1.05 + 1e-9
    ]
    near_ties.sort(key=lambda x: (x["complexity_rank"], -x["summary"]["mean_eq_exp_r"]))
    winner = near_ties[0] if near_ties else best
    return winner, ranked


def _build_step2a_cl_closely_specs(base_cfg: Engine2Config) -> list[CandidateSpec]:
    """Step 2A: K5-CL x Closely stop-width interaction (handoff Wave 1)."""
    base = base_cfg.model_dump()
    specs: list[CandidateSpec] = []
    closely_variants = [
        ("clOff", False, CloselyFiboRule.K4_F0_OFF.value, 0),
        ("clF382", True, CloselyFiboRule.K4_F38_382.value, 1),
        ("clF0", True, CloselyFiboRule.K4_F0_OFF.value, 1),
    ]
    cl_variants = [
        (CLRule.CL_PCT_5, "cl5", 0),
        (CLRule.CL_PCT_7_5, "cl7.5", 0),
        (CLRule.CL_PCT_10, "cl10", 0),
        (CLRule.CL_PCT_15, "cl15", 0),
        (CLRule.CL_BASE_20, "clBase20", 1),
    ]
    for cl_rule, cl_tag, cl_rank in cl_variants:
        for c_tag, c_on, c_fibo, c_rank in closely_variants:
            d = dict(base)
            d["cl_rule"] = cl_rule.value
            d["enable_closely"] = c_on
            d["closely_fibo_rule"] = c_fibo
            specs.append(
                CandidateSpec(
                    label=f"s2a_{cl_tag}_{c_tag}",
                    complexity_rank=cl_rank + c_rank,
                    cfg_dict=d,
                )
            )
    return specs


def _build_step2b_hsl_specs(step2a_cfg: dict[str, Any]) -> list[CandidateSpec]:
    """Step 2B: K5-HSL emergency Hard SL broker guardrail."""
    specs: list[CandidateSpec] = []
    for hsl_rule, tag, rank in (
        (HardSLRule.HSL_38_2, "hsl38.2", 0),
        (HardSLRule.HSL_50_0, "hsl50.0", 0),
        (HardSLRule.HSL_75_0, "hsl75.0", 1),
    ):
        d = dict(step2a_cfg)
        d["hard_sl_rule"] = hsl_rule.value
        specs.append(CandidateSpec(label=f"s2b_{tag}", complexity_rank=rank, cfg_dict=d))
    return specs


def _build_step2c_virgin_specs(step2b_cfg: dict[str, Any]) -> list[CandidateSpec]:
    """Step 2C: K5-VIR Virgin / Unused Area Touch #2 -> #3+."""
    specs: list[CandidateSpec] = []
    for vr, tag, rank in (
        (VirginRule.V1_STRICT_VIRGIN, "v1_strict", 0),
        (VirginRule.V2_RESET_HALF_RISK, "v2_half_risk", 1),
        (VirginRule.V3_50PCT_GATE, "v3_50pct_gate", 1),
    ):
        d = dict(step2b_cfg)
        d["virgin_rule"] = vr.value
        specs.append(CandidateSpec(label=f"s2c_{tag}", complexity_rank=rank, cfg_dict=d))
    return specs


def _build_step2d_entry_specs(step2c_cfg: dict[str, Any]) -> list[CandidateSpec]:
    """Step 2D: Entry Mode (E1/E2/E3) x Timing (E-A/E-B) x R10 (deduplicated)."""
    specs: list[CandidateSpec] = []

    # E1 Grid (3, 4, 5 layers) x E-A/E-B x R10-A/R10-B
    for layers in (3, 4, 5):
        for timing, t_tag, t_rank in (
            (EntryTiming.E_A_WAIT_EXIT, "EA", 0),
            (EntryTiming.E_B_IMMEDIATE_UNMITIGATED, "EB", 1),
        ):
            for r10, r_tag, r_rank in (
                (R10Rule.R10_A_LOCK_CYCLE, "R10A", 0),
                (R10Rule.R10_B_CANCEL_ON_NEW_PROVEN, "R10B", 1),
            ):
                d = dict(step2c_cfg)
                d["entry_mode"] = EntryMode.E1_GRID.value
                d["grid_layers"] = layers
                d["entry_timing"] = timing.value
                d["r10_rule"] = r10.value
                rank = 1 + (0 if layers == 4 else 1) + t_rank + r_rank
                specs.append(
                    CandidateSpec(
                        label=f"s2d_E1_L{layers}_{t_tag}_{r_tag}",
                        complexity_rank=rank,
                        cfg_dict=d,
                    )
                )

    # E2 Single Limit (0.125 mid, 0.05 deep) x E-A/E-B (1 layer -> R10_A identical to R10_B)
    for pct, p_tag in ((0.125, "mid12.5"), (0.05, "deep5")):
        for timing, t_tag, t_rank in (
            (EntryTiming.E_A_WAIT_EXIT, "EA", 0),
            (EntryTiming.E_B_IMMEDIATE_UNMITIGATED, "EB", 1),
        ):
            d = dict(step2c_cfg)
            d["entry_mode"] = EntryMode.E2_SINGLE.value
            d["single_limit_pct"] = pct
            d["entry_timing"] = timing.value
            d["r10_rule"] = R10Rule.R10_A_LOCK_CYCLE.value
            specs.append(
                CandidateSpec(
                    label=f"s2d_E2_{p_tag}_{t_tag}",
                    complexity_rank=t_rank,
                    cfg_dict=d,
                )
            )

    # E3 Reaction Market-on-Pivot (1 layer & ignores E_A wait_exit)
    d = dict(step2c_cfg)
    d["entry_mode"] = EntryMode.E3_REACTION.value
    d["entry_timing"] = EntryTiming.E_A_WAIT_EXIT.value
    d["r10_rule"] = R10Rule.R10_A_LOCK_CYCLE.value
    specs.append(
        CandidateSpec(
            label="s2d_E3_reaction",
            complexity_rank=1,
            cfg_dict=d,
        )
    )
    return specs


def verify_finalists_holdout_and_fractal(
    finalists: Sequence[dict[str, Any]],
    slices: dict[str, list[Candle]],
    max_workers: int | None = None,
) -> list[dict[str, Any]]:
    """Run Top-3 Wave 2 finalists on IS-Val (2025), M30 fractal (2016-2019), M1 compat (2020-2023), & M15."""
    specs = [
        CandidateSpec(label=f["label"], complexity_rank=f["complexity_rank"], cfg_dict=f["cfg"])
        for f in finalists
    ]
    extra_keys = [
        sk
        for sk in ("val_m5", "val_m1", "val_m15", "train_m15", "fractal_m30_2016_2019", "compat_m1_2020_2023")
        if sk in slices
    ]
    extra_metrics = run_specs_across_benchmarks_and_regimes(
        specs, slices, slice_keys=extra_keys, max_workers=max_workers
    )

    verified: list[dict[str, Any]] = []
    for f in finalists:
        lbl = f["label"]
        ext = extra_metrics[lbl]
        val_summaries: dict[str, Any] = {}
        for bname in BENCHMARK_TPS:
            eb = ext[bname]
            tb = f["benchmarks"][bname]
            vm5 = eb.get("val_m5", {})
            vm1 = eb.get("val_m1", {})
            fm30 = eb.get("fractal_m30_2016_2019", {})
            cm1 = eb.get("compat_m1_2020_2023", {})
            tm5 = tb["train_m5"]
            tm3 = tb["train_m3"]

            # M5 2020-2025 >= 5/6 positive years (combine train_m5 2020..2024 + val_m5 2025)
            m5_20_25_yearly = dict(tm5["yearly"])
            if "2025" in vm5.get("yearly", {}):
                m5_20_25_yearly["2025"] = vm5["yearly"]["2025"]
            m5_20_25_gate = _year_gate(m5_20_25_yearly, range(2020, 2026), min_pos_years=5)

            val_m5_ok = (
                vm5.get("expectancy_per_cycle_r", -1.0) > 0.0
                and vm5.get("buy_expectancy_r", -1.0) >= 0.0
                and vm5.get("sell_expectancy_r", -1.0) >= 0.0
            )
            val_m1_ok = (
                vm1.get("closed_cycles", 0) >= 30
                and vm1.get("expectancy_per_cycle_r", -1.0) > 0.0
                and vm1.get("buy_expectancy_r", -1.0) >= 0.0
                and vm1.get("sell_expectancy_r", -1.0) >= 0.0
            )
            m30_ok = (
                fm30.get("expectancy_per_cycle_r", -1.0) > 0.0
                and fm30.get("profit_factor", 0.0) >= 1.05
            )
            compat_m1_ok = cm1.get("expectancy_per_cycle_r", -1.0) >= 0.0
            # Occam R20.4: positive in both quiet (2020-2024 M3/M5) and volatile (2025 M1)
            quiet_ok = tm5["quiet_2020_2024_exp_r"] > 0.0 and tm3["quiet_2020_2024_exp_r"] > 0.0
            volatile_ok = vm1.get("expectancy_per_cycle_r", -1.0) > 0.0

            val_summaries[bname] = {
                "val_m5_exp_r": vm5.get("expectancy_per_cycle_r", 0.0),
                "val_m1_exp_r": vm1.get("expectancy_per_cycle_r", 0.0),
                "val_m15_exp_r": eb.get("val_m15", {}).get("expectancy_per_cycle_r", 0.0),
                "m5_2020_2025_gate": m5_20_25_gate,
                "fractal_m30_exp_r": fm30.get("expectancy_per_cycle_r", 0.0),
                "fractal_m30_pf": fm30.get("profit_factor", 0.0),
                "compat_m1_2020_2023_exp_r": cm1.get("expectancy_per_cycle_r", 0.0),
                "val_m5_ok": val_m5_ok,
                "val_m1_ok": val_m1_ok,
                "m30_fractal_ok": m30_ok,
                "compat_m1_ok": compat_m1_ok,
                "occam_quiet_and_volatile_ok": quiet_ok and volatile_ok,
                "full_holdout_pass": bool(
                    f["bench_summaries"][bname]["stability_ok"]
                    and m5_20_25_gate["passed"]
                    and val_m5_ok
                    and val_m1_ok
                    and m30_ok
                ),
            }

        val_pass_cnt = sum(1 for v in val_summaries.values() if v["full_holdout_pass"])
        val_m1_mean = sum(v["val_m1_exp_r"] for v in val_summaries.values()) / len(val_summaries)
        val_m5_mean = sum(v["val_m5_exp_r"] for v in val_summaries.values()) / len(val_summaries)
        verified.append(
            {
                **f,
                "holdout_and_fractal": ext,
                "holdout_summaries": val_summaries,
                "holdout_gate_summary": {
                    "benchmarks_full_pass": val_pass_cnt,
                    "passes_holdout_gate": val_pass_cnt >= 2,
                    "val_m1_mean_exp_r": round(val_m1_mean, 6),
                    "val_m5_mean_exp_r": round(val_m5_mean, 6),
                },
            }
        )
    return verified


def export_wave2_dashboard_history(
    report: dict[str, Any],
    output_path: Path = DEFAULT_DASHBOARD_KB_PATH,
) -> Path:
    """Append/update Stage 3 Wave 2 entries in Dashboard Kage Bunshin Lab history."""
    existing: list[dict[str, Any]] = []
    if output_path.exists():
        try:
            loaded = json.loads(output_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = [e for e in loaded if e.get("wave") != 2]
        except Exception:
            existing = []

    bars = report.get("bar_counts", {})
    dataset_label = (
        f"M5 16-24 ({bars.get('train_m5', 0):,}b) + M3 20-24 ({bars.get('train_m3', 0):,}b) "
        f"+ M1 24 ({bars.get('train_m1', 0):,}b) | IS-Val 2025 | OOS 2026 Sealed"
    )

    def _board(step_data: dict[str, Any], win_lbl: str) -> list[dict[str, Any]]:
        rows = step_data.get("ranked", [])
        board: list[dict[str, Any]] = []
        for idx, r in enumerate(rows, start=1):
            sm = r["summary"]
            is_win = r["label"] == win_lbl
            status = (
                "CHAMPION"
                if is_win
                else ("STABLE" if sm["passes_stability_gate"] else ("POS_2OF3" if sm["passes_bench_gate"] else "REJECTED"))
            )
            # Pull M5 Train metrics from Bench-1 for trade count & WR display
            b1_m5 = r["benchmarks"]["bench1_tp50_opp_close"]["train_m5"]
            board.append(
                {
                    "rank": idx,
                    "clone_id": r["label"],
                    "description": (
                        f"EqExp {sm['mean_eq_exp_r']:+.4f}R | Exp/1R {sm['mean_eq_exp_1r']:+.4f} "
                        f"| Ret/DD {sm['mean_eq_ret_dd']:.2f} | Bench+ {sm['benchmarks_positive']}/3 | R{r['complexity_rank']}"
                    ),
                    "net_pnl": f"{sm['mean_eq_exp_r']:+.4f}R/cyc",
                    "max_dd": f"{sm['mean_eq_max_dd_r']:.2f}R (W:{sm['worst_cycle_loss_r']:.2f}R)",
                    "win_rate": f"{b1_m5['win_rate_cycles']*100:.1f}%",
                    "max_streak": f"1R:{sm['mean_eq_exp_1r']:+.3f}",
                    "trades": b1_m5["closed_cycles"],
                    "status": status,
                }
            )
        return board

    s2a = report["step_2a_cl_closely"]
    s2b = report["step_2b_hsl"]
    s2c = report["step_2c_virgin"]
    s2d = report["step_2d_entry"]
    top3_lbls = [x["label"] for x in report.get("top3_finalists_verified", [])]

    wave2_entries = [
        {
            "wave": 2,
            "decision_ref": "E2-W2-Q5-CL",
            "title": "Wave 2 Step 2A: K5-CL x Closely Stop Width (Fixed-Risk 1R)",
            "clones_count": len(s2a.get("ranked", [])),
            "dataset_bars": dataset_label,
            "objective": "Menguji ambang Cut Loss (5%/7.5%/10%/15%/Base20) & interaksi lebar SL Closely di atas 3 Benchmark TP (Equal-Regime M5+M3+M1).",
            "hypothesis_tested": "CL terlalu sempit memicu false CL, sedangkan Closely tanpa filter memperbesar jarak SL dan mengubah Return/DD.",
            "methodology_architecture": "Fixed-Risk 1R to CL, Equal-Regime (1/3 M5 + 1/3 M3 + 1/3 M1) x 3 Orthogonal TP Benchmarks.",
            "champion_id": s2a["winner"]["label"],
            "champion_desc": f"CL={s2a['winner']['cfg']['cl_rule']}, Closely={s2a['winner']['cfg']['enable_closely']} ({s2a['winner']['cfg']['closely_fibo_rule']})",
            "champion_metrics": s2a["winner"]["summary"],
            "key_findings": [
                f"Mean Equal-Regime Expectancy: {s2a['winner']['summary']['mean_eq_exp_r']:+.4f}R/siklus.",
                f"Lolos >=2/3 Benchmark: {s2a['winner']['summary']['benchmarks_positive']}/3; Stability: {s2a['winner']['summary']['benchmarks_stable']}/3.",
            ],
            "full_leaderboard": _board(s2a, s2a["winner"]["label"]),
        },
        {
            "wave": 2,
            "decision_ref": "E2-W2-Q5-HSL",
            "title": "Wave 2 Step 2B: Emergency Hard SL Broker (K5-HSL)",
            "clones_count": len(s2b.get("ranked", [])),
            "dataset_bars": dataset_label,
            "objective": "Menguji jarak Hard SL (-38.2% vs -50% vs -75%) dengan guardrail Max DD & Worst Single Cycle Loss.",
            "hypothesis_tested": "Hard SL terlalu dekat tersapu wick sebelum close CL, terlalu jauh memperburuk tail loss saat spike.",
            "methodology_architecture": "Fixed Step 2A Winner -> Sweep K5-HSL x 3 Benchmark TP.",
            "champion_id": s2b["winner"]["label"],
            "champion_desc": f"HardSL={s2b['winner']['cfg']['hard_sl_rule']}",
            "champion_metrics": s2b["winner"]["summary"],
            "key_findings": [
                f"Worst Single Cycle Loss: {s2b['winner']['summary']['worst_cycle_loss_r']:.2f}R; Mean Max DD: {s2b['winner']['summary']['mean_eq_max_dd_r']:.2f}R."
            ],
            "full_leaderboard": _board(s2b, s2b["winner"]["label"]),
        },
        {
            "wave": 2,
            "decision_ref": "E2-W2-Q5-VIR",
            "title": "Wave 2 Step 2C: Virgin / Unused Area Touch #2->#3+ (K5-VIR)",
            "clones_count": len(s2c.get("ranked", [])),
            "dataset_bars": dataset_label,
            "objective": "Membandingkan V1 Strict Virgin vs V2 Reset Half Risk vs V3 50% Depth Gate.",
            "hypothesis_tested": "Membatasi area termitigasi menurunkan CL hit rate pada Touch #2/#3+.",
            "methodology_architecture": "Fixed Step 2B Winner -> Sweep K5-VIR x 3 Benchmark TP.",
            "champion_id": s2c["winner"]["label"],
            "champion_desc": f"Virgin={s2c['winner']['cfg']['virgin_rule']}",
            "champion_metrics": s2c["winner"]["summary"],
            "key_findings": [
                f"Mean Equal-Regime Expectancy: {s2c['winner']['summary']['mean_eq_exp_r']:+.4f}R (Exp/1R: {s2c['winner']['summary']['mean_eq_exp_1r']:+.4f})."
            ],
            "full_leaderboard": _board(s2c, s2c["winner"]["label"]),
        },
        {
            "wave": 2,
            "decision_ref": "E2-W2-Q5-ENTRY",
            "title": "Wave 2 Step 2D: Entry Mode (E1/E2/E3), Timing (E-A/E-B) & R10 + IS-Val 2025",
            "clones_count": len(s2d.get("ranked", [])),
            "dataset_bars": dataset_label,
            "objective": "Menyeleksi Top-3 Entry Q5 lintas 3 Benchmark TP lalu verifikasi 1x pada IS-Val 2025, Fraktal M30/M5 & Compat M1 20-23.",
            "hypothesis_tested": "Eksekusi Entry & timing terbaik konsisten positif di >=2/3 Benchmark TP serta di rezim tenang maupun volatil 2025.",
            "methodology_architecture": "17 non-redundant Entry x Timing x R10 clones -> Top-3 -> 1x Holdout IS-Val 2025 & Fractal Gate.",
            "champion_id": s2d["winner"]["label"],
            "champion_desc": f"Top-3 Finalists: {', '.join(top3_lbls)}",
            "champion_metrics": s2d["winner"]["summary"],
            "key_findings": [
                f"Top-3 dibawa ke Wave 3 (Naruto): {', '.join(top3_lbls)}.",
                f"Primary Champion Mean EqExp: {s2d['winner']['summary']['mean_eq_exp_r']:+.4f}R/siklus.",
            ],
            "full_leaderboard": _board(s2d, s2d["winner"]["label"]),
        },
    ]

    merged = existing + wave2_entries
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    return output_path


def run_wave2_kage_bunshin(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    max_workers: int | None = None,
    report_path: Path = DEFAULT_WAVE2_REPORT_PATH,
) -> dict[str, Any]:
    """Execute full Stage 3 Wave 2 Sequential Kage Bunshin (Q5 Entry & Fixed-Risk 1R)."""
    t0 = time.perf_counter()
    print("[Wave2] Loading & resampling non-OOS candle slices...", flush=True)
    slices = load_wave2_candle_slices(parquet_path=parquet_path)
    print(f"[Wave2] Loaded {len(slices)} slices in {time.perf_counter()-t0:.1f}s", flush=True)
    base_cfg = Engine2Config.wave1_locked(timeframe="M5")

    # Step 2A: K5-CL x Closely
    ts = time.perf_counter()
    specs_2a = _build_step2a_cl_closely_specs(base_cfg)
    raw_2a = run_specs_across_benchmarks_and_regimes(
        specs_2a, slices, slice_keys=IS_TRAIN_REGIMES, max_workers=max_workers
    )
    eval_2a = [evaluate_is_train_candidate(sp, raw_2a[sp.label]) for sp in specs_2a]
    win_2a, ranked_2a = rank_and_select_wave2(eval_2a, occam_delta_r=0.01)
    print(f"[Wave2] Step 2A done ({time.perf_counter()-ts:.1f}s) -> {win_2a['label']} {win_2a['summary']}", flush=True)

    # Step 2B: K5-HSL (guardrail Max DD & Worst Loss)
    ts = time.perf_counter()
    specs_2b = _build_step2b_hsl_specs(win_2a["cfg"])
    raw_2b = run_specs_across_benchmarks_and_regimes(
        specs_2b, slices, slice_keys=IS_TRAIN_REGIMES, max_workers=max_workers
    )
    eval_2b = [evaluate_is_train_candidate(sp, raw_2b[sp.label]) for sp in specs_2b]
    win_2b, ranked_2b = rank_and_select_wave2(eval_2b, occam_delta_r=0.01, guard_max_dd=True)
    print(f"[Wave2] Step 2B done ({time.perf_counter()-ts:.1f}s) -> {win_2b['label']} {win_2b['summary']}", flush=True)

    # Step 2C: K5-VIR
    ts = time.perf_counter()
    specs_2c = _build_step2c_virgin_specs(win_2b["cfg"])
    raw_2c = run_specs_across_benchmarks_and_regimes(
        specs_2c, slices, slice_keys=IS_TRAIN_REGIMES, max_workers=max_workers
    )
    eval_2c = [evaluate_is_train_candidate(sp, raw_2c[sp.label]) for sp in specs_2c]
    win_2c, ranked_2c = rank_and_select_wave2(eval_2c, occam_delta_r=0.01)
    print(f"[Wave2] Step 2C done ({time.perf_counter()-ts:.1f}s) -> {win_2c['label']} {win_2c['summary']}", flush=True)

    # Step 2D: Entry Mode x Timing x R10 -> Top-3
    ts = time.perf_counter()
    specs_2d = _build_step2d_entry_specs(win_2c["cfg"])
    raw_2d = run_specs_across_benchmarks_and_regimes(
        specs_2d, slices, slice_keys=IS_TRAIN_REGIMES, max_workers=max_workers
    )
    eval_2d = [evaluate_is_train_candidate(sp, raw_2d[sp.label]) for sp in specs_2d]
    win_2d, ranked_2d = rank_and_select_wave2(eval_2d, occam_delta_r=0.01)
    print(f"[Wave2] Step 2D done ({time.perf_counter()-ts:.1f}s) -> {win_2d['label']} {win_2d['summary']}", flush=True)

    # Select Top-3 unique candidates (winner first, then next top ranked)
    top3 = [win_2d]
    for r in ranked_2d:
        if len(top3) >= 3:
            break
        if r["label"] != win_2d["label"]:
            top3.append(r)

    # Step 2E: 1x IS-Val (2025) + M30/M5 Fractal + M1 2020-2023 Compatibility + M15 Continuity
    ts = time.perf_counter()
    top3_verified = verify_finalists_holdout_and_fractal(top3, slices, max_workers=max_workers)
    print(f"[Wave2] Step 2E holdout/fractal done ({time.perf_counter()-ts:.1f}s)", flush=True)

    report = {
        "stage": "Stage 3 Wave 2 (Q5 Entry & Fixed-Risk 1R)",
        "oos_sealed_start_utc": OOS_SEALED_START_UTC.isoformat(),
        "benchmarks": BENCHMARK_TPS,
        "bar_counts": {k: len(v) for k, v in slices.items()},
        "step_2a_cl_closely": {"winner": win_2a, "ranked": ranked_2a},
        "step_2b_hsl": {"winner": win_2b, "ranked": ranked_2b},
        "step_2c_virgin": {"winner": win_2c, "ranked": ranked_2c},
        "step_2d_entry": {"winner": win_2d, "ranked": ranked_2d},
        "top3_finalists_verified": top3_verified,
        "wave2_locked_config": win_2d["cfg"],
    }

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    export_wave2_dashboard_history(report)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Engine 2 Stage 3 Wave 2 Kage Bunshin Runner")
    parser.add_argument("--parquet", type=Path, default=DEFAULT_PARQUET_PATH)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--out", type=Path, default=DEFAULT_WAVE2_REPORT_PATH)
    args = parser.parse_args(argv)

    rep = run_wave2_kage_bunshin(
        parquet_path=args.parquet,
        max_workers=args.workers,
        report_path=args.out,
    )
    print(
        json.dumps(
            {
                "step_2a_winner": rep["step_2a_cl_closely"]["winner"]["label"],
                "step_2b_winner": rep["step_2b_hsl"]["winner"]["label"],
                "step_2c_winner": rep["step_2c_virgin"]["winner"]["label"],
                "step_2d_winner": rep["step_2d_entry"]["winner"]["label"],
                "top3": [
                    {
                        "label": x["label"],
                        "is_train": x["summary"],
                        "holdout": x["holdout_gate_summary"],
                    }
                    for x in rep["top3_finalists_verified"]
                ],
                "report": str(args.out),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
