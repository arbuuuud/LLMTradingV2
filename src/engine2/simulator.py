"""Deterministic 5-step bar simulator, Wave 1 physics evaluator, and Placebo Monte Carlo (R7-R19, R22-R30)."""

from __future__ import annotations

from dataclasses import dataclass, field
import random
from typing import Optional, Sequence

import numpy as np

from src.engine2.detectors import detect_control_at_bar, detect_pivots_at_bar
from src.engine2.models import (
    Candle,
    ControlStatus,
    ControlType,
    ControlZone,
    CycleSnapshot,
    Direction,
    Engine2Config,
    EntryMode,
    OppActionRule,
    OrderIntent,
    Pivot,
    PositionState,
    ReversalGuardRule,
    RunnerTrailRule,
    TPMode,
    TradeRecord,
    TradingArea,
    WickRule,
    compute_r_multiple,
)
from src.engine2.naruto import (
    apply_bep_to_remaining_positions,
    check_reversal_guardian,
    find_live_opposing_control,
    plan_p2_partial_close_fractions,
    update_runner_trailing,
    weighted_avg_entry,
)
from src.engine2.registry import ControlRegistry, PivotRegistry
from src.engine2.trading_area import (
    build_cycle_orders,
    build_trading_area,
    should_cancel_pending_on_layer_change,
)


@dataclass(slots=True)
class SimulationResult:
    trades: list[TradeRecord]
    total_cycles: int
    total_trades: int
    net_pnl_r: float
    total_risk_deployed_r: float
    expectancy_per_cycle_r: float
    expectancy_per_1r_deployed: float
    profit_factor: float
    max_dd_r: float
    return_to_dd: float
    buy_net_r: float
    sell_net_r: float
    pivots_count: int
    controls_count: int
    proven_count: int
    worst_cycle_loss_r: float = 0.0
    buy_cycles: int = 0
    sell_cycles: int = 0
    buy_expectancy_r: float = 0.0
    sell_expectancy_r: float = 0.0
    cl_exit_cycles: int = 0
    win_cycles: int = 0


@dataclass(slots=True)
class Wave1ControlStats:
    total_controls: int
    total_touches_evaluated: int
    hold_rate_1b: float  # Bounce >= 1.0*ATR & >= 3*Spread before close beyond distal
    hold_rate_1a: float  # Bounce >= 1.0*BaseWidth before close beyond distal
    touch_survival_by_num: dict[int, float]
    proven_controls: int = 0
    candidate_touches: int = 0
    candidate_hold_rate_1b: float = 0.0
    proven_touches: int = 0
    proven_hold_rate_1b: float = 0.0
    proven_hold_rate_1a: float = 0.0
    touch_counts_by_num: dict[int, int] = field(default_factory=dict)
    touch_hold_1a_by_num: dict[int, float] = field(default_factory=dict)
    selected_layer0_touches: int = 0
    selected_layer0_hold_rate_1b: float = 0.0
    selected_layer0_hold_rate_1a: float = 0.0
    reference_controls: list[ControlZone] = field(default_factory=list)


class Engine2Simulator:
    """Strict causal 5-step intra-bar simulator (R23.1)."""

    def __init__(self, cfg: Engine2Config) -> None:
        self.cfg = cfg
        self.pivot_registry = PivotRegistry()
        self.control_registry = ControlRegistry()
        self.pending_orders: list[OrderIntent] = []
        self.open_positions: list[PositionState] = []
        self.snapshots: dict[Direction, CycleSnapshot] = {}
        self.current_area: Optional[TradingArea] = None
        self.trades: list[TradeRecord] = []

        self._next_pivot_id = 1
        self._next_control_id = 1
        self._next_order_id = 1
        self._next_position_id = 1
        self._next_cycle_id = 1
        self._cycles_opened: set[int] = set()

        self._prev_floor_0_id: Optional[int] = None
        self._prev_roof_0_id: Optional[int] = None
        self._latest_pivots_prev_bar: list[Pivot] = []
        self._recent_swing_low_bar: int = 0
        self._recent_swing_high_bar: int = 0

    def _alloc_pivot_id(self) -> int:
        val = self._next_pivot_id
        self._next_pivot_id += 1
        return val

    def _alloc_control_id(self) -> int:
        val = self._next_control_id
        self._next_control_id += 1
        return val

    def _alloc_order_id(self) -> int:
        val = self._next_order_id
        self._next_order_id += 1
        return val

    def _alloc_position_id(self) -> int:
        val = self._next_position_id
        self._next_position_id += 1
        return val

    def _alloc_cycle_id(self) -> int:
        val = self._next_cycle_id
        self._next_cycle_id += 1
        return val

    def _open_positions_for_control(self, control_id: int) -> int:
        return sum(
            1
            for p in self.open_positions
            if p.control_id == control_id and p.remaining_fraction > 0.0
        )

    def _open_positions_for_direction(self, direction: Direction) -> list[PositionState]:
        return [
            p
            for p in self.open_positions
            if p.direction == direction and p.remaining_fraction > 0.0
        ]

    def _cancel_pending_for_cycle(self, cycle_id: int) -> None:
        self.pending_orders = [o for o in self.pending_orders if o.cycle_id != cycle_id]

    def _cancel_pending_for_direction(self, direction: Direction) -> None:
        self.pending_orders = [o for o in self.pending_orders if o.direction != direction]

    def _close_position_fraction(
        self,
        pos: PositionState,
        fraction: float,
        exit_price: float,
        exit_bar: int,
        reason: str,
    ) -> None:
        frac = min(pos.remaining_fraction, fraction)
        if frac <= 1e-12:
            return
        risk_slice = pos.initial_risk_slice * frac
        pnl_r = compute_r_multiple(
            pos.direction, pos.entry_price, pos.cl_price, exit_price, risk_slice=risk_slice
        )
        # Deduct optional external commission if configured (R13)
        pnl_r -= self.cfg.commission_per_1r * risk_slice
        snap = self.snapshots.get(pos.direction)
        touch_num = snap.touch_number if snap and snap.cycle_id == pos.cycle_id else 1

        self.trades.append(
            TradeRecord(
                cycle_id=pos.cycle_id,
                control_id=pos.control_id,
                position_id=pos.position_id,
                direction=pos.direction,
                layer_idx=pos.layer_idx,
                touch_number=touch_num,
                entry_bar=pos.entry_bar,
                exit_bar=exit_bar,
                entry_price=pos.entry_price,
                exit_price=exit_price,
                cl_price=pos.cl_price,
                initial_hard_sl=pos.initial_hard_sl,
                hard_sl=pos.hard_sl,
                fraction_closed=frac,
                risk_deployed_r=risk_slice,
                pnl_r=pnl_r,
                exit_reason=reason,
                comment=pos.comment,
            )
        )
        pos.remaining_fraction -= frac

    def _close_cycle_positions(
        self,
        cycle_id: int,
        exit_price_buy: float,
        exit_price_sell: float,
        exit_bar: int,
        reason: str,
    ) -> None:
        for pos in self.open_positions:
            if pos.cycle_id == cycle_id and pos.remaining_fraction > 0.0:
                px = exit_price_buy if pos.direction == Direction.BUY else exit_price_sell
                self._close_position_fraction(pos, pos.remaining_fraction, px, exit_bar, reason)
        self._cancel_pending_for_cycle(cycle_id)

    def _step_1_orders_and_positions(self, candle: Candle) -> None:
        """Step 1 of R23.1: Gap Open -> Limit Fill -> Hard SL -> TP / Opposing -> Close CL."""
        open_ask = candle.open + candle.spread
        open_bid = candle.open
        low_ask = candle.low + candle.spread
        high_ask = candle.high + candle.spread

        remaining_pending: list[OrderIntent] = []
        gapped_bad_cycles: set[int] = set()
        for order in self.pending_orders:
            filled_price: Optional[float] = None
            gapped_limit_invalid = False
            if order.order_kind == "MARKET_OPEN":
                # R24.2 E3 gap guard
                if order.direction == Direction.BUY:
                    gapped_bad = open_ask <= order.cl_price or open_ask <= order.hard_sl
                    gapped_past_tp = (
                        order.tp_price is not None
                        and (order.tp_price - open_ask) < self.cfg.min_buffer_pts
                    )
                    if not gapped_bad and not gapped_past_tp:
                        filled_price = open_ask
                else:
                    gapped_bad = open_bid >= order.cl_price or open_bid >= order.hard_sl
                    gapped_past_tp = (
                        order.tp_price is not None
                        and (open_bid - order.tp_price) < self.cfg.min_buffer_pts
                    )
                    if not gapped_bad and not gapped_past_tp:
                        filled_price = open_bid
            else:
                # LIMIT order (R7 Bid/Ask + R9 Gap Limit Fill with broker CL/SL gap invariant)
                if order.direction == Direction.BUY:
                    if open_ask <= order.cl_price or open_ask < order.hard_sl + self.cfg.min_buffer_pts:
                        gapped_limit_invalid = True
                        gapped_bad_cycles.add(order.cycle_id)
                    elif open_ask < order.entry_price:
                        filled_price = open_ask
                    elif low_ask <= order.entry_price:
                        filled_price = order.entry_price
                else:
                    if open_bid >= order.cl_price or open_bid > order.hard_sl - self.cfg.min_buffer_pts:
                        gapped_limit_invalid = True
                        gapped_bad_cycles.add(order.cycle_id)
                    elif open_bid > order.entry_price:
                        filled_price = open_bid
                    elif candle.high >= order.entry_price:
                        filled_price = order.entry_price

            if filled_price is not None:
                # Guard: if intra-bar low/high reaches Hard SL on fill bar, 1c stops out immediately
                self._cycles_opened.add(order.cycle_id)
                self.open_positions.append(
                    PositionState(
                        position_id=self._alloc_position_id(),
                        cycle_id=order.cycle_id,
                        control_id=order.control_id,
                        direction=order.direction,
                        layer_idx=order.layer_idx,
                        entry_bar=candle.bar_index,
                        entry_price=filled_price,
                        cl_price=order.cl_price,
                        initial_hard_sl=order.hard_sl,
                        hard_sl=order.hard_sl,
                        tp_price=order.tp_price,
                        initial_risk_slice=order.risk_slice,
                        remaining_fraction=1.0,
                        comment=order.comment,
                    )
                )
            elif order.order_kind == "LIMIT" and not gapped_limit_invalid:
                remaining_pending.append(order)

        self.pending_orders = [o for o in remaining_pending if o.cycle_id not in gapped_bad_cycles]

        # 1c. Hard SL / BEP / Trail SL (Gap Open & intra-bar wick) + atomic pending cancel (R8, R13, R15)
        def _sl_reason(pos_obj: PositionState, is_gap: bool) -> str:
            moved = abs(pos_obj.hard_sl - pos_obj.initial_hard_sl) > 1e-9
            base = ("BEP_SL" if pos_obj.bep_moved else "TRAIL_SL") if moved else "HARD_SL"
            return f"GAP_{base}" if is_gap else base

        hard_sl_hit_cycles: set[int] = set()
        for pos in self.open_positions:
            if pos.remaining_fraction <= 0.0:
                continue
            if pos.direction == Direction.BUY:
                if open_bid <= pos.hard_sl:
                    self._close_position_fraction(
                        pos,
                        pos.remaining_fraction,
                        open_bid - self.cfg.slippage_market_pts,
                        candle.bar_index,
                        _sl_reason(pos, is_gap=True),
                    )
                    hard_sl_hit_cycles.add(pos.cycle_id)
                elif candle.low <= pos.hard_sl:
                    self._close_position_fraction(
                        pos,
                        pos.remaining_fraction,
                        pos.hard_sl - self.cfg.slippage_market_pts,
                        candle.bar_index,
                        _sl_reason(pos, is_gap=False),
                    )
                    hard_sl_hit_cycles.add(pos.cycle_id)
            else:
                if open_ask >= pos.hard_sl:
                    self._close_position_fraction(
                        pos,
                        pos.remaining_fraction,
                        open_ask + self.cfg.slippage_market_pts,
                        candle.bar_index,
                        _sl_reason(pos, is_gap=True),
                    )
                    hard_sl_hit_cycles.add(pos.cycle_id)
                elif high_ask >= pos.hard_sl:
                    self._close_position_fraction(
                        pos,
                        pos.remaining_fraction,
                        pos.hard_sl + self.cfg.slippage_market_pts,
                        candle.bar_index,
                        _sl_reason(pos, is_gap=False),
                    )
                    hard_sl_hit_cycles.add(pos.cycle_id)

        for cid in hard_sl_hit_cycles:
            self._cancel_pending_for_cycle(cid)

        # 1d. TP & Opposing Control ONLY for positions opened prior to bar t (R8)
        for direction in (Direction.BUY, Direction.SELL):
            snap = self.snapshots.get(direction)
            dir_pos = [
                p
                for p in self.open_positions
                if p.direction == direction and p.remaining_fraction > 0.0
            ]
            prior_pos = [p for p in dir_pos if p.entry_bar < candle.bar_index]
            if prior_pos:
                for pos in prior_pos:
                    if pos.tp_price is None or pos.remaining_fraction <= 0.0:
                        continue
                    tp_hit = (
                        candle.high >= pos.tp_price
                        if direction == Direction.BUY
                        else low_ask <= pos.tp_price
                    )
                    if tp_hit:
                        if self.cfg.tp_mode == TPMode.TP_50_RUNNER and not pos.partial_taken:
                            half = 0.5 * pos.remaining_fraction
                            self._close_position_fraction(
                                pos, half, pos.tp_price, candle.bar_index, "TP50_PARTIAL"
                            )
                            pos.partial_taken = True
                            pos.tp_price = None
                            if snap is not None and snap.cycle_id == pos.cycle_id:
                                snap.runner_mode = True
                        else:
                            self._close_position_fraction(
                                pos, pos.remaining_fraction, pos.tp_price, candle.bar_index, "TP"
                            )

                # Live Opposing Control check (R5, R18.3, R29.2)
                if snap is not None and not snap.opposing_action_done:
                    cutoff = (
                        self._recent_swing_low_bar
                        if direction == Direction.BUY
                        else self._recent_swing_high_bar
                    )
                    opp_ctrl = find_live_opposing_control(
                        prior_pos,
                        self.control_registry.active_controls,
                        candle,
                        cutoff,
                        self.cfg,
                    )
                    if opp_ctrl is not None:
                        if self.cfg.opp_action_rule == OppActionRule.P1_CLOSE_ALL:
                            px_b = opp_ctrl.proximal - self.cfg.slippage_market_pts
                            px_s = opp_ctrl.proximal + candle.spread + self.cfg.slippage_market_pts
                            self._close_cycle_positions(
                                snap.cycle_id, px_b, px_s, candle.bar_index, "OPPOSING_CLOSE_ALL"
                            )
                            snap.opposing_action_done = True
                        elif self.cfg.opp_action_rule in (
                            OppActionRule.P2_PARTIAL_BEP,
                            OppActionRule.P3_PARTIAL_NO_BEP,
                        ):
                            plan = plan_p2_partial_close_fractions(prior_pos)
                            for p, frac in plan:
                                px = (
                                    opp_ctrl.proximal - self.cfg.slippage_market_pts
                                    if direction == Direction.BUY
                                    else opp_ctrl.proximal + candle.spread + self.cfg.slippage_market_pts
                                )
                                self._close_position_fraction(
                                    p, frac, px, candle.bar_index, "OPPOSING_PARTIAL"
                                )
                                p.partial_taken = True
                                if self.cfg.tp_mode == TPMode.TP_50_RUNNER:
                                    p.tp_price = None
                            for rem_p in dir_pos:
                                if rem_p.remaining_fraction > 0.0:
                                    rem_p.partial_taken = True
                                    if self.cfg.tp_mode == TPMode.TP_50_RUNNER:
                                        rem_p.tp_price = None
                            snap.opposing_action_done = True
                            if self.cfg.tp_mode == TPMode.TP_50_RUNNER:
                                snap.runner_mode = True
                            if self.cfg.opp_action_rule == OppActionRule.P2_PARTIAL_BEP:
                                apply_bep_to_remaining_positions(dir_pos, candle, self.cfg)
                        elif self.cfg.opp_action_rule == OppActionRule.P4_REACTION:
                            # Reaction-confirmed: counter candle close after touching opposing zone while net profit
                            counter_close = (
                                candle.close < candle.open
                                if direction == Direction.BUY
                                else candle.close > candle.open
                            )
                            avg_e = weighted_avg_entry(prior_pos)
                            net_prof = avg_e is not None and (
                                (candle.close > avg_e + self.cfg.min_buffer_pts)
                                if direction == Direction.BUY
                                else ((candle.close + candle.spread) < avg_e - self.cfg.min_buffer_pts)
                            )
                            if counter_close and net_prof:
                                px_b = candle.close - self.cfg.slippage_market_pts
                                px_s = candle.close + candle.spread + self.cfg.slippage_market_pts
                                self._close_cycle_positions(
                                    snap.cycle_id, px_b, px_s, candle.bar_index, "OPPOSING_REACTION"
                                )
                                snap.opposing_action_done = True

        # 1e. Atomic Close CL & T-Control close-triggered trailing (checked at Close[t] on ALL open pos)
        for direction in (Direction.BUY, Direction.SELL):
            snap = self.snapshots.get(direction)
            if snap is None:
                continue
            cl_hit = (
                candle.close < snap.cl_price
                if direction == Direction.BUY
                else candle.close > snap.cl_price
            )
            if cl_hit:
                self._close_cycle_positions(
                    snap.cycle_id,
                    candle.close - self.cfg.slippage_market_pts,
                    candle.close + candle.spread + self.cfg.slippage_market_pts,
                    candle.bar_index,
                    "CLOSE_CL",
                )
                continue

            if (
                snap.trailing_sl is not None
                and self.cfg.runner_trail_rule == RunnerTrailRule.T_CONTROL
            ):
                tc_hit = (
                    candle.close < snap.trailing_sl
                    if direction == Direction.BUY
                    else candle.close > snap.trailing_sl
                )
                if tc_hit:
                    self._close_cycle_positions(
                        snap.cycle_id,
                        candle.close - self.cfg.slippage_market_pts,
                        candle.close + candle.spread + self.cfg.slippage_market_pts,
                        candle.bar_index,
                        "TRAIL_CONTROL_CLOSE",
                    )

        # Clean up finished positions & empty snapshots
        self.open_positions = [p for p in self.open_positions if p.remaining_fraction > 1e-12]
        for direction in list(self.snapshots.keys()):
            snap = self.snapshots[direction]
            has_pos = any(p.cycle_id == snap.cycle_id for p in self.open_positions)
            has_ord = any(o.cycle_id == snap.cycle_id for o in self.pending_orders)
            if not has_pos and not has_ord:
                del self.snapshots[direction]

    def run(self, candles: Sequence[Candle]) -> SimulationResult:
        """Execute deterministic 5-step simulation loop over a Candle series."""
        for t, candle in enumerate(candles):
            prev_candle = candles[t - 1] if t > 0 else None

            # Step 1: Simulate pending orders & active positions from t-1
            self._step_1_orders_and_positions(candle)

            # Warmup guard (R22.1)
            if candle.bar_index < self.cfg.atr_period - 1 or candle.atr14 <= 0.0:
                continue

            # Step 2: Early Expiry Close & W-Strict BEFORE PROVEN promotion (R23.1)
            snap_buy = self.snapshots.get(Direction.BUY)
            snap_sell = self.snapshots.get(Direction.SELL)
            cl_buy = (
                snap_buy.cl_price
                if snap_buy is not None
                else (self.current_area.cl_buy if self.current_area else None)
            )
            cl_sell = (
                snap_sell.cl_price
                if snap_sell is not None
                else (self.current_area.cl_sell if self.current_area else None)
            )
            eff_floor_0_id = (
                snap_buy.anchor_control_id
                if snap_buy is not None and self._open_positions_for_direction(Direction.BUY)
                else self._prev_floor_0_id
            )
            eff_roof_0_id = (
                snap_sell.anchor_control_id
                if snap_sell is not None and self._open_positions_for_direction(Direction.SELL)
                else self._prev_roof_0_id
            )
            self.control_registry.step_early_expiry(
                candle,
                eff_floor_0_id,
                eff_roof_0_id,
                cl_buy,
                cl_sell,
                self._open_positions_for_control,
                self.cfg,
            )
            self.pivot_registry.update_intactness(candle)

            # Step 3: Visit State Machine (R23.1)
            self.control_registry.step_visit_state_machine(
                candle,
                self._latest_pivots_prev_bar,
                self._open_positions_for_control,
                self.cfg,
            )

            # Step 4: DetectPIVOT(t) & Promote PROVEN (R23.1)
            new_pivots = self.pivot_registry.add_pivots(
                detect_pivots_at_bar(candles, t, self.cfg, self._alloc_pivot_id)
            )
            self._latest_pivots_prev_bar = new_pivots
            for p in new_pivots:
                if p.direction == "LOW":
                    self._recent_swing_low_bar = p.c_ext_bar
                else:
                    self._recent_swing_high_bar = p.c_ext_bar

            newly_proven = self.control_registry.step_promote_proven(new_pivots, candle, self.cfg)
            newly_proven_ids = {c.control_id for c in newly_proven}

            # Update trailing runner stops (T-Pivot, T-Control, T-ATR)
            for direction in (Direction.BUY, Direction.SELL):
                snap = self.snapshots.get(direction)
                if snap is not None:
                    dir_pos = self._open_positions_for_direction(direction)
                    if dir_pos:
                        update_runner_trailing(
                            snap, dir_pos, candle, new_pivots, newly_proven, self.cfg
                        )

            # Step 5: DetectControl(t), N1/N2 guardian, & Rebuild TradingArea / orders for t+1
            new_ctrl = detect_control_at_bar(candles, t, self.cfg, self._alloc_control_id)
            if new_ctrl is not None:
                self.control_registry.add_control(new_ctrl, self.pivot_registry, self.cfg)

            # Reversal Guardian N1 (newly born opposing DetectControl) or N2 (candle pattern)
            for direction in list(self.snapshots.keys()):
                snap = self.snapshots[direction]
                dir_pos = self._open_positions_for_direction(direction)
                if dir_pos and check_reversal_guardian(
                    dir_pos, prev_candle, candle, new_ctrl, self.cfg
                ):
                    self._close_cycle_positions(
                        snap.cycle_id,
                        candle.close - self.cfg.slippage_market_pts,
                        candle.close + candle.spread + self.cfg.slippage_market_pts,
                        candle.bar_index,
                        f"NARUTO_{self.cfg.reversal_guard_rule.value}",
                    )
                    self.open_positions = [
                        p for p in self.open_positions if p.remaining_fraction > 1e-12
                    ]
                    del self.snapshots[direction]

            # Layer selection & TradingArea rebuild
            floor_open = len(self._open_positions_for_direction(Direction.BUY))
            roof_open = len(self._open_positions_for_direction(Direction.SELL))
            floor_0, floor_1, roof_0, roof_1 = self.control_registry.select_layers(
                candle.close,
                candle.atr14,
                self._prev_floor_0_id,
                self._prev_roof_0_id,
                floor_open,
                roof_open,
                self.cfg,
            )

            # Snapshot Siklus holds old anchor if >= 1 open position; update [0] IDs cleanly
            self._prev_floor_0_id = floor_0.control_id if floor_0 else None
            self._prev_roof_0_id = roof_0.control_id if roof_0 else None

            self.current_area = build_trading_area(
                candle.bar_index,
                floor_0,
                roof_0,
                floor_1,
                roof_1,
                candle.spread,
                self.cfg,
            )

            # Handle R17.5C / R10 pending limit cancellation & new cycle generation
            for direction in (Direction.BUY, Direction.SELL):
                cur_0 = floor_0 if direction == Direction.BUY else roof_0
                open_cnt = floor_open if direction == Direction.BUY else roof_open
                snap = self.snapshots.get(direction)

                if snap is not None and should_cancel_pending_on_layer_change(
                    open_cnt, snap, cur_0, newly_proven_ids, self.cfg
                ):
                    self._cancel_pending_for_direction(direction)
                    if open_cnt == 0:
                        self.snapshots.pop(direction, None)
                        snap = None

                # Create new cycle orders only if no active snapshot/orders exist on this side
                has_pending = any(o.direction == direction for o in self.pending_orders)
                if snap is None and not has_pending and self.current_area is not None and self.current_area.is_valid:
                    e3_ok = False
                    if self.cfg.entry_mode == EntryMode.E3_REACTION:
                        target_pdir = "LOW" if direction == Direction.BUY else "HIGH"
                        e3_ok = any(p.direction == target_pdir for p in new_pivots)

                    new_cid = self._alloc_cycle_id()
                    new_snap, new_orders = build_cycle_orders(
                        self.current_area,
                        direction,
                        candle,
                        new_cid,
                        self._alloc_order_id,
                        self.cfg,
                        e3_pivot_confirmed_now=e3_ok,
                    )
                    if new_snap is not None and new_orders:
                        self.snapshots[direction] = new_snap
                        self.pending_orders.extend(new_orders)

        return self._summarize()

    def _summarize(self) -> SimulationResult:
        net_pnl_r = sum(t.pnl_r for t in self.trades)
        tot_risk = sum(t.risk_deployed_r for t in self.trades)
        buy_net = sum(t.pnl_r for t in self.trades if t.direction == Direction.BUY)
        sell_net = sum(t.pnl_r for t in self.trades if t.direction == Direction.SELL)
        gross_win = sum(t.pnl_r for t in self.trades if t.pnl_r > 0.0)
        gross_loss = abs(sum(t.pnl_r for t in self.trades if t.pnl_r < 0.0))
        pf = (gross_win / gross_loss) if gross_loss > 0.0 else (float("inf") if gross_win > 0.0 else 0.0)

        # Max Drawdown on sequential equity curve (R)
        eq = 0.0
        peak = 0.0
        max_dd = 0.0
        for tr in self.trades:
            eq += tr.pnl_r
            if eq > peak:
                peak = eq
            dd = peak - eq
            if dd > max_dd:
                max_dd = dd

        n_cycles = len(self._cycles_opened)
        exp_cycle = (net_pnl_r / n_cycles) if n_cycles > 0 else 0.0
        exp_1r = (net_pnl_r / tot_risk) if tot_risk > 0.0 else 0.0
        ret_dd = (net_pnl_r / max_dd) if max_dd > 0.0 else (float("inf") if net_pnl_r > 0.0 else 0.0)

        all_ctrls = list(self.control_registry.active_controls.values()) + list(
            self.control_registry.archived_controls.values()
        )
        proven_cnt = sum(1 for c in all_ctrls if c.proving_bar is not None)

        cycle_pnl: dict[int, float] = {}
        cycle_dir: dict[int, Direction] = {}
        cycle_cl_hit: set[int] = set()
        for tr in self.trades:
            cycle_pnl[tr.cycle_id] = cycle_pnl.get(tr.cycle_id, 0.0) + tr.pnl_r
            cycle_dir[tr.cycle_id] = tr.direction
            if "CL" in tr.exit_reason or "HARD_SL" in tr.exit_reason:
                cycle_cl_hit.add(tr.cycle_id)

        worst_cycle_loss_r = min(0.0, min(cycle_pnl.values())) if cycle_pnl else 0.0
        buy_cycles = sum(1 for d in cycle_dir.values() if d == Direction.BUY)
        sell_cycles = sum(1 for d in cycle_dir.values() if d == Direction.SELL)
        buy_exp = (buy_net / buy_cycles) if buy_cycles > 0 else 0.0
        sell_exp = (sell_net / sell_cycles) if sell_cycles > 0 else 0.0
        win_cycles = sum(1 for v in cycle_pnl.values() if v > 0.0)

        return SimulationResult(
            trades=self.trades,
            total_cycles=n_cycles,
            total_trades=len(self.trades),
            net_pnl_r=net_pnl_r,
            total_risk_deployed_r=tot_risk,
            expectancy_per_cycle_r=exp_cycle,
            expectancy_per_1r_deployed=exp_1r,
            profit_factor=pf,
            max_dd_r=max_dd,
            return_to_dd=ret_dd,
            buy_net_r=buy_net,
            sell_net_r=sell_net,
            pivots_count=len(self.pivot_registry.pivots),
            controls_count=len(all_ctrls),
            proven_count=proven_cnt,
            worst_cycle_loss_r=worst_cycle_loss_r,
            buy_cycles=buy_cycles,
            sell_cycles=sell_cycles,
            buy_expectancy_r=buy_exp,
            sell_expectancy_r=sell_exp,
            cl_exit_cycles=len(cycle_cl_hit),
            win_cycles=win_cycles,
        )


def _eval_zone_bounce_causal(
    candles: Sequence[Candle],
    control_type: ControlType,
    proximal: float,
    target_1b: float,
    target_1a: float,
    touch_bar: int,
    boundary: float,
    max_horizon_bars: int,
    strict_wick: bool = False,
) -> tuple[bool, bool]:
    """Causally evaluate bounce >= target_1b / target_1a on bars AFTER touch_bar.

    Excludes touch_bar's own High/Low from bounce measurement to eliminate same-bar
    pre-touch OHLC lookahead bias while still invalidating if touch_bar itself breaks boundary.
    """
    tc = candles[touch_bar]
    if control_type == ControlType.RBR:
        if tc.close < boundary or (strict_wick and tc.low < boundary):
            return False, False
    else:
        if tc.close > boundary or (strict_wick and tc.high > boundary):
            return False, False

    won_1b = False
    won_1a = False
    end_bar = min(len(candles), touch_bar + 1 + max_horizon_bars)

    if control_type == ControlType.RBR:
        for b in range(touch_bar + 1, end_bar):
            c = candles[b]
            if c.high - proximal >= target_1a:
                won_1a = True
            if c.high - proximal >= target_1b:
                won_1b = True
                break
            if c.close < boundary or (strict_wick and c.low < boundary):
                break
    else:
        for b in range(touch_bar + 1, end_bar):
            c = candles[b]
            if proximal - c.low >= target_1a:
                won_1a = True
            if proximal - c.low >= target_1b:
                won_1b = True
                break
            if c.close > boundary or (strict_wick and c.high > boundary):
                break
    return won_1b, won_1a


def _eval_touch_horizon(
    candles: Sequence[Candle],
    ctrl: ControlZone,
    touch_bar: int,
    boundary: float,
    max_horizon_bars: int,
    strict_wick: bool = False,
) -> tuple[bool, bool]:
    """Evaluate 1b (>= max(1.0*ATR14, 3*spread)) and 1a (>= base_width) before boundary break."""
    tc = candles[touch_bar]
    target_1b = max(1.0 * tc.atr14, 3.0 * tc.spread)
    target_1a = ctrl.base_width
    return _eval_zone_bounce_causal(
        candles=candles,
        control_type=ctrl.control_type,
        proximal=ctrl.proximal,
        target_1b=target_1b,
        target_1a=target_1a,
        touch_bar=touch_bar,
        boundary=boundary,
        max_horizon_bars=max_horizon_bars,
        strict_wick=strict_wick,
    )


def evaluate_wave1_zone_physics(
    candles: Sequence[Candle],
    cfg: Engine2Config,
    max_horizon_bars: int = 240,
) -> Wave1ControlStats:
    """Pure Wave 1 zone-physics evaluator (NO lots, NO layers, NO TP/PF — R12 & R15)."""
    sim = Engine2Simulator(cfg)
    # Record real-time visit events: (ctrl, touch_num, touch_bar, was_proven, was_layer0, eff_point)
    visit_events: list[tuple[ControlZone, int, int, bool, bool, float]] = []

    # Run pure detection & lifecycle without trading
    for t, candle in enumerate(candles):
        if candle.bar_index < cfg.atr_period - 1 or candle.atr14 <= 0.0:
            continue
        prev_f0_id = sim._prev_floor_0_id
        prev_r0_id = sim._prev_roof_0_id
        sim.control_registry.step_early_expiry(
            candle, prev_f0_id, prev_r0_id, None, None, lambda _: 0, cfg
        )
        sim.pivot_registry.update_intactness(candle)
        sim.control_registry.step_visit_state_machine(
            candle, sim._latest_pivots_prev_bar, lambda _: 0, cfg
        )
        for ctrl in sim.control_registry.active_controls.values():
            if ctrl.last_touch_bar == candle.bar_index:
                visit_events.append(
                    (
                        ctrl,
                        ctrl.physical_touch,
                        candle.bar_index,
                        ctrl.status == ControlStatus.PROVEN,
                        ctrl.control_id in (prev_f0_id, prev_r0_id),
                        ctrl.point,
                    )
                )

        new_pivs = sim.pivot_registry.add_pivots(
            detect_pivots_at_bar(candles, t, cfg, sim._alloc_pivot_id)
        )
        sim._latest_pivots_prev_bar = new_pivs
        sim.control_registry.step_promote_proven(new_pivs, candle, cfg)
        nc = detect_control_at_bar(candles, t, cfg, sim._alloc_control_id)
        if nc is not None:
            sim.control_registry.add_control(nc, sim.pivot_registry, cfg)

        floor_0, _, roof_0, _ = sim.control_registry.select_layers(
            candle.close,
            candle.atr14,
            sim._prev_floor_0_id,
            sim._prev_roof_0_id,
            0,
            0,
            cfg,
        )
        sim._prev_floor_0_id = floor_0.control_id if floor_0 else None
        sim._prev_roof_0_id = roof_0.control_id if roof_0 else None

    all_ctrls = list(sim.control_registry.active_controls.values()) + list(
        sim.control_registry.archived_controls.values()
    )
    holds_1b = 0
    holds_1a = 0
    eval_cnt = 0

    for ctrl in all_ctrls:
        # Evaluate Touch #1 on CANDIDATE population (R12)
        first_touch_bar: Optional[int] = None
        for b in range(ctrl.birth_bar + 1, min(len(candles), ctrl.birth_bar + 1 + max_horizon_bars)):
            c = candles[b]
            if ctrl.control_type == ControlType.RBR:
                if c.close < ctrl.distal:
                    break
                if c.low <= ctrl.proximal:
                    first_touch_bar = b
                    break
            else:
                if c.close > ctrl.distal:
                    break
                if c.high >= ctrl.proximal:
                    first_touch_bar = b
                    break
        if first_touch_bar is None:
            continue

        eval_cnt += 1
        won_1b, won_1a = _eval_touch_horizon(
            candles, ctrl, first_touch_bar, ctrl.distal, max_horizon_bars
        )
        if won_1b:
            holds_1b += 1
        if won_1a:
            holds_1a += 1

    # Aggregate real-time visit events for Q1 (PROVEN vs CANDIDATE), Q3 (Touch #1/#2/#3), Q4 (Layer0/Point)
    strict_wick = cfg.wick_rule == WickRule.W_STRICT
    touch_wins_1b: dict[int, int] = {}
    touch_wins_1a: dict[int, int] = {}
    touch_totals: dict[int, int] = {}
    cand_cnt = 0
    cand_wins_1b = 0
    prov_cnt = 0
    prov_wins_1b = 0
    prov_wins_1a = 0
    sel0_cnt = 0
    sel0_wins_1b = 0
    sel0_wins_1a = 0

    for ctrl, t_num, t_bar, was_proven, was_layer0, eff_point in visit_events:
        won_1b, won_1a = _eval_touch_horizon(
            candles, ctrl, t_bar, ctrl.distal, max_horizon_bars, strict_wick=strict_wick
        )
        touch_totals[t_num] = touch_totals.get(t_num, 0) + 1
        if won_1b:
            touch_wins_1b[t_num] = touch_wins_1b.get(t_num, 0) + 1
        if won_1a:
            touch_wins_1a[t_num] = touch_wins_1a.get(t_num, 0) + 1

        if was_proven:
            prov_cnt += 1
            if won_1b:
                prov_wins_1b += 1
            if won_1a:
                prov_wins_1a += 1
        else:
            cand_cnt += 1
            if won_1b:
                cand_wins_1b += 1

        if was_layer0 and was_proven:
            l0_1b, l0_1a = (
                (won_1b, won_1a)
                if eff_point == ctrl.distal
                else _eval_touch_horizon(
                    candles, ctrl, t_bar, eff_point, max_horizon_bars, strict_wick=strict_wick
                )
            )
            sel0_cnt += 1
            if l0_1b:
                sel0_wins_1b += 1
            if l0_1a:
                sel0_wins_1a += 1

    survival = {
        k: (touch_wins_1b.get(k, 0) / v if v > 0 else 0.0)
        for k, v in sorted(touch_totals.items())
    }
    survival_1a = {
        k: (touch_wins_1a.get(k, 0) / v if v > 0 else 0.0)
        for k, v in sorted(touch_totals.items())
    }
    proven_ctrls = sum(1 for c in all_ctrls if c.proving_bar is not None)

    return Wave1ControlStats(
        total_controls=len(all_ctrls),
        total_touches_evaluated=eval_cnt,
        hold_rate_1b=(holds_1b / eval_cnt) if eval_cnt > 0 else 0.0,
        hold_rate_1a=(holds_1a / eval_cnt) if eval_cnt > 0 else 0.0,
        touch_survival_by_num=survival,
        proven_controls=proven_ctrls,
        candidate_touches=cand_cnt,
        candidate_hold_rate_1b=(cand_wins_1b / cand_cnt) if cand_cnt > 0 else 0.0,
        proven_touches=prov_cnt,
        proven_hold_rate_1b=(prov_wins_1b / prov_cnt) if prov_cnt > 0 else 0.0,
        proven_hold_rate_1a=(prov_wins_1a / prov_cnt) if prov_cnt > 0 else 0.0,
        touch_counts_by_num=dict(sorted(touch_totals.items())),
        touch_hold_1a_by_num=survival_1a,
        selected_layer0_touches=sel0_cnt,
        selected_layer0_hold_rate_1b=(sel0_wins_1b / sel0_cnt) if sel0_cnt > 0 else 0.0,
        selected_layer0_hold_rate_1a=(sel0_wins_1a / sel0_cnt) if sel0_cnt > 0 else 0.0,
        reference_controls=all_ctrls,
    )


def run_placebo_mc_controls(
    candles: Sequence[Candle],
    reference_controls: Sequence[ControlZone],
    n_mc: int = 100,
    seed: int = 42,
    max_horizon_bars: int = 240,
    use_point: bool = False,
) -> float:
    """Session-, volatility-, width-, & retest-matched random box Monte Carlo P95 threshold (R19.1)."""
    if not reference_controls or len(candles) < 200:
        return 0.0
    rng = random.Random(seed)
    n_bars = len(candles)
    scores: list[float] = []

    for _ in range(n_mc):
        wins = 0
        total = 0
        for ctrl in reference_controls:
            shift = rng.choice([-1, 1]) * rng.randint(60, 1440)
            b = ctrl.birth_bar + shift
            if b < 14 or b >= n_bars - 2:
                continue
            ref_c = candles[b]
            if ref_c.atr14 <= 0.0:
                continue
            width = abs(ctrl.proximal - ctrl.point) if use_point else ctrl.base_width
            if ctrl.control_type == ControlType.RBR:
                prox = ref_c.low
                dist = prox - width
            else:
                prox = ref_c.high
                dist = prox + width

            # Match evaluate_wave1_zone_physics: wait for first physical touch after birth+1
            first_touch_bar: Optional[int] = None
            for k in range(b + 1, min(n_bars, b + 1 + max_horizon_bars)):
                ck = candles[k]
                if ctrl.control_type == ControlType.RBR:
                    if ck.close < dist:
                        break
                    if ck.low <= prox:
                        first_touch_bar = k
                        break
                else:
                    if ck.close > dist:
                        break
                    if ck.high >= prox:
                        first_touch_bar = k
                        break
            if first_touch_bar is None:
                continue

            tc = candles[first_touch_bar]
            target = max(1.0 * tc.atr14, 3.0 * tc.spread)
            total += 1
            won_1b, _ = _eval_zone_bounce_causal(
                candles=candles,
                control_type=ctrl.control_type,
                proximal=prox,
                target_1b=target,
                target_1a=width,
                touch_bar=first_touch_bar,
                boundary=dist,
                max_horizon_bars=max_horizon_bars,
                strict_wick=False,
            )
            if won_1b:
                wins += 1
        scores.append((wins / total) if total > 0 else 0.0)

    return float(np.percentile(scores, 95)) if scores else 0.0
