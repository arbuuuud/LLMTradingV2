"""TradingArea builder, Snapshot Siklus, R6/R18/R30 invariants, and OrderIntent generator."""

from __future__ import annotations

from typing import Callable, Optional

from src.engine2.models import (
    CLRule,
    Candle,
    ControlZone,
    CycleSnapshot,
    Direction,
    Engine2Config,
    EntryMode,
    EntryTiming,
    HardSLRule,
    MathAnomalyError,
    OrderIntent,
    R10Rule,
    TPMode,
    TradingArea,
    VirginRule,
    format_mt5_comment,
    validate_broker_order_invariant,
)


def compute_cl_prices(
    floor_0: ControlZone,
    roof_0: ControlZone,
    floor_point: float,
    roof_point: float,
    area_width: float,
    cl_rule: CLRule,
) -> tuple[float, float]:
    """Compute (cl_buy, cl_sell) per K5-CL & R19.4."""
    if cl_rule == CLRule.CL_PCT_5:
        return floor_point - 0.05 * area_width, roof_point + 0.05 * area_width
    if cl_rule == CLRule.CL_PCT_7_5:
        return floor_point - 0.075 * area_width, roof_point + 0.075 * area_width
    if cl_rule == CLRule.CL_PCT_10:
        return floor_point - 0.10 * area_width, roof_point + 0.10 * area_width
    if cl_rule == CLRule.CL_PCT_15:
        return floor_point - 0.15 * area_width, roof_point + 0.15 * area_width
    # CL_BASE_20 (R19.4): min(point, distal) - 0.20 * BaseWidth / max(point, distal) + 0.20 * BaseWidth
    cl_buy = min(floor_0.point, floor_0.distal) - 0.20 * floor_0.base_width
    cl_sell = max(roof_0.point, roof_0.distal) + 0.20 * roof_0.base_width
    return cl_buy, cl_sell


def compute_hard_sl_prices(
    floor_point: float,
    roof_point: float,
    area_width: float,
    hsl_rule: HardSLRule,
) -> tuple[float, float]:
    """Compute emergency Hard SL (hsl_buy, hsl_sell) per K5-HSL."""
    if hsl_rule == HardSLRule.HSL_38_2:
        ext = 0.382 * area_width
    elif hsl_rule == HardSLRule.HSL_50_0:
        ext = 0.500 * area_width
    else:  # HSL_75_0 (3x entry area width)
        ext = 0.750 * area_width
    return floor_point - ext, roof_point + ext


def build_trading_area(
    bar_index: int,
    floor_0: Optional[ControlZone],
    roof_0: Optional[ControlZone],
    floor_1: Optional[ControlZone],
    roof_1: Optional[ControlZone],
    spread: float,
    cfg: Engine2Config,
) -> Optional[TradingArea]:
    """Construct TradingArea with R6 inversion & spread width guardrails."""
    if floor_0 is None or roof_0 is None:
        return None

    floor_point = floor_0.point
    roof_point = roof_0.point
    area_width = roof_point - floor_point

    if floor_point >= roof_point:
        return TradingArea(
            bar_index=bar_index,
            floor_0=floor_0,
            roof_0=roof_0,
            floor_1=floor_1,
            roof_1=roof_1,
            floor_point=floor_point,
            roof_point=roof_point,
            area_width=area_width,
            buy_zone_top=floor_point,
            sell_zone_bottom=roof_point,
            tp50=floor_point,
            tp75_buy=roof_point,
            tp75_sell=floor_point,
            cl_buy=floor_point,
            cl_sell=roof_point,
            is_valid=False,
            invalid_reason="INVERTED_POINTS",
        )

    if area_width <= 2.0 * spread:
        return TradingArea(
            bar_index=bar_index,
            floor_0=floor_0,
            roof_0=roof_0,
            floor_1=floor_1,
            roof_1=roof_1,
            floor_point=floor_point,
            roof_point=roof_point,
            area_width=area_width,
            buy_zone_top=floor_point + 0.25 * area_width,
            sell_zone_bottom=floor_point + 0.75 * area_width,
            tp50=floor_point + 0.50 * area_width,
            tp75_buy=floor_point + 0.75 * area_width,
            tp75_sell=floor_point + 0.25 * area_width,
            cl_buy=floor_point,
            cl_sell=roof_point,
            is_valid=False,
            invalid_reason="WIDTH_TOO_NARROW_FOR_SPREAD",
        )

    cl_buy, cl_sell = compute_cl_prices(
        floor_0, roof_0, floor_point, roof_point, area_width, cfg.cl_rule
    )
    return TradingArea(
        bar_index=bar_index,
        floor_0=floor_0,
        roof_0=roof_0,
        floor_1=floor_1,
        roof_1=roof_1,
        floor_point=floor_point,
        roof_point=roof_point,
        area_width=area_width,
        buy_zone_top=floor_point + 0.25 * area_width,
        sell_zone_bottom=floor_point + 0.75 * area_width,
        tp50=floor_point + 0.50 * area_width,
        tp75_buy=floor_point + 0.75 * area_width,
        tp75_sell=floor_point + 0.25 * area_width,
        cl_buy=cl_buy,
        cl_sell=cl_sell,
        is_valid=True,
    )


def _grid_percentages(direction: Direction, cfg: Engine2Config) -> list[float]:
    """Return zone percentages ordered shallowest (L1) -> deepest (LN)."""
    if cfg.entry_mode == EntryMode.E2_SINGLE:
        pct = cfg.single_limit_pct
        return [pct] if direction == Direction.BUY else [1.0 - pct]

    n = cfg.grid_layers
    if n == 1:
        return [0.125] if direction == Direction.BUY else [0.875]

    if direction == Direction.BUY:
        # L1=25% (shallowest), ..., LN=0% (deepest)
        return [0.25 * (n - 1 - i) / (n - 1) for i in range(n)]
    # L1=75% (shallowest), ..., LN=100% (deepest)
    return [0.75 + 0.25 * i / (n - 1) for i in range(n)]


def _target_tp_for_direction(
    area: TradingArea,
    direction: Direction,
    touch_number: int,
    cfg: Engine2Config,
) -> Optional[float]:
    tp_mode = cfg.tp_mode
    if cfg.touch3_conservative_tp and touch_number >= 3:
        tp_mode = TPMode.TP_50
    if tp_mode == TPMode.TP_50:
        return area.tp50
    if tp_mode == TPMode.TP_75:
        return area.tp75_buy if direction == Direction.BUY else area.tp75_sell
    # TP_50_RUNNER: initial TP50 triggers 50% partial; runner portion has tp_price=None (trailing/opposing)
    return area.tp50


def build_cycle_orders(
    area: TradingArea,
    direction: Direction,
    candle: Candle,
    cycle_id: int,
    next_order_id: Callable[[], int],
    cfg: Engine2Config,
    e3_pivot_confirmed_now: bool = False,
) -> tuple[Optional[CycleSnapshot], list[OrderIntent]]:
    """Build CycleSnapshot & validated OrderIntents for a side (BUY/SELL).

    Enforces R6, R18.1, R18.2, R18.3, R24.2, R30.1, K5-VIR, and RETROSPEKTIF invariants.
    """
    if not area.is_valid:
        return None, []

    ctrl = area.floor_0 if direction == Direction.BUY else area.roof_0
    cl_price = area.cl_buy if direction == Direction.BUY else area.cl_sell
    hsl_buy, hsl_sell = compute_hard_sl_prices(
        area.floor_point, area.roof_point, area.area_width, cfg.hard_sl_rule
    )
    hard_sl = hsl_buy if direction == Direction.BUY else hsl_sell

    # Keep Hard SL strictly <= CL (BUY) / >= CL (SELL) so emergency SL never sits inside CL
    if direction == Direction.BUY:
        hard_sl = min(hard_sl, cl_price - 0.05)
    else:
        hard_sl = max(hard_sl, cl_price + 0.05)

    # Wait-Exit-Zone (E-A): only place pending orders once price is outside zone,
    # OR Immediate Unmitigated (E-B): allow placing while in_zone on untouched levels
    if cfg.entry_timing == EntryTiming.E_A_WAIT_EXIT and ctrl.in_zone:
        if cfg.entry_mode != EntryMode.E3_REACTION:
            return None, []

    # Touch count for this cycle (if currently outside zone, next visit is physical_touch + 1)
    touch_num = ctrl.physical_touch if ctrl.in_zone else (ctrl.physical_touch + 1)
    if touch_num > cfg.max_touch:
        return None, []

    # V3 (>50% untouched depth gate on Touch #2+)
    if cfg.virgin_rule == VirginRule.V3_50PCT_GATE and touch_num >= 2 and ctrl.deepest_touch is not None:
        mid_entry = (
            area.floor_point + 0.125 * area.area_width
            if direction == Direction.BUY
            else area.floor_point + 0.875 * area.area_width
        )
        if direction == Direction.BUY and ctrl.deepest_touch < mid_entry:
            return None, []
        if direction == Direction.SELL and ctrl.deepest_touch > mid_entry:
            return None, []

    tp_price = _target_tp_for_direction(area, direction, touch_num, cfg)
    min_cl_dist = max(cfg.min_buffer_pts, candle.spread)

    # E3 Reaction / Market-on-Pivot Confirmation (R24.2)
    if cfg.entry_mode == EntryMode.E3_REACTION:
        if not e3_pivot_confirmed_now:
            return None, []
        in_entry_zone = (
            area.floor_point <= candle.close <= area.buy_zone_top
            if direction == Direction.BUY
            else area.sell_zone_bottom <= candle.close <= area.roof_point
        )
        if not in_entry_zone:
            return None, []

        ref_entry = candle.close + candle.spread if direction == Direction.BUY else candle.close
        dist_cl = (ref_entry - cl_price) if direction == Direction.BUY else (cl_price - ref_entry)
        if dist_cl < min_cl_dist:
            return None, []
        try:
            validate_broker_order_invariant(
                direction, ref_entry, hard_sl, tp_price, min_buffer=cfg.min_buffer_pts
            )
        except MathAnomalyError:
            return None, []

        risk_slice = 0.5 if (cfg.virgin_rule == VirginRule.V2_RESET_HALF_RISK and touch_num >= 2) else 1.0
        comment = format_mt5_comment(cfg.timeframe, ctrl.control_id, touch_num, 1)
        snap = CycleSnapshot(
            cycle_id=cycle_id,
            direction=direction,
            anchor_control_id=ctrl.control_id,
            touch_number=touch_num,
            floor_point=area.floor_point,
            roof_point=area.roof_point,
            area_width=area.area_width,
            cl_price=cl_price,
            hard_sl_anchor=hard_sl,
            tp50=area.tp50,
            tp75=area.tp75_buy if direction == Direction.BUY else area.tp75_sell,
            created_bar=candle.bar_index,
            total_layers=1,
            risk_slice_per_layer=risk_slice,
        )
        intent = OrderIntent(
            order_id=next_order_id(),
            cycle_id=cycle_id,
            control_id=ctrl.control_id,
            direction=direction,
            order_kind="MARKET_OPEN",
            layer_idx=1,
            entry_price=ref_entry,
            cl_price=cl_price,
            hard_sl=hard_sl,
            tp_price=tp_price,
            risk_slice=risk_slice,
            comment=comment,
            created_bar=candle.bar_index,
        )
        return snap, [intent]

    # Limit Grid (E1) / Single Limit (E2)
    pcts = _grid_percentages(direction, cfg)
    total_layers = len(pcts)
    base_slice = 1.0 / float(total_layers)  # R18.2 Equal Risk Slice
    if cfg.virgin_rule == VirginRule.V2_RESET_HALF_RISK and touch_num >= 2:
        base_slice *= 0.5

    # First check R30.1 on ALL active candidate layers before filtering virgin, or per remaining active layer
    candidate_levels: list[tuple[int, float]] = []
    for idx_0, pct in enumerate(pcts):
        layer_idx = idx_0 + 1
        lvl_price = area.floor_point + pct * area.area_width

        # Intra-visit & V1 Virgin Depth filtering (R18.3 Bid vs Ask execution depth)
        apply_virgin = (
            cfg.virgin_rule == VirginRule.V1_STRICT_VIRGIN
            or ctrl.in_zone  # Intra-visit INCIDENT-001 absolute rule
        )
        if apply_virgin and ctrl.virgin_execution_depth is not None:
            if direction == Direction.BUY and lvl_price >= ctrl.virgin_execution_depth - 1e-9:
                continue
            if direction == Direction.SELL and lvl_price <= ctrl.virgin_execution_depth + 1e-9:
                continue

        # Also skip limit levels already worse than current market price (would fill immediately out of zone)
        if direction == Direction.BUY and lvl_price >= (candle.close + candle.spread):
            if cfg.entry_timing == EntryTiming.E_B_IMMEDIATE_UNMITIGATED:
                continue
        if direction == Direction.SELL and lvl_price <= candle.close:
            if cfg.entry_timing == EntryTiming.E_B_IMMEDIATE_UNMITIGATED:
                continue

        candidate_levels.append((layer_idx, lvl_price))

    if not candidate_levels:
        return None, []

    # Enforce R30.1 min(Entry_to_CL) >= max(0.50, Spread) across every active layer
    for _, lvl_price in candidate_levels:
        dist_cl = (lvl_price - cl_price) if direction == Direction.BUY else (cl_price - lvl_price)
        if dist_cl < min_cl_dist:
            return None, []
        try:
            validate_broker_order_invariant(
                direction, lvl_price, hard_sl, tp_price, min_buffer=cfg.min_buffer_pts
            )
        except MathAnomalyError:
            return None, []

    snap = CycleSnapshot(
        cycle_id=cycle_id,
        direction=direction,
        anchor_control_id=ctrl.control_id,
        touch_number=touch_num,
        floor_point=area.floor_point,
        roof_point=area.roof_point,
        area_width=area.area_width,
        cl_price=cl_price,
        hard_sl_anchor=hard_sl,
        tp50=area.tp50,
        tp75=area.tp75_buy if direction == Direction.BUY else area.tp75_sell,
        created_bar=candle.bar_index,
        total_layers=total_layers,
        risk_slice_per_layer=base_slice,
    )

    intents: list[OrderIntent] = []
    for layer_idx, lvl_price in candidate_levels:
        intents.append(
            OrderIntent(
                order_id=next_order_id(),
                cycle_id=cycle_id,
                control_id=ctrl.control_id,
                direction=direction,
                order_kind="LIMIT",
                layer_idx=layer_idx,
                entry_price=lvl_price,
                cl_price=cl_price,
                hard_sl=hard_sl,
                tp_price=tp_price,
                risk_slice=base_slice,
                comment=format_mt5_comment(cfg.timeframe, ctrl.control_id, touch_num, layer_idx),
                created_bar=candle.bar_index,
            )
        )
    return snap, intents


def should_cancel_pending_on_layer_change(
    open_positions_count: int,
    snapshot: Optional[CycleSnapshot],
    current_0_ctrl: Optional[ControlZone],
    newly_proven_ids: set[int],
    cfg: Engine2Config,
) -> bool:
    """Apply R17.5C and R10 + R29.1 pending limit cancellation rules."""
    if snapshot is None:
        return False
    if open_positions_count == 0:
        # R17.5C: 0 open positions -> cancel old pending limits whenever [0] changed or disappeared
        return current_0_ctrl is None or current_0_ctrl.control_id != snapshot.anchor_control_id

    # >= 1 open position: Snapshot Siklus active
    if cfg.r10_rule == R10Rule.R10_A_LOCK_CYCLE:
        return False
    # R10_B + R29.1: cancel remaining pending limits ONLY if a newly PROVEN same-direction control replaced [0]
    return (
        current_0_ctrl is not None
        and current_0_ctrl.control_id != snapshot.anchor_control_id
        and current_0_ctrl.control_id in newly_proven_ids
    )
