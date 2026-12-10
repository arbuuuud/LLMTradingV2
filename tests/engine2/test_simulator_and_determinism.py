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

