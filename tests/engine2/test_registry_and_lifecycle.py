"""Unit tests for ControlRegistry, R17.1+R22.4 proving_pivot, R1/R4 reset, Max Touch, & R23.3 sorting."""

from __future__ import annotations

import pytest

from src.engine2.models import (
    Candle,
    CloselyFiboRule,
    ControlStatus,
    ControlType,
    ControlZone,
    Engine2Config,
    FiboFilterRule,
    LayerShiftRule,
    NearMissRule,
    Pivot,
    ResetRule,
)
from src.engine2.registry import ControlRegistry, PivotRegistry


def _c(idx: int, o: float, h: float, l: float, cl: float, spread: float = 0.25, atr: float = 2.0) -> Candle:
    return Candle(
        bar_index=idx,
        timestamp_ns=idx * 60_000_000_000,
        open=o,
        high=h,
        low=l,
        close=cl,
        spread=spread,
        atr14=atr,
        minute_epoch=idx,
    )


def _rbr(cid: int, birth: int, prox: float, dist: float, birth_min: int | None = None) -> ControlZone:
    return ControlZone(
        control_id=cid,
        control_type=ControlType.RBR,
        birth_bar=birth,
        birth_minute=birth_min if birth_min is not None else birth,
        leg_in_bar=birth - 2,
        base_start_bar=birth - 1,
        base_end_bar=birth - 1,
        leg_out_bar=birth,
        proximal=prox,
        distal=dist,
        base_width=abs(prox - dist),
        atr_birth=2.0,
        status=ControlStatus.CANDIDATE,
        point=dist,
    )


def test_r22_4_rejects_out_of_zone_proving_pivot_plus_8_atr() -> None:
    cfg = Engine2Config(near_miss_rule=NearMissRule.M1_STRICT_OVERLAP, reset_rule=ResetRule.R1)
    preg = PivotRegistry()
    creg = ControlRegistry()
    ctrl = _rbr(1, birth=100, prox=2600.0, dist=2598.0)
    creg.add_control(ctrl, preg, cfg)

    # Bar 101 touches zone -> in_zone=True, touch=1
    creg.step_visit_state_machine(_c(101, 2601.0, 2601.5, 2599.2, 2600.2), [], lambda _: 0, cfg)
    assert ctrl.in_zone is True and ctrl.last_touch_bar == 101

    # Bar 102 exits fully above proximal via R1 -> in_zone=False
    creg.step_visit_state_machine(_c(102, 2600.5, 2604.0, 2600.3, 2603.5), [], lambda _: 0, cfg)
    assert ctrl.in_zone is False

    # Bar 125 forms a Pivot Low +8 ATR above zone (2616.0) -> MUST NOT promote CANDIDATE!
    far_pivot = Pivot(
        pivot_id=10,
        direction="LOW",
        c_ext_bar=123,
        c0_bar=125,
        price=2616.0,
        c_ext_open=2617.0,
        c_ext_close=2616.5,
        c_ext_high=2618.0,
        c_ext_low=2616.0,
        jalur="A",
        pattern="A_STRICT",
        atr_at_c0=2.0,
    )
    promoted = creg.step_promote_proven([far_pivot], _c(125, 2617.0, 2619.0, 2616.5, 2618.5), cfg)
    assert promoted == []
    assert ctrl.status == ControlStatus.CANDIDATE

    # Now a real Pivot Low formed at bar 101 (during active visit) promotes it!
    valid_pivot = Pivot(
        pivot_id=11,
        direction="LOW",
        c_ext_bar=101,
        c0_bar=103,
        price=2599.2,
        c_ext_open=2601.0,
        c_ext_close=2600.2,
        c_ext_high=2601.5,
        c_ext_low=2599.2,
        jalur="A",
        pattern="A_STRICT",
        atr_at_c0=2.0,
    )
    promoted2 = creg.step_promote_proven([valid_pivot], _c(103, 2603.5, 2605.0, 2603.0, 2604.8), cfg)
    assert len(promoted2) == 1
    assert ctrl.status == ControlStatus.PROVEN


def test_r1_bounce_side_only_and_max_touch_state_expiry() -> None:
    cfg = Engine2Config(reset_rule=ResetRule.R1, max_touch=2)
    preg = PivotRegistry()
    creg = ControlRegistry()
    ctrl = _rbr(1, birth=10, prox=2600.0, dist=2598.0)
    ctrl.status = ControlStatus.PROVEN
    creg.add_control(ctrl, preg, cfg)

    # Touch #1
    creg.step_visit_state_machine(_c(11, 2601.0, 2601.2, 2599.0, 2599.5), [], lambda _: 0, cfg)
    assert ctrl.physical_touch == 1 and ctrl.in_zone is True

    # Bar 12 dips BELOW distal (drawdown while active [0] before CL): R1 MUST NOT reset in_zone!
    creg.step_visit_state_machine(_c(12, 2599.5, 2599.8, 2597.2, 2597.6), [], lambda _: 0, cfg)
    assert ctrl.in_zone is True and ctrl.physical_touch == 1

    # Bar 13 bounces above proximal -> R1 resets in_zone=False
    creg.step_visit_state_machine(_c(13, 2598.5, 2602.0, 2600.2, 2601.8), [], lambda _: 0, cfg)
    assert ctrl.in_zone is False

    # Touch #2 with 1 open position: bar 14 touches, bar 15 exits while pos still open -> still PROVEN!
    creg.step_visit_state_machine(_c(14, 2601.0, 2601.2, 2599.0, 2600.2), [], lambda _: 1, cfg)
    assert ctrl.physical_touch == 2
    creg.step_visit_state_machine(_c(15, 2600.5, 2604.0, 2600.3, 2603.5), [], lambda _: 1, cfg)
    assert ctrl.in_zone is False
    assert ctrl.status == ControlStatus.PROVEN

    # Later at bar 16 position closes (open_positions == 0) -> state condition immediately expires it!
    creg.step_early_expiry(_c(16, 2603.5, 2605.0, 2603.0, 2604.5), 1, None, 2595.0, None, lambda _: 0, cfg)
    assert ctrl.status == ControlStatus.EXPIRED
    assert ctrl.expired_reason == "MAX_TOUCH_EXPIRED"


def test_r4_anti_double_count_and_r23_3_layer_sort_and_k4_d2() -> None:
    cfg = Engine2Config(reset_rule=ResetRule.R4, max_touch=3, layer_shift_rule=LayerShiftRule.K4_D2_ANCHOR)
    preg = PivotRegistry()
    creg = ControlRegistry()
    c_old = _rbr(1, birth=10, prox=2600.0, dist=2598.0)
    c_old.status = ControlStatus.PROVEN
    c_new = _rbr(2, birth=20, prox=2604.0, dist=2602.0)
    c_new.status = ControlStatus.PROVEN
    creg.add_control(c_old, preg, cfg)
    creg.add_control(c_new, preg, cfg)

    # Touch c_old at bar 21 -> R4 confirms pivot at c0=22 -> bar 23 closes > proximal AND dips <= proximal
    # R4 resets in_zone=False at bar 23 and blocks double-count touch on bar 23 (ready at bar 24)
    creg.step_visit_state_machine(_c(21, 2601.0, 2601.5, 2599.2, 2599.8), [], lambda _: 0, cfg)
    piv = Pivot(
        pivot_id=1, direction="LOW", c_ext_bar=21, c0_bar=22, price=2599.2,
        c_ext_open=2601.0, c_ext_close=2599.8, c_ext_high=2601.5, c_ext_low=2599.2,
        jalur="A", pattern="A_STRICT", atr_at_c0=2.0,
    )
    creg.step_visit_state_machine(_c(22, 2599.8, 2601.0, 2599.5, 2600.8), [piv], lambda _: 0, cfg)
    creg.step_visit_state_machine(_c(23, 2600.0, 2602.0, 2599.6, 2601.5), [], lambda _: 0, cfg)
    assert c_old.in_zone is False
    assert c_old.physical_touch == 1  # NO double-count on bar 23!

    # R23.3 + K4-D2 Anchor-Until-Expired keeps c_old as Floor[0] when prev_floor_0_id=1
    f0, f1, _, _ = creg.select_layers(2606.0, 2.0, prev_floor_0_id=1, prev_roof_0_id=None, floor_open_positions=0, roof_open_positions=0, cfg=cfg)
    assert f0 is not None and f0.control_id == 1
    assert f1 is not None and f1.control_id == 2

    # Under K4-D1 Adaptive, highest proximal (c_new=2604.0) wins Floor[0]
    cfg_adapt = Engine2Config(layer_shift_rule=LayerShiftRule.K4_D1_ADAPTIVE)
    f0_a, f1_a, _, _ = creg.select_layers(2606.0, 2.0, prev_floor_0_id=1, prev_roof_0_id=None, floor_open_positions=0, roof_open_positions=0, cfg=cfg_adapt)
    assert f0_a is not None and f0_a.control_id == 2
    assert f1_a is not None and f1_a.control_id == 1


def test_k4_e_fibo_discount_premium_and_k4_b_age_minutes() -> None:
    cfg = Engine2Config(fibo_filter_rule=FiboFilterRule.F_618_ONLY)
    preg = PivotRegistry()
    preg.add_pivots([
        Pivot(1, "LOW", 10, 12, 2600.0, 2601.0, 2600.5, 2602.0, 2600.0, "A", "A_STRICT", 2.0),
        Pivot(2, "HIGH", 15, 17, 2620.0, 2619.0, 2619.5, 2620.0, 2618.0, "A", "A_STRICT", 2.0),
    ])
    creg = ControlRegistry()
    # Discount depth = (2620 - 2606) / 20 = 0.70 >= 0.618 -> PASS
    c_deep = _rbr(1, birth=20, prox=2606.0, dist=2604.0, birth_min=100)
    # Expensive RBR near top: (2620 - 2616) / 20 = 0.20 < 0.618 -> FAIL
    c_high = _rbr(2, birth=21, prox=2616.0, dist=2614.0, birth_min=105)
    creg.add_control(c_deep, preg, cfg)
    creg.add_control(c_high, preg, cfg)

    assert c_deep.fibo_depth == pytest.approx(0.70)
    assert c_high.fibo_depth == pytest.approx(0.20)
    assert c_deep.age_minutes(250) == 150  # R26.1 absolute minutes

    c_deep.status = ControlStatus.PROVEN
    c_high.status = ControlStatus.PROVEN
    f0, f1, _, _ = creg.select_layers(2622.0, 2.0, None, None, 0, 0, cfg)
    assert f0 is not None and f0.control_id == 1
    assert f1 is None


def test_closely_fibo_distance_and_intervening_control_guard() -> None:
    """Verify Closely measures (prior_pivot vs distal)/span and never hijacks across an active control."""
    preg = PivotRegistry()
    # Swing span = 2620.0 - 2600.0 = 20.0
    preg.add_pivots([
        Pivot(1, "LOW", 5, 7, 2600.0, 2601.0, 2600.5, 2602.0, 2600.0, "A", "A_STRICT", 2.0),
        Pivot(2, "HIGH", 10, 12, 2620.0, 2619.0, 2619.5, 2620.0, 2618.0, "A", "A_STRICT", 2.0),
    ])

    # Case 1: DBD distal=2618.0 is close to swing high 2620.0 -> depth = (2620 - 2618) / 20 = 0.10 <= 0.236
    cfg_20 = Engine2Config(enable_closely=True, closely_fibo_rule=CloselyFiboRule.K4_F20_236)
    creg = ControlRegistry()
    c_near = ControlZone(
        control_id=1, control_type=ControlType.DBD, birth_bar=15, birth_minute=15,
        leg_in_bar=12, base_start_bar=13, base_end_bar=14, leg_out_bar=15,
        proximal=2616.5, distal=2618.0, base_width=1.5, atr_birth=2.0, point=2618.0,
    )
    creg.add_control(c_near, preg, cfg_20)
    assert c_near.closely_fibo_depth == pytest.approx(0.10)
    assert c_near.has_extreme_swing_close is True
    assert c_near.point == 2620.0

    # Case 2: Second DBD below c_near (distal=2614.0) is blocked BOTH by depth 0.30 > 0.236
    # AND by intervening c_near (2614.0 < 2618.0 < 2620.0) even under K4_F0_OFF!
    c_far = ControlZone(
        control_id=2, control_type=ControlType.DBD, birth_bar=17, birth_minute=17,
        leg_in_bar=15, base_start_bar=16, base_end_bar=16, leg_out_bar=17,
        proximal=2612.5, distal=2614.0, base_width=1.5, atr_birth=2.0, point=2614.0,
    )
    creg.add_control(c_far, preg, Engine2Config(enable_closely=True, closely_fibo_rule=CloselyFiboRule.K4_F0_OFF))
    assert c_far.has_extreme_swing_close is False
    assert c_far.point == 2614.0


def test_proving_pivot_requires_close_outside_proximal_and_invalidates_swept_pending() -> None:
    """Wide DBD: pivot formed while still closing inside [proximal..distal] stays CANDIDATE until close < proximal."""
    cfg = Engine2Config(near_miss_rule=NearMissRule.M1_STRICT_OVERLAP, reset_rule=ResetRule.R1)
    preg = PivotRegistry()
    creg = ControlRegistry()
    dbd = ControlZone(
        control_id=1,
        control_type=ControlType.DBD,
        birth_bar=10,
        birth_minute=10,
        leg_in_bar=8,
        base_start_bar=9,
        base_end_bar=9,
        leg_out_bar=10,
        proximal=2600.0,
        distal=2606.0,
        base_width=6.0,
        atr_birth=2.0,
        status=ControlStatus.CANDIDATE,
        point=2606.0,
    )
    creg.add_control(dbd, preg, cfg)

    # Bar 11 touches wide DBD and peaks at 2604.0
    creg.step_visit_state_machine(_c(11, 2599.5, 2604.0, 2599.0, 2603.2), [], lambda _: 0, cfg)
    # Bar 13 confirms Pivot HIGH (c_ext=11 @ 2604.0), but close=2601.5 is STILL inside [2600..2606]!
    piv1 = Pivot(
        pivot_id=1, direction="HIGH", c_ext_bar=11, c0_bar=13, price=2604.0,
        c_ext_open=2599.5, c_ext_close=2603.2, c_ext_high=2604.0, c_ext_low=2599.0,
        jalur="A", pattern="A_STRICT", atr_at_c0=2.0,
    )
    creg.step_visit_state_machine(_c(13, 2602.5, 2602.8, 2601.0, 2601.5), [], lambda _: 0, cfg)
    promoted = creg.step_promote_proven([piv1], _c(13, 2602.5, 2602.8, 2601.0, 2601.5), cfg)
    assert promoted == []
    assert dbd.status == ControlStatus.CANDIDATE
    assert dbd.pending_proving_pivot_id == 1

    # Bar 14 closes BELOW proximal (2599.4 < 2600.0) without breaking 2604.0 -> now promoted PROVEN!
    c14 = _c(14, 2601.5, 2602.0, 2599.0, 2599.4)
    creg.step_visit_state_machine(c14, [], lambda _: 0, cfg)
    promoted2 = creg.step_promote_proven([], c14, cfg)
    assert len(promoted2) == 1
    assert dbd.status == ControlStatus.PROVEN
    assert dbd.proving_pivot_id == 1
    assert dbd.proving_bar == 14
    assert dbd.pending_proving_pivot_id is None

    # Scenario B: Pending pivot is swept above c_ext BEFORE closing outside proximal -> cleared, not promoted!
    creg2 = ControlRegistry()
    dbd2 = ControlZone(
        control_id=2,
        control_type=ControlType.DBD,
        birth_bar=20,
        birth_minute=20,
        leg_in_bar=18,
        base_start_bar=19,
        base_end_bar=19,
        leg_out_bar=20,
        proximal=2600.0,
        distal=2606.0,
        base_width=6.0,
        atr_birth=2.0,
        status=ControlStatus.CANDIDATE,
        point=2606.0,
    )
    creg2.add_control(dbd2, preg, cfg)
    creg2.step_visit_state_machine(_c(21, 2599.5, 2603.0, 2599.0, 2602.2), [], lambda _: 0, cfg)
    piv2 = Pivot(
        pivot_id=2, direction="HIGH", c_ext_bar=21, c0_bar=23, price=2603.0,
        c_ext_open=2599.5, c_ext_close=2602.2, c_ext_high=2603.0, c_ext_low=2599.0,
        jalur="A", pattern="A_STRICT", atr_at_c0=2.0,
    )
    c23 = _c(23, 2602.0, 2602.2, 2600.8, 2601.0)
    creg2.step_visit_state_machine(c23, [], lambda _: 0, cfg)
    creg2.step_promote_proven([piv2], c23, cfg)
    assert dbd2.pending_proving_pivot_id == 2

    # Bar 24 spikes to 2604.5 (> 2603.0!) and then drops below proximal without a new pivot -> must NOT promote on old piv2
    c24 = _c(24, 2601.0, 2604.5, 2598.5, 2599.0)
    creg2.step_visit_state_machine(c24, [], lambda _: 0, cfg)
    promoted3 = creg2.step_promote_proven([], c24, cfg)
    assert promoted3 == []
    assert dbd2.status == ControlStatus.CANDIDATE
    assert dbd2.pending_proving_pivot_id is None


