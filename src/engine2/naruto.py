"""Opposing Control & [NARUTO] Exit / Trailing / Reversal Manager (Q6, R5, R18.3, R19.6, R19.7, R24.3, R24.4, R29.2, R30.2)."""

from __future__ import annotations

import math
from typing import Optional

from src.engine2.detectors import candle_ratios
from src.engine2.models import (
    Candle,
    ControlStatus,
    ControlType,
    ControlZone,
    CycleSnapshot,
    Direction,
    Engine2Config,
    OppActionRule,
    OppFilterRule,
    Pivot,
    PositionState,
    ReversalGuardRule,
    RunnerTrailRule,
)


def cycle_floating_r(
    positions: list[PositionState],
    candle: Candle,
) -> float:
    """Compute aggregate cycle floating PnL in R-multiples at bar close."""
    total_r = 0.0
    for p in positions:
        if p.remaining_fraction <= 0.0:
            continue
        if p.direction == Direction.BUY:
            risk = p.entry_price - p.cl_price
            pnl = candle.close - p.entry_price
        else:
            risk = p.cl_price - p.entry_price
            pnl = p.entry_price - (candle.close + candle.spread)
        if risk > 0.0:
            total_r += (pnl / risk) * p.initial_risk_slice * p.remaining_fraction
    return total_r


def weighted_avg_entry(positions: list[PositionState]) -> Optional[float]:
    tot_w = sum(p.remaining_fraction for p in positions if p.remaining_fraction > 0.0)
    if tot_w <= 0.0:
        return None
    return (
        sum(p.entry_price * p.remaining_fraction for p in positions if p.remaining_fraction > 0.0)
        / tot_w
    )


def find_live_opposing_control(
    positions: list[PositionState],
    active_controls: dict[int, ControlZone],
    candle: Candle,
    recent_swing_birth_cutoff: int,
    cfg: Engine2Config,
) -> Optional[ControlZone]:
    """Check LIVE ControlRegistry for opposing Control proximal touch while net profitable (R5, R18.3, R29.2)."""
    if cfg.opp_filter_rule == OppFilterRule.O_NONE or cfg.opp_action_rule == OppActionRule.P0_IGNORE:
        return None
    eligible_pos = [
        p for p in positions if p.remaining_fraction > 0.0 and p.entry_bar < candle.bar_index
    ]
    if not eligible_pos:
        return None

    direction = eligible_pos[0].direction
    avg_entry = weighted_avg_entry(eligible_pos)
    if avg_entry is None:
        return None

    target_ctype = ControlType.DBD if direction == Direction.BUY else ControlType.RBR
    best_ctrl: Optional[ControlZone] = None

    for ctrl in active_controls.values():
        if ctrl.control_type != target_ctype:
            continue
        if ctrl.birth_bar >= candle.bar_index:
            continue
        if cfg.opp_filter_rule == OppFilterRule.O1_PROVEN:
            if ctrl.status != ControlStatus.PROVEN:
                continue
        elif cfg.opp_filter_rule == OppFilterRule.O1_VIRGIN_ALL:
            if not (
                ctrl.status == ControlStatus.PROVEN
                or (ctrl.status == ControlStatus.CANDIDATE and ctrl.physical_touch == 0)
            ):
                continue
        elif cfg.opp_filter_rule == OppFilterRule.O2_RECENT_SWING:
            if ctrl.status != ControlStatus.PROVEN or ctrl.birth_bar < recent_swing_birth_cutoff:
                continue

        # Check proximal touch + net profit above spread (R18.3)
        if direction == Direction.BUY:
            if candle.high >= ctrl.proximal and ctrl.proximal > avg_entry:
                if best_ctrl is None or ctrl.proximal < best_ctrl.proximal:
                    best_ctrl = ctrl
        else:
            if (candle.low + candle.spread) <= ctrl.proximal and (ctrl.proximal + candle.spread) < avg_entry:
                if best_ctrl is None or ctrl.proximal > best_ctrl.proximal:
                    best_ctrl = ctrl

    return best_ctrl


def plan_p2_partial_close_fractions(
    positions: list[PositionState],
) -> list[tuple[PositionState, float]]:
    """Return list of (PositionState, fraction_to_close) ordered shallowest L1->LN (R24.3)."""
    active = sorted(
        (p for p in positions if p.remaining_fraction > 0.0),
        key=lambda p: p.layer_idx,
    )
    if not active:
        return []
    if len(active) == 1:
        return [(active[0], active[0].remaining_fraction)]

    total_rem = sum(p.remaining_fraction for p in active)
    target_close = 0.5 * total_rem
    plan: list[tuple[PositionState, float]] = []
    for p in active:
        if target_close <= 1e-12:
            break
        take = min(p.remaining_fraction, target_close)
        if take > 1e-12:
            plan.append((p, take))
            target_close -= take
    return plan


def compute_micro_lot_partial_tickets(
    ticket_lots_shallowest_first: list[tuple[int, float]],
    lot_step: float = 0.01,
) -> list[tuple[int, float]]:
    """Stage 4 helper (R30.2): On 0.01 micro accounts, close whole shallowest tickets first."""
    if not ticket_lots_shallowest_first:
        return []
    if len(ticket_lots_shallowest_first) == 1:
        return [ticket_lots_shallowest_first[0]]

    total_lots = sum(lot for _, lot in ticket_lots_shallowest_first)
    raw_target = 0.5 * total_lots
    steps = int(math.floor(raw_target / lot_step + 1e-9))
    target = max(lot_step, steps * lot_step)
    # Keep at least one minimum lot running
    target = min(target, max(0.0, total_lots - lot_step))

    out: list[tuple[int, float]] = []
    rem = target
    for ticket_id, lot in ticket_lots_shallowest_first:
        if rem <= 1e-9:
            break
        if lot <= lot_step + 1e-9:
            if rem >= lot - 1e-9:
                out.append((ticket_id, lot))
                rem -= lot
        else:
            take = min(lot, math.floor(rem / lot_step + 1e-9) * lot_step)
            if take >= lot_step - 1e-9:
                out.append((ticket_id, round(take, 2)))
                rem -= take
    return out


def apply_bep_to_remaining_positions(
    positions: list[PositionState],
    candle: Candle,
    cfg: Engine2Config,
) -> Optional[float]:
    """Compute Weighted Avg BEP + 0.15 / - 0.15 from REMAINING positions & apply if safely profitable (R24.3, R30.2)."""
    rem_pos = [p for p in positions if p.remaining_fraction > 0.0]
    if not rem_pos:
        return None
    avg_entry = weighted_avg_entry(rem_pos)
    if avg_entry is None:
        return None

    direction = rem_pos[0].direction
    if direction == Direction.BUY:
        bep_sl = avg_entry + cfg.bep_offset_pts
        # Directional safe profit check (R24.3 + R30.2)
        if candle.close - bep_sl < cfg.min_buffer_pts:
            return None
        for p in rem_pos:
            if bep_sl > p.hard_sl:
                p.hard_sl = bep_sl
                p.bep_moved = True
        return bep_sl
    else:
        bep_sl = avg_entry - cfg.bep_offset_pts
        ask_now = candle.close + candle.spread
        if bep_sl - ask_now < cfg.min_buffer_pts:
            return None
        for p in rem_pos:
            if bep_sl < p.hard_sl:
                p.hard_sl = bep_sl
                p.bep_moved = True
        return bep_sl


def update_runner_trailing(
    snapshot: CycleSnapshot,
    positions: list[PositionState],
    candle: Candle,
    new_pivots: list[Pivot],
    newly_proven_controls: list[ControlZone],
    cfg: Engine2Config,
) -> Optional[float]:
    """Update monotonic trailing stop for T-Pivot, T-Control, or T-ATR when profit >= +0.5R / TP50 (R24.4)."""
    if cfg.runner_trail_rule == RunnerTrailRule.T_NONE:
        return None
    rem_pos = [p for p in positions if p.remaining_fraction > 0.0 and p.entry_bar < candle.bar_index]
    if not rem_pos:
        return None

    if not snapshot.runner_mode and cycle_floating_r(rem_pos, candle) < 0.5:
        return None

    direction = snapshot.direction
    min_entry_bar = min(p.entry_bar for p in rem_pos)
    candidate_sl: Optional[float] = None

    if cfg.runner_trail_rule == RunnerTrailRule.T_PIVOT:
        target_pdir = "LOW" if direction == Direction.BUY else "HIGH"
        for p in new_pivots:
            if p.direction == target_pdir and p.c_ext_bar > min_entry_bar:
                sl = (p.price - candle.spread) if direction == Direction.BUY else (p.price + candle.spread)
                if candidate_sl is None:
                    candidate_sl = sl
                elif direction == Direction.BUY:
                    candidate_sl = max(candidate_sl, sl)
                else:
                    candidate_sl = min(candidate_sl, sl)
        if candidate_sl is not None:
            if direction == Direction.BUY and (candle.close - candidate_sl) >= cfg.min_buffer_pts:
                for p in rem_pos:
                    if candidate_sl > p.hard_sl:
                        p.hard_sl = candidate_sl
                snapshot.trailing_sl = (
                    max(snapshot.trailing_sl, candidate_sl)
                    if snapshot.trailing_sl is not None
                    else candidate_sl
                )
            elif direction == Direction.SELL and (candidate_sl - (candle.close + candle.spread)) >= cfg.min_buffer_pts:
                for p in rem_pos:
                    if candidate_sl < p.hard_sl:
                        p.hard_sl = candidate_sl
                snapshot.trailing_sl = (
                    min(snapshot.trailing_sl, candidate_sl)
                    if snapshot.trailing_sl is not None
                    else candidate_sl
                )
        return snapshot.trailing_sl

    if cfg.runner_trail_rule == RunnerTrailRule.T_CONTROL:
        # Close-triggered trailing on PROVEN same-direction Control.distal confirmed post-entry (R24.4)
        target_ctype = ControlType.RBR if direction == Direction.BUY else ControlType.DBD
        for ctrl in newly_proven_controls:
            if ctrl.control_type == target_ctype and ctrl.birth_bar > min_entry_bar:
                sl = ctrl.distal
                if snapshot.trailing_sl is None:
                    snapshot.trailing_sl = sl
                elif direction == Direction.BUY:
                    snapshot.trailing_sl = max(snapshot.trailing_sl, sl)
                else:
                    snapshot.trailing_sl = min(snapshot.trailing_sl, sl)
        return snapshot.trailing_sl

    if cfg.runner_trail_rule in (RunnerTrailRule.T_ATR_1_5, RunnerTrailRule.T_ATR_2_5):
        mult = 1.5 if cfg.runner_trail_rule == RunnerTrailRule.T_ATR_1_5 else 2.5
        if direction == Direction.BUY:
            sl = candle.high - mult * candle.atr14
            if (candle.close - sl) >= cfg.min_buffer_pts:
                for p in rem_pos:
                    if sl > p.hard_sl:
                        p.hard_sl = sl
                snapshot.trailing_sl = (
                    max(snapshot.trailing_sl, sl)
                    if snapshot.trailing_sl is not None
                    else sl
                )
        else:
            sl = (candle.low + candle.spread) + mult * candle.atr14
            if (sl - (candle.close + candle.spread)) >= cfg.min_buffer_pts:
                for p in rem_pos:
                    if sl < p.hard_sl:
                        p.hard_sl = sl
                snapshot.trailing_sl = (
                    min(snapshot.trailing_sl, sl)
                    if snapshot.trailing_sl is not None
                    else sl
                )
        return snapshot.trailing_sl

    return None


def check_reversal_guardian(
    positions: list[PositionState],
    prev_candle: Optional[Candle],
    candle: Candle,
    newly_born_control: Optional[ControlZone],
    cfg: Engine2Config,
) -> bool:
    """Check N1 (only newly born opposing DetectControl) or N2 (Engulfing/Pin Bar) when profit >= +0.5R (R24.4, R29.2)."""
    if cfg.reversal_guard_rule == ReversalGuardRule.N_NONE:
        return False
    rem_pos = [p for p in positions if p.remaining_fraction > 0.0 and p.entry_bar < candle.bar_index]
    if not rem_pos:
        return False
    if cycle_floating_r(rem_pos, candle) < 0.5:
        return False

    direction = rem_pos[0].direction

    if cfg.reversal_guard_rule == ReversalGuardRule.N1_PAC_CONTROL:
        if newly_born_control is None or newly_born_control.birth_bar != candle.bar_index:
            return False
        return (
            (direction == Direction.BUY and newly_born_control.control_type == ControlType.DBD)
            or (direction == Direction.SELL and newly_born_control.control_type == ControlType.RBR)
        )

    # N2_CANDLE_PATTERN: Engulfing or Pin Bar (wick >= 60% range)
    _, _, rng = candle_ratios(candle)
    if rng <= 0.0:
        return False
    upper_wick = candle.high - max(candle.open, candle.close)
    lower_wick = min(candle.open, candle.close) - candle.low

    if direction == Direction.BUY:
        pin_bear = (upper_wick / rng) >= cfg.pin_bar_wick_ratio and candle.close <= candle.open
        engulf_bear = (
            prev_candle is not None
            and prev_candle.close > prev_candle.open
            and candle.close < candle.open
            and candle.close < prev_candle.open
            and candle.open >= prev_candle.close
        )
        return pin_bear or engulf_bear
    else:
        pin_bull = (lower_wick / rng) >= cfg.pin_bar_wick_ratio and candle.close >= candle.open
        engulf_bull = (
            prev_candle is not None
            and prev_candle.close < prev_candle.open
            and candle.close > candle.open
            and candle.close > prev_candle.open
            and candle.open <= prev_candle.close
        )
        return pin_bull or engulf_bull
