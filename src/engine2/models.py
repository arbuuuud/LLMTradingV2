"""Core data structures, configuration, and broker invariants for Engine 2 (PAC)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator


class MathAnomalyError(ValueError):
    """Raised on inverted SL/TP, zero/negative risk denominator, or non-causal math."""


class CommentLengthError(ValueError):
    """Raised when an MT5 order comment exceeds 31 characters."""


class Direction(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class ControlType(str, Enum):
    RBR = "RBR"  # Demand -> Floor
    DBD = "DBD"  # Supply -> Roof


class ControlBoundaryRule(str, Enum):
    BASE_ONLY = "BASE_ONLY"
    BASE_PLUS_LEGOUT_DISTAL = "BASE_PLUS_LEGOUT_DISTAL"


class ControlStatus(str, Enum):
    CANDIDATE = "CANDIDATE"
    PROVEN = "PROVEN"
    EXPIRED = "EXPIRED"


class JalurARule(str, Enum):
    A_STRICT = "A_STRICT"
    A_INTERLEAVED = "A_INTERLEAVED"


class ResetRule(str, Enum):
    R1 = "R1"
    R2 = "R2"
    R3 = "R3"
    R4 = "R4"


class WickRule(str, Enum):
    W_LOOSE = "W_LOOSE"
    W_STRICT = "W_STRICT"


class NearMissRule(str, Enum):
    M1_STRICT_OVERLAP = "M1_STRICT_OVERLAP"
    M2_HALF_BASE = "M2_HALF_BASE"
    M3_ATR = "M3_ATR"


class LayerShiftRule(str, Enum):
    K4_D1_ADAPTIVE = "K4_D1_ADAPTIVE"
    K4_D2_ANCHOR = "K4_D2_ANCHOR"
    K4_D3_DISTANCE_GATED = "K4_D3_DISTANCE_GATED"


class ClusterRule(str, Enum):
    C1_NEAREST = "C1_NEAREST"
    C2_DEEPEST = "C2_DEEPEST"
    C3_MERGE = "C3_MERGE"


class FiboFilterRule(str, Enum):
    F0_OFF = "F0_OFF"
    F_382_618 = "F_382_618"
    F_618_ONLY = "F_618_ONLY"
    F_382_ONLY = "F_382_ONLY"
    F_618_PREF = "F_618_PREF"


class CloselyFiboRule(str, Enum):
    K4_F0_OFF = "K4_F0_OFF"
    K4_F20_236 = "K4_F20_236"
    K4_F38_382 = "K4_F38_382"


class EntryMode(str, Enum):
    E1_GRID = "E1_GRID"
    E2_SINGLE = "E2_SINGLE"
    E3_REACTION = "E3_REACTION"


class EntryTiming(str, Enum):
    E_A_WAIT_EXIT = "E_A_WAIT_EXIT"
    E_B_IMMEDIATE_UNMITIGATED = "E_B_IMMEDIATE_UNMITIGATED"


class R10Rule(str, Enum):
    R10_A_LOCK_CYCLE = "R10_A_LOCK_CYCLE"
    R10_B_CANCEL_ON_NEW_PROVEN = "R10_B_CANCEL_ON_NEW_PROVEN"


class VirginRule(str, Enum):
    V1_STRICT_VIRGIN = "V1_STRICT_VIRGIN"
    V2_RESET_HALF_RISK = "V2_RESET_HALF_RISK"
    V3_50PCT_GATE = "V3_50PCT_GATE"


class CLRule(str, Enum):
    CL_PCT_5 = "CL_PCT_5"
    CL_PCT_7_5 = "CL_PCT_7_5"
    CL_PCT_10 = "CL_PCT_10"
    CL_PCT_15 = "CL_PCT_15"
    CL_BASE_20 = "CL_BASE_20"


class HardSLRule(str, Enum):
    HSL_38_2 = "HSL_38_2"   # -38.2% / 138.2%
    HSL_50_0 = "HSL_50_0"   # -50.0% / 150.0%
    HSL_75_0 = "HSL_75_0"   # -75.0% / 175.0% (3x lebar area entry)


class OppFilterRule(str, Enum):
    O1_PROVEN = "O1_PROVEN"
    O1_VIRGIN_ALL = "O1_VIRGIN_ALL"
    O2_RECENT_SWING = "O2_RECENT_SWING"
    O_NONE = "O_NONE"


class OppActionRule(str, Enum):
    P0_IGNORE = "P0_IGNORE"
    P1_CLOSE_ALL = "P1_CLOSE_ALL"
    P2_PARTIAL_BEP = "P2_PARTIAL_BEP"
    P3_PARTIAL_NO_BEP = "P3_PARTIAL_NO_BEP"
    P4_REACTION = "P4_REACTION"


class RunnerTrailRule(str, Enum):
    T_NONE = "T_NONE"
    T_PIVOT = "T_PIVOT"
    T_CONTROL = "T_CONTROL"
    T_ATR_1_5 = "T_ATR_1_5"
    T_ATR_2_5 = "T_ATR_2_5"


class ReversalGuardRule(str, Enum):
    N_NONE = "N_NONE"
    N1_PAC_CONTROL = "N1_PAC_CONTROL"
    N2_CANDLE_PATTERN = "N2_CANDLE_PATTERN"


class TPMode(str, Enum):
    TP_50 = "TP_50"
    TP_75 = "TP_75"
    TP_50_RUNNER = "TP_50_RUNNER"


def validate_broker_order_invariant(
    direction: Direction,
    entry: float,
    sl: float,
    tp: Optional[float] = None,
    min_buffer: float = 0.50,
) -> None:
    """Enforce RETROSPEKTIF.md absolute broker order invariants (no silent fallback)."""
    if min_buffer < 0.50:
        raise MathAnomalyError(f"min_buffer must be >= 0.50 pt, got {min_buffer}")
    eps = 1e-9
    if direction == Direction.BUY:
        if sl > entry - min_buffer + eps:
            raise MathAnomalyError(
                f"MATH_ANOMALY: Inverted/invalid BUY SL ({sl:.5f} > Entry {entry:.5f} - {min_buffer:.2f})"
            )
        if tp is not None and tp < entry + min_buffer - eps:
            raise MathAnomalyError(
                f"MATH_ANOMALY: Inverted/invalid BUY TP ({tp:.5f} < Entry {entry:.5f} + {min_buffer:.2f})"
            )
    else:
        if sl < entry + min_buffer - eps:
            raise MathAnomalyError(
                f"MATH_ANOMALY: Inverted/invalid SELL SL ({sl:.5f} < Entry {entry:.5f} + {min_buffer:.2f})"
            )
        if tp is not None and tp > entry - min_buffer + eps:
            raise MathAnomalyError(
                f"MATH_ANOMALY: Inverted/invalid SELL TP ({tp:.5f} > Entry {entry:.5f} - {min_buffer:.2f})"
            )


def compute_r_multiple(
    direction: Direction,
    entry: float,
    cl_price: float,
    exit_price: float,
    risk_slice: float = 1.0,
) -> float:
    """Compute signed R-multiple anchored strictly to CL risk distance (never max(..., 0.1))."""
    if direction == Direction.BUY:
        risk_dist = entry - cl_price
        pnl_dist = exit_price - entry
    else:
        risk_dist = cl_price - entry
        pnl_dist = entry - exit_price

    if risk_dist <= 0.0:
        raise MathAnomalyError(
            f"MATH_ANOMALY: Non-positive CL risk distance {risk_dist:.5f} for {direction.value} "
            f"(entry={entry:.5f}, cl={cl_price:.5f})"
        )
    return (pnl_dist / risk_dist) * risk_slice


def format_mt5_comment(
    timeframe: str,
    control_id: int,
    touch_count: int,
    layer_idx: int,
) -> str:
    """Format MT5 comment <= 31 characters (R16)."""
    tf_clean = str(timeframe).upper().strip()
    cid_str = str(control_id)
    comment = f"E2_{tf_clean}_{cid_str}_T{touch_count}_L{layer_idx}"
    if len(comment) > 31:
        # Compact CID to base-36 or trailing digits while preserving uniqueness suffix
        max_cid_len = 31 - len(f"E2_{tf_clean}__T{touch_count}_L{layer_idx}")
        if max_cid_len < 1:
            raise CommentLengthError(
                f"Cannot fit MT5 comment <= 31 chars for tf={tf_clean}, T={touch_count}, L={layer_idx}"
            )
        comment = f"E2_{tf_clean}_{cid_str[-max_cid_len:]}_T{touch_count}_L{layer_idx}"
    if len(comment) > 31:
        raise CommentLengthError(f"MT5 comment exceeds 31 chars: {comment!r} ({len(comment)})")
    return comment


class Engine2Config(BaseModel):
    """Unified deterministic configuration & Kage Bunshin parameter slots (Q1-Q6, R1-R31)."""

    timeframe: str = "M1"

    # Q1: DetectPIVOT
    jalur_a_rule: JalurARule = JalurARule.A_STRICT
    r3_require_dominant_body: bool = True
    min_departure_atr: float = 0.0

    # Q2: DetectControl
    dominant_body_ratio: float = Field(default=0.60, gt=0.0, lt=1.0)
    dominant_wick_ratio: float = Field(default=0.60, gt=0.0, lt=1.0)
    min_leg_out_atr: float = Field(default=0.50, ge=0.0)
    min_base_candles: int = Field(default=1, ge=1, le=6)
    max_base_candles: int = Field(default=3, ge=1, le=6)
    control_boundary_rule: ControlBoundaryRule = ControlBoundaryRule.BASE_ONLY
    require_leg_out_break_leg_in: bool = False

    # Multi-Candle S&D + Hybrid Base (MT5-Calibrated, disabled by default for Wave 1/2/3 backward parity)
    multi_candle_control: bool = False
    max_leg_in_candles: int = Field(default=1, ge=1, le=5)
    max_leg_out_candles: int = Field(default=1, ge=1, le=5)
    multi_leg_min_body_ratio: float = Field(default=0.45, gt=0.0, lt=1.0)
    min_leg_in_atr: float = Field(default=0.80, ge=0.0)
    min_departure_base_mult: float = Field(default=1.20, ge=0.0)
    allow_small_base: bool = False
    small_base_max_atr: float = Field(default=0.60, ge=0.0)
    small_base_max_leg_ratio: float = Field(default=0.55, ge=0.0)

    # Q3: Touch & Expiry
    reset_rule: ResetRule = ResetRule.R1
    max_touch: int = Field(default=3, ge=1, le=10)
    wick_rule: WickRule = WickRule.W_LOOSE

    # Q4: Lookback, Proving, Layering & Closely
    near_miss_rule: NearMissRule = NearMissRule.M1_STRICT_OVERLAP
    near_miss_atr_k: float = Field(default=0.50, gt=0.0)
    dynamic_point_update: bool = False  # K4-A1 (False) vs K4-A2 (True)
    cluster_rule: ClusterRule = ClusterRule.C1_NEAREST
    fibo_filter_rule: FiboFilterRule = FiboFilterRule.F0_OFF
    layer_shift_rule: LayerShiftRule = LayerShiftRule.K4_D1_ADAPTIVE
    require_2_plus_2: bool = False  # Q1 (1+1) vs Q2 (2+2)
    enable_closely: bool = True
    closely_fibo_rule: CloselyFiboRule = CloselyFiboRule.K4_F38_382

    # Q5: TradingArea, Entry, Virgin & Cut Loss
    entry_mode: EntryMode = EntryMode.E1_GRID
    entry_timing: EntryTiming = EntryTiming.E_A_WAIT_EXIT
    grid_layers: int = Field(default=4, ge=1, le=5)
    single_limit_pct: float = Field(default=0.125, ge=0.0, le=0.25)
    r10_rule: R10Rule = R10Rule.R10_A_LOCK_CYCLE
    virgin_rule: VirginRule = VirginRule.V1_STRICT_VIRGIN
    cl_rule: CLRule = CLRule.CL_PCT_7_5
    hard_sl_rule: HardSLRule = HardSLRule.HSL_50_0

    # Q6: TP, Opposing Control & Naruto
    opp_filter_rule: OppFilterRule = OppFilterRule.O1_PROVEN
    opp_action_rule: OppActionRule = OppActionRule.P2_PARTIAL_BEP
    tp_mode: TPMode = TPMode.TP_50
    runner_trail_rule: RunnerTrailRule = RunnerTrailRule.T_PIVOT
    reversal_guard_rule: ReversalGuardRule = ReversalGuardRule.N1_PAC_CONTROL
    touch3_conservative_tp: bool = False  # K6-TOUCH-TP
    bep_offset_pts: float = Field(default=0.15, ge=0.0)

    # Risk, Broker & Costs (R6, R13, R18, R22, R30)
    min_buffer_pts: float = Field(default=0.50, ge=0.50)
    atr_period: int = Field(default=14, ge=14)
    spread_sanitize_window: int = Field(default=100, ge=10)
    commission_per_1r: float = Field(default=0.0, ge=0.0)
    slippage_market_pts: float = Field(default=0.05, ge=0.0)
    pin_bar_wick_ratio: float = Field(default=0.60, ge=0.50, le=0.95)
    allow_same_bar_exit_after_open_fill: bool = False

    @model_validator(mode="after")
    def _validate_base_bounds(self) -> "Engine2Config":
        if self.min_base_candles > self.max_base_candles:
            raise ValueError("min_base_candles cannot exceed max_base_candles")
        return self

    @classmethod
    def wave1_locked(cls, timeframe: str = "M5", **overrides: Any) -> "Engine2Config":
        """Stage 3 Wave 1 locked pure zone-physics champion (Q1-Q4 + Placebo P95 validated)."""
        params: dict[str, Any] = {
            "timeframe": timeframe,
            "jalur_a_rule": JalurARule.A_STRICT,
            "r3_require_dominant_body": True,
            "min_departure_atr": 0.0,
            "dominant_body_ratio": 0.60,
            "dominant_wick_ratio": 0.60,
            "min_leg_out_atr": 1.50,
            "min_base_candles": 1,
            "max_base_candles": 3,
            "control_boundary_rule": ControlBoundaryRule.BASE_ONLY,
            "require_leg_out_break_leg_in": False,
            "reset_rule": ResetRule.R3,
            "max_touch": 3,
            "wick_rule": WickRule.W_LOOSE,
            "near_miss_rule": NearMissRule.M1_STRICT_OVERLAP,
            "fibo_filter_rule": FiboFilterRule.F0_OFF,
            "cluster_rule": ClusterRule.C1_NEAREST,
            "layer_shift_rule": LayerShiftRule.K4_D1_ADAPTIVE,
            "dynamic_point_update": False,
            "require_2_plus_2": False,
            "enable_closely": True,
            "closely_fibo_rule": CloselyFiboRule.K4_F0_OFF,
        }
        params.update(overrides)
        return cls(**params)

    @classmethod
    def mtf_calibrated(cls, timeframe: str = "M1", **overrides: Any) -> "Engine2Config":
        """MT5-calibrated Multi-Candle S&D + Hybrid Base + Wick-to-Wick preset."""
        params: dict[str, Any] = {
            "timeframe": timeframe,
            "multi_candle_control": True,
            "max_leg_in_candles": 3,
            "min_base_candles": 1,
            "max_base_candles": 5,
            "max_leg_out_candles": 3,
            "dominant_body_ratio": 0.60,
            "multi_leg_min_body_ratio": 0.45,
            "dominant_wick_ratio": 0.60,
            "allow_small_base": True,
            "small_base_max_atr": 0.60,
            "small_base_max_leg_ratio": 0.55,
            "min_leg_in_atr": 0.80,
            "min_leg_out_atr": 1.50,
            "min_departure_base_mult": 1.20,
            "control_boundary_rule": ControlBoundaryRule.BASE_ONLY,
            "require_leg_out_break_leg_in": False,
            "reset_rule": ResetRule.R3,
            "max_touch": 3,
            "wick_rule": WickRule.W_LOOSE,
            "near_miss_rule": NearMissRule.M1_STRICT_OVERLAP,
            "enable_closely": True,
            "closely_fibo_rule": CloselyFiboRule.K4_F0_OFF,
        }
        params.update(overrides)
        return cls(**params)


@dataclass(slots=True)
class Candle:
    bar_index: int
    timestamp_ns: int  # UTC epoch nanoseconds (or ms/s normalized consistently)
    open: float
    high: float
    low: float
    close: float
    spread: float
    atr14: float = 0.0
    minute_epoch: int = 0  # integer UTC minutes for R26.1 age_minutes


@dataclass(slots=True)
class Pivot:
    pivot_id: int
    direction: Literal["HIGH", "LOW"]
    c_ext_bar: int
    c0_bar: int
    price: float  # High for HIGH, Low for LOW
    c_ext_open: float
    c_ext_close: float
    c_ext_high: float
    c_ext_low: float
    jalur: Literal["A", "B"]
    pattern: str
    atr_at_c0: float
    still_intact: bool = True


@dataclass(slots=True)
class ControlZone:
    control_id: int
    control_type: ControlType
    birth_bar: int
    birth_minute: int
    leg_in_bar: int
    base_start_bar: int
    base_end_bar: int
    leg_out_bar: int
    proximal: float
    distal: float
    base_width: float
    atr_birth: float
    status: ControlStatus = ControlStatus.CANDIDATE
    proving_pivot_id: Optional[int] = None
    proving_bar: Optional[int] = None
    pending_proving_pivot_id: Optional[int] = None
    pending_proving_ext_price: Optional[float] = None

    # Visit State Machine (Bid-based)
    in_zone: bool = False
    visit_start_bar: Optional[int] = None
    last_touch_bar: Optional[int] = None
    physical_touch: int = 0
    near_miss_proving: int = 0
    deepest_touch: Optional[float] = None  # Bid price (lowest for Floor, highest for Roof)
    virgin_execution_depth: Optional[float] = None  # Ask for Floor, Bid for Roof
    r4_pending_reset_pivot_c0: Optional[int] = None
    r4_ready_bar: Optional[int] = None

    # Lifecycle & metadata (K4-B, Closely, Wick)
    leg_in_cnt: int = 1
    base_cnt: int = 1
    leg_out_cnt: int = 1
    wick_swept_point: bool = False
    max_excursion_atr: float = 0.0
    near_miss_count: int = 0
    intervening_controls: int = 0
    has_extreme_swing_close: bool = False
    extreme_swing_price: Optional[float] = None
    extreme_swing_pivot_id: Optional[int] = None
    point: float = 0.0  # Default distal; shifted to extreme_swing_price if Closely active
    fibo_depth: Optional[float] = None  # discount_depth (Floor) / premium_depth (Roof)
    closely_fibo_depth: Optional[float] = None
    expired_bar: Optional[int] = None
    expired_reason: Optional[str] = None

    # Dynamic history of bars where in_zone was True (for R22.4 check on c_ext_bar)
    in_zone_bars: set[int] = field(default_factory=set)

    @property
    def direction(self) -> Direction:
        return Direction.BUY if self.control_type == ControlType.RBR else Direction.SELL

    def age_minutes(self, current_minute: int) -> int:
        return max(0, current_minute - self.birth_minute)


@dataclass(slots=True)
class TradingArea:
    bar_index: int
    floor_0: ControlZone
    roof_0: ControlZone
    floor_1: Optional[ControlZone]
    roof_1: Optional[ControlZone]
    floor_point: float  # 0%
    roof_point: float   # 100%
    area_width: float
    buy_zone_top: float     # 25%
    sell_zone_bottom: float  # 75%
    tp50: float             # 50%
    tp75_buy: float         # 75%
    tp75_sell: float        # 25%
    cl_buy: float
    cl_sell: float
    is_valid: bool = True
    invalid_reason: Optional[str] = None


@dataclass(slots=True)
class CycleSnapshot:
    cycle_id: int
    direction: Direction
    anchor_control_id: int
    touch_number: int
    floor_point: float
    roof_point: float
    area_width: float
    cl_price: float
    hard_sl_anchor: float
    tp50: float
    tp75: float
    created_bar: int
    total_layers: int
    risk_slice_per_layer: float
    opposing_action_done: bool = False
    runner_mode: bool = False
    trailing_sl: Optional[float] = None


@dataclass(slots=True)
class OrderIntent:
    order_id: int
    cycle_id: int
    control_id: int
    direction: Direction
    order_kind: Literal["LIMIT", "MARKET_OPEN"]
    layer_idx: int  # 1-based (L1 shallowest near 25%/75%, LN deepest near 0%/100%)
    entry_price: float  # Reference target price (exact limit or expected E3 reference)
    cl_price: float
    hard_sl: float
    tp_price: Optional[float]
    risk_slice: float
    comment: str
    created_bar: int


@dataclass(slots=True)
class PositionState:
    position_id: int
    cycle_id: int
    control_id: int
    direction: Direction
    layer_idx: int
    entry_bar: int
    entry_price: float  # Actual execution price (Ask for BUY, Bid for SELL)
    cl_price: float
    initial_hard_sl: float
    hard_sl: float      # Effective stop (starts at initial_hard_sl, can tighten on BEP/trailing)
    tp_price: Optional[float]
    initial_risk_slice: float
    remaining_fraction: float  # 1.0 -> 0.5 -> 0.0
    comment: str
    partial_taken: bool = False
    bep_moved: bool = False


@dataclass(slots=True)
class TradeRecord:
    cycle_id: int
    control_id: int
    position_id: int
    direction: Direction
    layer_idx: int
    touch_number: int
    entry_bar: int
    exit_bar: int
    entry_price: float
    exit_price: float
    cl_price: float
    initial_hard_sl: float
    hard_sl: float
    fraction_closed: float
    risk_deployed_r: float
    pnl_r: float
    exit_reason: str
    comment: str
