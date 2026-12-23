"""Kage Bunshin CallistoFX v2 Tournament: Risk Gate, Entry Style, Exit Style & Placebo.

RETROSPEKTIF.md Protocol Declaration:
1. Hypotheses:
   - H1 (Friction/Risk Gate): Gating risk >= max(3.5*spread, 0.60*M5_ATR) + SL buffer 0.35*M15_ATR
     eliminates spread/noise death observed in v1 (~31% spread/risk drag).
   - H2 (Entry Style): NEXT_OPEN (market on next M1 open post-CiSD) avoids adverse selection of
     unfilled resting retest limits.
   - H3 (Exit Style): Removing premature TP1=1R+BEP (FIXED_2R, FIXED_3R, TRAIL_M15_ATR3) improves
     asymmetry and Profit Factor.
   - H4 (Confluence): Comparing C0_RAW_SWEEP, C3_HTF_CISD, C4_APLUS, and C5_APLUS_RBR_DBD (Fadli)
     against a deterministic Placebo Coin-Flip control.
2. Primary Objective: mean_r (Fixed-Risk 1R non-compounding, net of Bid/Ask spread + slippage).
3. Hard Guardrails: min_trades >= 40, zero inverted SL (`validate_broker_order_invariant`),
   no same-bar TP, beat Placebo Coin-Flip, OOS 2026+ strictly sealed.
4. Stability & Simplicity Rule: Report 2024 and 2025 separately; winner must hold across both.
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

from src.engine2.callistofx import (
    AblationMode,
    CallistoAPlusSetupEvaluator,
    CallistoConfig,
    CallistoSignal,
    CallistoZoneEvaluator,
    CausalAsianSweepTracker,
    CausalCiSDDetector,
    CausalFVGAndOBTracker,
    CausalHTFStructureTracker,
    CausalTFStructureState,
)
from src.engine2.indicators import ALL_MTF_M1_TO_M15, build_candles_from_polars
from src.engine2.kage_bunshin_amd import DEFAULT_PARQUET_PATH
from src.engine2.kage_bunshin_amd_v2 import _ClosedBucketTracker
from src.engine2.kage_bunshin_callistofx import summarize_r_metrics
from src.engine2.models import (
    Candle,
    ControlType,
    Direction,
    Engine2Config,
    MathAnomalyError,
    compute_r_multiple,
    validate_broker_order_invariant,
)
from src.engine2.mtf_confluence import MTFConfluenceEngine, merge_mtf_zones_intersection

V2_RESULTS_PATH = Path("reports/engine2/kage_bunshin_callistofx_v2_results.json")


class EntryStyle(str, Enum):
    RETEST_LIMIT = "RETEST"
    NEXT_OPEN = "NEXT_OPEN"


class ExitStyle(str, Enum):
    PARTIAL_BEP = "PARTIAL_BEP"
    FIXED_2R = "FIXED_2R"
    FIXED_3R = "FIXED_3R"
    TRAIL_M15_ATR3 = "TRAIL_ATR3"


class RiskProfile(str, Enum):
    RAW_V1 = "RAW"
    ATR_GATED = "GATED"


@dataclass(frozen=True)
class CloneSpec:
    name: str
    mode: AblationMode
    entry_style: EntryStyle
    exit_style: ExitStyle
    risk_profile: RiskProfile
    is_placebo: bool = False


@dataclass
class _PendingV2:
    direction: Direction
    entry_style: EntryStyle
    exit_style: ExitStyle
    limit_price: float
    hard_sl: float
    tp1_price: float
    tp2_price: float
    risk_pts: float
    m15_atr: float
    created_bar: int
    expires_bar: int


@dataclass
class _OpenV2:
    direction: Direction
    exit_style: ExitStyle
    entry_bar: int
    entry_price: float
    init_sl: float
    active_sl: float
    tp1_price: float
    tp2_price: float
    best_fav_px: float
    m15_atr: float
    remaining: float
    realized_r: float
    partial_done: bool


def _placebo_flip(minute_epoch: int, seed: str = "callisto_v2") -> Direction:
    digest = hashlib.blake2b(f"{seed}:{minute_epoch}".encode(), digest_size=1).digest()[0]
    return Direction.BUY if (digest & 1) == 0 else Direction.SELL


def _build_default_clones() -> list[CloneSpec]:
    clones: list[CloneSpec] = []
    # Core ablation x Entry x Exit with ATR_GATED (main focus)
    for mode, mtag in (
        (AblationMode.C0_RAW_SWEEP, "C0"),
        (AblationMode.C3_SWEEP_HTF_CISD, "C3"),
        (AblationMode.C4_APLUS_FULL, "C4"),
        (AblationMode.C5_APLUS_PLUS_RBR_DBD, "C5"),
    ):
        for ent in (EntryStyle.RETEST_LIMIT, EntryStyle.NEXT_OPEN):
            for ex in (ExitStyle.PARTIAL_BEP, ExitStyle.FIXED_2R, ExitStyle.FIXED_3R, ExitStyle.TRAIL_M15_ATR3):
                clones.append(CloneSpec(f"{mtag}|{ent.value}|{ex.value}|GATED", mode, ent, ex, RiskProfile.ATR_GATED))

    # V1 RAW control comparisons (C3 & C0)
    for mode, mtag in ((AblationMode.C0_RAW_SWEEP, "C0"), (AblationMode.C3_SWEEP_HTF_CISD, "C3")):
        clones.append(CloneSpec(f"{mtag}|NEXT_OPEN|FIXED_2R|RAW", mode, EntryStyle.NEXT_OPEN, ExitStyle.FIXED_2R, RiskProfile.RAW_V1))
        clones.append(CloneSpec(f"{mtag}|NEXT_OPEN|TRAIL_ATR3|RAW", mode, EntryStyle.NEXT_OPEN, ExitStyle.TRAIL_M15_ATR3, RiskProfile.RAW_V1))

    # Placebo coin-flip controls on C0 sweep bars (same risk gate & exits)
    for ex in (ExitStyle.FIXED_2R, ExitStyle.FIXED_3R, ExitStyle.TRAIL_M15_ATR3):
        clones.append(
            CloneSpec(
                f"PLACEBO|NEXT_OPEN|{ex.value}|GATED",
                AblationMode.C0_RAW_SWEEP,
                EntryStyle.NEXT_OPEN,
                ex,
                RiskProfile.ATR_GATED,
                is_placebo=True,
            )
        )
    return clones


def _make_plan(
    *,
    spec: CloneSpec,
    sig: CallistoSignal,
    direction: Direction,
    trig_close: float,
    m5_atr: float,
    m15_atr: float,
    spread: float,
    cfg: CallistoConfig,
) -> Optional[_PendingV2]:
    """Build broker-validated pending order plan per risk profile & exit style."""
    if spec.risk_profile == RiskProfile.ATR_GATED:
        buf = max(cfg.min_sl_buffer_pts, 0.35 * max(0.0, m15_atr))
        min_risk = max(3.5 * max(0.05, spread), 0.60 * max(0.0, m5_atr), 1.0)
        # Re-anchor SL wider from sweep extreme using ATR buffer
        if direction == Direction.BUY:
            raw_ext = sig.hard_sl + max(cfg.min_sl_buffer_pts, cfg.sl_atr_buffer * max(0.0, m5_atr))
            hard_sl = raw_ext - buf
        else:
            raw_ext = sig.hard_sl - max(cfg.min_sl_buffer_pts, cfg.sl_atr_buffer * max(0.0, m5_atr))
            hard_sl = raw_ext + buf
    else:
        min_risk = cfg.min_sl_buffer_pts
        hard_sl = sig.hard_sl

    entry_ref = sig.retest_entry if spec.entry_style == EntryStyle.RETEST_LIMIT else trig_close

    # For placebo, mirror SL distance cleanly using fixed ATR-based risk from trig_close
    if spec.is_placebo:
        risk_pts = max(min_risk, 1.0 * max(0.5, m15_atr))
        if direction == Direction.BUY:
            hard_sl = entry_ref - risk_pts
        else:
            hard_sl = entry_ref + risk_pts
    else:
        risk_pts = (entry_ref - hard_sl) if direction == Direction.BUY else (hard_sl - entry_ref)
        if risk_pts < min_risk:
            return None

    if direction == Direction.BUY:
        tp1 = entry_ref + 1.0 * risk_pts
        if spec.exit_style == ExitStyle.FIXED_2R:
            tp2 = entry_ref + 2.0 * risk_pts
        elif spec.exit_style == ExitStyle.FIXED_3R:
            tp2 = entry_ref + 3.0 * risk_pts
        elif spec.exit_style == ExitStyle.PARTIAL_BEP:
            tp2 = max(sig.tp2_price, entry_ref + 2.0 * risk_pts)
        else:
            tp2 = entry_ref + 100.0 * risk_pts  # uncapped trail
    else:
        tp1 = entry_ref - 1.0 * risk_pts
        if spec.exit_style == ExitStyle.FIXED_2R:
            tp2 = entry_ref - 2.0 * risk_pts
        elif spec.exit_style == ExitStyle.FIXED_3R:
            tp2 = entry_ref - 3.0 * risk_pts
        elif spec.exit_style == ExitStyle.PARTIAL_BEP:
            tp2 = min(sig.tp2_price, entry_ref - 2.0 * risk_pts)
        else:
            tp2 = entry_ref - 100.0 * risk_pts

    try:
        validate_broker_order_invariant(direction, entry_ref, hard_sl, tp1, min_buffer=cfg.min_sl_buffer_pts)
        validate_broker_order_invariant(direction, entry_ref, hard_sl, tp2, min_buffer=cfg.min_sl_buffer_pts)
    except MathAnomalyError:
        return None

    return _PendingV2(
        direction=direction,
        entry_style=spec.entry_style,
        exit_style=spec.exit_style,
        limit_price=entry_ref,
        hard_sl=hard_sl,
        tp1_price=tp1,
        tp2_price=tp2,
        risk_pts=risk_pts,
        m15_atr=max(0.5, m15_atr),
        created_bar=0,
        expires_bar=0,
    )


def _fill_v2(
    pend: _PendingV2,
    m1: Candle,
    bar_idx: int,
    slippage_pts: float,
    cfg: CallistoConfig,
) -> Optional[_OpenV2]:
    sp = max(0.01, m1.spread)
    if pend.entry_style == EntryStyle.NEXT_OPEN:
        fill_px = (m1.open + sp + slippage_pts) if pend.direction == Direction.BUY else (m1.open - slippage_pts)
        # Re-anchor targets strictly to actual fill distance
        risk = (fill_px - pend.hard_sl) if pend.direction == Direction.BUY else (pend.hard_sl - fill_px)
        if risk < cfg.min_sl_buffer_pts:
            return None
        if pend.direction == Direction.BUY:
            tp1 = fill_px + 1.0 * risk
            tp2 = fill_px + (2.0 if pend.exit_style == ExitStyle.FIXED_2R else 3.0 if pend.exit_style == ExitStyle.FIXED_3R else 100.0) * risk
            if pend.exit_style == ExitStyle.PARTIAL_BEP:
                tp2 = max(pend.tp2_price, fill_px + 2.0 * risk)
        else:
            tp1 = fill_px - 1.0 * risk
            tp2 = fill_px - (2.0 if pend.exit_style == ExitStyle.FIXED_2R else 3.0 if pend.exit_style == ExitStyle.FIXED_3R else 100.0) * risk
            if pend.exit_style == ExitStyle.PARTIAL_BEP:
                tp2 = min(pend.tp2_price, fill_px - 2.0 * risk)
    else:
        if pend.direction == Direction.BUY:
            if m1.low + sp > pend.limit_price:
                return None
            fill_px = min(pend.limit_price, m1.open + sp) + slippage_pts
        else:
            if m1.high < pend.limit_price:
                return None
            fill_px = max(pend.limit_price, m1.open) - slippage_pts
        tp1 = pend.tp1_price
        tp2 = pend.tp2_price

    try:
        validate_broker_order_invariant(pend.direction, fill_px, pend.hard_sl, tp1, min_buffer=cfg.min_sl_buffer_pts)
    except MathAnomalyError:
        return None

    return _OpenV2(
        direction=pend.direction,
        exit_style=pend.exit_style,
        entry_bar=bar_idx,
        entry_price=fill_px,
        init_sl=pend.hard_sl,
        active_sl=pend.hard_sl,
        tp1_price=tp1,
        tp2_price=tp2,
        best_fav_px=fill_px,
        m15_atr=pend.m15_atr,
        remaining=1.0,
        realized_r=0.0,
        partial_done=False,
    )


def _step_open_v2(
    op: _OpenV2,
    m1: Candle,
    bar_idx: int,
    slippage_pts: float,
    cur_m15_atr: float,
) -> Optional[float]:
    if bar_idx <= op.entry_bar:
        return None
    sp = max(0.01, m1.spread)

    if op.direction == Direction.BUY:
        if m1.low <= op.active_sl:
            exit_px = min(op.active_sl, m1.open) - slippage_pts
            op.realized_r += compute_r_multiple(Direction.BUY, op.entry_price, op.init_sl, exit_px, op.remaining)
            return op.realized_r

        if op.exit_style == ExitStyle.PARTIAL_BEP:
            if not op.partial_done and m1.high >= op.tp1_price:
                op.realized_r += compute_r_multiple(Direction.BUY, op.entry_price, op.init_sl, op.tp1_price, 0.5)
                op.remaining = 0.5
                op.partial_done = True
                op.active_sl = max(op.active_sl, op.entry_price)
            if op.partial_done and m1.high >= op.tp2_price:
                op.realized_r += compute_r_multiple(Direction.BUY, op.entry_price, op.init_sl, op.tp2_price, op.remaining)
                return op.realized_r
        elif op.exit_style in (ExitStyle.FIXED_2R, ExitStyle.FIXED_3R):
            if m1.high >= op.tp2_price:
                op.realized_r += compute_r_multiple(Direction.BUY, op.entry_price, op.init_sl, op.tp2_price, 1.0)
                return op.realized_r
        else:  # TRAIL_M15_ATR3
            if m1.high > op.best_fav_px:
                op.best_fav_px = m1.high
                atr_use = cur_m15_atr if cur_m15_atr > 0.0 else op.m15_atr
                cand_sl = op.best_fav_px - 3.0 * atr_use
                if cand_sl > op.active_sl:
                    op.active_sl = cand_sl
    else:
        ask_high = m1.high + sp
        ask_low = m1.low + sp
        ask_open = m1.open + sp
        if ask_high >= op.active_sl:
            exit_px = max(op.active_sl, ask_open) + slippage_pts
            op.realized_r += compute_r_multiple(Direction.SELL, op.entry_price, op.init_sl, exit_px, op.remaining)
            return op.realized_r

        if op.exit_style == ExitStyle.PARTIAL_BEP:
            if not op.partial_done and ask_low <= op.tp1_price:
                op.realized_r += compute_r_multiple(Direction.SELL, op.entry_price, op.init_sl, op.tp1_price, 0.5)
                op.remaining = 0.5
                op.partial_done = True
                op.active_sl = min(op.active_sl, op.entry_price)
            if op.partial_done and ask_low <= op.tp2_price:
                op.realized_r += compute_r_multiple(Direction.SELL, op.entry_price, op.init_sl, op.tp2_price, op.remaining)
                return op.realized_r
        elif op.exit_style in (ExitStyle.FIXED_2R, ExitStyle.FIXED_3R):
            if ask_low <= op.tp2_price:
                op.realized_r += compute_r_multiple(Direction.SELL, op.entry_price, op.init_sl, op.tp2_price, 1.0)
                return op.realized_r
        else:  # TRAIL_M15_ATR3
            if ask_low < op.best_fav_px:
                op.best_fav_px = ask_low
                atr_use = cur_m15_atr if cur_m15_atr > 0.0 else op.m15_atr
                cand_sl = op.best_fav_px + 3.0 * atr_use
                if cand_sl < op.active_sl:
                    op.active_sl = cand_sl
    return None


def _run_v2_quarter_worker(args: tuple[str, str, str, str, str, int, float, bool]) -> dict[str, Any]:
    parquet_s, warm_s, eval_s, end_s, trigger_tf, year_tag, slippage_pts, include_fadli_mtf = args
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
    clones = _build_default_clones()
    tf_trig = trigger_tf.upper()

    htf_struct = CausalHTFStructureTracker(left=cfg.swing_left, right=cfg.swing_right)
    ltf_struct_m5 = CausalTFStructureState(left=cfg.swing_left, right=cfg.swing_right)
    ltf_struct_m1 = CausalTFStructureState(left=cfg.swing_left, right=cfg.swing_right)
    asia_tracker = CausalAsianSweepTracker(cfg=cfg)
    fvg_m15 = CausalFVGAndOBTracker("M15", cfg=cfg)
    fvg_m5 = CausalFVGAndOBTracker("M5", cfg=cfg)
    fvg_m1 = CausalFVGAndOBTracker("M1", cfg=cfg)
    cisd_m5 = CausalCiSDDetector(max_lookback=cfg.max_cisd_lookback_bars)
    cisd_m1 = CausalCiSDDetector(max_lookback=cfg.max_cisd_lookback_bars)
    zone_eval_engine = CallistoZoneEvaluator(cfg=cfg)
    setup_eval_engine = CallistoAPlusSetupEvaluator(cfg=cfg)

    tr_m5 = _ClosedBucketTracker(5)
    tr_m15 = _ClosedBucketTracker(15)
    tr_h1 = _ClosedBucketTracker(60)
    tr_h4 = _ClosedBucketTracker(240)

    mtf_fadli = (
        MTFConfluenceEngine(timeframes=ALL_MTF_M1_TO_M15, cfg=Engine2Config.mtf_calibrated(timeframe="M1"))
        if include_fadli_mtf
        else None
    )

    states: dict[str, dict[str, Any]] = {
        c.name: {
            "spec": c,
            "pending": None,
            "open": None,
            "r_list": [],
            "signals": 0,
            "last_sig_bar": -10**9,
        }
        for c in clones
    }
    last_m1_s = ltf_struct_m1.current_snapshot()
    last_m5_s = ltf_struct_m5.current_snapshot()

    for idx, m1 in enumerate(candles):
        sp = max(0.01, m1.spread)
        cur_m15_atr = tr_m15.atr14

        for st in states.values():
            op: Optional[_OpenV2] = st["open"]
            if op is not None:
                res_r = _step_open_v2(op, m1, idx, slippage_pts, cur_m15_atr)
                if res_r is not None:
                    if op.entry_bar >= eval_start_bar:
                        st["r_list"].append(res_r)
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
                                    st["r_list"].append(r_sl)
                            elif filled.direction == Direction.SELL and m1.high + sp >= filled.active_sl:
                                exit_px = max(filled.active_sl, m1.open + sp) + slippage_pts
                                r_sl = compute_r_multiple(Direction.SELL, filled.entry_price, filled.init_sl, exit_px, 1.0)
                                if filled.entry_bar >= eval_start_bar:
                                    st["r_list"].append(r_sl)
                            else:
                                st["open"] = filled
                            st["pending"] = None
                        elif pend.entry_style == EntryStyle.RETEST_LIMIT:
                            if pend.direction == Direction.BUY and m1.high >= pend.tp1_price:
                                st["pending"] = None
                            elif pend.direction == Direction.SELL and m1.low + sp <= pend.tp1_price:
                                st["pending"] = None

        c5 = tr_m5.push_m1(m1)
        c15 = tr_m15.push_m1(m1)
        c60 = tr_h1.push_m1(m1)
        c240 = tr_h4.push_m1(m1)
        if c240 is not None:
            htf_struct.push_closed("H4", c240)
        if c60 is not None:
            htf_struct.push_closed("H1", c60)
        if c15 is not None:
            htf_struct.push_closed("M15", c15)
            fvg_m15.push_closed(c15)
        if c5 is not None:
            last_m5_s = ltf_struct_m5.push_closed(c5)
            fvg_m5.push_closed(c5)
            cisd_m5.push_closed(c5)
        last_m1_s = ltf_struct_m1.push_closed(m1)
        fvg_m1.push_closed(m1)
        cisd_m1.push_closed(m1)
        asia_snap = asia_tracker.push_m1(m1)
        if mtf_fadli is not None:
            mtf_fadli.push_m1(m1)

        if idx < eval_start_bar or not asia_snap.asia_locked:
            continue
        trig_bar = m1 if tf_trig == "M1" else c5
        if trig_bar is None:
            continue

        cand_dirs: list[tuple[Direction, float, float]] = []
        if asia_snap.reclaimed_low and asia_snap.sweep_low_age <= cfg.max_sweep_bars:
            cand_dirs.append((Direction.BUY, asia_snap.sweep_low_extreme, max(trig_bar.high, asia_snap.asia_low)))
        if asia_snap.reclaimed_high and asia_snap.sweep_high_age <= cfg.max_sweep_bars:
            cand_dirs.append((Direction.SELL, min(trig_bar.low, asia_snap.asia_high), asia_snap.sweep_high_extreme))
        if not cand_dirs:
            continue

        htf_snap = htf_struct.snapshot()
        ltf_struct = last_m1_s if tf_trig == "M1" else last_m5_s
        m5_atr = tr_m5.atr14 if tr_m5.atr14 > 0.0 else max(0.5, m1.high - m1.low)
        m15_atr = tr_m15.atr14 if tr_m15.atr14 > 0.0 else 1.5 * m5_atr
        cisd_det = cisd_m1 if tf_trig == "M1" else cisd_m5
        smc_zones = list(fvg_m15.active_zones) + list(fvg_m5.active_zones)
        if tf_trig == "M1":
            smc_zones.extend(fvg_m1.active_zones)
        raw_fadli = mtf_fadli.active_zones(include_candidates=True) if mtf_fadli is not None else ()

        # Cache per-direction signal evaluations across all 36+ clones
        for direction, probe_lo, probe_hi in cand_dirs:
            cisd_trig = cisd_det.check_trigger(direction, sweep_context_valid=True)
            if raw_fadli:
                tol = cfg.zone_overlap_tol_pts
                lo_b = min(probe_lo, probe_hi) - tol
                hi_b = max(probe_lo, probe_hi) + tol
                target_ct = ControlType.RBR if direction == Direction.BUY else ControlType.DBD
                near_items = [it for it in raw_fadli if it.zone.control_type == target_ct and max(it.low, lo_b) <= min(it.high, hi_b)]
                fadli_zones = merge_mtf_zones_intersection(near_items, min_tf_count=1, include_candidates=True) if near_items else ()
            else:
                fadli_zones = ()

            zeval = zone_eval_engine.evaluate(
                direction,
                probe_lo,
                probe_hi,
                htf_eq=htf_snap.equilibrium,
                asia_eq=asia_snap.asia_eq,
                smc_zones=smc_zones,
                fadli_zones=fadli_zones,
            )
            retest_anchor = 0.5 * (zeval.matched_zone_low + zeval.matched_zone_high) if (zeval.has_smc_poi or zeval.has_rbr_dbd_fadli) else None

            sig_cache: dict[AblationMode, Optional[CallistoSignal]] = {}
            for m in (
                AblationMode.C0_RAW_SWEEP,
                AblationMode.C3_SWEEP_HTF_CISD,
                AblationMode.C4_APLUS_FULL,
                AblationMode.C5_APLUS_PLUS_RBR_DBD,
            ):
                sig_cache[m] = setup_eval_engine.evaluate(
                    mode=m,
                    direction=direction,
                    trigger_bar=trig_bar,
                    htf=htf_snap,
                    asia=asia_snap,
                    zone_eval=zeval,
                    cisd=cisd_trig,
                    ltf_structure=ltf_struct,
                    ltf_atr=m5_atr,
                    retest_anchor=retest_anchor,
                )

            for st in states.values():
                if st["open"] is not None or st["pending"] is not None:
                    continue
                if idx - st["last_sig_bar"] < 30:
                    continue
                spec: CloneSpec = st["spec"]
                sig = sig_cache.get(spec.mode)
                if sig is None:
                    continue
                eff_dir = _placebo_flip(m1.minute_epoch) if spec.is_placebo else direction
                plan = _make_plan(
                    spec=spec,
                    sig=sig,
                    direction=eff_dir,
                    trig_close=trig_bar.close,
                    m5_atr=m5_atr,
                    m15_atr=m15_atr,
                    spread=m1.spread,
                    cfg=cfg,
                )
                if plan is not None:
                    plan.created_bar = idx
                    plan.expires_bar = idx + (5 if spec.entry_style == EntryStyle.NEXT_OPEN else cfg.retest_validity_bars * (5 if tf_trig == "M5" else 1))
                    st["pending"] = plan
                    st["signals"] += 1
                    st["last_sig_bar"] = idx

    return {
        "year": year_tag,
        "eval_bars": max(0, len(candles) - eval_start_bar),
        "clones": {
            name: {"signals": st["signals"], "raw_r": st["r_list"]}
            for name, st in states.items()
        },
    }


def run_v2_tournament(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    *,
    start_year: int = 2024,
    end_year: int = 2025,
    trigger_tf: str = "M5",
    slippage_pts: float = 0.05,
    include_fadli_mtf: bool = True,
    warmup_days: int = 10,
    max_workers: Optional[int] = None,
    allow_oos_2026: bool = False,
    output_path: Optional[Path] = V2_RESULTS_PATH,
) -> dict[str, Any]:
    if end_year >= 2026 and not allow_oos_2026:
        raise ValueError("RETROSPEKTIF OOS SEAL: years >= 2026 are sealed unless allow_oos_2026=True")

    tasks: list[tuple[str, str, str, str, str, int, float, bool]] = []
    for y in range(start_year, end_year + 1):
        for q_start_m in (1, 4, 7, 10):
            eval_dt = datetime(y, q_start_m, 1)
            end_y = y + 1 if q_start_m == 10 else y
            end_m = 1 if q_start_m == 10 else q_start_m + 3
            end_dt = datetime(end_y, end_m, 1)
            warm_dt = eval_dt - timedelta(days=warmup_days)
            tasks.append((str(parquet_path), warm_dt.isoformat(), eval_dt.isoformat(), end_dt.isoformat(), trigger_tf, y, slippage_pts, include_fadli_mtf))

    workers = max_workers or min(4, max(1, os.cpu_count() or 2))
    with ProcessPoolExecutor(max_workers=workers) as ex:
        chunks = list(ex.map(_run_v2_quarter_worker, tasks))

    all_r: dict[str, list[float]] = {}
    by_year_r: dict[str, dict[int, list[float]]] = {}
    sigs: dict[str, int] = {}
    total_bars = 0
    for ch in chunks:
        yr = int(ch["year"])
        total_bars += int(ch["eval_bars"])
        for name, data in ch["clones"].items():
            all_r.setdefault(name, []).extend(data["raw_r"])
            by_year_r.setdefault(name, {}).setdefault(yr, []).extend(data["raw_r"])
            sigs[name] = sigs.get(name, 0) + int(data["signals"])

    rows: list[dict[str, Any]] = []
    for name, r_list in all_r.items():
        m = summarize_r_metrics(r_list)
        m["name"] = name
        m["signals"] = sigs[name]
        m["by_year"] = {
            str(yr): summarize_r_metrics(yr_r)["total_r"]
            for yr, yr_r in sorted(by_year_r[name].items())
        }
        m["pf_by_year"] = {
            str(yr): summarize_r_metrics(yr_r)["profit_factor"]
            for yr, yr_r in sorted(by_year_r[name].items())
        }
        rows.append(m)

    rows.sort(key=lambda r: (r["trades"] >= 40, r["mean_r"], r["profit_factor"]), reverse=True)

    result = {
        "trigger_tf": trigger_tf.upper(),
        "period": f"{start_year}-{end_year}",
        "m1_bars": total_bars,
        "slippage_pts": slippage_pts,
        "leaderboard": rows,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run CallistoFX v2 Kage Bunshin Tournament")
    parser.add_argument("--start-year", type=int, default=2024)
    parser.add_argument("--end-year", type=int, default=2025)
    parser.add_argument("--trigger-tf", type=str, default="M5", choices=("M1", "M5"))
    parser.add_argument("--output", type=Path, default=V2_RESULTS_PATH)
    parser.add_argument("--allow-oos-2026", action="store_true")
    args = parser.parse_args()

    out = run_v2_tournament(
        start_year=args.start_year,
        end_year=args.end_year,
        trigger_tf=args.trigger_tf,
        allow_oos_2026=args.allow_oos_2026,
        output_path=args.output,
    )
    print(f"=== CallistoFX v2 ({out['trigger_tf']}, {out['period']}, bars={out['m1_bars']}) ===")
    for row in out["leaderboard"][:20]:
        print(
            f"{row['name']:36s} n={row['trades']:4d} wr={row['win_rate']:.3f} "
            f"totR={row['total_r']:+7.2f} meanR={row['mean_r']:+.4f} pf={row['profit_factor']:.2f} "
            f"dd={row['max_dd_r']:6.2f} yrs={row['by_year']}"
        )
