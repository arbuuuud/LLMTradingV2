"""Kage Bunshin AMD v3: Quality Zone Filter (S>=3 & MaxTF>=M5), D1/H4 Macro Bias, & Trailing ATR.

Reuses v2 causal HTF AMD classifiers (`V6_HTF_M15`, `V7_HYBRID`) and `_MacroRegimeCursor`,
comparing fixed TP vs causal Trailing `3.0 * M15_ATR` across:
  - BASELINE (no AMD): `BASE_S3_20R`, `BASE_S3_H4_20R`, `BASE_S3_H4_TR3`
  - Sideway (`PAC_RANGE_CHOP_S3`): `ACCUMULATION` + `H4 ER < 0.24` + `S3_M5_PLUS`, `TP 1.5R`
  - Manipulation (`JUDAS_S3_M5`, `JUDAS_S3_H4_20R`, `JUDAS_S3_H4_TR3`): `07-16 UTC`, `S3_M5_PLUS`
  - Distribution (`TREND_S3_H4_20R`, `TREND_S3_H4_TR3`): `07-19 UTC`, `S3_M5_PLUS` + `M5 EMA 8/21`
Strictly enforces R8/R9/R11/R13/R15 (`Fixed-Risk 1R`, next-bar Open fill, `OOS 2026+` sealed).
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

from src.engine2.indicators import ALL_MTF_M1_TO_M15, build_candles_from_polars
from src.engine2.kage_bunshin_amd import DEFAULT_PARQUET_PATH, _summarize_r_list
from src.engine2.kage_bunshin_amd_v2 import (
    AMDPhase,
    AMDv2Variant,
    CausalHTFAMDClassifier,
    _AsianRangeTracker,
    _ClosedBucketTracker,
)
from src.engine2.models import (
    Candle,
    ControlType,
    Direction,
    Engine2Config,
    compute_r_multiple,
    validate_broker_order_invariant,
)
from src.engine2.mtf_confluence import MTFConfluenceEngine, MergedControlZone
from src.engine2.unified_pac import (
    UnifiedPACConfig,
    _MacroRegimeCursor,
    resample_m1_polars_htf,
)

AMD_V3_RESULTS_PATH = Path("reports/engine2/amd_v3_results.json")
AMD_V3_OOS_STRESS_PATH = Path("reports/engine2/amd_v3_oos_and_cost_results.json")


@dataclass
class _PendingV3Order:
    direction: Direction
    hard_sl: float
    tp_price: Optional[float]
    trail_mult: Optional[float]


@dataclass
class _OpenV3Pos:
    direction: Direction
    entry_bar: int
    entry_price: float
    init_sl: float
    hard_sl: float
    tp_price: Optional[float]
    trail_mult: Optional[float]
    best_price: float


def _has_s3_m5_overlap(
    ext_px: float,
    ref_px: float,
    is_rbr: bool,
    zones_s3_m5: Sequence[MergedControlZone],
    tol: float,
) -> bool:
    lo_band = min(ext_px, ref_px) - tol
    hi_band = max(ext_px, ref_px) + tol
    target = ControlType.RBR if is_rbr else ControlType.DBD
    for z in zones_s3_m5:
        if z.control_type == target and max(z.low, lo_band) <= min(z.high, hi_band):
            return True
    return False


def _fill_pending_v3(
    pnd: _PendingV3Order,
    m1_idx: int,
    m1: Candle,
    m15_atr: float,
    slippage_pts: float,
    eval_start_bar: int,
    trades_out: list[float],
) -> Optional[_OpenV3Pos]:
    if pnd.direction == Direction.BUY:
        entry_px = m1.open + m1.spread + slippage_pts
        if entry_px <= pnd.hard_sl:
            if m1_idx >= eval_start_bar:
                trades_out.append(-1.0)
            return None
        if pnd.tp_price is not None and entry_px >= pnd.tp_price:
            return None
        risk = entry_px - pnd.hard_sl
        chk_tp = pnd.tp_price if pnd.tp_price is not None else (entry_px + 2.0 * risk)
        try:
            validate_broker_order_invariant(Direction.BUY, entry_px, pnd.hard_sl, chk_tp, min_buffer=0.50)
        except Exception:
            return None
        if m1.low <= pnd.hard_sl:
            if m1_idx >= eval_start_bar:
                trades_out.append(
                    compute_r_multiple(Direction.BUY, entry_px, pnd.hard_sl, pnd.hard_sl - slippage_pts)
                )
            return None
        best = m1.high
        sl_init = pnd.hard_sl
        if pnd.trail_mult is not None and m15_atr > 0.0:
            sl_init = max(pnd.hard_sl, best - pnd.trail_mult * m15_atr)
        return _OpenV3Pos(
            Direction.BUY, m1_idx, entry_px, pnd.hard_sl, sl_init, pnd.tp_price, pnd.trail_mult, best
        )

    entry_px = m1.open - slippage_pts
    if entry_px >= pnd.hard_sl:
        if m1_idx >= eval_start_bar:
            trades_out.append(-1.0)
        return None
    if pnd.tp_price is not None and entry_px <= pnd.tp_price:
        return None
    risk = pnd.hard_sl - entry_px
    chk_tp = pnd.tp_price if pnd.tp_price is not None else (entry_px - 2.0 * risk)
    try:
        validate_broker_order_invariant(Direction.SELL, entry_px, pnd.hard_sl, chk_tp, min_buffer=0.50)
    except Exception:
        return None
    if (m1.high + m1.spread) >= pnd.hard_sl:
        if m1_idx >= eval_start_bar:
            trades_out.append(
                compute_r_multiple(Direction.SELL, entry_px, pnd.hard_sl, pnd.hard_sl + slippage_pts)
            )
        return None
    best = m1.low + m1.spread
    sl_init = pnd.hard_sl
    if pnd.trail_mult is not None and m15_atr > 0.0:
        sl_init = min(pnd.hard_sl, best + pnd.trail_mult * m15_atr)
    return _OpenV3Pos(
        Direction.SELL, m1_idx, entry_px, pnd.hard_sl, sl_init, pnd.tp_price, pnd.trail_mult, best
    )


def _step_open_v3(
    pos: _OpenV3Pos,
    m1: Candle,
    m15_atr: float,
    slippage_pts: float,
) -> Optional[float]:
    if pos.direction == Direction.BUY:
        if m1.open <= pos.hard_sl:
            return m1.open - slippage_pts
        if m1.low <= pos.hard_sl:
            return pos.hard_sl - slippage_pts
        if pos.tp_price is not None and m1.high >= pos.tp_price:
            return pos.tp_price
        if pos.trail_mult is not None and m15_atr > 0.0:
            if m1.high > pos.best_price:
                pos.best_price = m1.high
            nsl = pos.best_price - pos.trail_mult * m15_atr
            if nsl > pos.hard_sl:
                pos.hard_sl = nsl
        return None

    oa = m1.open + m1.spread
    ha = m1.high + m1.spread
    la = m1.low + m1.spread
    if oa >= pos.hard_sl:
        return oa + slippage_pts
    if ha >= pos.hard_sl:
        return pos.hard_sl + slippage_pts
    if pos.tp_price is not None and la <= pos.tp_price:
        return pos.tp_price
    if pos.trail_mult is not None and m15_atr > 0.0:
        if la < pos.best_price:
            pos.best_price = la
        nsl = pos.best_price + pos.trail_mult * m15_atr
        if nsl < pos.hard_sl:
            pos.hard_sl = nsl
    return None


def evaluate_amd_v3_multi_slippage_on_candles(
    m1_candles: Sequence[Candle],
    h4_candles: Optional[Sequence[Candle]] = None,
    d1_candles: Optional[Sequence[Candle]] = None,
    *,
    eval_start_bar: int = 0,
    slippages: Sequence[float] = (0.05, 0.15, 0.30),
    trail_atr_mult: float = 3.0,
) -> dict[float, dict[str, Any]]:
    """Single-pass MTF & AMD evaluation simultaneously across multiple slippage levels."""
    eng = MTFConfluenceEngine(
        timeframes=ALL_MTF_M1_TO_M15,
        cfg=Engine2Config.mtf_calibrated(timeframe="M1"),
    )
    m5_tracker = _ClosedBucketTracker(5)
    m15_tracker = _ClosedBucketTracker(15)
    asia = _AsianRangeTracker()

    macro: Optional[_MacroRegimeCursor] = None
    if h4_candles is not None and d1_candles is not None:
        macro = _MacroRegimeCursor(h4_candles, d1_candles, UnifiedPACConfig())

    variants_tested = (AMDv2Variant.V6_HTF_M15, AMDv2Variant.V7_HYBRID)
    strat_keys = (
        "PAC_RANGE_CHOP_S3",
        "JUDAS_S3_M5",
        "JUDAS_S3_H4_20R",
        "JUDAS_S3_H4_TR3",
        "JUDAS_S3_H4_TR3_G",
        "TREND_S3_H4_20R",
        "TREND_S3_H4_TR3",
        "TREND_S3_H4_TR3_G",
        "TREND_S3_H4_PROV_G",
    )
    base_keys = ("BASE_S3_20R", "BASE_S3_H4_20R", "BASE_S3_H4_TR3", "BASE_S3_H4_TR3_G")

    def _new_trade_bucket(keys: Sequence[str]) -> dict[str, Any]:
        return {
            "pending": {k: None for k in keys},
            "active": {k: None for k in keys},
            "trades": {k: [] for k in keys},
            "trades_buy": {k: [] for k in keys},
            "trades_sell": {k: [] for k in keys},
            "cooldown": {k: -999 for k in keys},
            "sl_cooldown": {k: -999 for k in keys},
        }

    classifiers: dict[str, CausalHTFAMDClassifier] = {
        v.value: CausalHTFAMDClassifier(v) for v in variants_tested
    }
    slip_list = tuple(slippages)
    slip_states: dict[float, dict[str, Any]] = {
        sp: {
            "baseline": _new_trade_bucket(base_keys),
            "variants": {v.value: _new_trade_bucket(strat_keys) for v in variants_tested},
        }
        for sp in slip_list
    }
    m15_atr_hist: deque[float] = deque(maxlen=100)

    def _queue(
        st_d: dict[str, Any],
        skey: str,
        idx: int,
        direction: Direction,
        est_entry: float,
        hard_sl: float,
        rr: Optional[float],
        tmult: Optional[float],
        min_r: float,
        max_r: float,
    ) -> None:
        if st_d["active"][skey] is not None or st_d["pending"][skey] is not None:
            return
        if st_d["cooldown"][skey] >= idx - 10 or idx < st_d["sl_cooldown"][skey]:
            return
        risk = (est_entry - hard_sl) if direction == Direction.BUY else (hard_sl - est_entry)
        if risk < min_r or risk > max_r:
            return
        tp = None
        if rr is not None:
            tp = est_entry + rr * risk if direction == Direction.BUY else est_entry - rr * risk
        st_d["pending"][skey] = _PendingV3Order(direction, hard_sl, tp, tmult)
        st_d["cooldown"][skey] = idx

    for idx, m1 in enumerate(m1_candles):
        cur_m15_atr = m15_tracker.atr14

        for sp, sb in slip_states.items():
            for st in [sb["baseline"]] + list(sb["variants"].values()):
                for skey, pnd in list(st["pending"].items()):
                    if pnd is not None:
                        st["pending"][skey] = None
                        if st["active"][skey] is None:
                            pre_n = len(st["trades"][skey])
                            new_p = _fill_pending_v3(
                                pnd, idx, m1, cur_m15_atr, sp, eval_start_bar, st["trades"][skey]
                            )
                            st["active"][skey] = new_p
                            if new_p is None and len(st["trades"][skey]) > pre_n:
                                r_imm = st["trades"][skey][-1]
                                if pnd.direction == Direction.BUY:
                                    st["trades_buy"][skey].append(r_imm)
                                else:
                                    st["trades_sell"][skey].append(r_imm)
                                if skey.endswith("_G") and r_imm < 0.0:
                                    st["sl_cooldown"][skey] = idx + 30
                for skey, pos in list(st["active"].items()):
                    if pos is None or idx <= pos.entry_bar:
                        continue
                    exit_px = _step_open_v3(pos, m1, cur_m15_atr, sp)
                    if exit_px is not None:
                        if pos.entry_bar >= eval_start_bar:
                            r_val = compute_r_multiple(pos.direction, pos.entry_price, pos.init_sl, exit_px)
                            st["trades"][skey].append(r_val)
                            if pos.direction == Direction.BUY:
                                st["trades_buy"][skey].append(r_val)
                            else:
                                st["trades_sell"][skey].append(r_val)
                            if skey.endswith("_G") and r_val < 0.0:
                                st["sl_cooldown"][skey] = idx + 30
                        st["active"][skey] = None

        if macro is not None:
            macro.advance_to(m1.minute_epoch)
        asia.push_m1(m1)
        eng.push_m1(m1)
        closed_m5 = m5_tracker.push_m1(m1)
        closed_m15 = m15_tracker.push_m1(m1)
        if closed_m15 is not None and closed_m15.atr14 > 0.0:
            m15_atr_hist.append(closed_m15.atr14)

        m15_controls = list(eng.streams["M15"].control_registry.active_controls.values())
        merged_s2 = eng.merged_zones(min_tf_count=2, include_candidates=True)
        merged_s3_m5 = [z for z in merged_s2 if z.tf_count >= 3 and z.max_tf_minutes >= 5]

        atr_mean_100 = (sum(m15_atr_hist) / float(len(m15_atr_hist))) if m15_atr_hist else 0.0
        vol_spike_ok = (atr_mean_100 > 0.0) and ((m15_tracker.atr14 / atr_mean_100) < 1.45)
        h4_trend_ok = True if macro is None else (macro.h4_cur_er >= 0.24)
        freight_ok_m5 = (closed_m5 is not None and m5_tracker.atr14 > 0.0) and (
            (closed_m5.high - closed_m5.low) <= 1.80 * m5_tracker.atr14
        )
        guard_ok = h4_trend_ok and vol_spike_ok and freight_ok_m5

        utc_hour = (m1.minute_epoch % 1440) // 60
        m5_bounces_s3: list[tuple[MergedControlZone, bool, float, float]] = []
        if idx >= eval_start_bar and closed_m5 is not None and m5_tracker.atr14 > 0.0 and merged_s3_m5:
            c5 = closed_m5
            pad = 0.20 * m5_tracker.atr14
            for z in merged_s3_m5:
                if z.control_type == ControlType.RBR:
                    if c5.low <= z.proximal and c5.close > z.proximal and c5.close > c5.open:
                        m5_bounces_s3.append((z, True, c5.close + c5.spread, min(z.distal, c5.low) - pad))
                else:
                    if (c5.high + c5.spread) >= z.proximal and c5.close < z.proximal and c5.close < c5.open:
                        m5_bounces_s3.append((z, False, c5.close, max(z.distal, c5.high) + c5.spread + pad))

        min_risk = max(0.75, 2.0 * m1.spread)
        max_risk = (6.0 * m15_tracker.atr14) if m15_tracker.atr14 > 0.0 else 25.0

        # Baseline signals queued to each slippage bucket identically
        if m5_bounces_s3 and 7 <= utc_hour <= 19:
            for _, is_rbr, est_px, sl in m5_bounces_s3:
                d = Direction.BUY if is_rbr else Direction.SELL
                h4_ok = True if macro is None else ((macro.allow_buy and is_rbr) or (macro.allow_sell and not is_rbr))
                for sb in slip_states.values():
                    bst = sb["baseline"]
                    _queue(bst, "BASE_S3_20R", idx, d, est_px, sl, 2.0, None, min_risk, max_risk)
                    if h4_ok:
                        _queue(bst, "BASE_S3_H4_20R", idx, d, est_px, sl, 2.0, None, min_risk, max_risk)
                        _queue(bst, "BASE_S3_H4_TR3", idx, d, est_px, sl, None, trail_atr_mult, min_risk, max_risk)
                        if guard_ok:
                            _queue(bst, "BASE_S3_H4_TR3_G", idx, d, est_px, sl, None, trail_atr_mult, min_risk, max_risk)

        m5_bull_rib = m5_tracker.ema_ready and m5_tracker.ema8 > m5_tracker.ema21 and m5_tracker.ema21 > m5_tracker.ema125
        m5_bear_rib = m5_tracker.ema_ready and m5_tracker.ema8 < m5_tracker.ema21 and m5_tracker.ema21 < m5_tracker.ema125
        rib_lo = min(m5_tracker.ema8, m5_tracker.ema21)
        rib_hi = max(m5_tracker.ema8, m5_tracker.ema21)
        rib_tol = 0.50 * m5_tracker.atr14 if m5_tracker.atr14 > 0.0 else 1.0
        h4_chop = True if macro is None else (macro.h4_cur_er < 0.24)

        for v_val, clf in classifiers.items():
            snap = clf.step(
                m1, m5_tracker, m15_tracker, closed_m5, closed_m15, asia, m15_controls, merged_s2
            )
            if idx < eval_start_bar or m15_tracker.atr14 <= 0.0 or m5_tracker.atr14 <= 0.0:
                continue

            if snap.new_event in ("SPRING", "UPTHRUST") and 7 <= utc_hour <= 16:
                is_sp = snap.new_event == "SPRING"
                d = Direction.BUY if is_sp else Direction.SELL
                ref_lvl = snap.box_low if is_sp else snap.box_high
                if _has_s3_m5_overlap(snap.event_extreme, ref_lvl, is_sp, merged_s3_m5, 0.50 * m5_tracker.atr14):
                    pad = 0.20 * m5_tracker.atr14
                    sl = (snap.event_extreme - pad) if is_sp else (snap.event_extreme + m1.spread + pad)
                    est_px = (m1.close + m1.spread) if is_sp else m1.close
                    h4_ok = True if macro is None else ((macro.allow_buy and is_sp) or (macro.allow_sell and not is_sp))
                    for sb in slip_states.values():
                        vst = sb["variants"][v_val]
                        _queue(vst, "JUDAS_S3_M5", idx, d, est_px, sl, 2.0, None, min_risk, max_risk)
                        if h4_ok:
                            _queue(vst, "JUDAS_S3_H4_20R", idx, d, est_px, sl, 2.0, None, min_risk, max_risk)
                            _queue(vst, "JUDAS_S3_H4_TR3", idx, d, est_px, sl, None, trail_atr_mult, min_risk, max_risk)
                            if guard_ok:
                                _queue(vst, "JUDAS_S3_H4_TR3_G", idx, d, est_px, sl, None, trail_atr_mult, min_risk, max_risk)

            if m5_bounces_s3:
                box_mid = 0.5 * (snap.box_low + snap.box_high)
                for z, is_rbr, est_px, sl in m5_bounces_s3:
                    d = Direction.BUY if is_rbr else Direction.SELL
                    in_acc = snap.phase == AMDPhase.ACCUMULATION and snap.box_ready and h4_chop and utc_hour <= 15
                    in_disc = (z.proximal <= box_mid) if is_rbr else (z.proximal >= box_mid)
                    in_dist = 7 <= utc_hour <= 19 and (
                        (snap.phase == AMDPhase.DIST_BULL and is_rbr and m5_bull_rib)
                        or (snap.phase == AMDPhase.DIST_BEAR and not is_rbr and m5_bear_rib)
                    )
                    touches_rib = max(z.low, rib_lo - rib_tol) <= min(z.high, rib_hi + rib_tol)
                    h4_ok = True if macro is None else (
                        (macro.allow_buy and is_rbr) or (macro.allow_sell and not is_rbr)
                    )
                    for sb in slip_states.values():
                        vst = sb["variants"][v_val]
                        if in_acc and in_disc:
                            _queue(vst, "PAC_RANGE_CHOP_S3", idx, d, est_px, sl, 1.5, None, min_risk, max_risk)
                        if in_dist and touches_rib and h4_ok:
                            _queue(vst, "TREND_S3_H4_20R", idx, d, est_px, sl, 2.0, None, min_risk, max_risk)
                            _queue(vst, "TREND_S3_H4_TR3", idx, d, est_px, sl, None, trail_atr_mult, min_risk, max_risk)
                            if guard_ok:
                                _queue(vst, "TREND_S3_H4_TR3_G", idx, d, est_px, sl, None, trail_atr_mult, min_risk, max_risk)
                                if z.proven_count >= 1:
                                    _queue(vst, "TREND_S3_H4_PROV_G", idx, d, est_px, sl, None, trail_atr_mult, min_risk, max_risk)

    out_by_slip: dict[float, dict[str, Any]] = {}
    for sp, sb in slip_states.items():
        bst = sb["baseline"]
        out_by_slip[sp] = {
            "baseline": {
                "strategies": {k: _summarize_r_list(v) for k, v in bst["trades"].items()},
                "raw_trades": bst["trades"],
                "raw_buy": bst["trades_buy"],
                "raw_sell": bst["trades_sell"],
            },
            "variants": {
                v_val: {
                    "strategies": {k: _summarize_r_list(val) for k, val in st["trades"].items()},
                    "raw_trades": st["trades"],
                    "raw_buy": st["trades_buy"],
                    "raw_sell": st["trades_sell"],
                }
                for v_val, st in sb["variants"].items()
            },
        }
    return out_by_slip


def evaluate_amd_v3_on_candles(
    m1_candles: Sequence[Candle],
    h4_candles: Optional[Sequence[Candle]] = None,
    d1_candles: Optional[Sequence[Candle]] = None,
    *,
    eval_start_bar: int = 0,
    slippage_pts: float = 0.05,
    trail_atr_mult: float = 3.0,
) -> dict[str, Any]:
    """Single-pass evaluation of Baseline + V6_HTF_M15 + V7_HYBRID with S3_M5_PLUS & Trailing ATR."""
    return evaluate_amd_v3_multi_slippage_on_candles(
        m1_candles,
        h4_candles=h4_candles,
        d1_candles=d1_candles,
        eval_start_bar=eval_start_bar,
        slippages=(slippage_pts,),
        trail_atr_mult=trail_atr_mult,
    )[slippage_pts]


def _eval_v3_year_worker_multi(args: tuple[str, int, tuple[float, ...]]) -> dict[str, Any]:
    parquet_path_str, year, slippages = args
    htf_warmup = datetime(year - 1, 10, 1, 0, 0, 0)
    m1_warmup = datetime(year - 1, 12, 24, 0, 0, 0)
    year_start = datetime(year, 1, 1, 0, 0, 0)
    year_end = datetime(year, 12, 31, 23, 59, 59)

    df_htf = (
        pl.read_parquet(parquet_path_str)
        .filter((pl.col("timestamp") >= pl.lit(htf_warmup)) & (pl.col("timestamp") <= pl.lit(year_end)))
        .sort("timestamp")
    )
    h4_df = resample_m1_polars_htf(df_htf, "4h")
    d1_df = resample_m1_polars_htf(df_htf, "1d")

    df_m1 = df_htf.filter(pl.col("timestamp") >= pl.lit(m1_warmup))
    m1_candles = build_candles_from_polars(df_m1)
    h4_candles = build_candles_from_polars(h4_df)
    d1_candles = build_candles_from_polars(d1_df)

    year_start_min = int(year_start.replace(tzinfo=timezone.utc).timestamp()) // 60
    eval_start_bar = next((i for i, c in enumerate(m1_candles) if c.minute_epoch >= year_start_min), len(m1_candles))

    return {
        "year": year,
        "by_slip": evaluate_amd_v3_multi_slippage_on_candles(
            m1_candles,
            h4_candles=h4_candles,
            d1_candles=d1_candles,
            eval_start_bar=eval_start_bar,
            slippages=slippages,
        ),
    }


def _agg_with_dir(rows: list[dict[str, Any]], keys: Sequence[str], section_getter) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for sk in keys:
        r_all: list[float] = []
        r_buy: list[float] = []
        r_sell: list[float] = []
        for r in rows:
            sec = section_getter(r)
            r_all.extend(sec["raw_trades"][sk])
            r_buy.extend(sec["raw_buy"][sk])
            r_sell.extend(sec["raw_sell"][sk])
        m = _summarize_r_list(r_all)
        m["buy"] = _summarize_r_list(r_buy)
        m["sell"] = _summarize_r_list(r_sell)
        out[sk] = m
    return out


def run_amd_v3_kage_bunshin(
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    years: Sequence[int] = (2020, 2021, 2022, 2023, 2024, 2025),
    slippage_pts: float = 0.05,
    allow_oos_2026: bool = False,
    write_outputs: bool = True,
) -> dict[str, Any]:
    """Run Kage Bunshin AMD v3 on IS-Train (2020-2024) & IS-Val (2025), keeping 2026+ sealed unless unlocked."""
    for y in years:
        if y >= 2026 and not allow_oos_2026:
            raise ValueError(f"OOS_SEAL_VIOLATION: year={y} >= 2026 is strictly sealed")

    tasks = [(str(parquet_path), y, (slippage_pts,)) for y in years]
    year_rows: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=min(7, len(tasks))) as pool:
        for out in pool.map(_eval_v3_year_worker_multi, tasks):
            year_rows.append({"year": out["year"], "res": out["by_slip"][slippage_pts]})

    train_rows = [r for r in year_rows if r["year"] <= 2024]
    val_rows = [r for r in year_rows if r["year"] == 2025]
    base_keys = ("BASE_S3_20R", "BASE_S3_H4_20R", "BASE_S3_H4_TR3", "BASE_S3_H4_TR3_G")
    strat_keys = (
        "PAC_RANGE_CHOP_S3",
        "JUDAS_S3_M5",
        "JUDAS_S3_H4_20R",
        "JUDAS_S3_H4_TR3",
        "JUDAS_S3_H4_TR3_G",
        "TREND_S3_H4_20R",
        "TREND_S3_H4_TR3",
        "TREND_S3_H4_TR3_G",
        "TREND_S3_H4_PROV_G",
    )

    variants_summary = {}
    for v in (AMDv2Variant.V6_HTF_M15, AMDv2Variant.V7_HYBRID):
        variants_summary[v.value] = {
            "is_train_2020_2024": _agg_with_dir(
                train_rows, strat_keys, lambda rr, vn=v.value: rr["res"]["variants"][vn]
            ),
            "is_val_2025": _agg_with_dir(
                val_rows, strat_keys, lambda rr, vn=v.value: rr["res"]["variants"][vn]
            ),
            "by_year": {
                str(r["year"]): r["res"]["variants"][v.value]["strategies"]
                for r in sorted(year_rows, key=lambda x: x["year"])
            },
        }

    report = {
        "study": "Engine 2 AMD v3.1 (S>=3 M5+, D1/H4, H4 ER>=0.24 + Freight/Spike Guards, Trailing 3.0 ATR)",
        "years": list(years),
        "slippage_pts": slippage_pts,
        "baseline": {
            "is_train_2020_2024": _agg_with_dir(train_rows, base_keys, lambda rr: rr["res"]["baseline"]),
            "is_val_2025": _agg_with_dir(val_rows, base_keys, lambda rr: rr["res"]["baseline"]),
        },
        "variants": variants_summary,
    }
    if write_outputs:
        AMD_V3_RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        AMD_V3_RESULTS_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def run_amd_v3_oos_and_cost_stress(
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    slippages: Sequence[float] = (0.05, 0.15, 0.30),
    allow_oos_2026: bool = True,
    write_outputs: bool = True,
) -> dict[str, Any]:
    """Run 1x frozen Cost Sensitivity (0.05/0.15/0.30) across IS-Train (2020-24), IS-Val (2025), and OOS (2026)."""
    if not allow_oos_2026:
        raise ValueError("OOS_SEAL_VIOLATION: allow_oos_2026=True required to open sealed 2026 OOS")

    years = (2020, 2021, 2022, 2023, 2024, 2025, 2026)
    slip_tuple = tuple(slippages)
    tasks = [(str(parquet_path), y, slip_tuple) for y in years]
    year_rows_multi: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=7) as pool:
        for out in pool.map(_eval_v3_year_worker_multi, tasks):
            year_rows_multi.append(out)

    base_keys = ("BASE_S3_20R", "BASE_S3_H4_20R", "BASE_S3_H4_TR3", "BASE_S3_H4_TR3_G")
    strat_keys = (
        "PAC_RANGE_CHOP_S3",
        "JUDAS_S3_M5",
        "JUDAS_S3_H4_20R",
        "JUDAS_S3_H4_TR3",
        "JUDAS_S3_H4_TR3_G",
        "TREND_S3_H4_20R",
        "TREND_S3_H4_TR3",
        "TREND_S3_H4_TR3_G",
        "TREND_S3_H4_PROV_G",
    )

    by_slippage: dict[str, Any] = {}
    for sp in slip_tuple:
        yr_rows = [{"year": r["year"], "res": r["by_slip"][sp]} for r in year_rows_multi]
        train_rows = [r for r in yr_rows if r["year"] <= 2024]
        val_rows = [r for r in yr_rows if r["year"] == 2025]
        oos_rows = [r for r in yr_rows if r["year"] == 2026]

        v_block: dict[str, Any] = {}
        for v in (AMDv2Variant.V6_HTF_M15, AMDv2Variant.V7_HYBRID):
            v_block[v.value] = {
                "is_train_2020_2024": _agg_with_dir(
                    train_rows, strat_keys, lambda rr, vn=v.value: rr["res"]["variants"][vn]
                ),
                "is_val_2025": _agg_with_dir(
                    val_rows, strat_keys, lambda rr, vn=v.value: rr["res"]["variants"][vn]
                ),
                "oos_2026": _agg_with_dir(
                    oos_rows, strat_keys, lambda rr, vn=v.value: rr["res"]["variants"][vn]
                ),
                "by_year": {
                    str(r["year"]): r["res"]["variants"][v.value]["strategies"]
                    for r in sorted(yr_rows, key=lambda x: x["year"])
                },
            }

        by_slippage[f"{sp:.2f}"] = {
            "baseline": {
                "is_train_2020_2024": _agg_with_dir(train_rows, base_keys, lambda rr: rr["res"]["baseline"]),
                "is_val_2025": _agg_with_dir(val_rows, base_keys, lambda rr: rr["res"]["baseline"]),
                "oos_2026": _agg_with_dir(oos_rows, base_keys, lambda rr: rr["res"]["baseline"]),
            },
            "variants": v_block,
        }

    report = {
        "study": "Engine 2 AMD v3.1 Cost Sensitivity (0.05/0.15/0.30) + 1x Frozen OOS 2026",
        "years": list(years),
        "slippages": list(slip_tuple),
        "by_slippage": by_slippage,
    }
    if write_outputs:
        AMD_V3_OOS_STRESS_PATH.parent.mkdir(parents=True, exist_ok=True)
        AMD_V3_OOS_STRESS_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    import sys

    if "--oos-stress" in sys.argv:
        rep = run_amd_v3_oos_and_cost_stress()
        print(json.dumps({
            sp: {
                "base_oos": blk["baseline"]["oos_2026"]["BASE_S3_H4_TR3_G"],
                "v6_oos": blk["variants"]["AMD_V6_HTF_M15"]["oos_2026"]["TREND_S3_H4_PROV_G"],
                "v7_tr3_oos": blk["variants"]["AMD_V7_HYBRID"]["oos_2026"]["TREND_S3_H4_TR3_G"],
                "v7_prov_oos": blk["variants"]["AMD_V7_HYBRID"]["oos_2026"]["TREND_S3_H4_PROV_G"],
            }
            for sp, blk in rep["by_slippage"].items()
        }, indent=2))
    else:
        rep = run_amd_v3_kage_bunshin()
        print(json.dumps({"baseline": rep["baseline"], "variants": {k: {"train": v["is_train_2020_2024"], "val25": v["is_val_2025"]} for k, v in rep["variants"].items()}}, indent=2))
