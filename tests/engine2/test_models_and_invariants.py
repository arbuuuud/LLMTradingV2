"""Unit tests for Engine 2 broker order invariants, MT5 comments, and R6/R18/R30 width guards."""

from __future__ import annotations

import pytest

from src.engine2.models import (
    CLRule,
    Candle,
    ControlStatus,
    ControlType,
    ControlZone,
    Direction,
    Engine2Config,
    MathAnomalyError,
    compute_r_multiple,
    format_mt5_comment,
    validate_broker_order_invariant,
)
from src.engine2.trading_area import build_cycle_orders, build_trading_area


def _make_zone(
    cid: int,
    ctype: ControlType,
    proximal: float,
    distal: float,
    point: float | None = None,
) -> ControlZone:
    return ControlZone(
        control_id=cid,
        control_type=ctype,
        birth_bar=20,
        birth_minute=20,
        leg_in_bar=17,
        base_start_bar=18,
        base_end_bar=19,
        leg_out_bar=20,
        proximal=proximal,
        distal=distal,
        base_width=abs(proximal - distal),
        atr_birth=2.0,
        status=ControlStatus.PROVEN,
        point=point if point is not None else distal,
    )


def test_inverted_sl_and_tp_raise_math_anomaly_no_silent_fallback() -> None:
    with pytest.raises(MathAnomalyError, match="Inverted/invalid BUY SL"):
        validate_broker_order_invariant(Direction.BUY, entry=2600.0, sl=2600.5, tp=2610.0)

    with pytest.raises(MathAnomalyError, match="Inverted/invalid BUY SL"):
        validate_broker_order_invariant(Direction.BUY, entry=2600.0, sl=2599.6, tp=2610.0)

    with pytest.raises(MathAnomalyError, match="Inverted/invalid SELL SL"):
        validate_broker_order_invariant(Direction.SELL, entry=2600.0, sl=2599.5, tp=2590.0)

    with pytest.raises(MathAnomalyError, match="Inverted/invalid BUY TP"):
        validate_broker_order_invariant(Direction.BUY, entry=2600.0, sl=2595.0, tp=2600.2)

    with pytest.raises(MathAnomalyError, match="Non-positive CL risk distance"):
        compute_r_multiple(Direction.BUY, entry=2600.0, cl_price=2600.0, exit_price=2605.0)

    with pytest.raises(MathAnomalyError, match="Non-positive CL risk distance"):
        compute_r_multiple(Direction.BUY, entry=2600.0, cl_price=2601.0, exit_price=2605.0)

    # Valid order passes cleanly
    validate_broker_order_invariant(Direction.BUY, entry=2600.0, sl=2599.0, tp=2601.0)
    assert compute_r_multiple(Direction.BUY, 2600.0, 2598.0, 2604.0, risk_slice=0.25) == pytest.approx(0.50)


def test_mt5_comment_limit_31_chars() -> None:
    c1 = format_mt5_comment("M1", 42, 1, 1)
    assert c1 == "E2_M1_42_T1_L1"
    assert len(c1) <= 31

    c_long = format_mt5_comment("M30", 1234567890123456789012345, 99, 4)
    assert len(c_long) <= 31


def test_r6_inversion_and_r30_1_narrow_cl_base20_protection() -> None:
    cfg = Engine2Config(cl_rule=CLRule.CL_BASE_20)
    # Inverted Floor.point >= Roof.point -> INVALID
    f_inv = _make_zone(1, ControlType.RBR, proximal=2612.0, distal=2610.0)
    r_inv = _make_zone(2, ControlType.DBD, proximal=2608.0, distal=2610.0)
    area_inv = build_trading_area(25, f_inv, r_inv, None, None, spread=0.30, cfg=cfg)
    assert area_inv is not None
    assert not area_inv.is_valid
    assert area_inv.invalid_reason == "INVERTED_POINTS"

    # R30.1: Narrow BaseWidth ($0.15) with CL_BASE_20 -> CL only $0.03 below L4 (0%) < 0.50 pt!
    f_narrow = _make_zone(1, ControlType.RBR, proximal=2600.15, distal=2600.00)
    r_wide = _make_zone(2, ControlType.DBD, proximal=2610.00, distal=2612.00)
    area = build_trading_area(25, f_narrow, r_wide, None, None, spread=0.30, cfg=cfg)
    assert area is not None and area.is_valid
    candle = Candle(
        bar_index=25,
        timestamp_ns=25 * 60_000_000_000,
        open=2605.0,
        high=2605.5,
        low=2604.5,
        close=2605.0,
        spread=0.30,
        atr14=2.0,
        minute_epoch=25,
    )
    oid = 1
    snap, orders = build_cycle_orders(
        area, Direction.BUY, candle, cycle_id=1, next_order_id=lambda: oid, cfg=cfg
    )
    assert snap is None
    assert orders == []
