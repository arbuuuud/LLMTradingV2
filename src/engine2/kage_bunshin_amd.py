"""Kage Bunshin AMD Research Runner: Regime Separation & Strategy Test (PAC_RANGE vs SNIPER_TREND).

Evaluates 4 causal AMD classifiers (V1..V4) built on:
  - Calibrated M1..M15 RBR/DBD MTF Confluence (S=1..15)
  - EMA 8, EMA 21, EMA 125 (M1 and optional M5 macro anchor)

Strictly enforces R11/R20 OOS seal (2026+ rejected unless allow_oos_2026=True),
R7 Bid/Ask asymmetry, R9 no same-bar TP, R13 market/stop slippage, and R15 Fixed-Risk 1R.
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import json
import math
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

from src.engine2.indicators import ALL_MTF_M1_TO_M15, build_candles_from_polars
from src.engine2.models import (
    Candle,
    ControlType,
    Direction,
    Engine2Config,
    compute_r_multiple,
    validate_broker_order_invariant,
)
from src.engine2.mtf_confluence import MTFConfluenceEngine, MergedControlZone

DEFAULT_PARQUET_PATH = Path("data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet")
AMD_RESULTS_PATH = Path("reports/engine2/amd_kage_bunshin_results.json")


class AMDVariant(str, Enum):
    V1_EMA_M1 = "AMD_V1_EMA_M1"
    V2_MTF_ANCHORED = "AMD_V2_MTF_ANCHORED"
    V3_BOS_HYSTERESIS = "AMD_V3_BOS_HYSTERESIS"
    V4_M5_MACRO = "AMD_V4_M5_MACRO"


class AMDPhase(str, Enum):
    ACCUMULATION = "ACCUMULATION"
    MANIP_SPRING = "MANIP_SPRING"
    MANIP_UPTHRUST = "MANIP_UPTHRUST"
    DIST_BULL = "DIST_BULL"
    DIST_BEAR = "DIST_BEAR"


@dataclass
class AMDStepSnapshot:
    bar_index: int
    phase: AMDPhase
    acc_low: float
    acc_high: float
    acc_bars: int
    ema8: float
    ema21: float
    ema125: float
    m5_ema21: float
    m5_ema125: float
    atr14: float
    new_event: Optional[str] = None  # SPRING | UPTHRUST | DIST_BULL | DIST_BEAR
    event_extreme: float = 0.0


@dataclass
class _M5CausalEMA:
    """Strictly causal M5 EMA(21, 125) updated only when each 5m bucket closes."""

    cur_bucket: Optional[int] = None
    cur_close: float = 0.0
    ready: bool = False
    ema21: float = 0.0
    ema125: float = 0.0
    closed_bars: int = 0

    def push_m1(self, m1: Candle) -> None:
        bucket = (m1.minute_epoch // 5) * 5
        if self.cur_bucket is None:
            self.cur_bucket = bucket
            self.cur_close = m1.close
            return
        if bucket > self.cur_bucket:
            self._update_closed(self.cur_close)
            self.cur_bucket = bucket
            self.cur_close = m1.close
        else:
            self.cur_close = m1.close

    def _update_closed(self, close_px: float) -> None:
        self.closed_bars += 1
        if not self.ready:
            self.ema21 = close_px
            self.ema125 = close_px
            self.ready = True
        else:
            a21 = 2.0 / 22.0
            a125 = 2.0 / 126.0
            self.ema21 = close_px * a21 + self.ema21 * (1.0 - a21)
            self.ema125 = close_px * a125 + self.ema125 * (1.0 - a125)


class CausalAMDClassifier:
    """Deterministic causal AMD classifier implementing variants V1..V4."""

    def __init__(self, variant: AMDVariant) -> None:
        self.variant = variant
        self.phase: AMDPhase = AMDPhase.ACCUMULATION
        self.bars_in_state: int = 0

        self.ema_ready: bool = False
        self.ema8: float = 0.0
        self.ema21: float = 0.0
        self.ema125: float = 0.0
        self._diff_hist: deque[float] = deque(maxlen=32)
        self._ema21_hist: deque[float] = deque(maxlen=32)

        self.m5_ema = _M5CausalEMA()

        self.acc_active: bool = False
        self.acc_low: float = 0.0
        self.acc_high: float = 0.0
        self.acc_bars: int = 0

        self.sweep_dir: int = 0
        self.sweep_bars: int = 0
        self.sweep_ext: float = 0.0
        self.sweep_ref: float = 0.0

    def _nearest_bounds_from_zones(
        self,
        close_px: float,
        atr14: float,
        merged_zones: Sequence[MergedControlZone],
    ) -> tuple[Optional[float], Optional[float]]:
        best_floor: Optional[float] = None
        best_roof: Optional[float] = None
        max_dist = 4.0 * atr14 if atr14 > 0.0 else 10.0

        for z in merged_zones:
            if z.control_type == ControlType.RBR and z.low < close_px:
                if (close_px - z.low) <= max_dist:
                    if best_floor is None or z.high > best_floor:
                        best_floor = z.low
            elif z.control_type == ControlType.DBD and z.high > close_px:
                if (z.high - close_px) <= max_dist:
                    if best_roof is None or z.low < best_roof:
                        best_roof = z.high
        return best_floor, best_roof

    def _start_acc(
        self,
        m1: Candle,
        atr14: float,
        merged_zones: Sequence[MergedControlZone],
    ) -> None:
        lo = m1.low
        hi = m1.high
        if self.variant != AMDVariant.V1_EMA_M1 and merged_zones:
            fl, rf = self._nearest_bounds_from_zones(m1.close, atr14, merged_zones)
            if fl is not None and fl < m1.close:
                lo = min(lo, fl)
            if rf is not None and rf > m1.close:
                hi = max(hi, rf)
        self.acc_active = True
        self.acc_low = lo
        self.acc_high = hi
        self.acc_bars = 1
        self.sweep_dir = 0
        self.sweep_bars = 0

    def step(
        self,
        m1: Candle,
        atr14: float,
        merged_zones: Sequence[MergedControlZone],
    ) -> AMDStepSnapshot:
        self.m5_ema.push_m1(m1)

        if not self.ema_ready:
            self.ema8 = m1.close
            self.ema21 = m1.close
            self.ema125 = m1.close
            self.ema_ready = True
        else:
            a8 = 2.0 / 9.0
            a21 = 2.0 / 22.0
            a125 = 2.0 / 126.0
            self.ema8 = m1.close * a8 + self.ema8 * (1.0 - a8)
            self.ema21 = m1.close * a21 + self.ema21 * (1.0 - a21)
            self.ema125 = m1.close * a125 + self.ema125 * (1.0 - a125)

        diff = self.ema8 - self.ema21
        self._diff_hist.append(diff)
        self._ema21_hist.append(self.ema21)

        if atr14 <= 0.0 or len(self._diff_hist) < 20:
            if not self.acc_active:
                self._start_acc(m1, atr14, merged_zones)
            else:
                self.acc_low = min(self.acc_low, m1.low)
                self.acc_high = max(self.acc_high, m1.high)
                self.acc_bars += 1
            return AMDStepSnapshot(
                bar_index=m1.bar_index,
                phase=self.phase,
                acc_low=self.acc_low,
                acc_high=self.acc_high,
                acc_bars=self.acc_bars,
                ema8=self.ema8,
                ema21=self.ema21,
                ema125=self.ema125,
                m5_ema21=self.m5_ema.ema21,
                m5_ema125=self.m5_ema.ema125,
                atr14=atr14,
            )

        diffs = list(self._diff_hist)[-20:]
        cross_20 = sum(
            1
            for k in range(1, len(diffs))
            if (diffs[k] > 0.0 and diffs[k - 1] <= 0.0)
            or (diffs[k] < 0.0 and diffs[k - 1] >= 0.0)
        )
        ema21_slope_5 = abs(self.ema21 - self._ema21_hist[-6])
        ribbon_w = abs(diff)

        if self.variant in (AMDVariant.V3_BOS_HYSTERESIS, AMDVariant.V4_M5_MACRO):
            is_compressed = (ribbon_w <= 0.25 * atr14 and cross_20 >= 2) or (
                cross_20 >= 3 and ema21_slope_5 <= 0.60 * atr14
            )
            stack_thr = 0.50 * atr14
        else:
            is_compressed = (ribbon_w <= 0.35 * atr14) or (
                cross_20 >= 2 and ema21_slope_5 <= 0.80 * atr14
            )
            stack_thr = 0.40 * atr14

        if self.variant == AMDVariant.V4_M5_MACRO:
            m5_ready = self.m5_ema.ready and self.m5_ema.closed_bars >= 30
            is_bull_stack = (
                self.ema8 > self.ema21
                and diff >= 0.40 * atr14
                and (not m5_ready or self.m5_ema.ema21 > self.m5_ema.ema125)
            )
            is_bear_stack = (
                self.ema8 < self.ema21
                and (-diff) >= 0.40 * atr14
                and (not m5_ready or self.m5_ema.ema21 < self.m5_ema.ema125)
            )
        else:
            is_bull_stack = (
                self.ema8 > self.ema21 > self.ema125 and diff >= stack_thr
            )
            is_bear_stack = (
                self.ema8 < self.ema21 < self.ema125 and (-diff) >= stack_thr
            )

        self.bars_in_state += 1
        new_event: Optional[str] = None
        event_ext = 0.0

        min_acc_bars = 6 if self.variant == AMDVariant.V1_EMA_M1 else 12
        max_sweep_bars = 5 if self.variant == AMDVariant.V1_EMA_M1 else 3

        if self.phase == AMDPhase.ACCUMULATION:
            if not self.acc_active:
                self._start_acc(m1, atr14, merged_zones)

            prev_lo = self.acc_low
            prev_hi = self.acc_high
            can_break = self.acc_bars >= min_acc_bars

            if self.sweep_dir != 0:
                self.sweep_bars += 1
                if self.sweep_dir == -1:
                    self.sweep_ext = min(self.sweep_ext, m1.low)
                    if m1.close >= self.sweep_ref:
                        new_event = "SPRING"
                        event_ext = self.sweep_ext
                        self.phase = AMDPhase.MANIP_SPRING
                        self.bars_in_state = 1
                        self.sweep_dir = 0
                    elif is_bear_stack and m1.close < self.sweep_ref:
                        self.acc_active = False
                        new_event = "DIST_BEAR"
                        event_ext = m1.high
                        self.phase = AMDPhase.DIST_BEAR
                        self.bars_in_state = 1
                        self.sweep_dir = 0
                else:
                    self.sweep_ext = max(self.sweep_ext, m1.high)
                    if m1.close <= self.sweep_ref:
                        new_event = "UPTHRUST"
                        event_ext = self.sweep_ext
                        self.phase = AMDPhase.MANIP_UPTHRUST
                        self.bars_in_state = 1
                        self.sweep_dir = 0
                    elif is_bull_stack and m1.close > self.sweep_ref:
                        self.acc_active = False
                        new_event = "DIST_BULL"
                        event_ext = m1.low
                        self.phase = AMDPhase.DIST_BULL
                        self.bars_in_state = 1
                        self.sweep_dir = 0

                if self.sweep_dir != 0 and self.sweep_bars >= max_sweep_bars:
                    self.sweep_dir = 0

            if new_event is None and can_break:
                if is_bull_stack and m1.close > prev_hi:
                    self.acc_active = False
                    new_event = "DIST_BULL"
                    event_ext = m1.low
                    self.phase = AMDPhase.DIST_BULL
                    self.bars_in_state = 1
                elif is_bear_stack and m1.close < prev_lo:
                    self.acc_active = False
                    new_event = "DIST_BEAR"
                    event_ext = m1.high
                    self.phase = AMDPhase.DIST_BEAR
                    self.bars_in_state = 1
                elif self.sweep_dir == 0 and m1.low < prev_lo:
                    if m1.close >= prev_lo:
                        new_event = "SPRING"
                        event_ext = m1.low
                        self.phase = AMDPhase.MANIP_SPRING
                        self.bars_in_state = 1
                    else:
                        self.sweep_dir = -1
                        self.sweep_bars = 1
                        self.sweep_ext = m1.low
                        self.sweep_ref = prev_lo
                elif self.sweep_dir == 0 and m1.high > prev_hi:
                    if m1.close <= prev_hi:
                        new_event = "UPTHRUST"
                        event_ext = m1.high
                        self.phase = AMDPhase.MANIP_UPTHRUST
                        self.bars_in_state = 1
                    else:
                        self.sweep_dir = 1
                        self.sweep_bars = 1
                        self.sweep_ext = m1.high
                        self.sweep_ref = prev_hi

            if self.phase == AMDPhase.ACCUMULATION:
                self.acc_low = min(self.acc_low, m1.low)
                self.acc_high = max(self.acc_high, m1.high)
                self.acc_bars += 1

        elif self.phase in (AMDPhase.MANIP_SPRING, AMDPhase.MANIP_UPTHRUST):
            if is_bull_stack and m1.close > self.acc_high:
                self.acc_active = False
                new_event = "DIST_BULL"
                event_ext = m1.low
                self.phase = AMDPhase.DIST_BULL
                self.bars_in_state = 1
            elif is_bear_stack and m1.close < self.acc_low:
                self.acc_active = False
                new_event = "DIST_BEAR"
                event_ext = m1.high
                self.phase = AMDPhase.DIST_BEAR
                self.bars_in_state = 1
            elif self.bars_in_state >= 8 and is_compressed:
                self.phase = AMDPhase.ACCUMULATION
                self.bars_in_state = 1

        else:  # DIST_BULL or DIST_BEAR
            if self.phase == AMDPhase.DIST_BULL and is_bear_stack:
                new_event = "DIST_BEAR"
                event_ext = m1.high
                self.phase = AMDPhase.DIST_BEAR
                self.bars_in_state = 1
            elif self.phase == AMDPhase.DIST_BEAR and is_bull_stack:
                new_event = "DIST_BULL"
                event_ext = m1.low
                self.phase = AMDPhase.DIST_BULL
                self.bars_in_state = 1
            elif self.bars_in_state >= 5:
                if self.variant in (AMDVariant.V3_BOS_HYSTERESIS, AMDVariant.V4_M5_MACRO):
                    # Hysteresis: stay in DISTRIBUTION until price breaks EMA125 OR deep chop
                    anchor_ema = (
                        self.m5_ema.ema125
                        if (self.variant == AMDVariant.V4_M5_MACRO and self.m5_ema.ready and self.m5_ema.closed_bars >= 30)
                        else self.ema125
                    )
                    broke_macro = (
                        m1.close < anchor_ema
                        if self.phase == AMDPhase.DIST_BULL
                        else m1.close > anchor_ema
                    )
                    should_reset = broke_macro or is_compressed
                else:
                    should_reset = is_compressed

                if should_reset:
                    self.phase = AMDPhase.ACCUMULATION
                    self.bars_in_state = 1
                    self._start_acc(m1, atr14, merged_zones)

        return AMDStepSnapshot(
            bar_index=m1.bar_index,
            phase=self.phase,
            acc_low=self.acc_low,
            acc_high=self.acc_high,
            acc_bars=self.acc_bars,
            ema8=self.ema8,
            ema21=self.ema21,
            ema125=self.ema125,
            m5_ema21=self.m5_ema.ema21,
            m5_ema125=self.m5_ema.ema125,
            atr14=atr14,
            new_event=new_event,
            event_extreme=event_ext,
        )


@dataclass
class _ActiveTrade:
    strategy: str
    direction: Direction
    entry_bar: int
    entry_price: float
    cl_price: float
    hard_sl: float
    tp_price: float
    zone_key: tuple[str, float, float]


@dataclass
class TradeOutcome:
    strategy: str
    amd_phase_at_entry: str
    direction: Direction
    entry_bar: int
    exit_bar: int
    r_mult: float
    zone_strength: int


def _summarize_r_list(r_list: Sequence[float]) -> dict[str, Any]:
    n = len(r_list)
    if n == 0:
        return {
            "trades": 0,
            "win_rate": 0.0,
            "net_r": 0.0,
            "exp_r": 0.0,
            "pf": 0.0,
            "max_dd_r": 0.0,
            "t_stat": 0.0,
        }
    wins = [r for r in r_list if r > 0.0]
    losses = [r for r in r_list if r <= 0.0]
    net_r = sum(r_list)
    exp_r = net_r / float(n)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = (gross_win / gross_loss) if gross_loss > 0.0 else (99.9 if gross_win > 0.0 else 0.0)

    peak = 0.0
    cum = 0.0
    max_dd = 0.0
    for r in r_list:
        cum += r
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd

    if n > 1:
        var = sum((r - exp_r) ** 2 for r in r_list) / float(n - 1)
        std = math.sqrt(var)
        t_stat = (exp_r / (std / math.sqrt(float(n)))) if std > 1e-12 else 0.0
    else:
        t_stat = 0.0

    return {
        "trades": n,
        "win_rate": round(len(wins) / float(n), 4),
        "net_r": round(net_r, 4),
        "exp_r": round(exp_r, 4),
        "pf": round(pf, 3),
        "max_dd_r": round(max_dd, 4),
        "t_stat": round(t_stat, 2),
    }


def _step_open_trade_bar(
    tr: _ActiveTrade,
    m1: Candle,
    slippage_pts: float,
) -> Optional[float]:
    if tr.direction == Direction.BUY:
        if m1.open <= tr.hard_sl:
            return m1.open - slippage_pts
        if m1.low <= tr.hard_sl:
            return tr.hard_sl - slippage_pts
        if m1.high >= tr.tp_price:
            return tr.tp_price
        if m1.close < tr.cl_price:
            return m1.close - slippage_pts
        return None
    ask_open = m1.open + m1.spread
    ask_high = m1.high + m1.spread
    ask_low = m1.low + m1.spread
    if ask_open >= tr.hard_sl:
        return ask_open + slippage_pts
    if ask_high >= tr.hard_sl:
        return tr.hard_sl + slippage_pts
    if ask_low <= tr.tp_price:
        return tr.tp_price
    if m1.close > tr.cl_price:
        return (m1.close + m1.spread) + slippage_pts
    return None


def evaluate_all_amd_variants_on_candles(
    m1_candles: Sequence[Candle],
    variants: Sequence[AMDVariant] = tuple(AMDVariant),
    *,
    eval_start_bar: int = 0,
    slippage_pts: float = 0.05,
    pac_range_rr: float = 1.5,
    sniper_rr: float = 2.0,
    min_strength_range: int = 1,
) -> dict[str, dict[str, Any]]:
    """Single-pass MTFConfluenceEngine evaluation across AMD variants (4x faster)."""
    eng = MTFConfluenceEngine(
        timeframes=ALL_MTF_M1_TO_M15,
        cfg=Engine2Config.mtf_calibrated(timeframe="M1"),
    )

    states: dict[str, dict[str, Any]] = {}
    for v in variants:
        states[v.value] = {
            "amd": CausalAMDClassifier(variant=v),
            "phase_counts": {p.value: 0 for p in AMDPhase},
            "pending_horizon": [],
            "sep_stats": {
                "ACC_BOUNCE": [0, 0],
                "ALL_BOUNCE": [0, 0],
                "MANIP_REVERSAL": [0, 0],
                "DIST_CONT": [0, 0],
            },
            "active_trades": {
                "PAC_RANGE_ALL": None,
                "PAC_RANGE_ACC": None,
                "PAC_RANGE_S2_ACC": None,
                "SNIPER_ALL": None,
                "SNIPER_DIST": None,
            },
            "completed_trades": {
                "PAC_RANGE_ALL": [],
                "PAC_RANGE_ACC": [],
                "PAC_RANGE_S2_ACC": [],
                "SNIPER_ALL": [],
                "SNIPER_DIST": [],
            },
            "cooldown_zone": {},
            "last_bounce_touch_bar": -100,
            "last_dist_eval_bar": -100,
        }

    prev_m1: Optional[Candle] = None

    for idx, m1 in enumerate(m1_candles):
        for st in states.values():
            active_trades = st["active_trades"]
            completed_trades = st["completed_trades"]
            for strat_key, tr in list(active_trades.items()):
                if tr is None or idx <= tr.entry_bar:
                    continue
                exit_px = _step_open_trade_bar(tr, m1, slippage_pts)
                if exit_px is not None:
                    r_val = compute_r_multiple(tr.direction, tr.entry_price, tr.cl_price, exit_px)
                    if tr.entry_bar >= eval_start_bar:
                        completed_trades[strat_key].append(r_val)
                    active_trades[strat_key] = None

            still_pending = []
            sep_stats = st["sep_stats"]
            for kind, dsign, ref_px, tgt_px, inv_px, exp_bar, lbl in st["pending_horizon"]:
                resolved: Optional[bool] = None
                if dsign > 0:
                    if m1.low <= inv_px or m1.close < inv_px:
                        resolved = False
                    elif m1.high >= tgt_px:
                        resolved = True
                else:
                    if m1.high >= inv_px or m1.close > inv_px:
                        resolved = False
                    elif m1.low <= tgt_px:
                        resolved = True

                if resolved is not None:
                    sep_stats[lbl][1] += 1
                    if resolved:
                        sep_stats[lbl][0] += 1
                elif idx < exp_bar:
                    still_pending.append((kind, dsign, ref_px, tgt_px, inv_px, exp_bar, lbl))
                else:
                    sep_stats[lbl][1] += 1
            st["pending_horizon"] = still_pending

        eng.push_m1(m1)
        m1_stream_candles = eng.streams["M1"].candles
        m1_atr = m1_stream_candles[-1].atr14 if m1_stream_candles else 0.0
        current_zones = eng.merged_zones(min_tf_count=1, include_candidates=True)

        touched_candidates: list[tuple[MergedControlZone, bool, Direction, float, float, float, float]] = []
        if idx >= eval_start_bar and m1_atr > 0.0 and prev_m1 is not None and current_zones:
            min_risk = max(0.50, 1.0 * m1.spread)
            for z in current_zones:
                if z.tf_count < min_strength_range or z.width <= 0.0:
                    continue
                is_rbr = z.control_type == ControlType.RBR
                if is_rbr:
                    if not (prev_m1.low > z.proximal and (m1.low + m1.spread) <= z.proximal):
                        continue
                    if m1.close < z.distal:
                        continue
                    entry_px = z.proximal
                    cl_px = z.distal - 0.20 * z.width
                    hard_sl = z.distal - 1.00 * z.width
                    if m1.low <= hard_sl:
                        continue
                    direction = Direction.BUY
                    risk_dist = entry_px - cl_px
                else:
                    if not (prev_m1.high < z.proximal and m1.high >= z.proximal):
                        continue
                    if m1.close > z.distal:
                        continue
                    entry_px = z.proximal
                    cl_px = z.distal + 0.20 * z.width
                    hard_sl = z.distal + 1.00 * z.width
                    if (m1.high + m1.spread) >= hard_sl:
                        continue
                    direction = Direction.SELL
                    risk_dist = cl_px - entry_px
                if risk_dist < min_risk:
                    continue
                touched_candidates.append((z, is_rbr, direction, entry_px, cl_px, hard_sl, risk_dist))

        for st in states.values():
            snap = st["amd"].step(m1, m1_atr, current_zones)
            if idx < eval_start_bar or m1_atr <= 0.0:
                continue

            st["phase_counts"][snap.phase.value] += 1
            pending_horizon = st["pending_horizon"]

            if snap.new_event == "SPRING":
                pending_horizon.append(
                    ("MANIP", +1, m1.close, m1.close + 1.5 * m1_atr, snap.event_extreme, idx + 30, "MANIP_REVERSAL")
                )
            elif snap.new_event == "UPTHRUST":
                pending_horizon.append(
                    ("MANIP", -1, m1.close, m1.close - 1.5 * m1_atr, snap.event_extreme, idx + 30, "MANIP_REVERSAL")
                )

            if snap.phase in (AMDPhase.DIST_BULL, AMDPhase.DIST_BEAR) and idx - st["last_dist_eval_bar"] >= 20:
                st["last_dist_eval_bar"] = idx
                if snap.phase == AMDPhase.DIST_BULL:
                    pending_horizon.append(
                        ("DIST", +1, m1.close, m1.close + 2.0 * m1_atr, snap.ema125, idx + 45, "DIST_CONT")
                    )
                else:
                    pending_horizon.append(
                        ("DIST", -1, m1.close, m1.close - 2.0 * m1_atr, snap.ema125, idx + 45, "DIST_CONT")
                    )

            if touched_candidates:
                rib_lo = min(snap.ema8, snap.ema21)
                rib_hi = max(snap.ema8, snap.ema21)
                tol = 0.50 * m1_atr
                active_trades = st["active_trades"]
                cooldown_zone = st["cooldown_zone"]

                for z, is_rbr, direction, entry_px, cl_px, hard_sl, risk_dist in touched_candidates:
                    if idx - st["last_bounce_touch_bar"] >= 10:
                        st["last_bounce_touch_bar"] = idx
                        if is_rbr:
                            pending_horizon.append(
                                ("BOUNCE", +1, z.proximal, z.proximal + 1.0 * m1_atr, z.distal, idx + 30, "ALL_BOUNCE")
                            )
                            if snap.phase == AMDPhase.ACCUMULATION:
                                pending_horizon.append(
                                    ("BOUNCE", +1, z.proximal, z.proximal + 1.0 * m1_atr, z.distal, idx + 30, "ACC_BOUNCE")
                                )
                        else:
                            pending_horizon.append(
                                ("BOUNCE", -1, z.proximal, z.proximal - 1.0 * m1_atr, z.distal, idx + 30, "ALL_BOUNCE")
                            )
                            if snap.phase == AMDPhase.ACCUMULATION:
                                pending_horizon.append(
                                    ("BOUNCE", -1, z.proximal, z.proximal - 1.0 * m1_atr, z.distal, idx + 30, "ACC_BOUNCE")
                                )

                    zkey = (z.control_type.value, round(z.low, 3), round(z.high, 3))
                    tp_range = (
                        entry_px + pac_range_rr * risk_dist
                        if direction == Direction.BUY
                        else entry_px - pac_range_rr * risk_dist
                    )
                    try:
                        validate_broker_order_invariant(direction, entry_px, hard_sl, tp_range, min_buffer=0.50)
                    except Exception:
                        continue

                    in_acc = snap.phase in (AMDPhase.ACCUMULATION, AMDPhase.MANIP_SPRING, AMDPhase.MANIP_UPTHRUST)
                    for skey, cond in (
                        ("PAC_RANGE_ALL", True),
                        ("PAC_RANGE_ACC", in_acc),
                        ("PAC_RANGE_S2_ACC", z.tf_count >= 2 and in_acc),
                    ):
                        if cond and active_trades[skey] is None and cooldown_zone.get(skey, -999) < idx - 5:
                            active_trades[skey] = _ActiveTrade(
                                strategy=skey,
                                direction=direction,
                                entry_bar=idx,
                                entry_price=entry_px,
                                cl_price=cl_px,
                                hard_sl=hard_sl,
                                tp_price=tp_range,
                                zone_key=zkey,
                            )
                            cooldown_zone[skey] = idx

                    touches_rib = max(z.low, rib_lo - tol) <= min(z.high, rib_hi + tol)
                    ema_bull_ok = snap.ema8 > snap.ema21 > snap.ema125 and is_rbr and touches_rib
                    ema_bear_ok = snap.ema8 < snap.ema21 < snap.ema125 and (not is_rbr) and touches_rib
                    if ema_bull_ok or ema_bear_ok:
                        tp_sniper = (
                            entry_px + sniper_rr * risk_dist
                            if direction == Direction.BUY
                            else entry_px - sniper_rr * risk_dist
                        )
                        validate_broker_order_invariant(direction, entry_px, hard_sl, tp_sniper, min_buffer=0.50)
                        in_dist = (
                            (snap.phase == AMDPhase.DIST_BULL and is_rbr)
                            or (snap.phase == AMDPhase.DIST_BEAR and not is_rbr)
                        )
                        for skey, cond in (
                            ("SNIPER_ALL", True),
                            ("SNIPER_DIST", in_dist),
                        ):
                            if cond and active_trades[skey] is None and cooldown_zone.get(skey, -999) < idx - 5:
                                active_trades[skey] = _ActiveTrade(
                                    strategy=skey,
                                    direction=direction,
                                    entry_bar=idx,
                                    entry_price=entry_px,
                                    cl_price=cl_px,
                                    hard_sl=hard_sl,
                                    tp_price=tp_sniper,
                                    zone_key=zkey,
                                )
                                cooldown_zone[skey] = idx

        prev_m1 = m1

    results: dict[str, dict[str, Any]] = {}
    for v_val, st in states.items():
        phase_counts = st["phase_counts"]
        total_phase_bars = sum(phase_counts.values())
        phase_share = {
            k: round(val / float(total_phase_bars), 4) if total_phase_bars > 0 else 0.0
            for k, val in phase_counts.items()
        }
        sep_stats = st["sep_stats"]
        sep_rates = {
            k: {
                "hits": val[0],
                "samples": val[1],
                "rate": round(val[0] / float(val[1]), 4) if val[1] > 0 else 0.0,
            }
            for k, val in sep_stats.items()
        }
        completed_trades = st["completed_trades"]
        strategy_metrics = {
            k: _summarize_r_list(val)
            for k, val in completed_trades.items()
        }
        results[v_val] = {
            "variant": v_val,
            "phase_share": phase_share,
            "regime_separation": sep_rates,
            "strategies": strategy_metrics,
            "raw_trades": completed_trades,
            "raw_sep": sep_stats,
        }
    return results


def evaluate_amd_on_candles(
    m1_candles: Sequence[Candle],
    variant: AMDVariant,
    *,
    eval_start_bar: int = 0,
    slippage_pts: float = 0.05,
    pac_range_rr: float = 1.5,
    sniper_rr: float = 2.0,
    min_strength_range: int = 1,
) -> dict[str, Any]:
    """Run causal M1..M15 confluence + single AMD variant evaluation."""
    return evaluate_all_amd_variants_on_candles(
        m1_candles,
        variants=(variant,),
        eval_start_bar=eval_start_bar,
        slippage_pts=slippage_pts,
        pac_range_rr=pac_range_rr,
        sniper_rr=sniper_rr,
        min_strength_range=min_strength_range,
    )[variant.value]


def _eval_year_all_variants_worker(args: tuple[str, int, float]) -> dict[str, Any]:
    parquet_str, year, slippage_pts = args
    if year >= 2026:
        raise ValueError(f"OOS_SEAL_VIOLATION: year={year} >= 2026 is sealed")

    warmup_start = datetime(year - 1, 12, 26, 0, 0, 0)
    year_start = datetime(year, 1, 1, 0, 0, 0)
    year_end = datetime(year, 12, 31, 23, 59, 59)

    df = pl.read_parquet(parquet_str)
    sub = df.filter(
        (pl.col("timestamp") >= pl.lit(warmup_start))
        & (pl.col("timestamp") <= pl.lit(year_end))
    ).sort("timestamp")

    candles = build_candles_from_polars(sub)
    year_start_min = int(year_start.replace(tzinfo=timezone.utc).timestamp()) // 60
    eval_start_bar = next(
        (i for i, c in enumerate(candles) if c.minute_epoch >= year_start_min),
        len(candles),
    )

    by_variant = evaluate_all_amd_variants_on_candles(
        candles,
        eval_start_bar=eval_start_bar,
        slippage_pts=slippage_pts,
    )
    return {"year": year, "by_variant": by_variant}


def run_amd_kage_bunshin(
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    years: Sequence[int] = (2020, 2021, 2022, 2023, 2024, 2025),
    slippage_pts: float = 0.05,
    write_outputs: bool = True,
) -> dict[str, Any]:
    """Run Kage Bunshin across AMD_V1..V4 on IS-Train (2020-2024) & IS-Val (2025) strictly pre-2026."""
    for y in years:
        if y >= 2026:
            raise ValueError(f"OOS_SEAL_VIOLATION: year={y} >= 2026 is strictly sealed")

    tasks = [(str(parquet_path), y, slippage_pts) for y in years]
    year_results: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=min(6, len(tasks))) as pool:
        for out in pool.map(_eval_year_all_variants_worker, tasks):
            year_results.append(out)

    summary: dict[str, Any] = {}
    for v in AMDVariant:
        v_rows = [
            {**r["by_variant"][v.value], "year": r["year"]}
            for r in year_results
        ]
        train_rows = [r for r in v_rows if r["year"] <= 2024]
        val_rows = [r for r in v_rows if r["year"] == 2025]

        def _agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
            sep_agg: dict[str, Any] = {}
            for sk in ("ALL_BOUNCE", "ACC_BOUNCE", "MANIP_REVERSAL", "DIST_CONT"):
                hits = sum(r["raw_sep"][sk][0] for r in rows)
                tot = sum(r["raw_sep"][sk][1] for r in rows)
                sep_agg[sk] = {
                    "hits": hits,
                    "samples": tot,
                    "rate": round(hits / float(tot), 4) if tot > 0 else 0.0,
                }
            strat_agg: dict[str, Any] = {}
            for st in ("PAC_RANGE_ALL", "PAC_RANGE_ACC", "PAC_RANGE_S2_ACC", "SNIPER_ALL", "SNIPER_DIST"):
                r_all: list[float] = []
                for r in rows:
                    r_all.extend(r["raw_trades"][st])
                strat_agg[st] = _summarize_r_list(r_all)

            avg_share: dict[str, float] = {}
            if rows:
                for p in AMDPhase:
                    avg_share[p.value] = round(
                        sum(r["phase_share"][p.value] for r in rows) / float(len(rows)), 4
                    )
            return {
                "phase_share": avg_share,
                "regime_separation": sep_agg,
                "strategies": strat_agg,
            }

        summary[v.value] = {
            "is_train_2020_2024": _agg(train_rows),
            "is_val_2025": _agg(val_rows),
            "by_year": {
                str(r["year"]): {
                    "phase_share": r["phase_share"],
                    "regime_separation": r["regime_separation"],
                    "strategies": r["strategies"],
                }
                for r in sorted(v_rows, key=lambda x: x["year"])
            },
        }

    report = {
        "study": "Engine 2 AMD (MTF RBR/DBD M1..M15 + EMA 8/21/125) Kage Bunshin",
        "years": list(years),
        "slippage_pts": slippage_pts,
        "variants": summary,
    }
    if write_outputs:
        AMD_RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        AMD_RESULTS_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    out = run_amd_kage_bunshin()
    print(json.dumps({k: {"train": v["is_train_2020_2024"], "val25": v["is_val_2025"]} for k, v in out["variants"].items()}, indent=2))
