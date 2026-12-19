"""Kage Bunshin AMD v2: HTF (Asia Box + M15) Regime Map & MTF (M1..M15 S>=2) Execution.

Tests whether separating timeframe roles fixes v1's M1 failure:
  - HTF (`Asia Session 00:00-06:59 UTC` + `M15/H4/D1` closed bars) defines AMD phase.
  - MTF (`M1..M15` RBR/DBD Confluence `S >= 2` + `M5 EMA 8/21/125`) executes entries.
  - Confirmation entry (`M5` bar close outside proximal, filled next `M1 Open` with
    structural wick Hard SL; zero same-bar TP; Fixed-Risk 1R; OOS 2026+ sealed).

Variants evaluated in a single causal MTF pass:
  - BASELINE_NO_AMD: raw M5-confirmed MTF S>=2 bounces (control benchmark)
  - AMD_V5_ASIA_BOX: 00:00-06:59 UTC Asia Low/High + London/NY sweep & breakout
  - AMD_V6_HTF_M15:  24h M15 compression + M15 Floor/Roof anchor + M15 EMA stack
  - AMD_V7_HYBRID:   Asia Box primary (07:00-18:59 UTC when valid) + M15 Box fallback
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
import math
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

from src.engine2.indicators import ALL_MTF_M1_TO_M15, build_candles_from_polars
from src.engine2.kage_bunshin_amd import DEFAULT_PARQUET_PATH, _summarize_r_list
from src.engine2.models import (
    Candle,
    ControlStatus,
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
    compute_kaufman_er,
    resample_m1_polars_htf,
)

AMD_V2_RESULTS_PATH = Path("reports/engine2/amd_v2_results.json")


class AMDv2Variant(str, Enum):
    V5_ASIA_BOX = "AMD_V5_ASIA_BOX"
    V6_HTF_M15 = "AMD_V6_HTF_M15"
    V7_HYBRID = "AMD_V7_HYBRID"


class AMDPhase(str, Enum):
    ACCUMULATION = "ACCUMULATION"
    MANIP_SPRING = "MANIP_SPRING"
    MANIP_UPTHRUST = "MANIP_UPTHRUST"
    DIST_BULL = "DIST_BULL"
    DIST_BEAR = "DIST_BEAR"


@dataclass
class _ClosedBucketTracker:
    """Builds causal TF bars + Wilder ATR(14) + EMA(8,21,125) strictly on bucket close."""

    tf_minutes: int
    cur_bucket: Optional[int] = None
    cur_open: float = 0.0
    cur_high: float = 0.0
    cur_low: float = 0.0
    cur_close: float = 0.0
    cur_ts_ns: int = 0
    cur_spread_sum: float = 0.0
    cur_count: int = 0

    closed_count: int = 0
    last_bar: Optional[Candle] = None
    prev_bar: Optional[Candle] = None

    ema_ready: bool = False
    ema8: float = 0.0
    ema21: float = 0.0
    ema125: float = 0.0
    closes_hist: list[float] = None  # type: ignore[assignment]

    _prev_close_atr: Optional[float] = None
    _tr_seed: list[float] = None  # type: ignore[assignment]
    atr14: float = 0.0

    def __post_init__(self) -> None:
        self.closes_hist = []
        self._tr_seed = []

    def push_m1(self, m1: Candle) -> Optional[Candle]:
        bucket = (m1.minute_epoch // self.tf_minutes) * self.tf_minutes
        if self.cur_bucket is None:
            self._start(bucket, m1)
            return None
        if bucket > self.cur_bucket:
            closed = self._close_bucket()
            self._start(bucket, m1)
            return closed
        if m1.high > self.cur_high:
            self.cur_high = m1.high
        if m1.low < self.cur_low:
            self.cur_low = m1.low
        self.cur_close = m1.close
        self.cur_spread_sum += m1.spread
        self.cur_count += 1
        return None

    def _start(self, bucket: int, m1: Candle) -> None:
        self.cur_bucket = bucket
        self.cur_open = m1.open
        self.cur_high = m1.high
        self.cur_low = m1.low
        self.cur_close = m1.close
        self.cur_ts_ns = m1.timestamp_ns
        self.cur_spread_sum = m1.spread
        self.cur_count = 1

    def _close_bucket(self) -> Candle:
        hi, lo, cl = self.cur_high, self.cur_low, self.cur_close
        if self._prev_close_atr is None:
            tr = max(0.0, hi - lo)
        else:
            tr = max(0.0, hi - lo, abs(hi - self._prev_close_atr), abs(lo - self._prev_close_atr))
        self._prev_close_atr = cl
        if len(self._tr_seed) < 14:
            self._tr_seed.append(tr)
            if len(self._tr_seed) == 14:
                self.atr14 = sum(self._tr_seed) / 14.0
        else:
            self.atr14 = (self.atr14 * 13.0 + tr) / 14.0

        c = Candle(
            bar_index=self.closed_count,
            timestamp_ns=self.cur_ts_ns,
            open=self.cur_open,
            high=hi,
            low=lo,
            close=cl,
            spread=self.cur_spread_sum / float(max(1, self.cur_count)),
            atr14=self.atr14,
            minute_epoch=self.cur_bucket or 0,
        )
        self.prev_bar = self.last_bar
        self.last_bar = c
        self.closed_count += 1
        self.closes_hist.append(cl)
        if len(self.closes_hist) > 64:
            self.closes_hist.pop(0)

        if not self.ema_ready:
            self.ema8 = cl
            self.ema21 = cl
            self.ema125 = cl
            self.ema_ready = True
        else:
            self.ema8 = cl * (2.0 / 9.0) + self.ema8 * (7.0 / 9.0)
            self.ema21 = cl * (2.0 / 22.0) + self.ema21 * (20.0 / 22.0)
            self.ema125 = cl * (2.0 / 126.0) + self.ema125 * (124.0 / 126.0)
        return c

    def er(self, period: int = 20) -> float:
        n = len(self.closes_hist)
        if n <= period:
            return 0.5
        net = abs(self.closes_hist[-1] - self.closes_hist[-1 - period])
        tot = sum(abs(self.closes_hist[k] - self.closes_hist[k - 1]) for k in range(n - period, n))
        return (net / tot) if tot > 1e-9 else 0.0


@dataclass
class _AsianRangeTracker:
    """Strictly causal 00:00-06:59 UTC Asian session range per calendar UTC day."""

    cur_day: Optional[int] = None
    in_asia: bool = False
    asia_locked: bool = False
    asia_bars: int = 0
    asia_low: float = 0.0
    asia_high: float = 0.0
    day_just_reset: bool = False

    def push_m1(self, m1: Candle) -> None:
        day = m1.minute_epoch // 1440
        utc_hour = (m1.minute_epoch % 1440) // 60
        self.day_just_reset = False

        if self.cur_day is None or day > self.cur_day:
            self.cur_day = day
            self.asia_locked = False
            self.asia_bars = 0
            self.asia_low = m1.low
            self.asia_high = m1.high
            self.in_asia = utc_hour < 7
            if self.in_asia:
                self.asia_bars = 1
            self.day_just_reset = True
            return

        if utc_hour < 7:
            self.in_asia = True
            if self.asia_bars == 0:
                self.asia_low = m1.low
                self.asia_high = m1.high
            else:
                self.asia_low = min(self.asia_low, m1.low)
                self.asia_high = max(self.asia_high, m1.high)
            self.asia_bars += 1
        else:
            self.in_asia = False
            if self.asia_bars >= 60 and self.asia_high > self.asia_low:
                self.asia_locked = True


@dataclass
class HTFAMDSnapshot:
    phase: AMDPhase
    box_low: float
    box_high: float
    box_ready: bool
    new_event: Optional[str] = None
    event_extreme: float = 0.0
    event_has_mtf_s2: bool = False


class CausalHTFAMDClassifier:
    """Causal HTF AMD classifier supporting V5 (Asia Box), V6 (M15), V7 (Hybrid)."""

    def __init__(
        self,
        variant: AMDv2Variant,
        *,
        max_sweep_m5_bars: int = 6,
        require_manip_before_dist: bool = False,
    ) -> None:
        self.variant = variant
        self.max_sweep_m5_bars = max_sweep_m5_bars
        self.require_manip_before_dist = require_manip_before_dist
        self.phase: AMDPhase = AMDPhase.ACCUMULATION
        self.bars_in_state: int = 0

        self.acc_active: bool = False
        self.acc_low: float = 0.0
        self.acc_high: float = 0.0
        self.acc_m15_bars: int = 0

        self.sweep_dir: int = 0
        self.sweep_m5_bars: int = 0
        self.sweep_ext: float = 0.0
        self.sweep_ref: float = 0.0
        self._asia_box_consumed: bool = False
        self._last_day: Optional[int] = None

    def _start_m15_acc(
        self,
        m15_bar: Candle,
        m15_controls: Sequence[Any],
    ) -> None:
        lo = m15_bar.low
        hi = m15_bar.high
        atr = m15_bar.atr14 if m15_bar.atr14 > 0.0 else 3.0
        max_d = 4.0 * atr
        best_fl_hi = -1e18
        best_rf_lo = 1e18
        fl_val: Optional[float] = None
        rf_val: Optional[float] = None
        for c in m15_controls:
            if c.status == ControlStatus.EXPIRED:
                continue
            zlo = min(c.proximal, c.distal)
            zhi = max(c.proximal, c.distal)
            if c.control_type == ControlType.RBR and zlo < m15_bar.close and (m15_bar.close - zlo) <= max_d:
                if zhi > best_fl_hi:
                    best_fl_hi = zhi
                    fl_val = zlo
            elif c.control_type == ControlType.DBD and zhi > m15_bar.close and (zhi - m15_bar.close) <= max_d:
                if zlo < best_rf_lo:
                    best_rf_lo = zlo
                    rf_val = zhi
        if fl_val is not None:
            lo = min(lo, fl_val)
        if rf_val is not None:
            hi = max(hi, rf_val)
        self.acc_active = True
        self.acc_low = lo
        self.acc_high = hi
        self.acc_m15_bars = 1
        self.sweep_dir = 0
        self.sweep_m5_bars = 0

    def _has_mtf_overlap(
        self,
        price_ext: float,
        ref_lvl: float,
        is_rbr: bool,
        merged_s2: Sequence[MergedControlZone],
        tol: float,
    ) -> bool:
        lo_band = min(price_ext, ref_lvl) - tol
        hi_band = max(price_ext, ref_lvl) + tol
        target = ControlType.RBR if is_rbr else ControlType.DBD
        for z in merged_s2:
            if z.control_type != target:
                continue
            if max(z.low, lo_band) <= min(z.high, hi_band):
                return True
        return False

    def step(
        self,
        m1: Candle,
        m5: _ClosedBucketTracker,
        m15: _ClosedBucketTracker,
        closed_m5: Optional[Candle],
        closed_m15: Optional[Candle],
        asia: _AsianRangeTracker,
        m15_controls: Sequence[Any],
        merged_s2: Sequence[MergedControlZone],
    ) -> HTFAMDSnapshot:
        utc_hour = (m1.minute_epoch % 1440) // 60
        day = m1.minute_epoch // 1440

        if self._last_day is None or day > self._last_day:
            self._last_day = day
            self._asia_box_consumed = False
            if self.variant == AMDv2Variant.V5_ASIA_BOX:
                self.phase = AMDPhase.ACCUMULATION
                self.bars_in_state = 0
                self.sweep_dir = 0
                self.sweep_m5_bars = 0

        if closed_m15 is not None:
            if not self.acc_active:
                self._start_m15_acc(closed_m15, m15_controls)
            elif self.phase == AMDPhase.ACCUMULATION:
                self.acc_low = min(self.acc_low, closed_m15.low)
                self.acc_high = max(self.acc_high, closed_m15.high)
                self.acc_m15_bars += 1

        m15_ready = m15.closed_count >= 25 and m15.atr14 > 0.0
        m5_ready = m5.closed_count >= 30 and m5.atr14 > 0.0
        if not m15_ready or not m5_ready:
            return HTFAMDSnapshot(
                phase=self.phase,
                box_low=asia.asia_low if asia.asia_bars > 0 else m1.low,
                box_high=asia.asia_high if asia.asia_bars > 0 else m1.high,
                box_ready=False,
            )

        asia_span = asia.asia_high - asia.asia_low
        asia_valid_size = (0.30 * m15.atr14) <= asia_span <= (8.0 * m15.atr14)

        use_asia_box = False
        if self.variant == AMDv2Variant.V5_ASIA_BOX:
            use_asia_box = True
        elif self.variant == AMDv2Variant.V7_HYBRID:
            if asia.in_asia or (asia.asia_locked and asia_valid_size and 7 <= utc_hour < 19 and not self._asia_box_consumed):
                use_asia_box = True

        # Active reference box
        if use_asia_box:
            box_lo = asia.asia_low
            box_hi = asia.asia_high
            box_ready = asia.asia_locked and asia_valid_size
        else:
            box_lo = self.acc_low
            box_hi = self.acc_high
            box_ready = self.acc_active and self.acc_m15_bars >= 4

        m15_er = m15.er(20)
        m15_compressed = m15_er < 0.24 or abs(m15.ema8 - m15.ema21) <= 0.35 * m15.atr14
        m15_bull = m15.ema8 > m15.ema21 and m15.ema21 > m15.ema125 and (m15.ema8 - m15.ema21) >= 0.25 * m15.atr14
        m15_bear = m15.ema8 < m15.ema21 and m15.ema21 < m15.ema125 and (m15.ema21 - m15.ema8) >= 0.25 * m15.atr14

        self.bars_in_state += 1
        new_event: Optional[str] = None
        event_ext = 0.0
        event_mtf = False

        # For Asia session itself (`00:00-06:59 UTC`), V5 & V7 stay in ACCUMULATION building the box
        if use_asia_box and asia.in_asia:
            self.phase = AMDPhase.ACCUMULATION
            self.sweep_dir = 0
            return HTFAMDSnapshot(
                phase=self.phase,
                box_low=box_lo,
                box_high=box_hi,
                box_ready=(asia.asia_bars >= 60 and box_hi > box_lo),
            )

        tol = 0.50 * m5.atr14

        if self.phase == AMDPhase.ACCUMULATION:
            if box_ready:
                # 1. Evaluate state transitions STRICTLY on previously closed M5 bar BEFORE inspecting new m1
                if closed_m5 is not None:
                    if self.sweep_dir == -1:
                        self.sweep_m5_bars += 1
                        if closed_m5.close >= self.sweep_ref:
                            new_event = "SPRING"
                            event_ext = self.sweep_ext
                            event_mtf = self._has_mtf_overlap(event_ext, self.sweep_ref, True, merged_s2, tol)
                            self.phase = AMDPhase.MANIP_SPRING
                            self.bars_in_state = 1
                            self.sweep_dir = 0
                        elif self.sweep_m5_bars >= self.max_sweep_m5_bars or (
                            not self.require_manip_before_dist
                            and m15_bear
                            and closed_m5.close < self.sweep_ref - 0.25 * m15.atr14
                        ):
                            if use_asia_box:
                                self._asia_box_consumed = True
                            self.acc_active = False
                            self.sweep_dir = 0
                            if not self.require_manip_before_dist:
                                new_event = "DIST_BEAR"
                                event_ext = closed_m5.high
                                self.phase = AMDPhase.DIST_BEAR
                                self.bars_in_state = 1
                    elif self.sweep_dir == +1:
                        self.sweep_m5_bars += 1
                        if closed_m5.close <= self.sweep_ref:
                            new_event = "UPTHRUST"
                            event_ext = self.sweep_ext
                            event_mtf = self._has_mtf_overlap(event_ext, self.sweep_ref, False, merged_s2, tol)
                            self.phase = AMDPhase.MANIP_UPTHRUST
                            self.bars_in_state = 1
                            self.sweep_dir = 0
                        elif self.sweep_m5_bars >= self.max_sweep_m5_bars or (
                            not self.require_manip_before_dist
                            and m15_bull
                            and closed_m5.close > self.sweep_ref + 0.25 * m15.atr14
                        ):
                            if use_asia_box:
                                self._asia_box_consumed = True
                            self.acc_active = False
                            self.sweep_dir = 0
                            if not self.require_manip_before_dist:
                                new_event = "DIST_BULL"
                                event_ext = closed_m5.low
                                self.phase = AMDPhase.DIST_BULL
                                self.bars_in_state = 1
                    elif (
                        not self.require_manip_before_dist
                        and m15_bull
                        and closed_m5.close > box_hi + 0.15 * m15.atr14
                    ):
                        if use_asia_box:
                            self._asia_box_consumed = True
                        self.acc_active = False
                        new_event = "DIST_BULL"
                        event_ext = closed_m5.low
                        self.phase = AMDPhase.DIST_BULL
                        self.bars_in_state = 1
                    elif (
                        not self.require_manip_before_dist
                        and m15_bear
                        and closed_m5.close < box_lo - 0.15 * m15.atr14
                    ):
                        if use_asia_box:
                            self._asia_box_consumed = True
                        self.acc_active = False
                        new_event = "DIST_BEAR"
                        event_ext = closed_m5.high
                        self.phase = AMDPhase.DIST_BEAR
                        self.bars_in_state = 1

                # 2. Watch intra-bar extremes of the newly closed M1 bar for upcoming M5 bucket
                if self.phase == AMDPhase.ACCUMULATION:
                    if self.sweep_dir == 0:
                        if m1.low < box_lo:
                            self.sweep_dir = -1
                            self.sweep_m5_bars = 0
                            self.sweep_ext = m1.low
                            self.sweep_ref = box_lo
                        elif m1.high > box_hi:
                            self.sweep_dir = +1
                            self.sweep_m5_bars = 0
                            self.sweep_ext = m1.high
                            self.sweep_ref = box_hi
                    elif self.sweep_dir == -1:
                        self.sweep_ext = min(self.sweep_ext, m1.low)
                    elif self.sweep_dir == +1:
                        self.sweep_ext = max(self.sweep_ext, m1.high)

        elif self.phase in (AMDPhase.MANIP_SPRING, AMDPhase.MANIP_UPTHRUST):
            if closed_m5 is not None:
                if closed_m5.close > box_hi and m15.ema21 > m15.ema125:
                    if use_asia_box:
                        self._asia_box_consumed = True
                    self.acc_active = False
                    new_event = "DIST_BULL"
                    event_ext = closed_m5.low
                    self.phase = AMDPhase.DIST_BULL
                    self.bars_in_state = 1
                elif closed_m5.close < box_lo and m15.ema21 < m15.ema125:
                    if use_asia_box:
                        self._asia_box_consumed = True
                    self.acc_active = False
                    new_event = "DIST_BEAR"
                    event_ext = closed_m5.high
                    self.phase = AMDPhase.DIST_BEAR
                    self.bars_in_state = 1
                elif self.bars_in_state >= 60 and m15_compressed:
                    self.phase = AMDPhase.ACCUMULATION
                    self.bars_in_state = 1

        else:  # DIST_BULL or DIST_BEAR
            if closed_m15 is not None:
                if self.phase == AMDPhase.DIST_BULL and (m15_bear or closed_m15.close < m15.ema125):
                    if m15_bear:
                        new_event = "DIST_BEAR"
                        event_ext = closed_m15.high
                        self.phase = AMDPhase.DIST_BEAR
                    else:
                        self.phase = AMDPhase.ACCUMULATION
                        self._start_m15_acc(closed_m15, m15_controls)
                    self.bars_in_state = 1
                elif self.phase == AMDPhase.DIST_BEAR and (m15_bull or closed_m15.close > m15.ema125):
                    if m15_bull:
                        new_event = "DIST_BULL"
                        event_ext = closed_m15.low
                        self.phase = AMDPhase.DIST_BULL
                    else:
                        self.phase = AMDPhase.ACCUMULATION
                        self._start_m15_acc(closed_m15, m15_controls)
                    self.bars_in_state = 1
                elif self.bars_in_state >= 90 and m15_er < 0.20:
                    self.phase = AMDPhase.ACCUMULATION
                    self._start_m15_acc(closed_m15, m15_controls)
                    self.bars_in_state = 1

        return HTFAMDSnapshot(
            phase=self.phase,
            box_low=box_lo,
            box_high=box_hi,
            box_ready=box_ready,
            new_event=new_event,
            event_extreme=event_ext,
            event_has_mtf_s2=event_mtf,
        )


@dataclass
class _PendingMarketOrder:
    direction: Direction
    hard_sl: float
    tp_price: float


@dataclass
class _OpenPos:
    direction: Direction
    entry_bar: int
    entry_price: float
    hard_sl: float
    tp_price: float


def _step_open_pos(pos: _OpenPos, m1: Candle, slippage_pts: float) -> Optional[float]:
    """Fixed-Risk 1R structural HardSL vs TP (R8 gap + R9 worst-case intra-bar)."""
    if pos.direction == Direction.BUY:
        if m1.open <= pos.hard_sl:
            return m1.open - slippage_pts
        if m1.low <= pos.hard_sl:
            return pos.hard_sl - slippage_pts
        if m1.high >= pos.tp_price:
            return pos.tp_price
        return None
    ask_open = m1.open + m1.spread
    ask_high = m1.high + m1.spread
    ask_low = m1.low + m1.spread
    if ask_open >= pos.hard_sl:
        return ask_open + slippage_pts
    if ask_high >= pos.hard_sl:
        return pos.hard_sl + slippage_pts
    if ask_low <= pos.tp_price:
        return pos.tp_price
    return None


def _fill_pending_order(
    pending: _PendingMarketOrder,
    m1_idx: int,
    m1: Candle,
    slippage_pts: float,
    eval_start_bar: int,
    completed_list: list[float],
) -> Optional[_OpenPos]:
    """Fill confirmed market order on next M1 Open; enforces R8 gap-SL & R9 no same-bar TP."""
    if pending.direction == Direction.BUY:
        entry_px = m1.open + m1.spread + slippage_pts
        if entry_px <= pending.hard_sl or entry_px >= pending.tp_price:
            # Gapped past SL -> immediate structural loss; gapped past TP -> skip chasing
            if m1_idx >= eval_start_bar and entry_px <= pending.hard_sl:
                completed_list.append(-1.0)
            return None
        try:
            validate_broker_order_invariant(
                Direction.BUY, entry_px, pending.hard_sl, pending.tp_price, min_buffer=0.50
            )
        except Exception:
            return None
        if m1.low <= pending.hard_sl:
            if m1_idx >= eval_start_bar:
                r_val = compute_r_multiple(
                    Direction.BUY, entry_px, pending.hard_sl, pending.hard_sl - slippage_pts
                )
                completed_list.append(r_val)
            return None
        return _OpenPos(Direction.BUY, m1_idx, entry_px, pending.hard_sl, pending.tp_price)

    entry_px = m1.open - slippage_pts
    if entry_px >= pending.hard_sl or entry_px <= pending.tp_price:
        if m1_idx >= eval_start_bar and entry_px >= pending.hard_sl:
            completed_list.append(-1.0)
        return None
    try:
        validate_broker_order_invariant(
            Direction.SELL, entry_px, pending.hard_sl, pending.tp_price, min_buffer=0.50
        )
    except Exception:
        return None
    if (m1.high + m1.spread) >= pending.hard_sl:
        if m1_idx >= eval_start_bar:
            r_val = compute_r_multiple(
                Direction.SELL, entry_px, pending.hard_sl, pending.hard_sl + slippage_pts
            )
            completed_list.append(r_val)
        return None
    return _OpenPos(Direction.SELL, m1_idx, entry_px, pending.hard_sl, pending.tp_price)


def evaluate_amd_v2_on_candles(
    m1_candles: Sequence[Candle],
    h4_candles: Optional[Sequence[Candle]] = None,
    d1_candles: Optional[Sequence[Candle]] = None,
    *,
    eval_start_bar: int = 0,
    slippage_pts: float = 0.05,
    min_strength: int = 2,
) -> dict[str, Any]:
    """Single-pass causal evaluation of Baseline + AMD_V5/V6/V7 across Sideways & Trend strategies."""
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

    strat_keys = (
        "PAC_RANGE_CONF",
        "JUDAS_RAW",
        "JUDAS_MTF_S2",
        "TREND_SNIPER",
        "TREND_SNIPER_H4",
    )

    states: dict[str, dict[str, Any]] = {}
    for v in AMDv2Variant:
        states[v.value] = {
            "amd": CausalHTFAMDClassifier(v),
            "phase_counts": {p.value: 0 for p in AMDPhase},
            "pending": {sk: None for sk in strat_keys},
            "active": {sk: None for sk in strat_keys},
            "trades": {sk: [] for sk in strat_keys},
            "cooldown": {sk: -999 for sk in strat_keys},
        }

    baseline_keys = ("BASE_M5_CONF_15R", "BASE_M5_CONF_20R", "BASE_M5_CONF_20R_H4")
    base_state = {
        "pending": {sk: None for sk in baseline_keys},
        "active": {sk: None for sk in baseline_keys},
        "trades": {sk: [] for sk in baseline_keys},
        "cooldown": {sk: -999 for sk in baseline_keys},
    }

    def _queue_trade(
        st_dict: dict[str, Any],
        skey: str,
        idx: int,
        direction: Direction,
        est_entry: float,
        hard_sl: float,
        rr: float,
        min_risk: float,
        max_risk: float,
    ) -> None:
        if st_dict["active"][skey] is not None or st_dict["pending"][skey] is not None:
            return
        if st_dict["cooldown"][skey] >= idx - 10:
            return
        risk = (est_entry - hard_sl) if direction == Direction.BUY else (hard_sl - est_entry)
        if risk < min_risk or risk > max_risk:
            return
        tp = est_entry + rr * risk if direction == Direction.BUY else est_entry - rr * risk
        st_dict["pending"][skey] = _PendingMarketOrder(direction, hard_sl, tp)
        st_dict["cooldown"][skey] = idx

    for idx, m1 in enumerate(m1_candles):
        # 1. Fill pending orders at bar open & step existing open positions
        all_buckets = [base_state] + list(states.values())
        for st in all_buckets:
            for skey, pnd in list(st["pending"].items()):
                if pnd is not None:
                    st["pending"][skey] = None
                    if st["active"][skey] is None:
                        st["active"][skey] = _fill_pending_order(
                            pnd, idx, m1, slippage_pts, eval_start_bar, st["trades"][skey]
                        )
            for skey, pos in list(st["active"].items()):
                if pos is None or idx <= pos.entry_bar:
                    continue
                exit_px = _step_open_pos(pos, m1, slippage_pts)
                if exit_px is not None:
                    if pos.entry_bar >= eval_start_bar:
                        r_val = compute_r_multiple(pos.direction, pos.entry_price, pos.hard_sl, exit_px)
                        st["trades"][skey].append(r_val)
                    st["active"][skey] = None

        # 2. Advance causal streams
        if macro is not None:
            macro.advance_to(m1.minute_epoch)
        asia.push_m1(m1)
        eng.push_m1(m1)
        closed_m5 = m5_tracker.push_m1(m1)
        closed_m15 = m15_tracker.push_m1(m1)

        m15_controls = list(eng.streams["M15"].control_registry.active_controls.values())
        merged_s2 = eng.merged_zones(min_tf_count=min_strength, include_candidates=True)

        # Precompute M5 close bounce candidates on MTF S>=2 zones (shared across variants + baseline)
        m5_bounces: list[tuple[MergedControlZone, bool, float, float]] = []
        if idx >= eval_start_bar and closed_m5 is not None and m5_tracker.atr14 > 0.0 and merged_s2:
            c5 = closed_m5
            pad = 0.20 * m5_tracker.atr14
            for z in merged_s2:
                if z.control_type == ControlType.RBR:
                    if c5.low <= z.proximal and c5.close > z.proximal and c5.close > c5.open:
                        sl = min(z.distal, c5.low) - pad
                        m5_bounces.append((z, True, c5.close + c5.spread, sl))
                else:
                    if (c5.high + c5.spread) >= z.proximal and c5.close < z.proximal and c5.close < c5.open:
                        sl = max(z.distal, c5.high) + c5.spread + pad
                        m5_bounces.append((z, False, c5.close, sl))

        min_risk = max(0.75, 2.0 * m1.spread)
        max_risk = (6.0 * m15_tracker.atr14) if m15_tracker.atr14 > 0.0 else 25.0

        # Baseline unfiltered M5 confirmed bounces
        if m5_bounces:
            for z, is_rbr, est_px, sl in m5_bounces:
                d = Direction.BUY if is_rbr else Direction.SELL
                h4_ok = True if macro is None else ((macro.allow_buy and is_rbr) or (macro.allow_sell and not is_rbr))
                _queue_trade(base_state, "BASE_M5_CONF_15R", idx, d, est_px, sl, 1.5, min_risk, max_risk)
                _queue_trade(base_state, "BASE_M5_CONF_20R", idx, d, est_px, sl, 2.0, min_risk, max_risk)
                if h4_ok:
                    _queue_trade(base_state, "BASE_M5_CONF_20R_H4", idx, d, est_px, sl, 2.0, min_risk, max_risk)

        # 3. Step each HTF AMD variant
        utc_hour = (m1.minute_epoch % 1440) // 60
        m5_bull_rib = m5_tracker.ema_ready and m5_tracker.ema8 > m5_tracker.ema21 and m5_tracker.ema21 > m5_tracker.ema125
        m5_bear_rib = m5_tracker.ema_ready and m5_tracker.ema8 < m5_tracker.ema21 and m5_tracker.ema21 < m5_tracker.ema125
        rib_lo = min(m5_tracker.ema8, m5_tracker.ema21)
        rib_hi = max(m5_tracker.ema8, m5_tracker.ema21)
        rib_tol = 0.50 * m5_tracker.atr14 if m5_tracker.atr14 > 0.0 else 1.0

        for v_val, st in states.items():
            snap = st["amd"].step(
                m1, m5_tracker, m15_tracker, closed_m5, closed_m15, asia, m15_controls, merged_s2
            )
            if idx < eval_start_bar or m15_tracker.atr14 <= 0.0 or m5_tracker.atr14 <= 0.0:
                continue

            st["phase_counts"][snap.phase.value] += 1

            # A. JUDAS_SNIPER (Manipulation SPRING / UPTHRUST events)
            if snap.new_event in ("SPRING", "UPTHRUST") and 7 <= utc_hour <= 19:
                is_sp = snap.new_event == "SPRING"
                d = Direction.BUY if is_sp else Direction.SELL
                pad = 0.20 * m5_tracker.atr14
                sl = (snap.event_extreme - pad) if is_sp else (snap.event_extreme + m1.spread + pad)
                est_px = (m1.close + m1.spread) if is_sp else m1.close
                _queue_trade(st, "JUDAS_RAW", idx, d, est_px, sl, 2.0, min_risk, max_risk)
                if snap.event_has_mtf_s2:
                    _queue_trade(st, "JUDAS_MTF_S2", idx, d, est_px, sl, 2.0, min_risk, max_risk)

            # B. PAC_RANGE_CONF (Sideways in ACCUMULATION) & TREND_SNIPER (DISTRIBUTION pullback)
            if m5_bounces:
                box_mid = 0.5 * (snap.box_low + snap.box_high)
                for z, is_rbr, est_px, sl in m5_bounces:
                    d = Direction.BUY if is_rbr else Direction.SELL
                    if snap.phase == AMDPhase.ACCUMULATION and snap.box_ready:
                        in_discount = z.proximal <= box_mid if is_rbr else z.proximal >= box_mid
                        if in_discount:
                            _queue_trade(st, "PAC_RANGE_CONF", idx, d, est_px, sl, 1.5, min_risk, max_risk)

                    if (
                        (snap.phase == AMDPhase.DIST_BULL and is_rbr and m5_bull_rib)
                        or (snap.phase == AMDPhase.DIST_BEAR and not is_rbr and m5_bear_rib)
                    ):
                        touches_rib = max(z.low, rib_lo - rib_tol) <= min(z.high, rib_hi + rib_tol)
                        if touches_rib:
                            _queue_trade(st, "TREND_SNIPER", idx, d, est_px, sl, 2.0, min_risk, max_risk)
                            h4_ok = True if macro is None else (
                                (macro.allow_buy and is_rbr) or (macro.allow_sell and not is_rbr)
                            )
                            if h4_ok:
                                _queue_trade(st, "TREND_SNIPER_H4", idx, d, est_px, sl, 2.0, min_risk, max_risk)

    out_variants: dict[str, Any] = {}
    for v_val, st in states.items():
        pc = st["phase_counts"]
        tot = sum(pc.values())
        out_variants[v_val] = {
            "phase_share": {k: round(val / float(tot), 4) if tot > 0 else 0.0 for k, val in pc.items()},
            "strategies": {k: _summarize_r_list(val) for k, val in st["trades"].items()},
            "raw_trades": st["trades"],
        }

    return {
        "baseline": {
            "strategies": {k: _summarize_r_list(val) for k, val in base_state["trades"].items()},
            "raw_trades": base_state["trades"],
        },
        "variants": out_variants,
    }


def _eval_v2_year_worker(args: tuple[str, int, float]) -> dict[str, Any]:
    parquet_path_str, year, slippage_pts = args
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

    res = evaluate_amd_v2_on_candles(
        m1_candles,
        h4_candles=h4_candles,
        d1_candles=d1_candles,
        eval_start_bar=eval_start_bar,
        slippage_pts=slippage_pts,
    )
    return {"year": year, "res": res}


def run_amd_v2_kage_bunshin(
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    years: Sequence[int] = (2020, 2021, 2022, 2023, 2024, 2025),
    slippage_pts: float = 0.05,
    write_outputs: bool = True,
) -> dict[str, Any]:
    """Run Kage Bunshin AMD v2 across IS-Train (2020-2024) & IS-Val (2025), keeping 2026+ sealed."""
    for y in years:
        if y >= 2026:
            raise ValueError(f"OOS_SEAL_VIOLATION: year={y} >= 2026 is strictly sealed")

    tasks = [(str(parquet_path), y, slippage_pts) for y in years]
    year_rows: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=min(6, len(tasks))) as pool:
        for out in pool.map(_eval_v2_year_worker, tasks):
            year_rows.append(out)

    def _agg_strat_block(rows: list[dict[str, Any]], keys: Sequence[str], getter) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for sk in keys:
            r_all: list[float] = []
            for r in rows:
                r_all.extend(getter(r)[sk])
            out[sk] = _summarize_r_list(r_all)
        return out

    train_rows = [r for r in year_rows if r["year"] <= 2024]
    val_rows = [r for r in year_rows if r["year"] == 2025]

    base_keys = ("BASE_M5_CONF_15R", "BASE_M5_CONF_20R", "BASE_M5_CONF_20R_H4")
    strat_keys = ("PAC_RANGE_CONF", "JUDAS_RAW", "JUDAS_MTF_S2", "TREND_SNIPER", "TREND_SNIPER_H4")

    variants_summary: dict[str, Any] = {}
    for v in AMDv2Variant:
        def _agg_v(rows: list[dict[str, Any]], vn: str = v.value) -> dict[str, Any]:
            avg_share = {}
            if rows:
                for p in AMDPhase:
                    avg_share[p.value] = round(
                        sum(r["res"]["variants"][vn]["phase_share"][p.value] for r in rows) / float(len(rows)),
                        4,
                    )
            return {
                "phase_share": avg_share,
                "strategies": _agg_strat_block(
                    rows, strat_keys, lambda rr, name=vn: rr["res"]["variants"][name]["raw_trades"]
                ),
            }

        variants_summary[v.value] = {
            "is_train_2020_2024": _agg_v(train_rows),
            "is_val_2025": _agg_v(val_rows),
            "by_year": {
                str(r["year"]): {
                    "phase_share": r["res"]["variants"][v.value]["phase_share"],
                    "strategies": r["res"]["variants"][v.value]["strategies"],
                }
                for r in sorted(year_rows, key=lambda x: x["year"])
            },
        }

    report = {
        "study": "Engine 2 AMD v2 (HTF Asia/M15 Map + MTF S>=2 M5-Confirmed Entry)",
        "years": list(years),
        "slippage_pts": slippage_pts,
        "baseline": {
            "is_train_2020_2024": _agg_strat_block(train_rows, base_keys, lambda rr: rr["res"]["baseline"]["raw_trades"]),
            "is_val_2025": _agg_strat_block(val_rows, base_keys, lambda rr: rr["res"]["baseline"]["raw_trades"]),
        },
        "variants": variants_summary,
    }

    if write_outputs:
        AMD_V2_RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        AMD_V2_RESULTS_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    rep = run_amd_v2_kage_bunshin()
    print(
        json.dumps(
            {
                "baseline": rep["baseline"],
                "variants": {
                    k: {"train": v["is_train_2020_2024"], "val25": v["is_val_2025"]}
                    for k, v in rep["variants"].items()
                },
            },
            indent=2,
        )
    )
