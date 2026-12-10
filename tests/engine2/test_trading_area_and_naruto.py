"""Unit tests for Snapshot Siklus, R10 Opsi B, Live Opposing Control, P2 partial+BEP, & N1."""

from __future__ import annotations

import pytest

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
    PositionState,
    R10Rule,
    ReversalGuardRule,
)
from src.engine2.naruto import (
    apply_bep_to_remaining_positions,
    check_reversal_guardian,
    compute_micro_lot_partial_tickets,
    find_live_opposing_control,
    plan_p2_partial_close_fractions,
)
from src.engine2.trading_area import should_cancel_pending_on_layer_change


def _pos(pid: int, layer: int, entry: float, cl: float = 2595.0, sl: float = 2590.0) -> PositionState:
    return PositionState(
        position_id=pid,
        cycle_id=1,
        control_id=10,
        direction=Direction.BUY,
        layer_idx=layer,
        entry_bar=10,
        entry_price=entry,
        cl_price=cl,
        initial_hard_sl=sl,
        hard_sl=sl,
        tp_price=2620.0,
        initial_risk_slice=0.25,
        remaining_fraction=1.0,
        comment=f"E2_M1_10_T1_L{layer}",
    )


def _dbd(cid: int, birth: int, prox: float, dist: float, status: ControlStatus = ControlStatus.PROVEN) -> ControlZone:
    return ControlZone(
        control_id=cid,
        control_type=ControlType.DBD,
        birth_bar=birth,
        birth_minute=birth,
        leg_in_bar=birth - 2,
        base_start_bar=birth - 1,
        base_end_bar=birth - 1,
        leg_out_bar=birth,
        proximal=prox,
        distal=dist,
        base_width=abs(dist - prox),
        atr_birth=2.0,
        status=status,
        point=dist,
    )


def test_r10_opsi_b_and_r29_1_trigger_only_on_newly_proven_shift() -> None:
    snap = CycleSnapshot(
        cycle_id=1,
        direction=Direction.BUY,
        anchor_control_id=10,
        touch_number=1,
        floor_point=2600.0,
        roof_point=2640.0,
        area_width=40.0,
        cl_price=2597.0,
        hard_sl_anchor=2580.0,
        tp50=2620.0,
        tp75=2630.0,
        created_bar=15,
        total_layers=4,
        risk_slice_per_layer=0.25,
    )
    cfg_b = Engine2Config(r10_rule=R10Rule.R10_B_CANCEL_ON_NEW_PROVEN)
    new_ctrl = ControlZone(
        control_id=11, control_type=ControlType.RBR, birth_bar=16, birth_minute=16,
        leg_in_bar=14, base_start_bar=15, base_end_bar=15, leg_out_bar=16,
        proximal=2605.0, distal=2603.0, base_width=2.0, atr_birth=2.0,
        status=ControlStatus.PROVEN, point=2603.0,
    )
    # Must NOT cancel if control_id=11 was already proven earlier (not in newly_proven_ids)
    assert should_cancel_pending_on_layer_change(1, snap, new_ctrl, set(), cfg_b) is False
    # MUST cancel when newly PROVEN control replaced [0]
    assert should_cancel_pending_on_layer_change(1, snap, new_ctrl, {11}, cfg_b) is True


def test_p2_shallowest_first_and_directional_bep_guard_r24_3_r30_2() -> None:
    # L1 (2605.0 shallowest near 50%), L2 (2602.5), L3 (2600.0 deepest)
    positions = [_pos(3, layer=3, entry=2600.0), _pos(1, layer=1, entry=2605.0), _pos(2, layer=2, entry=2602.5)]
    plan = plan_p2_partial_close_fractions(positions)
    # 50% of 3.0 = 1.5 -> closes 100% of L1 (1.0) + 50% of L2 (0.5)
    assert [(p.layer_idx, frac) for p, frac in plan] == [(1, 1.0), (2, 0.5)]
    for p, frac in plan:
        p.remaining_fraction -= frac

    # Remaining avg BEP = (2602.5*0.5 + 2600.0*1.0) / 1.5 = 2600.8333 -> +0.15 = 2600.9833
    c_too_close = Candle(20, 20, 2601.0, 2601.3, 2600.8, 2601.2, 0.25, 2.0, 20)
    assert apply_bep_to_remaining_positions(positions, c_too_close, Engine2Config()) is None

    # Even worse: price BELOW bep_sl (abs() would falsely pass, directional MUST reject!)
    c_loss_side = Candle(21, 21, 2599.5, 2599.8, 2599.0, 2599.2, 0.25, 2.0, 21)
    assert apply_bep_to_remaining_positions(positions, c_loss_side, Engine2Config()) is None

    # Safe profit side: Bid 2603.0 - 2600.9833 >= 0.50 -> shifts SL cleanly
    c_safe = Candle(22, 22, 2602.0, 2603.5, 2601.8, 2603.0, 0.25, 2.0, 22)
    bep_sl = apply_bep_to_remaining_positions(positions, c_safe, Engine2Config())
    assert bep_sl == pytest.approx(2600.9833333, rel=1e-5)
    assert positions[0].hard_sl == pytest.approx(bep_sl)

    # R30.2 micro-lot 0.01 rounding
    micro = compute_micro_lot_partial_tickets([(101, 0.01), (102, 0.01)], lot_step=0.01)
    assert micro == [(101, 0.01)]


def test_live_opposing_and_n1_pac_only_when_profit_ge_0_5r() -> None:
    cfg = Engine2Config(
        opp_filter_rule=OppFilterRule.O1_PROVEN,
        opp_action_rule=OppActionRule.P2_PARTIAL_BEP,
        reversal_guard_rule=ReversalGuardRule.N1_PAC_CONTROL,
    )
    pos = [_pos(1, 1, entry=2600.0, cl=2596.0)]  # 1R = 4.0 pt * 0.25 slice = 0.25R? Wait: floating R = (pnl/risk)*0.25
    pos[0].initial_risk_slice = 1.0
    live_opp = _dbd(50, birth=15, prox=2603.0, dist=2605.0, status=ControlStatus.PROVEN)
    candle_touch = Candle(20, 20, 2601.5, 2603.2, 2601.4, 2602.5, 0.25, 2.0, 20)

    found = find_live_opposing_control(pos, {50: live_opp}, candle_touch, 0, cfg)
    assert found is not None and found.control_id == 50

    # N1 ignores control born on earlier bar; triggers ONLY when new opposing Control born at bar 20 & profit >= 0.5R
    new_dbd = _dbd(51, birth=20, prox=2602.0, dist=2604.0, status=ControlStatus.CANDIDATE)
    assert check_reversal_guardian(pos, None, candle_touch, new_dbd, cfg) is True
    candle_low_prof = Candle(20, 20, 2600.5, 2601.2, 2600.2, 2601.0, 0.25, 2.0, 20)
    assert check_reversal_guardian(pos, None, candle_low_prof, new_dbd, cfg) is False
