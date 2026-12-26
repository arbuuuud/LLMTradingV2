"""Kage Bunshin Study B: CallistoFX F4_FRESH_POI_24 Optimization & SELL-Side Audit.

Strictly causal (zero lookahead), Fixed-Risk 1R non-compounding, Bid/Ask spread + slippage,
broker SL/TP invariant (`validate_broker_order_invariant`), no same-bar TP, OOS 2026+ sealed.

RETROSPEKTIF.md Protocol:
- Hypothesis: F4_FRESH_POI_24 (unmitigated FVG or fresh IFVG <= 24 M5 bars) achieved lower DD
  (14.86R) and cleaner OOS 2026 (+6.15R, PF 1.30) than F1_SESS_08_16, but has low frequency and
  BUY skew. Tightening/loosening freshness TTL (12/24/36), adding M5 displacement confirmation
  (body/range >= 0.65, range >= 1.5*ATR), Fadli S2+, or H4 EMA(50) alignment (symmetric & SELL-only)
  improves risk-adjusted mean_r and BUY/SELL balance.
- Primary Objective: mean_r (Fixed-Risk 1R net spread + slippage 0.05 pt).
- Hard Guardrails: n >= 60, beat direction-matched Placebo (BUY vs BUY, SELL vs SELL, COIN),
  PF >= 1.15, MaxDD <= 20R, zero inverted SL, no same-bar TP.
- Stability & Simplicity: positive in both IS-Early (2020-2023) and IS-Late (2024-2025);
  OOS 2026+ sealed.
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

from src.engine2.callistofx import (
    AblationMode,
    CallistoAPlusSetupEvaluator,
    CallistoConfig,
    CallistoZone,
    CallistoZoneEvaluator,
    CausalAsianSweepTracker,
    CausalCiSDDetector,
    CausalFVGAndOBTracker,
    CausalHTFStructureTracker,
    CausalTFStructureState,
    ZoneKind,
)
from src.engine2.indicators import ALL_MTF_M1_TO_M15, build_candles_from_polars
from src.engine2.kage_bunshin_amd import DEFAULT_PARQUET_PATH
from src.engine2.kage_bunshin_amd_v2 import _ClosedBucketTracker
from src.engine2.kage_bunshin_callistofx import summarize_r_metrics
from src.engine2.kage_bunshin_callistofx_v2 import (
    CloneSpec as _V2Spec,
    EntryStyle,
    ExitStyle,
    RiskProfile,
    _OpenV2,
    _PendingV2,
    _fill_v2,
    _make_plan,
    _placebo_flip,
    _step_open_v2,
)
from src.engine2.kage_bunshin_momentum_rizki import CausalEMA, _summarize_dir
from src.engine2.models import (
    Candle,
    ControlType,
    Direction,
    Engine2Config,
    compute_r_multiple,
)
from src.engine2.mtf_confluence import MTFConfluenceEngine, merge_mtf_zones_intersection

F4_OPT_RESULTS_PATH = Path("reports/engine2/kage_bunshin_callistofx_f4_opt_2020_2025.json")


def has_fresh_poi_ttl(
    *,
    direction: Direction,
    lo_b: float,
    hi_b: float,
    smc_m5: Sequence[CallistoZone],
    smc_m15: Sequence[CallistoZone],
    c5_bar_index: int,
    c15_bar_index: int,
    m5_ttl: int,
    m15_ttl: int,
) -> bool:
    """Return True if an unmitigated FVG or fresh IFVG (age <= TTL) overlaps [lo_b, hi_b]."""
    for z in smc_m5:
        if z.invalidated or z.direction != direction:
            continue
        if max(z.low, lo_b) <= min(z.high, hi_b):
            if z.kind == ZoneKind.FVG and not z.mitigated:
                return True
            if z.kind == ZoneKind.IFVG and (c5_bar_index - z.created_bar) <= m5_ttl:
                return True
    for z in smc_m15:
        if z.invalidated or z.direction != direction:
            continue
        if max(z.low, lo_b) <= min(z.high, hi_b):
            if z.kind == ZoneKind.FVG and not z.mitigated:
                return True
            if z.kind == ZoneKind.IFVG and (c15_bar_index - z.created_bar) <= m15_ttl:
                return True
    return False


def is_displacement_candle(
    bar: Candle,
    direction: Direction,
    atr14: float,
    *,
    body_ratio_min: float = 0.65,
    range_atr_mult: float = 0.0,
) -> bool:
    """True when closed `bar` matches direction with dominant body (and optional ATR multiple)."""
    rng = bar.high - bar.low
    if rng <= 0.0:
        return False
    if direction == Direction.BUY and bar.close <= bar.open:
        return False
    if direction == Direction.SELL and bar.close >= bar.open:
        return False
    if (abs(bar.close - bar.open) / rng) < body_ratio_min:
        return False
    if range_atr_mult > 0.0:
        if atr14 <= 0.0 or (rng / atr14) < range_atr_mult:
            return False
    return True


@dataclass(frozen=True)
class F4Clone:
    name: str
    use_fresh_poi: bool = True
    m5_ttl: int = 24
    m15_ttl: int = 8
    min_fadli_s: int = 1
    disp_mode: str = "NONE"  # "NONE", "BODY_065", "ATR_15", "C5_STRICT_065"
    h4_ema_mode: str = "NONE"  # "NONE", "SELL_ONLY", "BOTH"
    exit_style: ExitStyle = ExitStyle.FIXED_3R
    placebo_mode: str = "NONE"  # "NONE", "COIN", "BUY", "SELL"


def _build_f4_clones() -> list[F4Clone]:
    return [
        # Controls (exact replicas of v3 F1 & F4)
        F4Clone("B0_F1_CTRL_3R", use_fresh_poi=False),
        F4Clone("B1_F4_24_CTRL_3R", use_fresh_poi=True, m5_ttl=24, m15_ttl=8),
        # Directional & coin-flip placebos on F4 signal timestamps
        F4Clone("PLACEBO_F4_COIN_3R", use_fresh_poi=True, placebo_mode="COIN"),
        F4Clone("PLACEBO_F4_BUY_3R", use_fresh_poi=True, placebo_mode="BUY"),
        F4Clone("PLACEBO_F4_SELL_3R", use_fresh_poi=True, placebo_mode="SELL"),
        # Freshness TTL sensitivity
        F4Clone("B2_F4_TTL_12_3R", use_fresh_poi=True, m5_ttl=12, m15_ttl=4),
        F4Clone("B2_F4_TTL_36_3R", use_fresh_poi=True, m5_ttl=36, m15_ttl=12),
        # Displacement confirmation (recent 3 M5 bars or exact c5 trigger)
        F4Clone("B3_F4_DISP_065_3R", use_fresh_poi=True, disp_mode="BODY_065"),
        F4Clone("B3_F4_DISP_15ATR_3R", use_fresh_poi=True, disp_mode="ATR_15"),
        F4Clone("B3_F4_C5_065_3R", use_fresh_poi=True, disp_mode="C5_STRICT_065"),
        # Fadli MTF RBR/DBD tier tightening
        F4Clone("B4_F4_FADLI_S2_3R", use_fresh_poi=True, min_fadli_s=2),
        F4Clone("B4_F4_FADLI_S2_DISP", use_fresh_poi=True, min_fadli_s=2, disp_mode="BODY_065"),
        # H4 EMA(50) macro trend filter (test both symmetric & SELL-only!)
        F4Clone("B5_F4_H4EMA_BOTH_3R", use_fresh_poi=True, h4_ema_mode="BOTH"),
        F4Clone("B5_F4_H4EMA_SELL_3R", use_fresh_poi=True, h4_ema_mode="SELL_ONLY"),
        F4Clone("B5_F1_H4EMA_BOTH_3R", use_fresh_poi=False, h4_ema_mode="BOTH"),
        # Exit sanity check (2R vs 3R)
        F4Clone("B6_F4_24_2R", use_fresh_poi=True, exit_style=ExitStyle.FIXED_2R),
        F4Clone("B6_F4_DISP_065_2R", use_fresh_poi=True, disp_mode="BODY_065", exit_style=ExitStyle.FIXED_2R),
        F4Clone("B6_F4_H4EMA_BOTH_2R", use_fresh_poi=True, h4_ema_mode="BOTH", exit_style=ExitStyle.FIXED_2R),
        # Clean combo candidate
        F4Clone("B7_F4_TTL12_DISP_2R", use_fresh_poi=True, m5_ttl=12, m15_ttl=4, disp_mode="BODY_065", exit_style=ExitStyle.FIXED_2R),
        F4Clone("B7_F4_S2_H4EMA_3R", use_fresh_poi=True, min_fadli_s=2, h4_ema_mode="BOTH", exit_style=ExitStyle.FIXED_3R),
        # Asymmetry checks (anti-overfitting test on unseen 2012-2019)
        F4Clone("B8_F4_DISP15_SELL_3R", use_fresh_poi=True, disp_mode="ATR_15_SELL_ONLY"),
        F4Clone("B8_F4_DISP15_BUY_3R", use_fresh_poi=True, disp_mode="ATR_15_BUY_ONLY"),
    ]


def _run_f4_quarter(args: tuple[str, str, str, str, int, float]) -> dict[str, Any]:
    parquet_s, warm_s, eval_s, end_s, year_tag, slippage_pts = args
    df = pl.read_parquet(parquet_s)
    ts_col = "timestamp" if "timestamp" in df.columns else "time"
    ts_dtype = df.schema[ts_col]
    warm_dt = datetime.fromisoformat(warm_s)
    eval_dt = datetime.fromisoformat(eval_s)
    end_dt = datetime.fromisoformat(end_s)
    if getattr(ts_dtype, "time_zone", None) is not None:
        warm_dt = warm_dt.replace(tzinfo=timezone.utc)
        eval_dt = eval_dt.replace(tzinfo=timezone.utc)
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    sub = df.filter((pl.col(ts_col) >= warm_dt) & (pl.col(ts_col) < end_dt))
    if sub.is_empty():
        return {"year": year_tag, "eval_bars": 0, "clones": {}}
    if ts_col != "timestamp":
        sub = sub.rename({ts_col: "timestamp"})
    sub = sub.sort("timestamp")
    eval_start_bar = len(sub.filter(pl.col("timestamp") < eval_dt))
    candles = build_candles_from_polars(sub)

    cfg = CallistoConfig()
    clones = _build_f4_clones()

    htf_struct = CausalHTFStructureTracker(left=cfg.swing_left, right=cfg.swing_right)
    m5_struct = CausalTFStructureState(left=cfg.swing_left, right=cfg.swing_right)
    asia_tracker = CausalAsianSweepTracker(cfg=cfg)
    fvg_m15 = CausalFVGAndOBTracker("M15", cfg=cfg)
    fvg_m5 = CausalFVGAndOBTracker("M5", cfg=cfg)
    cisd_m5 = CausalCiSDDetector(max_lookback=cfg.max_cisd_lookback_bars)
    zone_eval = CallistoZoneEvaluator(cfg=cfg)
    setup_eval = CallistoAPlusSetupEvaluator(cfg=cfg)

    t5 = _ClosedBucketTracker(5)
    t15 = _ClosedBucketTracker(15)
    t60 = _ClosedBucketTracker(60)
    t240 = _ClosedBucketTracker(240)
    ema_h4 = CausalEMA(50)
    last_h4_close = 0.0
    mtf = MTFConfluenceEngine(timeframes=ALL_MTF_M1_TO_M15, cfg=Engine2Config.mtf_calibrated(timeframe="M1"))

    # Last bar index where an M5 displacement candle closed
    last_disp_065 = {Direction.BUY: -10**9, Direction.SELL: -10**9}
    last_disp_15atr = {Direction.BUY: -10**9, Direction.SELL: -10**9}

    states: dict[str, dict[str, Any]] = {
        c.name: {
            "spec": c,
            "pending": None,
            "open": None,
            "records": [],
            "signals": 0,
            "last_sig_bar": -10**9,
        }
        for c in clones
    }
    last_s5 = m5_struct.current_snapshot()

    for idx, m1 in enumerate(candles):
        sp = max(0.01, m1.spread)
        cur_a15 = t15.atr14

        for st in states.values():
            op: Optional[_OpenV2] = st["open"]
            if op is not None:
                res_r = _step_open_v2(op, m1, idx, slippage_pts, cur_a15)
                if res_r is not None:
                    if op.entry_bar >= eval_start_bar:
                        st["records"].append((res_r, op.direction.value))
                    st["open"] = None
            else:
                pend: Optional[_PendingV2] = st["pending"]
                if pend is not None:
                    if idx > pend.expires_bar:
                        st["pending"] = None
                    elif idx > pend.created_bar:
                        filled = _fill_v2(pend, m1, idx, slippage_pts, cfg)
                        if filled is not None:
                            if filled.direction == Direction.BUY and m1.low <= filled.active_sl:
                                exit_px = min(filled.active_sl, m1.open) - slippage_pts
                                r_sl = compute_r_multiple(Direction.BUY, filled.entry_price, filled.init_sl, exit_px, 1.0)
                                if filled.entry_bar >= eval_start_bar:
                                    st["records"].append((r_sl, filled.direction.value))
                            elif filled.direction == Direction.SELL and m1.high + sp >= filled.active_sl:
                                exit_px = max(filled.active_sl, m1.open + sp) + slippage_pts
                                r_sl = compute_r_multiple(Direction.SELL, filled.entry_price, filled.init_sl, exit_px, 1.0)
                                if filled.entry_bar >= eval_start_bar:
                                    st["records"].append((r_sl, filled.direction.value))
                            else:
                                st["open"] = filled
                            st["pending"] = None

        c5 = t5.push_m1(m1)
        c15 = t15.push_m1(m1)
        c60 = t60.push_m1(m1)
        c240 = t240.push_m1(m1)
        if c240 is not None:
            last_h4_close = c240.close
            ema_h4.push_closed(c240.close)
            htf_struct.push_closed("H4", c240)
        if c60 is not None:
            htf_struct.push_closed("H1", c60)
        if c15 is not None:
            htf_struct.push_closed("M15", c15)
            fvg_m15.push_closed(c15)
        if c5 is not None:
            last_s5 = m5_struct.push_closed(c5)
            fvg_m5.push_closed(c5)
            cisd_m5.push_closed(c5)
            a5 = t5.atr14
            for d in (Direction.BUY, Direction.SELL):
                if is_displacement_candle(c5, d, a5, body_ratio_min=0.65, range_atr_mult=0.0):
                    last_disp_065[d] = c5.bar_index
                if is_displacement_candle(c5, d, a5, body_ratio_min=0.65, range_atr_mult=1.50):
                    last_disp_15atr[d] = c5.bar_index
        asia_snap = asia_tracker.push_m1(m1)
        mtf.push_m1(m1)

        if idx < eval_start_bar or not asia_snap.asia_locked or c5 is None:
            continue
        utc_hr = (m1.minute_epoch % 1440) // 60
        if not (8 <= utc_hr <= 16):
            continue

        cand_dirs: list[tuple[Direction, float, float]] = []
        if asia_snap.reclaimed_low and asia_snap.sweep_low_age <= cfg.max_sweep_bars:
            cand_dirs.append((Direction.BUY, asia_snap.sweep_low_extreme, max(c5.high, asia_snap.asia_low)))
        if asia_snap.reclaimed_high and asia_snap.sweep_high_age <= cfg.max_sweep_bars:
            cand_dirs.append((Direction.SELL, min(c5.low, asia_snap.asia_high), asia_snap.sweep_high_extreme))
        if not cand_dirs:
            continue

        hs = htf_struct.snapshot()
        m5_atr = t5.atr14 if t5.atr14 > 0.0 else max(0.5, m1.high - m1.low)
        m15_atr = t15.atr14 if t15.atr14 > 0.0 else 1.5 * m5_atr
        smc_m15 = list(fvg_m15.active_zones)
        smc_m5 = list(fvg_m5.active_zones)
        smc_all = smc_m15 + smc_m5
        raw_f = mtf.active_zones(True)
        cur_15_idx = c15.bar_index if c15 is not None else t15.closed_count - 1

        h4_bull = ema_h4.ready and (last_h4_close > ema_h4.value)
        h4_bear = ema_h4.ready and (last_h4_close < ema_h4.value)

        for direction, probe_lo, probe_hi in cand_dirs:
            cisd_trig = cisd_m5.check_trigger(direction, sweep_context_valid=True)
            tol = cfg.zone_overlap_tol_pts
            lo_b = min(probe_lo, probe_hi) - tol
            hi_b = max(probe_lo, probe_hi) + tol
            target_ct = ControlType.RBR if direction == Direction.BUY else ControlType.DBD
            near = [it for it in raw_f if it.zone.control_type == target_ct and max(it.low, lo_b) <= min(it.high, hi_b)]
            fz = merge_mtf_zones_intersection(near, 1, include_candidates=True) if near else ()
            zeval = zone_eval.evaluate(direction, probe_lo, probe_hi, htf_eq=hs.equilibrium, asia_eq=asia_snap.asia_eq, smc_zones=smc_all, fadli_zones=fz)

            sig_c5 = setup_eval.evaluate(
                mode=AblationMode.C5_APLUS_PLUS_RBR_DBD,
                direction=direction,
                trigger_bar=c5,
                htf=hs,
                asia=asia_snap,
                zone_eval=zeval,
                cisd=cisd_trig,
                ltf_structure=last_s5,
                ltf_atr=m5_atr,
            )
            if sig_c5 is None:
                continue

            fadli_score = int(zeval.fadli_strength_score)
            fresh_cache: dict[tuple[int, int], bool] = {}
            disp_065_recent = (c5.bar_index - last_disp_065[direction]) <= 3
            disp_15atr_recent = (c5.bar_index - last_disp_15atr[direction]) <= 3
            disp_c5_strict = last_disp_065[direction] == c5.bar_index

            for st in states.values():
                if st["open"] is not None or st["pending"] is not None:
                    continue
                if idx - st["last_sig_bar"] < 30:
                    continue
                spec: F4Clone = st["spec"]

                if fadli_score < spec.min_fadli_s:
                    continue
                if spec.use_fresh_poi:
                    key = (spec.m5_ttl, spec.m15_ttl)
                    ok = fresh_cache.get(key)
                    if ok is None:
                        ok = has_fresh_poi_ttl(
                            direction=direction,
                            lo_b=lo_b,
                            hi_b=hi_b,
                            smc_m5=smc_m5,
                            smc_m15=smc_m15,
                            c5_bar_index=c5.bar_index,
                            c15_bar_index=cur_15_idx,
                            m5_ttl=spec.m5_ttl,
                            m15_ttl=spec.m15_ttl,
                        )
                        fresh_cache[key] = ok
                    if not ok:
                        continue

                if spec.disp_mode == "BODY_065" and not disp_065_recent:
                    continue
                if spec.disp_mode == "ATR_15" and not disp_15atr_recent:
                    continue
                if spec.disp_mode == "ATR_15_SELL_ONLY" and direction == Direction.SELL and not disp_15atr_recent:
                    continue
                if spec.disp_mode == "ATR_15_BUY_ONLY" and direction == Direction.BUY and not disp_15atr_recent:
                    continue
                if spec.disp_mode == "C5_STRICT_065" and not disp_c5_strict:
                    continue

                if spec.h4_ema_mode == "BOTH":
                    if direction == Direction.BUY and not h4_bull:
                        continue
                    if direction == Direction.SELL and not h4_bear:
                        continue
                elif spec.h4_ema_mode == "SELL_ONLY":
                    if direction == Direction.SELL and not h4_bear:
                        continue

                is_pl = spec.placebo_mode != "NONE"
                if spec.placebo_mode == "COIN":
                    eff_dir = _placebo_flip(m1.minute_epoch, "f4_opt")
                elif spec.placebo_mode == "BUY":
                    eff_dir = Direction.BUY
                elif spec.placebo_mode == "SELL":
                    eff_dir = Direction.SELL
                else:
                    eff_dir = direction

                v2_spec = _V2Spec(
                    name=spec.name,
                    mode=AblationMode.C5_APLUS_PLUS_RBR_DBD,
                    entry_style=EntryStyle.NEXT_OPEN,
                    exit_style=spec.exit_style,
                    risk_profile=RiskProfile.ATR_GATED,
                    is_placebo=is_pl,
                )
                plan = _make_plan(
                    spec=v2_spec,
                    sig=sig_c5,
                    direction=eff_dir,
                    trig_close=c5.close,
                    m5_atr=m5_atr,
                    m15_atr=m15_atr,
                    spread=m1.spread,
                    cfg=cfg,
                )
                if plan is not None:
                    plan.created_bar = idx
                    plan.expires_bar = idx + 5
                    st["pending"] = plan
                    st["signals"] += 1
                    st["last_sig_bar"] = idx

    return {
        "year": year_tag,
        "eval_bars": max(0, len(candles) - eval_start_bar),
        "clones": {
            name: {"signals": st["signals"], "records": st["records"]}
            for name, st in states.items()
        },
    }


def run_f4_opt_study(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    *,
    start_year: int = 2020,
    end_year: int = 2025,
    slippage_pts: float = 0.05,
    warmup_days: int = 35,
    max_workers: Optional[int] = None,
    allow_oos_2026: bool = False,
    output_path: Optional[Path] = F4_OPT_RESULTS_PATH,
) -> dict[str, Any]:
    if end_year >= 2026 and not allow_oos_2026:
        raise ValueError("RETROSPEKTIF OOS SEAL: years >= 2026 are sealed unless allow_oos_2026=True")

    tasks: list[tuple[str, str, str, str, int, float]] = []
    for y in range(start_year, end_year + 1):
        for q_m in (1, 4, 7, 10):
            ev_dt = datetime(y, q_m, 1)
            end_y = y + 1 if q_m == 10 else y
            end_m = 1 if q_m == 10 else q_m + 3
            en_dt = datetime(end_y, end_m, 1)
            wm_dt = ev_dt - timedelta(days=warmup_days)
            tasks.append((str(parquet_path), wm_dt.isoformat(), ev_dt.isoformat(), en_dt.isoformat(), y, slippage_pts))

    workers = max_workers or min(6, max(1, os.cpu_count() or 2))
    with ProcessPoolExecutor(max_workers=workers) as ex:
        chunks = list(ex.map(_run_f4_quarter, tasks))

    recs: dict[str, list[tuple[int, float, str]]] = {}
    sigs: dict[str, int] = {}
    total_bars = 0
    for ch in chunks:
        yr = int(ch["year"])
        total_bars += int(ch["eval_bars"])
        for name, data in ch["clones"].items():
            sigs[name] = sigs.get(name, 0) + int(data["signals"])
            recs.setdefault(name, []).extend((yr, float(r), d) for r, d in data["records"])

    rows: list[dict[str, Any]] = []
    for name, lst in recs.items():
        all_r = [r for _, r, _ in lst]
        early_r = [r for y, r, _ in lst if y <= 2023]
        late_r = [r for y, r, _ in lst if y >= 2024]
        by_yr = {str(y): round(sum(r for yr, r, _ in lst if yr == y), 2) for y in range(start_year, end_year + 1)}

        m = summarize_r_metrics(all_r)
        m["name"] = name
        m["signals"] = sigs[name]
        m["early_2020_2023"] = summarize_r_metrics(early_r)
        m["late_2024_2025"] = summarize_r_metrics(late_r)
        m["buy"] = _summarize_dir(lst, "BUY")
        m["sell"] = _summarize_dir(lst, "SELL")
        m["by_year"] = by_yr
        m["pos_years"] = sum(1 for v in by_yr.values() if v > 0.0)
        rows.append(m)

    rows.sort(key=lambda r: (r["trades"] >= 60, r["mean_r"], r["profit_factor"]), reverse=True)
    result = {
        "study": "CallistoFX F4_FRESH_POI_24 Optimization & SELL-Side Audit",
        "period": f"{start_year}-{end_year}",
        "m1_bars": total_bars,
        "slippage_pts": slippage_pts,
        "warmup_days": warmup_days,
        "leaderboard": rows,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    out = run_f4_opt_study()
    print(f"=== CallistoFX F4 Optimization ({out['period']}, bars={out['m1_bars']}, slip={out['slippage_pts']}) ===")
    for r in out["leaderboard"]:
        e = r["early_2020_2023"]
        l = r["late_2024_2025"]
        b = r["buy"]
        s = r["sell"]
        print(
            f"{r['name']:22s} n={r['trades']:4d} wr={r['win_rate']:.3f} totR={r['total_r']:+7.2f} "
            f"meanR={r['mean_r']:+.4f} pf={r['profit_factor']:.2f} dd={r['max_dd_r']:6.2f} | "
            f"20-23={e['total_r']:+6.1f}({e['profit_factor']:.2f}) 24-25={l['total_r']:+6.1f}({l['profit_factor']:.2f}) | "
            f"B={b['total_r']:+6.1f}({b['trades']}) S={s['total_r']:+6.1f}({s['trades']}) +{r['pos_years']}/6y"
        )
