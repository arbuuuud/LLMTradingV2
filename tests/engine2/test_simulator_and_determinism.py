"""Integration tests for 5-step simulator, Bid/Ask, Gap Open, R25 selector, & real XAUUSD Parquet smoke test."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from src.engine2.indicators import build_candles_from_polars, resample_m1_to_tf, select_daily_timeframe_r25
from src.engine2.models import Candle, Direction, Engine2Config, EntryMode, MathAnomalyError
from src.engine2.simulator import (
    Engine2Simulator,
    evaluate_wave1_zone_physics,
    run_placebo_mc_controls,
)


def test_r25_daily_selector_scale_invariant_and_causal() -> None:
    d0 = date(2025, 1, 1)
    # 10 full days D-10..D-1 + 1 short Sunday day (< 60 bars) that must be ignored
    day_map_m1 = {
        date(2024, 12, 18 + i): (1.60, 1200) for i in range(10)
    }
    day_map_m1[date(2024, 12, 29)] = (0.30, 30)  # Sunday short session -> excluded!
    day_map_m1[date(2025, 1, 1)] = (0.20, 1400)  # Future day -> excluded causally!

    chosen = select_daily_timeframe_r25({"M1": day_map_m1}, current_utc_date=d0)
    assert chosen == "M1"

    # When M1 median < 1.5x, falls back cleanly to M3 >= 1.5x
    day_map_m1_low = {date(2024, 12, 18 + i): (1.20, 1200) for i in range(10)}
    day_map_m3_ok = {date(2024, 12, 18 + i): (2.10, 1200) for i in range(10)}
    assert select_daily_timeframe_r25({"M1": day_map_m1_low, "M3": day_map_m3_ok}, d0) == "M3"


def test_real_parquet_smoke_2019_zero_range_and_2024_m1() -> None:
    pq_path = Path("data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet")
    if not pq_path.exists():
        pytest.skip("Parquet dataset not available locally")

    # Load 1 week from 2019 (contains zero-range bars) and 1 week from 2024
    lf = pl.scan_parquet(pq_path)
    df_2019 = lf.filter(
        (pl.col("timestamp").dt.year() == 2019) & (pl.col("timestamp").dt.month() == 1)
    ).head(2500).collect()
    candles_2019 = build_candles_from_polars(df_2019)
    assert len(candles_2019) == 2500
    assert any(c.high == c.low for c in candles_2019)

    sim_2019 = Engine2Simulator(Engine2Config(timeframe="M1"))
    res_2019 = sim_2019.run(candles_2019)
    assert res_2019.pivots_count > 0
    assert res_2019.controls_count > 0

    df_2024 = lf.filter(
        (pl.col("timestamp").dt.year() == 2024) & (pl.col("timestamp").dt.month() == 1)
    ).head(3000).collect()
    candles_2024 = build_candles_from_polars(df_2024)
    sim_2024 = Engine2Simulator(Engine2Config(timeframe="M1", entry_mode=EntryMode.E1_GRID))
    res_2024 = sim_2024.run(candles_2024)
    assert res_2024.pivots_count > 0
    # Verify per 1R Deployed & broker invariants on every trade
    for tr in res_2024.trades:
        assert tr.risk_deployed_r > 0.0
        assert len(tr.comment) <= 31
        if tr.direction == Direction.BUY:
            assert tr.initial_hard_sl <= tr.entry_price - 0.50 + 1e-9
            assert tr.cl_price < tr.entry_price
        else:
            assert tr.initial_hard_sl >= tr.entry_price + 0.50 - 1e-9
            assert tr.cl_price > tr.entry_price

    # Verify Wave 1 Physics + Placebo P95 & UTC M5 resampler
    w1 = evaluate_wave1_zone_physics(candles_2024, Engine2Config(timeframe="M1"))
    assert w1.total_controls > 0
    all_ctrls = list(sim_2024.control_registry.active_controls.values()) + list(
        sim_2024.control_registry.archived_controls.values()
    )
    p95 = run_placebo_mc_controls(candles_2024, all_ctrls[:30], n_mc=10, seed=42)
    assert 0.0 <= p95 <= 1.0

    df_m5 = resample_m1_to_tf(df_2024, "M5")
    assert df_m5.height < df_2024.height
    assert all(ts.minute % 5 == 0 for ts in df_m5["timestamp"].to_list()[:20])


def test_gap_limit_fill_and_worst_case_intrabars_r8_r9() -> None:
    from src.engine2.models import OrderIntent

    cfg = Engine2Config(slippage_market_pts=0.05)

    # 1. Gap Limit Fill + Fill+TP on same bar MUST NOT exit at TP until t+1 (R8 + R9)
    sim1 = Engine2Simulator(cfg)
    sim1.pending_orders.append(
        OrderIntent(
            order_id=1, cycle_id=1, control_id=1, direction=Direction.BUY,
            order_kind="LIMIT", layer_idx=1, entry_price=2605.0, cl_price=2598.0,
            hard_sl=2595.0, tp_price=2615.0, risk_slice=1.0, comment="E2_M1_1_T1_L1", created_bar=19,
        )
    )
    # Bar 20 opens at 2602.0 (Ask=2602.20 < Limit=2605.0 -> Gap Limit Fill at 2602.20!)
    # AND spikes high to 2618.0 (>= TP=2615.0) on bar 20 -> MUST stay open until bar 21!
    c20 = Candle(20, 20, 2602.0, 2618.0, 2601.5, 2610.0, 0.20, 2.0, 20)
    sim1._step_1_orders_and_positions(c20)
    assert len(sim1.open_positions) == 1
    assert sim1.open_positions[0].entry_price == pytest.approx(2602.20)
    assert len(sim1.trades) == 0

    # Bar 21 hits TP=2615.0 -> closes cleanly
    c21 = Candle(21, 21, 2610.0, 2616.0, 2609.0, 2615.5, 0.20, 2.0, 21)
    sim1._step_1_orders_and_positions(c21)
    assert len(sim1.trades) == 1
    assert sim1.trades[0].exit_reason == "TP"
    assert sim1.trades[0].exit_price == pytest.approx(2615.0)

    # 2. Fill + Hard SL on same bar -> fills then stops out at Hard SL - slippage, & cancels sibling pending!
    sim2 = Engine2Simulator(cfg)
    sim2.pending_orders.extend([
        OrderIntent(
            order_id=1, cycle_id=2, control_id=1, direction=Direction.BUY,
            order_kind="LIMIT", layer_idx=1, entry_price=2605.0, cl_price=2598.0,
            hard_sl=2595.0, tp_price=2615.0, risk_slice=0.5, comment="E2_M1_1_T1_L1", created_bar=19,
        ),
        OrderIntent(
            order_id=2, cycle_id=2, control_id=1, direction=Direction.BUY,
            order_kind="LIMIT", layer_idx=2, entry_price=2590.0, cl_price=2588.0,
            hard_sl=2585.0, tp_price=2615.0, risk_slice=0.5, comment="E2_M1_1_T1_L2", created_bar=19,
        ),
    ])
    c_crash = Candle(20, 20, 2606.0, 2606.5, 2594.0, 2600.0, 0.20, 2.0, 20)
    sim2._step_1_orders_and_positions(c_crash)
    assert len(sim2.trades) == 1
    assert sim2.trades[0].exit_reason == "HARD_SL"
    assert sim2.trades[0].exit_price == pytest.approx(2595.0 - 0.05)
    assert sim2.pending_orders == []  # Sibling L2 atomically cancelled!

    # 3. E3 MARKET_OPEN gap guard (R24.2): aborts if Open[t+1] gaps beyond CL
    sim3 = Engine2Simulator(cfg)
    sim3.pending_orders.append(
        OrderIntent(
            order_id=1, cycle_id=3, control_id=1, direction=Direction.BUY,
            order_kind="MARKET_OPEN", layer_idx=1, entry_price=2602.0, cl_price=2598.0,
            hard_sl=2595.0, tp_price=2615.0, risk_slice=1.0, comment="E2_M1_1_T1_L1", created_bar=19,
        )
    )
    c_gap_cl = Candle(20, 20, 2597.0, 2605.0, 2596.5, 2603.0, 0.20, 2.0, 20)
    sim3._step_1_orders_and_positions(c_gap_cl)
    assert sim3.open_positions == []
    assert sim3.trades == []

    # 4. LIMIT gap beyond CL / Hard SL (e.g. weekend -47pt gap): must NOT fill with negative CL distance
    sim4 = Engine2Simulator(cfg)
    sim4.pending_orders.extend([
        OrderIntent(
            order_id=1, cycle_id=4, control_id=1, direction=Direction.BUY,
            order_kind="LIMIT", layer_idx=1, entry_price=4105.0, cl_price=4096.57,
            hard_sl=4080.0, tp_price=4140.0, risk_slice=0.5, comment="E2_M1_1_T1_L1", created_bar=19,
        ),
        OrderIntent(
            order_id=2, cycle_id=4, control_id=1, direction=Direction.BUY,
            order_kind="LIMIT", layer_idx=2, entry_price=4100.0, cl_price=4096.57,
            hard_sl=4080.0, tp_price=4140.0, risk_slice=0.5, comment="E2_M1_1_T1_L2", created_bar=19,
        ),
    ])
    c_big_gap = Candle(20, 20, 4064.05, 4070.0, 4060.0, 4068.0, 1.99, 3.0, 20)
    sim4._step_1_orders_and_positions(c_big_gap)
    assert sim4.open_positions == []
    assert sim4.trades == []
    assert sim4.pending_orders == []


def test_p2_opposing_partial_converts_remaining_to_runner_and_labels_bep_sl():
    """Remaining deeper layers become runner (tp_price=None) on P2, and BEP/Trail SL exits use BEP_SL/TRAIL_SL."""
    from src.engine2.models import (
        ControlStatus,
        ControlType,
        ControlZone,
        CycleSnapshot,
        OppActionRule,
        OppFilterRule,
        PositionState,
        TPMode,
    )

    cfg = Engine2Config(
        tp_mode=TPMode.TP_50_RUNNER,
        opp_filter_rule=OppFilterRule.O1_PROVEN,
        opp_action_rule=OppActionRule.P2_PARTIAL_BEP,
        bep_offset_pts=0.15,
        min_buffer_pts=0.50,
    )
    sim = Engine2Simulator(cfg)
    sim.snapshots[Direction.BUY] = CycleSnapshot(
        cycle_id=1,
        direction=Direction.BUY,
        anchor_control_id=10,
        touch_number=1,
        floor_point=2600.0,
        roof_point=2620.0,
        area_width=20.0,
        cl_price=2598.5,
        hard_sl_anchor=2590.0,
        tp50=2610.0,
        tp75=2615.0,
        created_bar=10,
        total_layers=2,
        risk_slice_per_layer=0.5,
    )
    sim.open_positions = [
        PositionState(
            position_id=1, cycle_id=1, control_id=10, direction=Direction.BUY,
            layer_idx=1, entry_bar=11, entry_price=2604.0, cl_price=2598.5,
            initial_hard_sl=2590.0, hard_sl=2590.0, tp_price=2610.0,
            initial_risk_slice=0.5, remaining_fraction=1.0, comment="E2_M1_10_T1_L1",
        ),
        PositionState(
            position_id=2, cycle_id=1, control_id=10, direction=Direction.BUY,
            layer_idx=2, entry_bar=11, entry_price=2602.0, cl_price=2598.5,
            initial_hard_sl=2590.0, hard_sl=2590.0, tp_price=2610.0,
            initial_risk_slice=0.5, remaining_fraction=1.0, comment="E2_M1_10_T1_L2",
        ),
    ]
    sim.control_registry.active_controls[20] = ControlZone(
        control_id=20, control_type=ControlType.DBD, birth_bar=12, birth_minute=12,
        leg_in_bar=9, base_start_bar=10, base_end_bar=11, leg_out_bar=12,
        proximal=2608.0, distal=2611.0, base_width=3.0, atr_birth=2.0,
        status=ControlStatus.PROVEN, point=2611.0,
    )
    # Bar 13 touches opposing DBD@2608.0 while close=2606.0 (safely > BEP 2602.15 + 0.50)
    c13 = Candle(13, 13, 2605.0, 2608.2, 2604.5, 2606.0, 0.20, 2.0, 13)
    sim._step_1_orders_and_positions(c13)
    # L1 closed at opposing partial, L2 remains as runner with BEP SL & tp_price=None
    assert len(sim.trades) == 1
    assert sim.trades[0].layer_idx == 1
    assert sim.trades[0].exit_reason == "OPPOSING_PARTIAL"
    assert len(sim.open_positions) == 1
    rem_l2 = sim.open_positions[0]
    assert rem_l2.layer_idx == 2
    assert rem_l2.partial_taken is True
    assert rem_l2.tp_price is None
    assert rem_l2.bep_moved is True
    assert rem_l2.hard_sl == pytest.approx(2602.15)

    # Bar 14 sweeps BEP SL -> exit_reason must be BEP_SL, not HARD_SL
    c14 = Candle(14, 14, 2606.0, 2606.5, 2601.5, 2603.0, 0.20, 2.0, 14)
    sim._step_1_orders_and_positions(c14)
    assert len(sim.trades) == 2
    assert sim.trades[1].exit_reason == "BEP_SL"


def test_p2_opposing_partial_preserves_fixed_tp_in_non_runner_mode() -> None:
    """Under fixed TP_50 with 3 layers, partially closed L2 and untouched L3 must both keep tp_price."""
    from src.engine2.models import (
        ControlStatus,
        ControlType,
        ControlZone,
        CycleSnapshot,
        OppActionRule,
        OppFilterRule,
        PositionState,
        TPMode,
    )

    cfg = Engine2Config(
        tp_mode=TPMode.TP_50,
        opp_filter_rule=OppFilterRule.O1_PROVEN,
        opp_action_rule=OppActionRule.P2_PARTIAL_BEP,
        bep_offset_pts=0.15,
        min_buffer_pts=0.50,
    )
    sim = Engine2Simulator(cfg)
    snap = CycleSnapshot(
        cycle_id=1,
        direction=Direction.BUY,
        anchor_control_id=10,
        touch_number=1,
        floor_point=2600.0,
        roof_point=2620.0,
        area_width=20.0,
        cl_price=2598.5,
        hard_sl_anchor=2590.0,
        tp50=2610.0,
        tp75=2615.0,
        created_bar=10,
        total_layers=3,
        risk_slice_per_layer=1.0 / 3.0,
    )
    sim.snapshots[Direction.BUY] = snap
    sim.open_positions = [
        PositionState(
            position_id=1, cycle_id=1, control_id=10, direction=Direction.BUY,
            layer_idx=1, entry_bar=11, entry_price=2604.0, cl_price=2598.5,
            initial_hard_sl=2590.0, hard_sl=2590.0, tp_price=2610.0,
            initial_risk_slice=1.0 / 3.0, remaining_fraction=1.0, comment="E2_M1_10_T1_L1",
        ),
        PositionState(
            position_id=2, cycle_id=1, control_id=10, direction=Direction.BUY,
            layer_idx=2, entry_bar=11, entry_price=2602.5, cl_price=2598.5,
            initial_hard_sl=2590.0, hard_sl=2590.0, tp_price=2610.0,
            initial_risk_slice=1.0 / 3.0, remaining_fraction=1.0, comment="E2_M1_10_T1_L2",
        ),
        PositionState(
            position_id=3, cycle_id=1, control_id=10, direction=Direction.BUY,
            layer_idx=3, entry_bar=11, entry_price=2601.0, cl_price=2598.5,
            initial_hard_sl=2590.0, hard_sl=2590.0, tp_price=2610.0,
            initial_risk_slice=1.0 / 3.0, remaining_fraction=1.0, comment="E2_M1_10_T1_L3",
        ),
    ]
    sim.control_registry.active_controls[20] = ControlZone(
        control_id=20, control_type=ControlType.DBD, birth_bar=12, birth_minute=12,
        leg_in_bar=9, base_start_bar=10, base_end_bar=11, leg_out_bar=12,
        proximal=2608.0, distal=2611.0, base_width=3.0, atr_birth=2.0,
        status=ControlStatus.PROVEN, point=2611.0,
    )

    c13 = Candle(13, 13, 2605.0, 2608.2, 2604.5, 2606.0, 0.20, 2.0, 13)
    sim._step_1_orders_and_positions(c13)

    assert snap.runner_mode is False
    rem_by_layer = {p.layer_idx: p for p in sim.open_positions}
    assert sorted(rem_by_layer.keys()) == [2, 3]
    assert rem_by_layer[2].remaining_fraction == pytest.approx(0.5)
    assert rem_by_layer[2].tp_price == pytest.approx(2610.0)
    assert rem_by_layer[3].remaining_fraction == pytest.approx(1.0)
    assert rem_by_layer[3].tp_price == pytest.approx(2610.0)

    c14 = Candle(14, 14, 2606.0, 2610.5, 2605.5, 2610.2, 0.20, 2.0, 14)
    sim._step_1_orders_and_positions(c14)
    assert sim.open_positions == []
    assert [tr.exit_reason for tr in sim.trades if tr.layer_idx in (2, 3) and tr.exit_bar == 14] == ["TP", "TP"]


def test_eval_touch_horizon_is_strictly_causal_no_touch_bar_lookahead() -> None:
    """Pre-touch High/Low on touch_bar must NOT count as a bounce; only touch_bar+1.. may bounce."""
    from src.engine2.models import ControlStatus, ControlType, ControlZone
    from src.engine2.simulator import _eval_touch_horizon

    ctrl = ControlZone(
        control_id=1,
        control_type=ControlType.RBR,
        birth_bar=1,
        birth_minute=1,
        leg_in_bar=0,
        base_start_bar=0,
        base_end_bar=1,
        leg_out_bar=1,
        proximal=2600.0,
        distal=2598.0,
        base_width=2.0,
        atr_birth=2.0,
        status=ControlStatus.PROVEN,
        point=2598.0,
    )
    # Bar 0 (touch_bar=0): opened high at 2605, fell to touch proximal=2600, closed 2599.5 (above distal=2598)
    # Bar 1: immediately breaks close=2597.5 < distal=2598.0 without bouncing.
    candles = [
        Candle(0, 0, 2604.0, 2605.0, 2599.5, 2599.5, 0.20, 2.0, 0),
        Candle(1, 1, 2599.5, 2599.8, 2597.0, 2597.5, 0.20, 2.0, 1),
    ]
    won_1b, won_1a = _eval_touch_horizon(candles, ctrl, touch_bar=0, boundary=2598.0, max_horizon_bars=10)
    assert won_1b is False
    assert won_1a is False

    # If Bar 1 genuinely bounces +2.5 >= target_1b=2.0 and >= base_width=2.0, both must pass.
    candles_bounce = [
        Candle(0, 0, 2604.0, 2605.0, 2599.5, 2599.5, 0.20, 2.0, 0),
        Candle(1, 1, 2599.5, 2602.5, 2599.0, 2602.0, 0.20, 2.0, 1),
    ]
    won_1b_ok, won_1a_ok = _eval_touch_horizon(
        candles_bounce, ctrl, touch_bar=0, boundary=2598.0, max_horizon_bars=10
    )
    assert won_1b_ok is True
    assert won_1a_ok is True




