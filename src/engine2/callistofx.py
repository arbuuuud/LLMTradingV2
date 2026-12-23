"""CallistoFX Causal Trading Methodology + CiSD + RBR/DBD Fadli Confluence Engine.

Strictly causal (zero lookahead), bar-by-bar streaming architecture designed to
plug into Engine 2 backtests and reuse existing `MTFConfluenceEngine` (RBR/DBD Fadli)
and `_AsianRangeTracker` (`00:00-06:59 UTC`).

Core components:
1. `CausalHTFStructureTracker`: H4/H1/M15 market structure (BOS/CHoCH body-close only)
   with CallistoFX 2/3 alignment rule and Premium/Discount (50% EQ) mapping.
2. `CausalAsianSweepTracker`: Asian High/Low tracking (`00:00-06:59 UTC`) plus London/NY
   liquidity sweep & reclaim detection.
3. `CausalFVGAndOBTracker`: Causal 3-bar FVG, Inversion FVG (IFVG), and engulfing
   Order Block (OB) lifecycle (virgin / mitigated / invalidated).
4. `CausalCiSDDetector`: Change in State of Delivery (body close across the open of the
   last opposing candle run driving into a sweep/zone).
5. `CallistoZoneEvaluator`: Buy Zone (Discount + OB/FVG/IFVG + RBR Fadli) and
   Sell Zone (Premium + OB/FVG/IFVG + DBD Fadli).
6. `CallistoAPlusSetupEvaluator`: Full A+ TRC checklist scoring, ablation mode gates
   (C0..C5), retest entry planning, and broker SL/TP invariant enforcement.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Sequence

from src.engine2.kage_bunshin_amd_v2 import _AsianRangeTracker
from src.engine2.models import (
    Candle,
    ControlType,
    Direction,
    MathAnomalyError,
    validate_broker_order_invariant,
)
from src.engine2.mtf_confluence import MergedControlZone


class CallistoBias(str, Enum):
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    NEUTRAL = "NEUTRAL"


class StructureEventType(str, Enum):
    BOS_BULL = "BOS_BULL"
    BOS_BEAR = "BOS_BEAR"
    CHOCH_BULL = "CHOCH_BULL"
    CHOCH_BEAR = "CHOCH_BEAR"


class ZoneKind(str, Enum):
    OB = "OB"
    FVG = "FVG"
    IFVG = "IFVG"


class SessionName(str, Enum):
    ASIAN = "ASIAN"
    LONDON = "LONDON"
    NY_OVERLAP = "NY_OVERLAP"
    NY_LATE = "NY_LATE"
    OFF_HOURS = "OFF_HOURS"


class AblationMode(str, Enum):
    C0_RAW_SWEEP = "C0_RAW_SWEEP"
    C1_SWEEP_HTF = "C1_SWEEP_HTF"
    C2_SWEEP_HTF_ZONE = "C2_SWEEP_HTF_ZONE"
    C3_SWEEP_HTF_CISD = "C3_SWEEP_HTF_CISD"
    C3B_SWEEP_HTF_CHOCH = "C3B_SWEEP_HTF_CHOCH"
    C4_APLUS_FULL = "C4_APLUS_FULL"
    C5_APLUS_PLUS_RBR_DBD = "C5_APLUS_PLUS_RBR_DBD"


@dataclass(frozen=True)
class CallistoConfig:
    """Parameters for CallistoFX causal engine (defaults align with XAUUSD M1/M5)."""

    asia_start_utc: int = 0
    asia_end_utc: int = 7  # exclusive -> 00:00..06:59 UTC
    active_start_utc: int = 7
    active_end_utc: int = 20  # exclusive -> 07:00..19:59 UTC (London + NY)
    min_asia_bars: int = 60
    swing_left: int = 2
    swing_right: int = 2
    min_body_ratio: float = 0.55
    min_fvg_pts: float = 0.15
    max_active_zones: int = 40
    max_sweep_bars: int = 90  # M1 bars (90m) allowed for sweep->reclaim->trigger window
    max_choch_bars: int = 18  # trigger-TF bars allowed for CHoCH/BOS recency
    max_cisd_lookback_bars: int = 20
    sl_atr_buffer: float = 0.15
    min_sl_buffer_pts: float = 0.50  # RETROSPEKTIF.md broker invariant floor
    tp1_rr: float = 1.0
    tp2_min_rr: float = 2.0
    partial_ratio: float = 0.5
    zone_overlap_tol_pts: float = 0.25
    retest_validity_bars: int = 12


@dataclass(frozen=True)
class SwingLevel:
    bar_index: int
    minute_epoch: int
    price: float
    is_high: bool


@dataclass
class StructureSnapshot:
    bias: CallistoBias
    last_event: Optional[StructureEventType]
    last_event_bar: int
    last_swing_high: Optional[SwingLevel]
    last_swing_low: Optional[SwingLevel]
    range_low: float
    range_high: float
    equilibrium: float
    wick_sweep_high: bool
    wick_sweep_low: bool

    def in_discount(self, price: float) -> bool:
        if self.range_high <= self.range_low:
            return False
        return price <= self.equilibrium

    def in_premium(self, price: float) -> bool:
        if self.range_high <= self.range_low:
            return False
        return price >= self.equilibrium


class CausalTFStructureState:
    """Strictly causal market structure tracker on a single timeframe.

    - Swing highs/lows at index `i - right` are confirmed only when bar `i` closes.
    - BOS/CHoCH require a strict candle BODY CLOSE beyond the latest swing level.
    - Wick-only penetrations are flagged as `wick_sweep_high`/`wick_sweep_low`.
    """

    def __init__(self, left: int = 2, right: int = 2) -> None:
        if left < 1 or right < 1:
            raise ValueError("swing left/right must be >= 1")
        self.left = left
        self.right = right
        self._buf: deque[Candle] = deque(maxlen=left + right + 1)
        self.last_sh: Optional[SwingLevel] = None
        self.prev_sh: Optional[SwingLevel] = None
        self.last_sl: Optional[SwingLevel] = None
        self.prev_sl: Optional[SwingLevel] = None
        self.bias: CallistoBias = CallistoBias.NEUTRAL
        self.last_event: Optional[StructureEventType] = None
        self.last_event_bar: int = -1
        self._sh_broken_bar: int = -1
        self._sl_broken_bar: int = -1

    def push_closed(self, bar: Candle) -> StructureSnapshot:
        self._buf.append(bar)
        if len(self._buf) == self.left + self.right + 1:
            cand = self._buf[self.left]
            is_sh = all(
                cand.high > self._buf[k].high
                for k in range(len(self._buf))
                if k != self.left
            )
            is_sl = all(
                cand.low < self._buf[k].low
                for k in range(len(self._buf))
                if k != self.left
            )
            if is_sh:
                self.prev_sh = self.last_sh
                self.last_sh = SwingLevel(
                    bar_index=cand.bar_index,
                    minute_epoch=cand.minute_epoch,
                    price=cand.high,
                    is_high=True,
                )
            if is_sl:
                self.prev_sl = self.last_sl
                self.last_sl = SwingLevel(
                    bar_index=cand.bar_index,
                    minute_epoch=cand.minute_epoch,
                    price=cand.low,
                    is_high=False,
                )

        wick_sweep_high = False
        wick_sweep_low = False

        # Strictly body-close breaks for BOS / CHoCH
        if self.last_sh is not None and self.last_sh.bar_index != self._sh_broken_bar:
            if bar.close > self.last_sh.price:
                if self.bias == CallistoBias.BULLISH:
                    self.last_event = StructureEventType.BOS_BULL
                else:
                    self.last_event = StructureEventType.CHOCH_BULL
                self.bias = CallistoBias.BULLISH
                self.last_event_bar = bar.bar_index
                self._sh_broken_bar = self.last_sh.bar_index
            elif bar.high > self.last_sh.price and bar.close <= self.last_sh.price:
                wick_sweep_high = True

        if self.last_sl is not None and self.last_sl.bar_index != self._sl_broken_bar:
            if bar.close < self.last_sl.price:
                if self.bias == CallistoBias.BEARISH:
                    self.last_event = StructureEventType.BOS_BEAR
                else:
                    self.last_event = StructureEventType.CHOCH_BEAR
                self.bias = CallistoBias.BEARISH
                self.last_event_bar = bar.bar_index
                self._sl_broken_bar = self.last_sl.bar_index
            elif bar.low < self.last_sl.price and bar.close >= self.last_sl.price:
                wick_sweep_low = True

        # Determine dealing range & 50% equilibrium
        if self.last_sh is not None and self.last_sl is not None and self.last_sh.price > self.last_sl.price:
            rng_lo = self.last_sl.price
            rng_hi = self.last_sh.price
        else:
            rng_lo = bar.low
            rng_hi = bar.high
        eq = 0.5 * (rng_lo + rng_hi)

        return StructureSnapshot(
            bias=self.bias,
            last_event=self.last_event,
            last_event_bar=self.last_event_bar,
            last_swing_high=self.last_sh,
            last_swing_low=self.last_sl,
            range_low=rng_lo,
            range_high=rng_hi,
            equilibrium=eq,
            wick_sweep_high=wick_sweep_high,
            wick_sweep_low=wick_sweep_low,
        )

    def current_snapshot(self) -> StructureSnapshot:
        if self.last_sh is not None and self.last_sl is not None and self.last_sh.price > self.last_sl.price:
            rng_lo = self.last_sl.price
            rng_hi = self.last_sh.price
        else:
            rng_lo = 0.0
            rng_hi = 0.0
        return StructureSnapshot(
            bias=self.bias,
            last_event=self.last_event,
            last_event_bar=self.last_event_bar,
            last_swing_high=self.last_sh,
            last_swing_low=self.last_sl,
            range_low=rng_lo,
            range_high=rng_hi,
            equilibrium=0.5 * (rng_lo + rng_hi),
            wick_sweep_high=False,
            wick_sweep_low=False,
        )


@dataclass(frozen=True)
class HTFBiasSnapshot:
    bias: CallistoBias
    bullish_count: int
    bearish_count: int
    neutral_count: int
    per_tf: dict[str, CallistoBias]
    range_low: float
    range_high: float
    equilibrium: float


class CausalHTFStructureTracker:
    """CallistoFX HTF Bias Tracker: H4, H1, M15 with strict 2/3 Alignment Rule."""

    def __init__(self, left: int = 2, right: int = 2) -> None:
        self.states: dict[str, CausalTFStructureState] = {
            "H4": CausalTFStructureState(left=left, right=right),
            "H1": CausalTFStructureState(left=left, right=right),
            "M15": CausalTFStructureState(left=left, right=right),
        }
        self._last_snaps: dict[str, StructureSnapshot] = {
            tf: st.current_snapshot() for tf, st in self.states.items()
        }

    def push_closed(self, tf: str, bar: Candle) -> StructureSnapshot:
        tf_key = tf.upper()
        if tf_key not in self.states:
            raise KeyError(f"Unsupported HTF key: {tf!r}; expected one of H4/H1/M15")
        snap = self.states[tf_key].push_closed(bar)
        self._last_snaps[tf_key] = snap
        return snap

    def snapshot(self) -> HTFBiasSnapshot:
        per_tf = {tf: self._last_snaps[tf].bias for tf in ("H4", "H1", "M15")}
        bull = sum(1 for b in per_tf.values() if b == CallistoBias.BULLISH)
        bear = sum(1 for b in per_tf.values() if b == CallistoBias.BEARISH)
        neut = 3 - bull - bear

        if bull >= 2:
            bias = CallistoBias.BULLISH
        elif bear >= 2:
            bias = CallistoBias.BEARISH
        else:
            bias = CallistoBias.NEUTRAL

        # Range/EQ anchor preference: H1 -> H4 -> M15
        rng_lo, rng_hi = 0.0, 0.0
        for tf in ("H1", "H4", "M15"):
            s = self._last_snaps[tf]
            if s.range_high > s.range_low:
                rng_lo, rng_hi = s.range_low, s.range_high
                break

        return HTFBiasSnapshot(
            bias=bias,
            bullish_count=bull,
            bearish_count=bear,
            neutral_count=neut,
            per_tf=per_tf,
            range_low=rng_lo,
            range_high=rng_hi,
            equilibrium=0.5 * (rng_lo + rng_hi),
        )


def classify_utc_session(minute_epoch: int, cfg: CallistoConfig = CallistoConfig()) -> SessionName:
    hour = (minute_epoch % 1440) // 60
    if cfg.asia_start_utc <= hour < cfg.asia_end_utc:
        return SessionName.ASIAN
    if 7 <= hour < 12:
        return SessionName.LONDON
    if 12 <= hour < 16:
        return SessionName.NY_OVERLAP
    if 16 <= hour < cfg.active_end_utc:
        return SessionName.NY_LATE
    return SessionName.OFF_HOURS


@dataclass(frozen=True)
class AsianSweepSnapshot:
    session: SessionName
    asia_locked: bool
    asia_low: float
    asia_high: float
    asia_eq: float
    swept_low: bool
    swept_high: bool
    reclaimed_low: bool   # bullish liquidity sweep & reclaim
    reclaimed_high: bool  # bearish liquidity sweep & reclaim
    sweep_low_extreme: float
    sweep_high_extreme: float
    sweep_low_age: int
    sweep_high_age: int
    new_reclaim_buy: bool
    new_reclaim_sell: bool


class CausalAsianSweepTracker:
    """Tracks Asian Low/High (`00:00-06:59 UTC`) and London/NY sweep + reclaim events."""

    def __init__(self, cfg: CallistoConfig = CallistoConfig()) -> None:
        self.cfg = cfg
        self._asia = _AsianRangeTracker()
        self._cur_day: Optional[int] = None

        self._swept_low: bool = False
        self._swept_high: bool = False
        self._reclaimed_low: bool = False
        self._reclaimed_high: bool = False
        self._sweep_low_extreme: float = 0.0
        self._sweep_high_extreme: float = 0.0
        self._sweep_low_bar: int = -10**9
        self._sweep_high_bar: int = -10**9

    def push_m1(self, bar: Candle) -> AsianSweepSnapshot:
        self._asia.push_m1(bar)
        day = bar.minute_epoch // 1440
        if self._cur_day is None or day > self._cur_day:
            self._cur_day = day
            self._swept_low = False
            self._swept_high = False
            self._reclaimed_low = False
            self._reclaimed_high = False
            self._sweep_low_extreme = 0.0
            self._sweep_high_extreme = 0.0
            self._sweep_low_bar = -10**9
            self._sweep_high_bar = -10**9

        sess = classify_utc_session(bar.minute_epoch, self.cfg)
        hour = (bar.minute_epoch % 1440) // 60
        in_active = self.cfg.active_start_utc <= hour < self.cfg.active_end_utc

        new_reclaim_buy = False
        new_reclaim_sell = False

        if self._asia.asia_locked and in_active:
            asia_lo = self._asia.asia_low
            asia_hi = self._asia.asia_high

            # Sell-side liquidity sweep (below Asian Low -> bullish reversal trap)
            if bar.low < asia_lo:
                if not self._swept_low:
                    self._swept_low = True
                    self._reclaimed_low = False
                    self._sweep_low_extreme = bar.low
                    self._sweep_low_bar = bar.bar_index
                else:
                    if bar.low < self._sweep_low_extreme:
                        self._sweep_low_extreme = bar.low
                    if not self._reclaimed_low:
                        self._sweep_low_bar = bar.bar_index
            if (
                self._swept_low
                and not self._reclaimed_low
                and bar.close >= asia_lo
                and (bar.bar_index - self._sweep_low_bar) <= self.cfg.max_sweep_bars
            ):
                self._reclaimed_low = True
                new_reclaim_buy = True

            # Buy-side liquidity sweep (above Asian High -> bearish reversal trap)
            if bar.high > asia_hi:
                if not self._swept_high:
                    self._swept_high = True
                    self._reclaimed_high = False
                    self._sweep_high_extreme = bar.high
                    self._sweep_high_bar = bar.bar_index
                else:
                    if bar.high > self._sweep_high_extreme:
                        self._sweep_high_extreme = bar.high
                    if not self._reclaimed_high:
                        self._sweep_high_bar = bar.bar_index
            if (
                self._swept_high
                and not self._reclaimed_high
                and bar.close <= asia_hi
                and (bar.bar_index - self._sweep_high_bar) <= self.cfg.max_sweep_bars
            ):
                self._reclaimed_high = True
                new_reclaim_sell = True

        lo_age = bar.bar_index - self._sweep_low_bar if self._swept_low else 10**9
        hi_age = bar.bar_index - self._sweep_high_bar if self._swept_high else 10**9
        asia_eq = 0.5 * (self._asia.asia_low + self._asia.asia_high)

        return AsianSweepSnapshot(
            session=sess,
            asia_locked=self._asia.asia_locked,
            asia_low=self._asia.asia_low,
            asia_high=self._asia.asia_high,
            asia_eq=asia_eq,
            swept_low=self._swept_low,
            swept_high=self._swept_high,
            reclaimed_low=self._reclaimed_low,
            reclaimed_high=self._reclaimed_high,
            sweep_low_extreme=self._sweep_low_extreme,
            sweep_high_extreme=self._sweep_high_extreme,
            sweep_low_age=lo_age,
            sweep_high_age=hi_age,
            new_reclaim_buy=new_reclaim_buy,
            new_reclaim_sell=new_reclaim_sell,
        )


@dataclass
class CallistoZone:
    zone_id: int
    timeframe: str
    kind: ZoneKind
    direction: Direction  # BUY = support/demand, SELL = resistance/supply
    low: float
    high: float
    created_bar: int
    has_fvg_confluence: bool = False
    mitigated: bool = False
    invalidated: bool = False
    inverted_from_fvg: bool = False

    @property
    def midpoint(self) -> float:
        return 0.5 * (self.low + self.high)


class CausalFVGAndOBTracker:
    """Strictly causal tracker for 3-bar FVG, Inversion FVG (IFVG), and engulfing OB."""

    def __init__(self, timeframe: str, cfg: CallistoConfig = CallistoConfig()) -> None:
        self.timeframe = timeframe
        self.cfg = cfg
        self._hist: deque[Candle] = deque(maxlen=4)
        self._zones: list[CallistoZone] = []
        self._next_id: int = 1

    def _alloc_id(self) -> int:
        zid = self._next_id
        self._next_id += 1
        return zid

    @property
    def active_zones(self) -> list[CallistoZone]:
        return [z for z in self._zones if not z.invalidated]

    def push_closed(self, bar: Candle) -> list[CallistoZone]:
        """Update existing zones for mitigation/inversion and detect new OB/FVG on `bar` close."""
        newly_created: list[CallistoZone] = []

        # 1. Update lifecycle of existing active zones against closed `bar`
        kept: list[CallistoZone] = []
        for z in self._zones:
            if z.invalidated:
                continue

            if z.direction == Direction.BUY:
                if bar.close < z.low:
                    if z.kind == ZoneKind.FVG and not z.inverted_from_fvg:
                        # Body-close violation flips bullish FVG into bearish IFVG!
                        ifvg = CallistoZone(
                            zone_id=self._alloc_id(),
                            timeframe=self.timeframe,
                            kind=ZoneKind.IFVG,
                            direction=Direction.SELL,
                            low=z.low,
                            high=z.high,
                            created_bar=bar.bar_index,
                            has_fvg_confluence=True,
                            inverted_from_fvg=True,
                        )
                        newly_created.append(ifvg)
                        kept.append(ifvg)
                    z.invalidated = True
                    continue
                if bar.low <= z.high and bar.bar_index > z.created_bar:
                    z.mitigated = True
            else:  # Direction.SELL
                if bar.close > z.high:
                    if z.kind == ZoneKind.FVG and not z.inverted_from_fvg:
                        # Body-close violation flips bearish FVG into bullish IFVG!
                        ifvg = CallistoZone(
                            zone_id=self._alloc_id(),
                            timeframe=self.timeframe,
                            kind=ZoneKind.IFVG,
                            direction=Direction.BUY,
                            low=z.low,
                            high=z.high,
                            created_bar=bar.bar_index,
                            has_fvg_confluence=True,
                            inverted_from_fvg=True,
                        )
                        newly_created.append(ifvg)
                        kept.append(ifvg)
                    z.invalidated = True
                    continue
                if bar.high >= z.low and bar.bar_index > z.created_bar:
                    z.mitigated = True

            kept.append(z)
        self._zones = kept

        # 2. Detect new 3-bar FVG & displacement engulfing OB
        self._hist.append(bar)
        created_fvg_dir: Optional[Direction] = None

        if len(self._hist) >= 3:
            c2 = self._hist[-3]
            c1 = self._hist[-2]
            c0 = self._hist[-1]
            # Bullish FVG: c0.low > c2.high
            if (c0.low - c2.high) >= self.cfg.min_fvg_pts:
                fvg = CallistoZone(
                    zone_id=self._alloc_id(),
                    timeframe=self.timeframe,
                    kind=ZoneKind.FVG,
                    direction=Direction.BUY,
                    low=c2.high,
                    high=c0.low,
                    created_bar=c0.bar_index,
                )
                self._zones.append(fvg)
                newly_created.append(fvg)
                created_fvg_dir = Direction.BUY
            # Bearish FVG: c2.low > c0.high
            elif (c2.low - c0.high) >= self.cfg.min_fvg_pts:
                fvg = CallistoZone(
                    zone_id=self._alloc_id(),
                    timeframe=self.timeframe,
                    kind=ZoneKind.FVG,
                    direction=Direction.SELL,
                    low=c0.high,
                    high=c2.low,
                    created_bar=c0.bar_index,
                )
                self._zones.append(fvg)
                newly_created.append(fvg)
                created_fvg_dir = Direction.SELL

            # Check displacement engulfing OB (c2 opposing candle, c1 strong body close engulfing c2)
            c1_rng = c1.high - c1.low
            c1_body = abs(c1.close - c1.open)
            c1_ratio = (c1_body / c1_rng) if c1_rng > 0.0 else 0.0
            if c1_ratio >= self.cfg.min_body_ratio:
                if c2.close < c2.open and c1.close > c1.open and c1.close > c2.high:
                    ob = CallistoZone(
                        zone_id=self._alloc_id(),
                        timeframe=self.timeframe,
                        kind=ZoneKind.OB,
                        direction=Direction.BUY,
                        low=c2.low,
                        high=c2.high,
                        created_bar=c0.bar_index,
                        has_fvg_confluence=(created_fvg_dir == Direction.BUY),
                    )
                    self._zones.append(ob)
                    newly_created.append(ob)
                elif c2.close > c2.open and c1.close < c1.open and c1.close < c2.low:
                    ob = CallistoZone(
                        zone_id=self._alloc_id(),
                        timeframe=self.timeframe,
                        kind=ZoneKind.OB,
                        direction=Direction.SELL,
                        low=c2.low,
                        high=c2.high,
                        created_bar=c0.bar_index,
                        has_fvg_confluence=(created_fvg_dir == Direction.SELL),
                    )
                    self._zones.append(ob)
                    newly_created.append(ob)

        # Bound memory deterministically (keep newest zones)
        if len(self._zones) > self.cfg.max_active_zones:
            self._zones = self._zones[-self.cfg.max_active_zones :]

        return newly_created


@dataclass(frozen=True)
class CiSDTrigger:
    direction: Direction
    level: float          # Open price of the first candle in the opposing delivery run
    trigger_bar: int
    run_start_bar: int
    run_end_bar: int
    run_extreme: float    # Lowest low (for BUY) or highest high (for SELL) of the run
    close_price: float


class CausalCiSDDetector:
    """Change in State of Delivery (CiSD) causal detector.

    - Bullish CiSD: after a sell-side sweep/zone tap, finds the latest consecutive
      down-close (`close < open`) candle run and waits for a subsequent candle to
      **body close** strictly ABOVE the `open` of the first candle in that run.
    - Bearish CiSD: after a buy-side sweep/zone tap, finds the latest consecutive
      up-close (`close > open`) candle run and waits for a subsequent candle to
      **body close** strictly BELOW the `open` of the first candle in that run.
    """

    def __init__(self, max_lookback: int = 20) -> None:
        self.max_lookback = max(4, int(max_lookback))
        self._bars: deque[Candle] = deque(maxlen=self.max_lookback)
        self._fired_bull_run_starts: set[int] = set()
        self._fired_bear_run_starts: set[int] = set()

    def push_closed(self, bar: Candle) -> None:
        self._bars.append(bar)

    def _find_opposing_run(self, direction: Direction) -> Optional[tuple[int, int, float, float]]:
        """Find (run_start_bar, run_end_bar, cisd_open_level, run_extreme) strictly before latest bar."""
        bars = list(self._bars)
        n = len(bars)
        if n < 2:
            return None

        # Start scanning backward from the bar BEFORE the trigger candle `bars[-1]`
        idx = n - 2
        if direction == Direction.BUY:
            # Find most recent bearish (down-close) candle
            while idx >= 0 and bars[idx].close >= bars[idx].open:
                idx -= 1
            if idx < 0:
                return None
            run_end = idx
            run_ext = bars[idx].low
            while idx - 1 >= 0 and bars[idx - 1].close < bars[idx - 1].open:
                idx -= 1
                run_ext = min(run_ext, bars[idx].low)
            run_start = idx
            cisd_level = bars[run_start].open
            return bars[run_start].bar_index, bars[run_end].bar_index, cisd_level, run_ext
        else:
            # Find most recent bullish (up-close) candle
            while idx >= 0 and bars[idx].close <= bars[idx].open:
                idx -= 1
            if idx < 0:
                return None
            run_end = idx
            run_ext = bars[idx].high
            while idx - 1 >= 0 and bars[idx - 1].close > bars[idx - 1].open:
                idx -= 1
                run_ext = max(run_ext, bars[idx].high)
            run_start = idx
            cisd_level = bars[run_start].open
            return bars[run_start].bar_index, bars[run_end].bar_index, cisd_level, run_ext

    def check_trigger(self, direction: Direction, *, sweep_context_valid: bool = True) -> Optional[CiSDTrigger]:
        """Evaluate whether the latest closed candle confirms a CiSD in `direction`.

        Enforces CallistoFX rule: "No Sweep, No Trade" (`sweep_context_valid=True`).
        """
        if not sweep_context_valid or len(self._bars) < 2:
            return None

        latest = self._bars[-1]
        run_info = self._find_opposing_run(direction)
        if run_info is None:
            return None
        run_start_bar, run_end_bar, cisd_level, run_ext = run_info

        if direction == Direction.BUY:
            if run_start_bar in self._fired_bull_run_starts:
                return None
            # Body close strictly above the opening price of the first down-close candle
            if latest.close > cisd_level and latest.close > latest.open:
                self._fired_bull_run_starts.add(run_start_bar)
                if len(self._fired_bull_run_starts) > 128:
                    self._fired_bull_run_starts.remove(min(self._fired_bull_run_starts))
                return CiSDTrigger(
                    direction=Direction.BUY,
                    level=cisd_level,
                    trigger_bar=latest.bar_index,
                    run_start_bar=run_start_bar,
                    run_end_bar=run_end_bar,
                    run_extreme=run_ext,
                    close_price=latest.close,
                )
        else:
            if run_start_bar in self._fired_bear_run_starts:
                return None
            # Body close strictly below the opening price of the first up-close candle
            if latest.close < cisd_level and latest.close < latest.open:
                self._fired_bear_run_starts.add(run_start_bar)
                if len(self._fired_bear_run_starts) > 128:
                    self._fired_bear_run_starts.remove(min(self._fired_bear_run_starts))
                return CiSDTrigger(
                    direction=Direction.SELL,
                    level=cisd_level,
                    trigger_bar=latest.bar_index,
                    run_start_bar=run_start_bar,
                    run_end_bar=run_end_bar,
                    run_extreme=run_ext,
                    close_price=latest.close,
                )
        return None


@dataclass(frozen=True)
class ZoneEvaluation:
    direction: Direction
    in_discount_or_premium: bool
    has_ob: bool
    has_fvg: bool
    has_ifvg: bool
    has_rbr_dbd_fadli: bool
    fadli_strength_score: float
    fadli_timeframes: tuple[str, ...]
    matched_zone_low: float
    matched_zone_high: float

    @property
    def has_smc_poi(self) -> bool:
        return self.has_ob or self.has_fvg or self.has_ifvg

    @property
    def is_valid_callisto_zone(self) -> bool:
        return self.in_discount_or_premium and self.has_smc_poi


class CallistoZoneEvaluator:
    """Evaluates Buy Zone (Discount + OB/FVG/IFVG + RBR Fadli) & Sell Zone (Premium + DBD Fadli)."""

    def __init__(self, cfg: CallistoConfig = CallistoConfig()) -> None:
        self.cfg = cfg

    def evaluate(
        self,
        direction: Direction,
        probe_low: float,
        probe_high: float,
        *,
        htf_eq: float,
        asia_eq: float,
        smc_zones: Sequence[CallistoZone],
        fadli_zones: Sequence[MergedControlZone] = (),
        require_virgin: bool = False,
    ) -> ZoneEvaluation:
        tol = self.cfg.zone_overlap_tol_pts
        lo_band = min(probe_low, probe_high) - tol
        hi_band = max(probe_low, probe_high) + tol
        probe_ref = probe_low if direction == Direction.BUY else probe_high

        eq_ref = htf_eq if htf_eq > 0.0 else asia_eq
        if eq_ref <= 0.0:
            in_disc_prem = True
        elif direction == Direction.BUY:
            in_disc_prem = probe_ref <= eq_ref + tol
        else:
            in_disc_prem = probe_ref >= eq_ref - tol

        has_ob = False
        has_fvg = False
        has_ifvg = False
        matched_low: Optional[float] = None
        matched_high: Optional[float] = None

        for z in smc_zones:
            if z.invalidated or z.direction != direction:
                continue
            if require_virgin and z.mitigated:
                continue
            if max(z.low, lo_band) <= min(z.high, hi_band):
                if z.kind == ZoneKind.OB:
                    has_ob = True
                elif z.kind == ZoneKind.FVG:
                    has_fvg = True
                elif z.kind == ZoneKind.IFVG:
                    has_ifvg = True
                if matched_low is None or z.low < matched_low:
                    matched_low = z.low
                if matched_high is None or z.high > matched_high:
                    matched_high = z.high

        # Fadli RBR/DBD MTF confluence check
        target_ctype = ControlType.RBR if direction == Direction.BUY else ControlType.DBD
        has_fadli = False
        best_score = 0.0
        best_tfs: tuple[str, ...] = ()
        for fz in fadli_zones:
            if fz.control_type != target_ctype:
                continue
            if max(fz.low, lo_band) <= min(fz.high, hi_band):
                has_fadli = True
                if fz.strength_score > best_score:
                    best_score = fz.strength_score
                    best_tfs = fz.timeframes
                if matched_low is None or fz.low < matched_low:
                    matched_low = fz.low
                if matched_high is None or fz.high > matched_high:
                    matched_high = fz.high

        return ZoneEvaluation(
            direction=direction,
            in_discount_or_premium=in_disc_prem,
            has_ob=has_ob,
            has_fvg=has_fvg,
            has_ifvg=has_ifvg,
            has_rbr_dbd_fadli=has_fadli,
            fadli_strength_score=best_score,
            fadli_timeframes=best_tfs,
            matched_zone_low=matched_low if matched_low is not None else probe_low,
            matched_zone_high=matched_high if matched_high is not None else probe_high,
        )


@dataclass(frozen=True)
class CallistoChecklist:
    htf_aligned: bool
    asian_sweep_reclaim: bool
    zone_hit: bool
    cisd_confirmed: bool
    choch_confirmed: bool
    fvg_or_ifvg: bool
    rbr_dbd_fadli: bool

    @property
    def score(self) -> int:
        return sum(
            (
                int(self.htf_aligned),
                int(self.asian_sweep_reclaim),
                int(self.zone_hit),
                int(self.cisd_confirmed),
                int(self.choch_confirmed),
                int(self.fvg_or_ifvg),
                int(self.rbr_dbd_fadli),
            )
        )

    @property
    def grade(self) -> str:
        core_aplus = (
            self.htf_aligned
            and self.asian_sweep_reclaim
            and self.zone_hit
            and (self.cisd_confirmed or self.choch_confirmed)
            and self.fvg_or_ifvg
        )
        if core_aplus and self.rbr_dbd_fadli:
            return "A++"
        if core_aplus:
            return "A+"
        if self.asian_sweep_reclaim and self.htf_aligned and (self.cisd_confirmed or self.choch_confirmed):
            return "A"
        if self.asian_sweep_reclaim:
            return "B"
        return "NO_SETUP"


@dataclass(frozen=True)
class CallistoSignal:
    direction: Direction
    ablation_mode: AblationMode
    trigger_bar: int
    trigger_minute: int
    retest_entry: float
    hard_sl: float
    tp1_price: float
    tp2_price: float
    risk_pts: float
    grade: str
    score: int
    checklist: CallistoChecklist
    cisd_level: Optional[float] = None
    fadli_timeframes: tuple[str, ...] = ()
    metadata: dict[str, object] = field(default_factory=dict)


class CallistoAPlusSetupEvaluator:
    """Evaluates CallistoFX TRC A+ checklist and builds broker-validated retest plans."""

    def __init__(self, cfg: CallistoConfig = CallistoConfig()) -> None:
        self.cfg = cfg

    def evaluate(
        self,
        *,
        mode: AblationMode,
        direction: Direction,
        trigger_bar: Candle,
        htf: HTFBiasSnapshot,
        asia: AsianSweepSnapshot,
        zone_eval: ZoneEvaluation,
        cisd: Optional[CiSDTrigger],
        ltf_structure: StructureSnapshot,
        ltf_atr: float,
        retest_anchor: Optional[float] = None,
    ) -> Optional[CallistoSignal]:
        # 1. Checklist evaluation
        expected_bias = CallistoBias.BULLISH if direction == Direction.BUY else CallistoBias.BEARISH
        htf_aligned = htf.bias == expected_bias
        asian_sweep_reclaim = asia.reclaimed_low if direction == Direction.BUY else asia.reclaimed_high
        zone_hit = zone_eval.is_valid_callisto_zone
        cisd_confirmed = cisd is not None and cisd.direction == direction
        choch_ev = StructureEventType.CHOCH_BULL if direction == Direction.BUY else StructureEventType.CHOCH_BEAR
        bos_ev = StructureEventType.BOS_BULL if direction == Direction.BUY else StructureEventType.BOS_BEAR
        choch_confirmed = (
            ltf_structure.last_event in (choch_ev, bos_ev)
            and ltf_structure.last_event_bar >= trigger_bar.bar_index - self.cfg.max_choch_bars
        )
        fvg_or_ifvg = zone_eval.has_fvg or zone_eval.has_ifvg
        rbr_dbd_fadli = zone_eval.has_rbr_dbd_fadli

        checklist = CallistoChecklist(
            htf_aligned=htf_aligned,
            asian_sweep_reclaim=asian_sweep_reclaim,
            zone_hit=zone_hit,
            cisd_confirmed=cisd_confirmed,
            choch_confirmed=choch_confirmed,
            fvg_or_ifvg=fvg_or_ifvg,
            rbr_dbd_fadli=rbr_dbd_fadli,
        )

        # 2. Mode gate (C0..C5 ablation)
        if not asian_sweep_reclaim:
            return None

        if mode == AblationMode.C0_RAW_SWEEP:
            pass
        elif mode == AblationMode.C1_SWEEP_HTF:
            if not htf_aligned:
                return None
        elif mode == AblationMode.C2_SWEEP_HTF_ZONE:
            if not (htf_aligned and zone_hit):
                return None
        elif mode == AblationMode.C3_SWEEP_HTF_CISD:
            if not (htf_aligned and cisd_confirmed):
                return None
        elif mode == AblationMode.C3B_SWEEP_HTF_CHOCH:
            if not (htf_aligned and choch_confirmed):
                return None
        elif mode == AblationMode.C4_APLUS_FULL:
            if not (htf_aligned and zone_hit and (cisd_confirmed or choch_confirmed) and fvg_or_ifvg):
                return None
        elif mode == AblationMode.C5_APLUS_PLUS_RBR_DBD:
            if not (
                htf_aligned
                and zone_hit
                and (cisd_confirmed or choch_confirmed)
                and fvg_or_ifvg
                and rbr_dbd_fadli
            ):
                return None

        # 3. Retest entry & SL/TP construction with RETROSPEKTIF.md invariants
        buf = max(self.cfg.min_sl_buffer_pts, self.cfg.sl_atr_buffer * max(0.0, ltf_atr))

        if direction == Direction.BUY:
            sweep_ext = asia.sweep_low_extreme if asia.sweep_low_extreme > 0.0 else trigger_bar.low
            if cisd is not None:
                sweep_ext = min(sweep_ext, cisd.run_extreme)
            hard_sl = sweep_ext - buf

            if retest_anchor is not None and retest_anchor > hard_sl + self.cfg.min_sl_buffer_pts:
                entry = min(retest_anchor, trigger_bar.close)
            elif cisd is not None and cisd.level > hard_sl + self.cfg.min_sl_buffer_pts:
                entry = min(cisd.level, trigger_bar.close)
            else:
                entry = trigger_bar.close

            risk = entry - hard_sl
            if risk < self.cfg.min_sl_buffer_pts:
                return None
            tp1 = entry + self.cfg.tp1_rr * risk
            min_tp2 = entry + self.cfg.tp2_min_rr * risk
            tp2 = max(asia.asia_high, min_tp2) if asia.asia_high > entry else min_tp2
        else:
            sweep_ext = asia.sweep_high_extreme if asia.sweep_high_extreme > 0.0 else trigger_bar.high
            if cisd is not None:
                sweep_ext = max(sweep_ext, cisd.run_extreme)
            hard_sl = sweep_ext + buf

            if retest_anchor is not None and retest_anchor < hard_sl - self.cfg.min_sl_buffer_pts:
                entry = max(retest_anchor, trigger_bar.close)
            elif cisd is not None and cisd.level < hard_sl - self.cfg.min_sl_buffer_pts:
                entry = max(cisd.level, trigger_bar.close)
            else:
                entry = trigger_bar.close

            risk = hard_sl - entry
            if risk < self.cfg.min_sl_buffer_pts:
                return None
            tp1 = entry - self.cfg.tp1_rr * risk
            min_tp2 = entry - self.cfg.tp2_min_rr * risk
            tp2 = min(asia.asia_low, min_tp2) if 0.0 < asia.asia_low < entry else min_tp2

        try:
            validate_broker_order_invariant(
                direction,
                entry,
                hard_sl,
                tp1,
                min_buffer=self.cfg.min_sl_buffer_pts,
            )
            validate_broker_order_invariant(
                direction,
                entry,
                hard_sl,
                tp2,
                min_buffer=self.cfg.min_sl_buffer_pts,
            )
        except MathAnomalyError:
            return None

        return CallistoSignal(
            direction=direction,
            ablation_mode=mode,
            trigger_bar=trigger_bar.bar_index,
            trigger_minute=trigger_bar.minute_epoch,
            retest_entry=entry,
            hard_sl=hard_sl,
            tp1_price=tp1,
            tp2_price=tp2,
            risk_pts=risk,
            grade=checklist.grade,
            score=checklist.score,
            checklist=checklist,
            cisd_level=cisd.level if cisd is not None else None,
            fadli_timeframes=zone_eval.fadli_timeframes,
            metadata={
                "session": asia.session.value,
                "htf_per_tf": {k: v.value for k, v in htf.per_tf.items()},
                "fadli_score": zone_eval.fadli_strength_score,
                "asia_low": asia.asia_low,
                "asia_high": asia.asia_high,
            },
        )
