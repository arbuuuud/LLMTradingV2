"""Kage Bunshin Study A: Rizki Aditama Momentum Candle (M0..M3 + Directional Placebos).

Strictly causal (zero lookahead), Fixed-Risk 1R non-compounding, Bid/Ask spread + slippage,
broker SL/TP invariant (`validate_broker_order_invariant`), no same-bar TP, OOS 2026+ sealed.

RETROSPEKTIF.md Protocol:
- Hypothesis: Raw momentum breakouts fail on XAUUSD (consistent with SL_BRK_* PF 0.44-0.56).
  Edge emerges only when momentum candle (dominant body, short wicks, N-bar break) is paired with:
  (1) compression + HTF EMA(H4/D1) + London/NY session (08-16 UTC),
  (2) 50% body pullback limit entry (avoiding chasing extremes), or
  (3) CallistoFX F1/F4 Asian sweep hybrid (gate or CiSD/CHoCH replacement).
- Primary Objective: mean_r (Fixed-Risk 1R net spread + slippage 0.05 pt).
- Hard Guardrails: n >= 60, beat direction-matched Placebo (BUY vs BUY, SELL vs SELL),
  PF >= 1.15, MaxDD <= 25R, zero inverted SL, no same-bar TP.
- Stability & Simplicity: positive in both IS-Early (2020-2023) and IS-Late (2024-2025);
  OOS 2026+ sealed.
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Optional

import polars as pl

from src.engine2.callistofx import (
    AblationMode,
    CallistoAPlusSetupEvaluator,
    CallistoConfig,
    CallistoZoneEvaluator,
    CausalAsianSweepTracker,
    CausalCiSDDetector,
    CausalFVGAndOBTracker,
    CausalHTFStructureTracker,
    CausalTFStructureState,
    StructureEventType,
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
    _step_open_v2,
)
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

RIZKI_RESULTS_PATH = Path("reports/engine2/kage_bunshin_momentum_rizki_2020_2025.json")


class CausalEMA:
    """Strictly causal EMA seeded by SMA of the first `period` closed bars."""

    def __init__(self, period: int) -> None:
        if period < 1:
            raise ValueError(f"EMA period must be >= 1, got {period}")
        self.period = period
        self._k = 2.0 / (period + 1.0)
        self._seed: list[float] = []
        self.value: float = 0.0
        self.ready: bool = False

    def push_closed(self, price: float) -> float:
        if not self.ready:
            self._seed.append(price)
            if len(self._seed) >= self.period:
                self.value = sum(self._seed) / float(self.period)
                self.ready = True
                self._seed.clear()
            else:
                self.value = sum(self._seed) / float(len(self._seed))
            return self.value
        self.value = (price - self.value) * self._k + self.value
        return self.value


@dataclass(frozen=True)
class MomentumSignal:
    direction: Direction
    bar_index: int
    minute_epoch: int
    bar_open: float
    bar_high: float
    bar_low: float
    bar_close: float
    body_ratio: float
    range_atr: float
    pullback_50: float
    sl_anchor: float
    compressed: bool


class CausalMomentumDetector:
    """Detects Rizki-style momentum candles strictly on bar close (zero lookahead)."""

    def __init__(
        self,
        *,
        body_ratio_min: float = 0.65,
        range_atr_mult: float = 1.50,
        break_lookback: int = 10,
        comp_avg_atr_mult: float = 0.90,
        sl_atr_buf: float = 0.15,
        min_sl_buf_pts: float = 0.50,
    ) -> None:
        if break_lookback < 1:
            raise ValueError("break_lookback must be >= 1")
        self.body_ratio_min = body_ratio_min
        self.range_atr_mult = range_atr_mult
        self.break_lookback = break_lookback
        self.comp_avg_atr_mult = comp_avg_atr_mult
        self.sl_atr_buf = sl_atr_buf
        self.min_sl_buf_pts = min_sl_buf_pts
        self._hist: deque[Candle] = deque(maxlen=break_lookback)
        self.last_bull_bar: int = -10**9
        self.last_bear_bar: int = -10**9

    def push_closed(self, bar: Candle, atr14: float) -> Optional[MomentumSignal]:
        sig: Optional[MomentumSignal] = None
        if len(self._hist) == self.break_lookback and atr14 > 0.0:
            rng = bar.high - bar.low
            body = abs(bar.close - bar.open)
            body_ratio = (body / rng) if rng > 0.0 else 0.0
            range_atr = rng / atr14

            if body_ratio >= self.body_ratio_min and range_atr >= self.range_atr_mult:
                prev_hi = max(b.high for b in self._hist)
                prev_lo = min(b.low for b in self._hist)
                avg_rng = sum((b.high - b.low) for b in self._hist) / float(self.break_lookback)
                compressed = avg_rng <= (self.comp_avg_atr_mult * atr14)
                buf = max(self.min_sl_buf_pts, self.sl_atr_buf * atr14)
                mid_body = 0.5 * (bar.open + bar.close)

                if bar.close > bar.open and bar.close > prev_hi:
                    self.last_bull_bar = bar.bar_index
                    sig = MomentumSignal(
                        direction=Direction.BUY,
                        bar_index=bar.bar_index,
                        minute_epoch=bar.minute_epoch,
                        bar_open=bar.open,
                        bar_high=bar.high,
                        bar_low=bar.low,
                        bar_close=bar.close,
                        body_ratio=body_ratio,
                        range_atr=range_atr,
                        pullback_50=mid_body,
                        sl_anchor=bar.low - buf,
                        compressed=compressed,
                    )
                elif bar.close < bar.open and bar.close < prev_lo:
                    self.last_bear_bar = bar.bar_index
                    sig = MomentumSignal(
                        direction=Direction.SELL,
                        bar_index=bar.bar_index,
                        minute_epoch=bar.minute_epoch,
                        bar_open=bar.open,
                        bar_high=bar.high,
                        bar_low=bar.low,
                        bar_close=bar.close,
                        body_ratio=body_ratio,
                        range_atr=range_atr,
                        pullback_50=mid_body,
                        sl_anchor=bar.high + buf,
                        compressed=compressed,
                    )

        self._hist.append(bar)
        return sig


class CloneKind(str, Enum):
    MOM_STANDALONE = "MOM"
    MOM_PLACEBO_COIN = "PL_COIN"
    MOM_PLACEBO_BUY = "PL_BUY"
    MOM_PLACEBO_SELL = "PL_SELL"
    HYBRID_CTRL = "H_CTRL"
    HYBRID_GATE = "H_GATE"
    HYBRID_REPLACE = "H_REP"


@dataclass(frozen=True)
class RizkiClone:
    name: str
    kind: CloneKind
    tf: str = "M5"  # "M5" or "M15"
    body_ratio_min: float = 0.65
    require_compression: bool = False
    require_htf_ema: bool = False
    hr_start: int = 0
    hr_end: int = 23
    pullback_50: bool = False
    rr: float = 2.0
    require_fresh_poi: bool = False
    mom_window_bars: int = 3
    cooldown_m1: int = 30


def _build_rizki_clones() -> list[RizkiClone]:
    return [
        # Directional & coin-flip placebos (expose XAUUSD bull drift!)
        RizkiClone("PLACEBO_M_BUY_2R", CloneKind.MOM_PLACEBO_BUY, "M5", hr_start=8, hr_end=16, rr=2.0),
        RizkiClone("PLACEBO_M_SELL_2R", CloneKind.MOM_PLACEBO_SELL, "M5", hr_start=8, hr_end=16, rr=2.0),
        RizkiClone("PLACEBO_M_COIN_2R", CloneKind.MOM_PLACEBO_COIN, "M5", hr_start=8, hr_end=16, rr=2.0),
        # M0: Standalone raw momentum (baseline controls)
        RizkiClone("M0_RAW_M5_2R", CloneKind.MOM_STANDALONE, "M5", body_ratio_min=0.65, hr_start=0, hr_end=23, rr=2.0),
        RizkiClone("M0_RAW_M15_2R", CloneKind.MOM_STANDALONE, "M15", body_ratio_min=0.65, hr_start=0, hr_end=23, rr=2.0),
        # M1: Context-filtered momentum (compression + HTF H4/D1 EMA + London/NY 08-16 UTC)
        RizkiClone("M1_NCOMP_M5_2R", CloneKind.MOM_STANDALONE, "M5", body_ratio_min=0.65, require_compression=False, require_htf_ema=True, hr_start=8, hr_end=16, rr=2.0),
        RizkiClone("M1_CTX_M5_2R", CloneKind.MOM_STANDALONE, "M5", body_ratio_min=0.65, require_compression=True, require_htf_ema=True, hr_start=8, hr_end=16, rr=2.0),
        RizkiClone("M1_CTX_M5_3R", CloneKind.MOM_STANDALONE, "M5", body_ratio_min=0.65, require_compression=True, require_htf_ema=True, hr_start=8, hr_end=16, rr=3.0),
        RizkiClone("M1_CTX_M5_B75_2R", CloneKind.MOM_STANDALONE, "M5", body_ratio_min=0.75, require_compression=True, require_htf_ema=True, hr_start=8, hr_end=16, rr=2.0),
        RizkiClone("M1_CTX_M15_2R", CloneKind.MOM_STANDALONE, "M15", body_ratio_min=0.65, require_compression=True, require_htf_ema=True, hr_start=8, hr_end=16, rr=2.0),
        RizkiClone("M1_CTX_M15_3R", CloneKind.MOM_STANDALONE, "M15", body_ratio_min=0.65, require_compression=True, require_htf_ema=True, hr_start=8, hr_end=16, rr=3.0),
        # M2: Pullback 50% body limit entry (avoid chasing extremes)
        RizkiClone("M2_PLB50_M5_2R", CloneKind.MOM_STANDALONE, "M5", body_ratio_min=0.65, require_compression=True, require_htf_ema=True, hr_start=8, hr_end=16, pullback_50=True, rr=2.0),
        RizkiClone("M2_PLB50_M5_3R", CloneKind.MOM_STANDALONE, "M5", body_ratio_min=0.65, require_compression=True, require_htf_ema=True, hr_start=8, hr_end=16, pullback_50=True, rr=3.0),
        RizkiClone("M2_PLB50_NCOMP_M5_2R", CloneKind.MOM_STANDALONE, "M5", body_ratio_min=0.65, require_compression=False, require_htf_ema=True, hr_start=8, hr_end=16, pullback_50=True, rr=2.0),
        RizkiClone("M2_PLB50_M15_2R", CloneKind.MOM_STANDALONE, "M15", body_ratio_min=0.65, require_compression=True, require_htf_ema=True, hr_start=8, hr_end=16, pullback_50=True, rr=2.0),
        RizkiClone("M2_PLB50_M15_3R", CloneKind.MOM_STANDALONE, "M15", body_ratio_min=0.65, require_compression=True, require_htf_ema=True, hr_start=8, hr_end=16, pullback_50=True, rr=3.0),
        # M3: CallistoFX F1/F4 controls & momentum hybrids (3R)
        RizkiClone("CTRL_F1_08_16_3R", CloneKind.HYBRID_CTRL, "M5", hr_start=8, hr_end=16, rr=3.0),
        RizkiClone("CTRL_F4_FRESH24_3R", CloneKind.HYBRID_CTRL, "M5", hr_start=8, hr_end=16, rr=3.0, require_fresh_poi=True),
        RizkiClone("M3_HYB_F1_MOM_GATE", CloneKind.HYBRID_GATE, "M5", hr_start=8, hr_end=16, rr=3.0),
        RizkiClone("M3_HYB_F4_MOM_GATE", CloneKind.HYBRID_GATE, "M5", hr_start=8, hr_end=16, rr=3.0, require_fresh_poi=True),
        RizkiClone("M3_HYB_F1_MOM_REP", CloneKind.HYBRID_REPLACE, "M5", hr_start=8, hr_end=16, rr=3.0),
        RizkiClone("M3_HYB_F4_MOM_REP", CloneKind.HYBRID_REPLACE, "M5", hr_start=8, hr_end=16, rr=3.0, require_fresh_poi=True),
    ]


def _coin_dir(minute_epoch: int, seed: str = "rizki_m") -> Direction:
    d = hashlib.blake2b(f"{seed}:{minute_epoch}".encode(), digest_size=1).digest()[0]
    return Direction.BUY if (d & 1) == 0 else Direction.SELL


def _make_momentum_pending(
    *,
    direction: Direction,
    entry_ref: float,
    sl_price: float,
    rr: float,
    spread: float,
    tf_atr: float,
    pullback_50: bool,
    created_bar: int,
    expiry_m1: int,
    min_buf_pts: float = 0.50,
) -> Optional[_PendingV2]:
    risk_pts = (entry_ref - sl_price) if direction == Direction.BUY else (sl_price - entry_ref)
    min_risk = max(3.5 * max(0.05, spread), 0.60 * max(0.0, tf_atr), 1.0)
    if risk_pts < min_risk:
        return None
    if direction == Direction.BUY:
        tp1 = entry_ref + risk_pts
        tp2 = entry_ref + rr * risk_pts
    else:
        tp1 = entry_ref - risk_pts
        tp2 = entry_ref - rr * risk_pts
    try:
        validate_broker_order_invariant(direction, entry_ref, sl_price, tp1, min_buffer=min_buf_pts)
        validate_broker_order_invariant(direction, entry_ref, sl_price, tp2, min_buffer=min_buf_pts)
    except MathAnomalyError:
        return None
    ex_style = ExitStyle.FIXED_3R if rr >= 2.99 else ExitStyle.FIXED_2R
    return _PendingV2(
        direction=direction,
        entry_style=EntryStyle.RETEST_LIMIT if pullback_50 else EntryStyle.NEXT_OPEN,
        exit_style=ex_style,
        limit_price=entry_ref,
        hard_sl=sl_price,
        tp1_price=tp1,
        tp2_price=tp2,
        risk_pts=risk_pts,
        m15_atr=max(0.5, tf_atr),
        created_bar=created_bar,
        expires_bar=created_bar + expiry_m1,
    )


def _summarize_dir(records: list[tuple[int, float, str]], d: str) -> dict[str, Any]:
    rs = [r for _, r, dr in records if dr == d]
    m = summarize_r_metrics(rs)
    return {
        "trades": m["trades"],
        "win_rate": m["win_rate"],
        "total_r": m["total_r"],
        "mean_r": m["mean_r"],
        "profit_factor": m["profit_factor"],
        "max_dd_r": m["max_dd_r"],
    }


def _run_quarter(args: tuple[str, str, str, str, int, float]) -> dict[str, Any]:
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
    clones = _build_rizki_clones()

    # Causal trackers
    t5 = _ClosedBucketTracker(5)
    t15 = _ClosedBucketTracker(15)
    t60 = _ClosedBucketTracker(60)
    t240 = _ClosedBucketTracker(240)
    t1440 = _ClosedBucketTracker(1440)
    ema_h4 = CausalEMA(50)
    ema_d1 = CausalEMA(20)
    last_h4_close = 0.0
    last_d1_close = 0.0

    mom_m5_65 = CausalMomentumDetector(body_ratio_min=0.65, range_atr_mult=1.50, break_lookback=10)
    mom_m5_75 = CausalMomentumDetector(body_ratio_min=0.75, range_atr_mult=1.50, break_lookback=10)
    mom_m15_65 = CausalMomentumDetector(body_ratio_min=0.65, range_atr_mult=1.50, break_lookback=10)

    # CallistoFX F1/F4 hybrid trackers
    htf_struct = CausalHTFStructureTracker(left=cfg.swing_left, right=cfg.swing_right)
    m5_struct = CausalTFStructureState(left=cfg.swing_left, right=cfg.swing_right)
    asia_tracker = CausalAsianSweepTracker(cfg=cfg)
    fvg_m15 = CausalFVGAndOBTracker("M15", cfg=cfg)
    fvg_m5 = CausalFVGAndOBTracker("M5", cfg=cfg)
    cisd_m5 = CausalCiSDDetector(max_lookback=cfg.max_cisd_lookback_bars)
    zone_eval = CallistoZoneEvaluator(cfg=cfg)
    setup_eval = CallistoAPlusSetupEvaluator(cfg=cfg)
    mtf = MTFConfluenceEngine(timeframes=ALL_MTF_M1_TO_M15, cfg=Engine2Config.mtf_calibrated(timeframe="M1"))
    last_s5 = m5_struct.current_snapshot()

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

    for idx, m1 in enumerate(candles):
        sp = max(0.01, m1.spread)
        cur_a15 = t15.atr14

        # 1. Step open/pending orders causally on current M1 bar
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

        # 2. Push closed bars across timeframes
        c5 = t5.push_m1(m1)
        c15 = t15.push_m1(m1)
        c60 = t60.push_m1(m1)
        c240 = t240.push_m1(m1)
        c1440 = t1440.push_m1(m1)
        if c1440 is not None:
            last_d1_close = c1440.close
            ema_d1.push_closed(c1440.close)
        if c240 is not None:
            last_h4_close = c240.close
            ema_h4.push_closed(c240.close)
            htf_struct.push_closed("H4", c240)
        if c60 is not None:
            htf_struct.push_closed("H1", c60)
        if c15 is not None:
            htf_struct.push_closed("M15", c15)
            fvg_m15.push_closed(c15)
            sig_m15 = mom_m15_65.push_closed(c15, t15.atr14)
        else:
            sig_m15 = None
        if c5 is not None:
            last_s5 = m5_struct.push_closed(c5)
            fvg_m5.push_closed(c5)
            cisd_m5.push_closed(c5)
            sig_m5_65 = mom_m5_65.push_closed(c5, t5.atr14)
            sig_m5_75 = mom_m5_75.push_closed(c5, t5.atr14)
        else:
            sig_m5_65 = None
            sig_m5_75 = None
        asia_snap = asia_tracker.push_m1(m1)
        mtf.push_m1(m1)

        if idx < eval_start_bar:
            continue

        utc_hr = (m1.minute_epoch % 1440) // 60
        m5_atr = t5.atr14 if t5.atr14 > 0.0 else max(0.5, m1.high - m1.low)
        m15_atr = t15.atr14 if t15.atr14 > 0.0 else 1.5 * m5_atr

        htf_ready = ema_h4.ready and ema_d1.ready
        htf_bull = htf_ready and (last_h4_close > ema_h4.value) and (last_d1_close > ema_d1.value)
        htf_bear = htf_ready and (last_h4_close < ema_h4.value) and (last_d1_close < ema_d1.value)

        # 3. Evaluate directional placebos on M5 close in 08-16 UTC (every 12 M5 bars = 1h cadence)
        if c5 is not None and (8 <= utc_hr <= 16) and (c5.bar_index % 12 == 0):
            risk_pl = max(3.5 * max(0.05, m1.spread), 1.0 * m15_atr, 1.0)
            for pname, pdir in (
                ("PLACEBO_M_BUY_2R", Direction.BUY),
                ("PLACEBO_M_SELL_2R", Direction.SELL),
                ("PLACEBO_M_COIN_2R", _coin_dir(m1.minute_epoch, "rizki_placebo")),
            ):
                st = states[pname]
                if st["open"] is not None or st["pending"] is not None:
                    continue
                sl_pl = (c5.close - risk_pl) if pdir == Direction.BUY else (c5.close + risk_pl)
                plan = _make_momentum_pending(
                    direction=pdir,
                    entry_ref=c5.close,
                    sl_price=sl_pl,
                    rr=2.0,
                    spread=m1.spread,
                    tf_atr=m5_atr,
                    pullback_50=False,
                    created_bar=idx,
                    expiry_m1=5,
                )
                if plan is not None:
                    st["pending"] = plan
                    st["signals"] += 1
                    st["last_sig_bar"] = idx

        # 4. Evaluate standalone momentum clones (M0, M1, M2)
        if sig_m5_65 is not None or sig_m5_75 is not None or sig_m15 is not None:
            for st in states.values():
                spec: RizkiClone = st["spec"]
                if spec.kind != CloneKind.MOM_STANDALONE:
                    continue
                if st["open"] is not None or st["pending"] is not None:
                    continue
                if idx - st["last_sig_bar"] < spec.cooldown_m1:
                    continue
                if not (spec.hr_start <= utc_hr <= spec.hr_end):
                    continue

                if spec.tf == "M15":
                    msig = sig_m15
                    tf_atr = m15_atr
                    expiry = 90 if spec.pullback_50 else 5
                else:
                    msig = sig_m5_75 if spec.body_ratio_min >= 0.74 else sig_m5_65
                    tf_atr = m5_atr
                    expiry = 30 if spec.pullback_50 else 5
                if msig is None:
                    continue
                if spec.require_compression and not msig.compressed:
                    continue
                if spec.require_htf_ema:
                    if msig.direction == Direction.BUY and not htf_bull:
                        continue
                    if msig.direction == Direction.SELL and not htf_bear:
                        continue

                entry_ref = msig.pullback_50 if spec.pullback_50 else msig.bar_close
                plan = _make_momentum_pending(
                    direction=msig.direction,
                    entry_ref=entry_ref,
                    sl_price=msig.sl_anchor,
                    rr=spec.rr,
                    spread=m1.spread,
                    tf_atr=tf_atr,
                    pullback_50=spec.pullback_50,
                    created_bar=idx,
                    expiry_m1=expiry,
                )
                if plan is not None:
                    st["pending"] = plan
                    st["signals"] += 1
                    st["last_sig_bar"] = idx

        # 5. Evaluate M3 Hybrids & F1/F4 Controls on M5 close
        if c5 is None or not asia_snap.asia_locked:
            continue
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
        smc_m15 = list(fvg_m15.active_zones)
        smc_m5 = list(fvg_m5.active_zones)
        smc_all = smc_m15 + smc_m5
        raw_f = mtf.active_zones(True)

        for direction, probe_lo, probe_hi in cand_dirs:
            cisd_trig = cisd_m5.check_trigger(direction, sweep_context_valid=True)
            tol = cfg.zone_overlap_tol_pts
            lo_b = min(probe_lo, probe_hi) - tol
            hi_b = max(probe_lo, probe_hi) + tol
            target_ct = ControlType.RBR if direction == Direction.BUY else ControlType.DBD
            near = [it for it in raw_f if it.zone.control_type == target_ct and max(it.low, lo_b) <= min(it.high, hi_b)]
            fz = merge_mtf_zones_intersection(near, 1, include_candidates=True) if near else ()
            zeval = zone_eval.evaluate(direction, probe_lo, probe_hi, htf_eq=hs.equilibrium, asia_eq=asia_snap.asia_eq, smc_zones=smc_all, fadli_zones=fz)

            has_fresh_poi = False
            for z in smc_m5:
                if z.invalidated or z.direction != direction:
                    continue
                if max(z.low, lo_b) <= min(z.high, hi_b):
                    if z.kind == ZoneKind.FVG and not z.mitigated:
                        has_fresh_poi = True
                        break
                    if z.kind == ZoneKind.IFVG and (c5.bar_index - z.created_bar) <= 24:
                        has_fresh_poi = True
                        break
            if not has_fresh_poi:
                cur_15_idx = c15.bar_index if c15 is not None else t15.closed_count - 1
                for z in smc_m15:
                    if z.invalidated or z.direction != direction:
                        continue
                    if max(z.low, lo_b) <= min(z.high, hi_b):
                        if z.kind == ZoneKind.FVG and not z.mitigated:
                            has_fresh_poi = True
                            break
                        if z.kind == ZoneKind.IFVG and (cur_15_idx - z.created_bar) <= 8:
                            has_fresh_poi = True
                            break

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
            # For HYBRID_REPLACE: check HTF 2/3 + zone + Fadli S1+ WITHOUT requiring CiSD/CHoCH
            sig_c2_like = setup_eval.evaluate(
                mode=AblationMode.C2_SWEEP_HTF_ZONE,
                direction=direction,
                trigger_bar=c5,
                htf=hs,
                asia=asia_snap,
                zone_eval=zeval,
                cisd=cisd_trig,
                ltf_structure=last_s5,
                ltf_atr=m5_atr,
            )
            fadli_ok = int(zeval.fadli_strength_score) >= 1
            last_mom_bar = mom_m5_65.last_bull_bar if direction == Direction.BUY else mom_m5_65.last_bear_bar
            has_recent_mom = (c5.bar_index - last_mom_bar) <= 3

            for st in states.values():
                spec = st["spec"]
                if spec.kind not in (CloneKind.HYBRID_CTRL, CloneKind.HYBRID_GATE, CloneKind.HYBRID_REPLACE):
                    continue
                if st["open"] is not None or st["pending"] is not None:
                    continue
                if idx - st["last_sig_bar"] < spec.cooldown_m1:
                    continue
                if spec.require_fresh_poi and not has_fresh_poi:
                    continue

                if spec.kind == CloneKind.HYBRID_CTRL:
                    sig = sig_c5
                elif spec.kind == CloneKind.HYBRID_GATE:
                    sig = sig_c5 if has_recent_mom else None
                else:  # HYBRID_REPLACE
                    sig = sig_c2_like if (fadli_ok and has_recent_mom) else None

                if sig is None:
                    continue
                v2_spec = _V2Spec(
                    name=spec.name,
                    mode=AblationMode.C5_APLUS_PLUS_RBR_DBD,
                    entry_style=EntryStyle.NEXT_OPEN,
                    exit_style=ExitStyle.FIXED_3R,
                    risk_profile=RiskProfile.ATR_GATED,
                )
                plan = _make_plan(
                    spec=v2_spec,
                    sig=sig,
                    direction=direction,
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


def run_rizki_momentum_study(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    *,
    start_year: int = 2020,
    end_year: int = 2025,
    slippage_pts: float = 0.05,
    warmup_days: int = 35,
    max_workers: Optional[int] = None,
    allow_oos_2026: bool = False,
    output_path: Optional[Path] = RIZKI_RESULTS_PATH,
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
        chunks = list(ex.map(_run_quarter, tasks))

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
        "study": "Rizki Aditama Momentum Candle (M0..M3 + Directional Placebos)",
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
    out = run_rizki_momentum_study()
    print(f"=== Rizki Momentum Candle ({out['period']}, bars={out['m1_bars']}, slip={out['slippage_pts']}) ===")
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
