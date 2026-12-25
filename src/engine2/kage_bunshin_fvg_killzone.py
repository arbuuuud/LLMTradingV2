"""Kage Bunshin Study: Style 1 (FVG Anatomy 1a/1b/1c + IFVG) & Style 2 (Killzone Sweep -> Post-MSS FVG/OB -> LTF Entry).

RETROSPEKTIF.md Protocol:
- Hypotheses:
  - H1 (Style 1a): Rebalancing 50% FVG after C3 closes inside C2 upper wick -> bull candle -> TP at C2 high
    has positive expectancy net of spread/slippage (vs C3 runaway skip 1b).
  - H2 (Style 1c): Failed FVG flipping to IFVG -> retest close beyond IFVG -> TP at C1 extreme
    has positive expectancy.
  - H3 (Style 2): Killzone sweep of PDH/PDL or Asia H/L -> MSS/CHoCH/CiSD -> post-MSS FVG/OB
    comparing DIRECT_D vs LTF_ENGULF (M1/M5) vs LTF_IFVG (M1/M5).
  - H4 (Combination): Adding F1 filters (HTF 2/3, 08-16 UTC, Fadli RBR/DBD) & running non-cannibal
    portfolio (S1 + S2 + F1) improves Risk-Adjusted Return / frequency.
- Primary Objective: mean_r (Fixed-Risk 1R non-compounding, Bid/Ask spread + 0.05 pt slippage).
- Hard Guardrails: n >= 60, beat Placebo Coin-Flip, zero inverted SL (`validate_broker_order_invariant`),
  no same-bar TP, IS-Early (2020-2023) vs IS-Late (2024-2025) stability, OOS 2026+ sealed.
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

from src.engine2.callistofx import (
    CallistoBias,
    CallistoConfig,
    CallistoZone,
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
from src.engine2.kage_bunshin_callistofx_v4 import LevelSweepTracker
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

OUT_PATH = Path("reports/engine2/kage_bunshin_fvg_killzone_2020_2025.json")
SLIPPAGE_PTS = 0.05
MIN_BUF = 0.50


def _coin_flip(seed: str, key: int) -> Direction:
    b = hashlib.blake2b(f"{seed}:{key}".encode(), digest_size=1).digest()[0]
    return Direction.BUY if (b & 1) == 0 else Direction.SELL


@dataclass(frozen=True)
class TradeSignal:
    strategy: str
    direction: Direction
    sl_price: float
    tp_price: float
    risk_hint: float
    meta: str = ""


@dataclass
class _ActivePos:
    strategy: str
    direction: Direction
    entry_bar: int
    entry_price: float
    init_sl: float
    tp_price: float
    year: int


@dataclass
class _PendingMkt:
    sig: TradeSignal
    created_bar: int


@dataclass
class _S1Item:
    direction: Direction  # original FVG direction (BUY for bull FVG)
    fvg_lo: float
    fvg_hi: float
    fvg_50: float
    c1_low: float
    c1_high: float
    c2_high: float
    c2_low: float
    created_bar: int
    # 1a state
    allow_1a: bool
    touched_50: bool = False
    done_1a: bool = False
    # 1c state
    allow_1c: bool = False
    flipped_ifvg: bool = False
    done_1c: bool = False


class FVGAnatomyTracker:
    """Tracks user Style 1 rules (1a rebalance, 1b runaway skip, 1c IFVG flip) causally on one TF."""

    def __init__(
        self,
        tf_name: str,
        *,
        mid_mode: str = "MID_WICK",  # MID_WICK or UPPER_WICK
        c1_mode_1c: str = "STRICT_C3",  # STRICT_C3 or ANY_FAILED
        sl_1a_mode: str = "FVG_EDGE",  # FVG_EDGE or C1_EXT
        min_gap: float = 0.25,
        max_age_bars: int = 24,
        min_rr: float = 0.50,
    ) -> None:
        self.tf_name = tf_name
        self.mid_mode = mid_mode
        self.c1_mode_1c = c1_mode_1c
        self.sl_1a_mode = sl_1a_mode
        self.min_gap = min_gap
        self.max_age_bars = max_age_bars
        self.min_rr = min_rr
        self._hist: deque[Candle] = deque(maxlen=4)
        self._items: list[_S1Item] = []

    def push_closed(self, bar: Candle, *, spread: float = 0.20, atr: float = 1.0) -> list[TradeSignal]:
        signals: list[TradeSignal] = []
        buf = max(MIN_BUF, 0.20 * max(0.0, atr))
        min_risk = max(3.5 * max(0.05, spread), MIN_BUF)

        # 1. Advance existing items against newly closed `bar`
        kept: list[_S1Item] = []
        for it in self._items:
            if (bar.bar_index - it.created_bar) > self.max_age_bars:
                continue
            if it.done_1a and it.done_1c:
                continue

            if it.direction == Direction.BUY:
                # --- 1a: Bullish FVG rebalance -> touch 50% -> bull candle -> BUY TP c2.high ---
                if it.allow_1a and not it.done_1a:
                    if bar.close < it.fvg_lo or bar.high >= it.c2_high:
                        it.done_1a = True
                    else:
                        if bar.low <= it.fvg_50:
                            it.touched_50 = True
                        if it.touched_50 and bar.close > bar.open:
                            sl = (it.fvg_lo - buf) if self.sl_1a_mode == "FVG_EDGE" else (it.c1_low - buf)
                            tp = it.c2_high
                            risk = bar.close - sl
                            reward = tp - bar.close
                            if risk >= min_risk and reward >= max(MIN_BUF, self.min_rr * risk):
                                signals.append(TradeSignal("S1A", Direction.BUY, sl, tp, risk, self.tf_name))
                            it.done_1a = True

                # --- 1c: Bullish FVG fails -> IFVG Bear -> retest & close below fvg_lo -> SELL TP c1.low ---
                if it.allow_1c and not it.done_1c:
                    if not it.flipped_ifvg:
                        if bar.close < it.fvg_lo:
                            it.flipped_ifvg = True
                            if bar.low <= it.c1.low if hasattr(it, "c1") else (bar.low <= it.c1_low):
                                it.done_1c = True
                    else:
                        if bar.close > it.fvg_hi or bar.low <= it.c1_low:
                            it.done_1c = True
                        elif bar.high >= it.fvg_lo and bar.close < it.fvg_lo:
                            sl = max(it.fvg_hi, bar.high) + buf
                            tp = it.c1_low
                            risk = sl - bar.close
                            reward = bar.close - tp
                            if risk >= min_risk and reward >= max(MIN_BUF, self.min_rr * risk):
                                signals.append(TradeSignal("S1C", Direction.SELL, sl, tp, risk, self.tf_name))
                            it.done_1c = True
            else:
                # Mirror symmetric Bearish FVG
                if it.allow_1a and not it.done_1a:
                    if bar.close > it.fvg_hi or bar.low <= it.c2_low:
                        it.done_1a = True
                    else:
                        if bar.high >= it.fvg_50:
                            it.touched_50 = True
                        if it.touched_50 and bar.close < bar.open:
                            sl = (it.fvg_hi + buf) if self.sl_1a_mode == "FVG_EDGE" else (it.c1_high + buf)
                            tp = it.c2_low
                            risk = sl - bar.close
                            reward = bar.close - tp
                            if risk >= min_risk and reward >= max(MIN_BUF, self.min_rr * risk):
                                signals.append(TradeSignal("S1A", Direction.SELL, sl, tp, risk, self.tf_name))
                            it.done_1a = True

                if it.allow_1c and not it.done_1c:
                    if not it.flipped_ifvg:
                        if bar.close > it.fvg_hi:
                            it.flipped_ifvg = True
                            if bar.high >= it.c1_high:
                                it.done_1c = True
                    else:
                        if bar.close < it.fvg_lo or bar.high >= it.c1_high:
                            it.done_1c = True
                        elif bar.low <= it.fvg_hi and bar.close > it.fvg_hi:
                            sl = min(it.fvg_lo, bar.low) - buf
                            tp = it.c1_high
                            risk = bar.close - sl
                            reward = tp - bar.close
                            if risk >= min_risk and reward >= max(MIN_BUF, self.min_rr * risk):
                                signals.append(TradeSignal("S1C", Direction.BUY, sl, tp, risk, self.tf_name))
                            it.done_1c = True

            if not (it.done_1a and it.done_1c):
                kept.append(it)
        self._items = kept

        # 2. Detect newly formed 3-candle FVG (c1, c2, c3=bar)
        self._hist.append(bar)
        if len(self._hist) >= 3:
            c1, c2, c3 = self._hist[-3], self._hist[-2], self._hist[-1]
            c2_mid = 0.5 * (c2.high + c2.low)
            c2_body_hi = max(c2.open, c2.close)
            c2_body_lo = min(c2.open, c2.close)

            # Bullish FVG: c3.low > c1.high
            if (c3.low - c1.high) >= self.min_gap:
                # 1b: runaway (c3 close strictly above c2 high) -> skip!
                if c3.close <= c2.high:
                    if self.mid_mode == "UPPER_WICK":
                        allow_1a = c2_body_hi <= c3.close <= c2.high
                    else:
                        allow_1a = c2_mid <= c3.close <= c2.high
                    allow_1c = (c3.close < c2_body_hi) if self.c1_mode_1c == "STRICT_C3" else True
                    if allow_1a or allow_1c:
                        self._items.append(
                            _S1Item(
                                direction=Direction.BUY,
                                fvg_lo=c1.high,
                                fvg_hi=c3.low,
                                fvg_50=0.5 * (c1.high + c3.low),
                                c1_low=c1.low,
                                c1_high=c1.high,
                                c2_high=c2.high,
                                c2_low=c2.low,
                                created_bar=c3.bar_index,
                                allow_1a=allow_1a,
                                allow_1c=allow_1c,
                                done_1a=not allow_1a,
                                done_1c=not allow_1c,
                            )
                        )
            # Bearish FVG: c1.low > c3.high
            elif (c1.low - c3.high) >= self.min_gap:
                if c3.close >= c2.low:
                    if self.mid_mode == "UPPER_WICK":
                        allow_1a = c2.low <= c3.close <= c2_body_lo
                    else:
                        allow_1a = c2.low <= c3.close <= c2_mid
                    allow_1c = (c3.close > c2_body_lo) if self.c1_mode_1c == "STRICT_C3" else True
                    if allow_1a or allow_1c:
                        self._items.append(
                            _S1Item(
                                direction=Direction.SELL,
                                fvg_lo=c3.high,
                                fvg_hi=c1.low,
                                fvg_50=0.5 * (c3.high + c1.low),
                                c1_low=c1.low,
                                c1_high=c1.high,
                                c2_high=c2.high,
                                c2_low=c2.low,
                                created_bar=c3.bar_index,
                                allow_1a=allow_1a,
                                allow_1c=allow_1c,
                                done_1a=not allow_1a,
                                done_1c=not allow_1c,
                            )
                        )

        if len(self._items) > 40:
            self._items = self._items[-40:]
        return signals


@dataclass
class _KZSetup:
    """Active post-MSS Killzone setup awaiting tap on newly formed FVG/OB."""

    direction: Direction
    sweep_ext: float
    opp_liq: float
    mss_bar: int
    zone_lo: float
    zone_hi: float
    zone_kind: ZoneKind
    tapped: bool = False
    tap_m5_bar: int = -1
    tap_m1_bar: int = -1
    done_direct: bool = False
    done_eng_m5: bool = False
    done_eng_m1: bool = False
    done_ifvg_m5: bool = False
    done_ifvg_m1: bool = False
    htf_aligned: bool = False
    fadli_overlap: bool = False


class _SlotBook:
    """Lightweight single-position 1R simulator with Bid/Ask spread + slippage + no same-bar TP."""

    def __init__(self, name: str, *, is_placebo: bool = False, seed: str = "") -> None:
        self.name = name
        self.is_placebo = is_placebo
        self.seed = seed or name
        self.pending: Optional[_PendingMkt] = None
        self.pos: Optional[_ActivePos] = None
        self.records: list[tuple[int, float, str]] = []  # (year, r, dir)
        self.signals = 0
        self.last_sig_bar = -(10**9)

    def step_bar(self, m1: Candle, idx: int, year: int, eval_start: int) -> None:
        sp = max(0.01, m1.spread)
        if self.pos is not None:
            p = self.pos
            if idx <= p.entry_bar:
                return
            exit_px: Optional[float] = None
            if p.direction == Direction.BUY:
                if m1.low <= p.init_sl:
                    exit_px = min(p.init_sl, m1.open) - SLIPPAGE_PTS
                elif m1.high >= p.tp_price:
                    exit_px = p.tp_price
            else:
                ask_hi, ask_lo, ask_op = m1.high + sp, m1.low + sp, m1.open + sp
                if ask_hi >= p.init_sl:
                    exit_px = max(p.init_sl, ask_op) + SLIPPAGE_PTS
                elif ask_lo <= p.tp_price:
                    exit_px = p.tp_price
            if exit_px is not None:
                r = compute_r_multiple(p.direction, p.entry_price, p.init_sl, exit_px, 1.0)
                if p.entry_bar >= eval_start:
                    self.records.append((p.year, r, p.direction.value))
                self.pos = None
        elif self.pending is not None:
            pend = self.pending
            if idx > pend.created_bar:
                sig = pend.sig
                d = sig.direction
                fill_px = (m1.open + sp + SLIPPAGE_PTS) if d == Direction.BUY else (m1.open - SLIPPAGE_PTS)
                sl = sig.sl_price
                tp = sig.tp_price
                if self.is_placebo:
                    d = _coin_flip(self.seed, m1.minute_epoch)
                    risk_dist = abs(fill_px - sig.sl_price)
                    rew_dist = abs(sig.tp_price - fill_px)
                    if risk_dist >= MIN_BUF and rew_dist >= MIN_BUF:
                        sl = (fill_px - risk_dist) if d == Direction.BUY else (fill_px + risk_dist)
                        tp = (fill_px + rew_dist) if d == Direction.BUY else (fill_px - rew_dist)
                try:
                    validate_broker_order_invariant(d, fill_px, sl, tp, min_buffer=MIN_BUF)
                except MathAnomalyError:
                    self.pending = None
                    return
                hit_sl = (d == Direction.BUY and m1.low <= sl) or (d == Direction.SELL and m1.high + sp >= sl)
                if hit_sl:
                    ex = (min(sl, m1.open) - SLIPPAGE_PTS) if d == Direction.BUY else (max(sl, m1.open + sp) + SLIPPAGE_PTS)
                    r = compute_r_multiple(d, fill_px, sl, ex, 1.0)
                    if idx >= eval_start:
                        self.records.append((year, r, d.value))
                else:
                    self.pos = _ActivePos(sig.strategy, d, idx, fill_px, sl, tp, year)
                self.pending = None

    def submit(self, sig: TradeSignal, idx: int, cooldown: int = 15) -> bool:
        if self.pos is not None or self.pending is not None or (idx - self.last_sig_bar) < cooldown:
            return False
        self.pending = _PendingMkt(sig, idx)
        self.signals += 1
        self.last_sig_bar = idx
        return True


def _is_engulf(prev_b: Candle, cur_b: Candle, d: Direction) -> bool:
    if d == Direction.BUY:
        return cur_b.close > cur_b.open and prev_b.close < prev_b.open and cur_b.close > prev_b.high
    return cur_b.close < cur_b.open and prev_b.close > prev_b.open and cur_b.close < prev_b.low


def _make_fixed_r_sig(name: str, d: Direction, close_px: float, sl: float, rr: float, min_risk: float) -> Optional[TradeSignal]:
    risk = (close_px - sl) if d == Direction.BUY else (sl - close_px)
    if risk < min_risk:
        return None
    tp = (close_px + rr * risk) if d == Direction.BUY else (close_px - rr * risk)
    return TradeSignal(name, d, sl, tp, risk)


def _run_quarter(args: tuple[str, str, str, str, int]) -> dict[str, Any]:
    parquet_s, warm_s, eval_s, end_s, year_tag = args
    df = pl.read_parquet(parquet_s)
    ts_col = "timestamp" if "timestamp" in df.columns else "time"
    w_dt, e_dt, end_dt = (datetime.fromisoformat(x) for x in (warm_s, eval_s, end_s))
    if getattr(df.schema[ts_col], "time_zone", None) is not None:
        w_dt, e_dt, end_dt = (x.replace(tzinfo=timezone.utc) for x in (w_dt, e_dt, end_dt))
    sub = df.filter((pl.col(ts_col) >= w_dt) & (pl.col(ts_col) < end_dt))
    if sub.is_empty():
        return {"year": year_tag, "eval_days": 0, "eval_bars": 0, "books": {}}
    if ts_col != "timestamp":
        sub = sub.rename({ts_col: "timestamp"})
    sub = sub.sort("timestamp")
    eval_start = len(sub.filter(pl.col("timestamp") < e_dt))
    candles = build_candles_from_polars(sub)

    cfg = CallistoConfig()
    tol = cfg.zone_overlap_tol_pts
    t5, t15, t60, t240 = (_ClosedBucketTracker(n) for n in (5, 15, 60, 240))
    htf = CausalHTFStructureTracker(left=cfg.swing_left, right=cfg.swing_right)
    m5s = CausalTFStructureState(left=cfg.swing_left, right=cfg.swing_right)
    asia = CausalAsianSweepTracker(cfg=cfg)
    pd_lo, pd_hi = LevelSweepTracker(True, 90), LevelSweepTracker(False, 90)
    fvg_m1 = CausalFVGAndOBTracker("M1", cfg=cfg)
    fvg_m5 = CausalFVGAndOBTracker("M5", cfg=cfg)
    fvg_m15 = CausalFVGAndOBTracker("M15", cfg=cfg)
    cisd_m5 = CausalCiSDDetector(max_lookback=cfg.max_cisd_lookback_bars)
    zone_eval = CallistoZoneEvaluator(cfg=cfg)
    mtf = MTFConfluenceEngine(timeframes=ALL_MTF_M1_TO_M15, cfg=Engine2Config.mtf_calibrated(timeframe="M1"))

    # Style 1 trackers across M5 / M15 / H1 and parameter variants
    s1_trackers: dict[str, FVGAnatomyTracker] = {
        "M5_MID": FVGAnatomyTracker("M5", mid_mode="MID_WICK", c1_mode_1c="STRICT_C3", sl_1a_mode="FVG_EDGE", min_gap=0.25),
        "M5_UPW": FVGAnatomyTracker("M5", mid_mode="UPPER_WICK", c1_mode_1c="ANY_FAILED", sl_1a_mode="FVG_EDGE", min_gap=0.25),
        "M15_MID": FVGAnatomyTracker("M15", mid_mode="MID_WICK", c1_mode_1c="STRICT_C3", sl_1a_mode="FVG_EDGE", min_gap=0.40),
        "M15_UPW": FVGAnatomyTracker("M15", mid_mode="UPPER_WICK", c1_mode_1c="ANY_FAILED", sl_1a_mode="C1_EXT", min_gap=0.40),
        "H1_MID": FVGAnatomyTracker("H1", mid_mode="MID_WICK", c1_mode_1c="ANY_FAILED", sl_1a_mode="FVG_EDGE", min_gap=0.60),
    }

    # All comparison books (isolated 1-position slots)
    book_names = [
        # Style 1 (alone + F1 filter + Placebo)
        "S1A_M5_MID", "S1C_M5_STRICT", "S1_M5_COMBO", "S1_M5_ANY_IFVG",
        "S1A_M15_MID", "S1C_M15_STRICT", "S1_M15_COMBO", "S1C_M15_ANY", "S1A_M15_C1SL",
        "S1A_H1_MID", "S1C_H1_ANY",
        "S1_M15_F1HTF", "S1_M15_PLB", "S1_M5_PLB",
        # Style 2 Killzone post-MSS FVG/OB -> entry comparison (2R, 3R, OPP_LIQ)
        "S2_DIRECT_D_2R", "S2_DIRECT_D_3R", "S2_DIRECT_D_OPP",
        "S2_ENG_M5_2R", "S2_ENG_M5_3R", "S2_ENG_M1_2R", "S2_ENG_M1_3R",
        "S2_IFVG_M5_2R", "S2_IFVG_M5_3R", "S2_IFVG_M1_2R", "S2_IFVG_M1_3R",
        # Style 2 + F1 filters (HTF 2/3, 08-16 UTC, Fadli RBR/DBD)
        "S2F_DIRECT_D_3R", "S2F_ENG_M5_3R", "S2F_IFVG_M5_3R", "S2F_ENG_M1_3R",
        "S2_DIRECT_PLB_3R", "S2_ENG_M5_PLB_3R",
        # Baseline F1_SESS_08_16 (CallistoFX champion)
        "F1_BASE_3R",
    ]
    books = {n: _SlotBook(n, is_placebo=("_PLB" in n), seed=f"fkz_{n}") for n in book_names}

    # Style 2 state
    cur_day: Optional[int] = None
    day_hi = day_lo = 0.0
    prev_pdh: Optional[float] = None
    prev_pdl: Optional[float] = None
    # Active MSS bias awaiting post-MSS FVG/OB: (dir, mss_m5_bar, sweep_ext, opp_liq, htf_ok)
    pending_mss: Optional[tuple[Direction, int, float, float, bool]] = None
    kz_setups: list[_KZSetup] = []
    prev_m1: Optional[Candle] = None
    prev_m5: Optional[Candle] = None
    last_s5 = m5s.current_snapshot()
    f1_cisd = CausalCiSDDetector(max_lookback=cfg.max_cisd_lookback_bars)
    f1_last_sig = -(10**9)
    eval_days: set[int] = set()
    recent_ifvg_m1_bar: dict[Direction, int] = {Direction.BUY: -999999, Direction.SELL: -999999}
    recent_ifvg_m5_bar: dict[Direction, int] = {Direction.BUY: -999999, Direction.SELL: -999999}

    for idx, m1 in enumerate(candles):
        for bk in books.values():
            bk.step_bar(m1, idx, year_tag, eval_start)

        c5 = t5.push_m1(m1)
        c15 = t15.push_m1(m1)
        c60 = t60.push_m1(m1)
        c240 = t240.push_m1(m1)
        if c240 is not None:
            htf.push_closed("H4", c240)
        if c60 is not None:
            htf.push_closed("H1", c60)
        if c15 is not None:
            htf.push_closed("M15", c15)
            fvg_m15.push_closed(c15)
        if c5 is not None:
            last_s5 = m5s.push_closed(c5)
            new_m5_z = fvg_m5.push_closed(c5)
            for nz in new_m5_z:
                if nz.kind == ZoneKind.IFVG:
                    recent_ifvg_m5_bar[nz.direction] = c5.bar_index
            cisd_m5.push_closed(c5)
            f1_cisd.push_closed(c5)
        new_m1_z = fvg_m1.push_closed(m1)
        for nz in new_m1_z:
            if nz.kind == ZoneKind.IFVG:
                recent_ifvg_m1_bar[nz.direction] = m1.bar_index
        asia_snap = asia.push_m1(m1)
        mtf.push_m1(m1)

        utc_day = m1.minute_epoch // 1440
        hr = (m1.minute_epoch % 1440) // 60
        if idx >= eval_start:
            eval_days.add(utc_day)

        if cur_day is None or utc_day > cur_day:
            if cur_day is not None:
                prev_pdh, prev_pdl = day_hi, day_lo
            cur_day = utc_day
            day_hi, day_lo = m1.high, m1.low
            pd_lo.set_level(prev_pdl)
            pd_hi.set_level(prev_pdh)
        else:
            day_hi = max(day_hi, m1.high)
            day_lo = min(day_lo, m1.low)

        in_kz = 7 <= hr <= 16
        in_f1_sess = 8 <= hr <= 16
        pd_lo.push(m1, idx, in_kz)
        pd_hi.push(m1, idx, in_kz)

        m5_atr = t5.atr14 if t5.atr14 > 0.0 else max(0.5, m1.high - m1.low)
        m15_atr = t15.atr14 if t15.atr14 > 0.0 else 1.5 * m5_atr
        h1_atr = t60.atr14 if t60.atr14 > 0.0 else 2.5 * m15_atr
        hs = htf.snapshot()
        min_risk_f1 = max(3.5 * max(0.05, m1.spread), 0.60 * m5_atr, 1.0)
        buf_sl = max(MIN_BUF, 0.35 * m15_atr)

        # --- STYLE 1 EXECUTION ---
        if c5 is not None:
            s1_sigs_m5 = s1_trackers["M5_MID"].push_closed(c5, spread=m1.spread, atr=m5_atr)
            s1_sigs_m5u = s1_trackers["M5_UPW"].push_closed(c5, spread=m1.spread, atr=m5_atr)
            if idx >= eval_start:
                for sg in s1_sigs_m5:
                    if sg.strategy == "S1A":
                        books["S1A_M5_MID"].submit(sg, idx)
                        books["S1_M5_COMBO"].submit(sg, idx)
                        books["S1_M5_PLB"].submit(sg, idx)
                    else:
                        books["S1C_M5_STRICT"].submit(sg, idx)
                        books["S1_M5_COMBO"].submit(sg, idx)
                        books["S1_M5_PLB"].submit(sg, idx)
                for sg in s1_sigs_m5u:
                    if sg.strategy == "S1C":
                        books["S1_M5_ANY_IFVG"].submit(sg, idx)

        if c15 is not None:
            s1_sigs_m15 = s1_trackers["M15_MID"].push_closed(c15, spread=m1.spread, atr=m15_atr)
            s1_sigs_m15u = s1_trackers["M15_UPW"].push_closed(c15, spread=m1.spread, atr=m15_atr)
            if idx >= eval_start:
                for sg in s1_sigs_m15:
                    exp_b = CallistoBias.BULLISH if sg.direction == Direction.BUY else CallistoBias.BEARISH
                    if sg.strategy == "S1A":
                        books["S1A_M15_MID"].submit(sg, idx)
                        books["S1_M15_COMBO"].submit(sg, idx)
                        books["S1_M15_PLB"].submit(sg, idx)
                    else:
                        books["S1C_M15_STRICT"].submit(sg, idx)
                        books["S1_M15_COMBO"].submit(sg, idx)
                        books["S1_M15_PLB"].submit(sg, idx)
                    if in_f1_sess and hs.bias == exp_b:
                        books["S1_M15_F1HTF"].submit(sg, idx)
                for sg in s1_sigs_m15u:
                    if sg.strategy == "S1C":
                        books["S1C_M15_ANY"].submit(sg, idx)
                    else:
                        books["S1A_M15_C1SL"].submit(sg, idx)

        if c60 is not None:
            s1_sigs_h1 = s1_trackers["H1_MID"].push_closed(c60, spread=m1.spread, atr=h1_atr)
            if idx >= eval_start:
                for sg in s1_sigs_h1:
                    if sg.strategy == "S1A":
                        books["S1A_H1_MID"].submit(sg, idx)
                    else:
                        books["S1C_H1_ANY"].submit(sg, idx)

        # --- STYLE 2: KILLZONE SWEEP -> MSS/CHoCH/CiSD -> POST-MSS FVG/OB -> ENTRY ---
        if idx >= eval_start and c5 is not None and in_kz:
            # Step (b): detect latest sweep+reclaim bias from Asia H/L or PDH/PDL
            sweep_bias: Optional[tuple[Direction, float, float]] = None
            if asia_snap.asia_locked and asia_snap.reclaimed_low and asia_snap.sweep_low_age <= 90:
                sweep_bias = (Direction.BUY, asia_snap.sweep_low_extreme, asia_snap.asia_high)
            elif asia_snap.asia_locked and asia_snap.reclaimed_high and asia_snap.sweep_high_age <= 90:
                sweep_bias = (Direction.SELL, asia_snap.sweep_high_extreme, asia_snap.asia_low)
            elif pd_lo.valid(idx) and prev_pdh is not None:
                sweep_bias = (Direction.BUY, pd_lo.ext, prev_pdh)
            elif pd_hi.valid(idx) and prev_pdl is not None:
                sweep_bias = (Direction.SELL, pd_hi.ext, prev_pdl)

            # Step (c): confirm MSS / CHoCH / CiSD on M5 after sweep
            if sweep_bias is not None:
                sd, s_ext, opp_liq = sweep_bias
                ci = cisd_m5.check_trigger(sd, sweep_context_valid=True)
                choch_ev = StructureEventType.CHOCH_BULL if sd == Direction.BUY else StructureEventType.CHOCH_BEAR
                bos_ev = StructureEventType.BOS_BULL if sd == Direction.BUY else StructureEventType.BOS_BEAR
                ch_ok = last_s5.last_event in (choch_ev, bos_ev) and last_s5.last_event_bar >= c5.bar_index - 6
                if ci is not None or ch_ok:
                    exp_b = CallistoBias.BULLISH if sd == Direction.BUY else CallistoBias.BEARISH
                    ext_use = (min(s_ext, ci.run_extreme) if sd == Direction.BUY else max(s_ext, ci.run_extreme)) if ci is not None else s_ext
                    pending_mss = (sd, c5.bar_index, ext_use, opp_liq, hs.bias == exp_b)

            # Step (d): capture NEW FVG/OB formed strictly AFTER MSS bar
            if pending_mss is not None:
                md, mss_bar, m_ext, m_opp, m_htf = pending_mss
                if (c5.bar_index - mss_bar) > 18:
                    pending_mss = None
                else:
                    for z in fvg_m5.active_zones:
                        if z.direction == md and z.created_bar > mss_bar and z.kind in (ZoneKind.FVG, ZoneKind.OB):
                            # Check Fadli overlap once when created
                            raw_f = mtf.active_zones(include_candidates=True)
                            tct = ControlType.RBR if md == Direction.BUY else ControlType.DBD
                            fadli_ok = any(
                                it.zone.control_type == tct and max(it.low, z.low - tol) <= min(it.high, z.high + tol)
                                for it in raw_f
                            )
                            kz_setups.append(_KZSetup(md, m_ext, m_opp, mss_bar, z.low, z.high, z.kind, htf_aligned=m_htf, fadli_overlap=fadli_ok))
                            pending_mss = None
                            break

        # Advance active Style 2 post-MSS setups on M5 & M1
        if idx >= eval_start and kz_setups:
            alive: list[_KZSetup] = []
            for st in kz_setups:
                if (t5.closed_count - st.mss_bar) > 36:
                    continue
                d = st.direction
                sl_px = (st.sweep_ext - buf_sl) if d == Direction.BUY else (st.sweep_ext + buf_sl)

                # Check tap into post-MSS zone (d)
                if not st.tapped:
                    hit = (m1.low <= st.zone_hi + tol and m1.close >= st.zone_lo - tol) if d == Direction.BUY else (m1.high >= st.zone_lo - tol and m1.close <= st.zone_hi + tol)
                    if hit:
                        st.tapped = True
                        st.tap_m5_bar = t5.closed_count
                        st.tap_m1_bar = m1.bar_index
                else:
                    # (e1) DIRECT_D on M5 bar close after tap
                    if c5 is not None and not st.done_direct:
                        sg2 = _make_fixed_r_sig("S2D", d, c5.close, sl_px, 2.0, min_risk_f1)
                        sg3 = _make_fixed_r_sig("S2D", d, c5.close, sl_px, 3.0, min_risk_f1)
                        if sg2 is not None:
                            books["S2_DIRECT_D_2R"].submit(sg2, idx)
                        if sg3 is not None:
                            books["S2_DIRECT_D_3R"].submit(sg3, idx)
                            books["S2_DIRECT_PLB_3R"].submit(sg3, idx)
                            if in_f1_sess and st.htf_aligned and st.fadli_overlap:
                                books["S2F_DIRECT_D_3R"].submit(sg3, idx)
                            # Opposing liquidity TP (min 1.5R)
                            risk3 = sg3.risk_hint
                            opp_tp = max(st.opp_liq, c5.close + 1.5 * risk3) if d == Direction.BUY else min(st.opp_liq, c5.close - 1.5 * risk3)
                            if (d == Direction.BUY and opp_tp > c5.close + MIN_BUF) or (d == Direction.SELL and opp_tp < c5.close - MIN_BUF):
                                books["S2_DIRECT_D_OPP"].submit(TradeSignal("S2O", d, sl_px, opp_tp, risk3), idx)
                        st.done_direct = True

                    # (e2) LTF ENGULF M5
                    if c5 is not None and prev_m5 is not None and not st.done_eng_m5 and (t5.closed_count - st.tap_m5_bar) <= 8:
                        if _is_engulf(prev_m5, c5, d):
                            sg2 = _make_fixed_r_sig("S2E5", d, c5.close, sl_px, 2.0, min_risk_f1)
                            sg3 = _make_fixed_r_sig("S2E5", d, c5.close, sl_px, 3.0, min_risk_f1)
                            if sg2 is not None:
                                books["S2_ENG_M5_2R"].submit(sg2, idx)
                            if sg3 is not None:
                                books["S2_ENG_M5_3R"].submit(sg3, idx)
                                books["S2_ENG_M5_PLB_3R"].submit(sg3, idx)
                                if in_f1_sess and st.htf_aligned and st.fadli_overlap:
                                    books["S2F_ENG_M5_3R"].submit(sg3, idx)
                            st.done_eng_m5 = True

                    # (e3) LTF ENGULF M1
                    if prev_m1 is not None and not st.done_eng_m1 and (m1.bar_index - st.tap_m1_bar) <= 20:
                        if _is_engulf(prev_m1, m1, d):
                            sg2 = _make_fixed_r_sig("S2E1", d, m1.close, sl_px, 2.0, min_risk_f1)
                            sg3 = _make_fixed_r_sig("S2E1", d, m1.close, sl_px, 3.0, min_risk_f1)
                            if sg2 is not None:
                                books["S2_ENG_M1_2R"].submit(sg2, idx)
                            if sg3 is not None:
                                books["S2_ENG_M1_3R"].submit(sg3, idx)
                                if in_f1_sess and st.htf_aligned and st.fadli_overlap:
                                    books["S2F_ENG_M1_3R"].submit(sg3, idx)
                            st.done_eng_m1 = True

                    # (e4) LTF IFVG M5
                    if c5 is not None and not st.done_ifvg_m5 and (t5.closed_count - st.tap_m5_bar) <= 12:
                        if recent_ifvg_m5_bar[d] >= st.tap_m5_bar:
                            sg2 = _make_fixed_r_sig("S2I5", d, c5.close, sl_px, 2.0, min_risk_f1)
                            sg3 = _make_fixed_r_sig("S2I5", d, c5.close, sl_px, 3.0, min_risk_f1)
                            if sg2 is not None:
                                books["S2_IFVG_M5_2R"].submit(sg2, idx)
                            if sg3 is not None:
                                books["S2_IFVG_M5_3R"].submit(sg3, idx)
                                if in_f1_sess and st.htf_aligned and st.fadli_overlap:
                                    books["S2F_IFVG_M5_3R"].submit(sg3, idx)
                            st.done_ifvg_m5 = True

                    # (e5) LTF IFVG M1
                    if not st.done_ifvg_m1 and (m1.bar_index - st.tap_m1_bar) <= 30:
                        if recent_ifvg_m1_bar[d] >= st.tap_m1_bar:
                            sg2 = _make_fixed_r_sig("S2I1", d, m1.close, sl_px, 2.0, min_risk_f1)
                            sg3 = _make_fixed_r_sig("S2I1", d, m1.close, sl_px, 3.0, min_risk_f1)
                            if sg2 is not None:
                                books["S2_IFVG_M1_2R"].submit(sg2, idx)
                            if sg3 is not None:
                                books["S2_IFVG_M1_3R"].submit(sg3, idx)
                            st.done_ifvg_m1 = True

                if not (st.done_direct and st.done_eng_m5 and st.done_eng_m1 and st.done_ifvg_m5 and st.done_ifvg_m1):
                    alive.append(st)
            kz_setups = alive[-16:]

        # --- BASELINE F1_SESS_08_16 (CallistoFX champion replica) ---
        if idx >= eval_start and c5 is not None and in_f1_sess and asia_snap.asia_locked and (idx - f1_last_sig) >= 30:
            f1_cands: list[tuple[Direction, float, float]] = []
            if asia_snap.reclaimed_low and asia_snap.sweep_low_age <= 90:
                f1_cands.append((Direction.BUY, asia_snap.sweep_low_extreme, max(c5.high, asia_snap.asia_low)))
            if asia_snap.reclaimed_high and asia_snap.sweep_high_age <= 90:
                f1_cands.append((Direction.SELL, min(c5.low, asia_snap.asia_high), asia_snap.sweep_high_extreme))
            if f1_cands:
                smc_all = list(fvg_m15.active_zones) + list(fvg_m5.active_zones)
                raw_f = mtf.active_zones(include_candidates=True)
                for d, plo, phi in f1_cands:
                    exp_b = CallistoBias.BULLISH if d == Direction.BUY else CallistoBias.BEARISH
                    if hs.bias != exp_b:
                        continue
                    ci = f1_cisd.check_trigger(d, sweep_context_valid=True)
                    ch_ev = StructureEventType.CHOCH_BULL if d == Direction.BUY else StructureEventType.CHOCH_BEAR
                    b_ev = StructureEventType.BOS_BULL if d == Direction.BUY else StructureEventType.BOS_BEAR
                    ch_ok = last_s5.last_event in (ch_ev, b_ev) and last_s5.last_event_bar >= c5.bar_index - cfg.max_choch_bars
                    if ci is None and not ch_ok:
                        continue
                    lo_b, hi_b = min(plo, phi) - tol, max(plo, phi) + tol
                    tct = ControlType.RBR if d == Direction.BUY else ControlType.DBD
                    near = [it for it in raw_f if it.zone.control_type == tct and max(it.low, lo_b) <= min(it.high, hi_b)]
                    fz = merge_mtf_zones_intersection(near, 1, include_candidates=True) if near else ()
                    z = zone_eval.evaluate(d, plo, phi, htf_eq=hs.equilibrium, asia_eq=asia_snap.asia_eq, smc_zones=smc_all, fadli_zones=fz)
                    if not (z.in_discount_or_premium and (z.has_fvg or z.has_ifvg) and z.has_rbr_dbd_fadli):
                        continue
                    ext = plo if d == Direction.BUY else phi
                    if ci is not None:
                        ext = min(ext, ci.run_extreme) if d == Direction.BUY else max(ext, ci.run_extreme)
                    sl = (ext - buf_sl) if d == Direction.BUY else (ext + buf_sl)
                    sg = _make_fixed_r_sig("F1", d, c5.close, sl, 3.0, min_risk_f1)
                    if sg is not None and books["F1_BASE_3R"].submit(sg, idx, cooldown=30):
                        f1_last_sig = idx
                        break

        prev_m1 = m1
        if c5 is not None:
            prev_m5 = c5

    return {
        "year": year_tag,
        "eval_bars": max(0, len(candles) - eval_start),
        "eval_days": len(eval_days),
        "books": {n: {"signals": b.signals, "records": b.records} for n, b in books.items()},
    }


def run_study(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    *,
    start_year: int = 2020,
    end_year: int = 2025,
    warmup_days: int = 10,
    max_workers: Optional[int] = None,
    allow_oos_2026: bool = False,
    output_path: Optional[Path] = OUT_PATH,
) -> dict[str, Any]:
    if end_year >= 2026 and not allow_oos_2026:
        raise ValueError("RETROSPEKTIF OOS SEAL: years >= 2026 are sealed unless allow_oos_2026=True")

    tasks: list[tuple[str, str, str, str, int]] = []
    for y in range(start_year, end_year + 1):
        for q_m in (1, 4, 7, 10):
            ev_dt = datetime(y, q_m, 1)
            en_dt = datetime(y + 1, 1, 1) if q_m == 10 else datetime(y, q_m + 3, 1)
            wm_dt = ev_dt - timedelta(days=warmup_days)
            tasks.append((str(parquet_path), wm_dt.isoformat(), ev_dt.isoformat(), en_dt.isoformat(), y))

    workers = max_workers or min(6, max(1, os.cpu_count() or 2))
    with ProcessPoolExecutor(max_workers=workers) as ex:
        chunks = list(ex.map(_run_quarter, tasks))

    recs: dict[str, list[tuple[int, float, str]]] = {}
    sigs: dict[str, int] = {}
    total_bars = total_days = 0
    for ch in chunks:
        total_bars += int(ch["eval_bars"])
        total_days += int(ch["eval_days"])
        for n, data in ch["books"].items():
            sigs[n] = sigs.get(n, 0) + int(data["signals"])
            recs.setdefault(n, []).extend((int(y), float(r), d) for y, r, d in data["records"])

    def _row(name: str, lst: list[tuple[int, float, str]], sig_cnt: int) -> dict[str, Any]:
        all_r = [r for _, r, _ in lst]
        m = summarize_r_metrics(all_r)
        m["name"] = name
        m["signals"] = sig_cnt
        m["tpd"] = round(len(all_r) / float(max(1, total_days)), 3)
        m["early_20_23"] = summarize_r_metrics([r for y, r, _ in lst if y <= 2023])
        m["late_24_25"] = summarize_r_metrics([r for y, r, _ in lst if y >= 2024])
        m["buy_r"] = round(sum(r for _, r, d in lst if d == "BUY"), 2)
        m["sell_r"] = round(sum(r for _, r, d in lst if d == "SELL"), 2)
        m["by_year"] = {str(y): round(sum(r for yr, r, _ in lst if yr == y), 2) for y in range(start_year, end_year + 1)}
        m["pos_years"] = sum(1 for v in m["by_year"].values() if v > 0.0)
        return m

    rows = [_row(n, recs.get(n, []), sigs.get(n, 0)) for n in sorted(recs.keys())]
    rows.sort(key=lambda r: (r["trades"] >= 60, r["mean_r"], r["profit_factor"]), reverse=True)

    # Non-cannibal portfolio view (sum of independent slots: F1 + best S1 + best S2)
    best_s1 = next((r["name"] for r in rows if r["name"].startswith("S1") and "_PLB" not in r["name"] and r["trades"] >= 60), None)
    best_s2 = next((r["name"] for r in rows if r["name"].startswith("S2") and "_PLB" not in r["name"] and r["trades"] >= 60), None)
    portfolios: dict[str, Any] = {}
    if best_s1 and best_s2:
        for pname, keys in (
            ("PORT_F1_PLUS_S1", ["F1_BASE_3R", best_s1]),
            ("PORT_F1_PLUS_S2", ["F1_BASE_3R", best_s2]),
            ("PORT_F1_S1_S2", ["F1_BASE_3R", best_s1, best_s2]),
        ):
            combined = sorted(
                [(y, r, d) for k in keys for y, r, d in recs.get(k, [])],
                key=lambda x: x[0],
            )
            portfolios[pname] = _row(f"{pname} ({'+'.join(keys)})", combined, sum(sigs.get(k, 0) for k in keys))

    out = {
        "period": f"{start_year}-{end_year}",
        "m1_bars": total_bars,
        "trading_days": total_days,
        "leaderboard": rows,
        "portfolios": portfolios,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    out = run_study()
    print(f"=== FVG Anatomy + Killzone Study ({out['period']}, bars={out['m1_bars']}, days={out['trading_days']}) ===")
    for r in out["leaderboard"]:
        e, l = r["early_20_23"], r["late_24_25"]
        print(
            f"{r['name']:20s} n={r['trades']:4d} tpd={r['tpd']:.2f} wr={r['win_rate']:.3f} "
            f"totR={r['total_r']:+7.2f} meanR={r['mean_r']:+.4f} pf={r['profit_factor']:.2f} dd={r['max_dd_r']:6.2f} | "
            f"20-23={e['total_r']:+6.1f}({e['profit_factor']:.2f}) 24-25={l['total_r']:+6.1f}({l['profit_factor']:.2f}) | "
            f"B={r['buy_r']:+6.1f} S={r['sell_r']:+6.1f} +{r['pos_years']}/6y"
        )
    if out["portfolios"]:
        print("=== Non-Cannibal Portfolios ===")
        for pname, r in out["portfolios"].items():
            e, l = r["early_20_23"], r["late_24_25"]
            print(
                f"{r['name']:58s} n={r['trades']:4d} tpd={r['tpd']:.2f} totR={r['total_r']:+7.2f} "
                f"meanR={r['mean_r']:+.4f} pf={r['profit_factor']:.2f} dd={r['max_dd_r']:6.2f} | "
                f"20-23={e['total_r']:+6.1f} 24-25={l['total_r']:+6.1f}"
            )
