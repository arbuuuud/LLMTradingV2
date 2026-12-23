"""Deterministic unit tests for LiveCallistoTrader (`F1_SESS_08_16`, `magic=2002`)."""

from __future__ import annotations

from datetime import datetime, timezone

from src.data.adapter import BrokerAdapter, BrokerSpec
from src.engine2.live_callisto_trader import (
    CALLISTO_MAGIC,
    CALLISTO_STRATEGY_ID,
    CallistoLiveCandidate,
    LiveCallistoTrader,
    format_callisto_comment,
)
from src.engine2.models import Direction


def _mk_adapter() -> BrokerAdapter:
    return BrokerAdapter(
        BrokerSpec(
            broker_name="DemoTest",
            broker_symbol="XAUUSD",
            point=0.01,
            digits=2,
            contract_size=100.0,
            tick_value=1.0,
            tick_size=0.01,
            min_lot=0.01,
            max_lot=50.0,
            lot_step=0.01,
        )
    )


def _mk_bar(ts_utc_sec: int, o: float, h: float, l: float, c: float, sp: float = 0.20) -> dict:
    return {
        "time_utc": ts_utc_sec,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "spread": sp,
    }


def _mk_candidate(minute_ep: int = 29_000_000, direction: Direction = Direction.BUY) -> CallistoLiveCandidate:
    if direction == Direction.BUY:
        return CallistoLiveCandidate(
            minute_epoch=minute_ep,
            direction=Direction.BUY,
            est_entry=2500.0,
            hard_sl=2496.0,
            tp_price=2512.0,
            risk_pts=4.0,
            m5_atr14=1.5,
            m15_atr14=2.5,
            grade="A++",
            score=7,
            session="LONDON",
            comment=format_callisto_comment(Direction.BUY, minute_ep),
            fadli_timeframes=("M5", "M15"),
        )
    return CallistoLiveCandidate(
        minute_epoch=minute_ep,
        direction=Direction.SELL,
        est_entry=2500.0,
        hard_sl=2504.0,
        tp_price=2488.0,
        risk_pts=4.0,
        m5_atr14=1.5,
        m15_atr14=2.5,
        grade="A++",
        score=7,
        session="NY_OVERLAP",
        comment=format_callisto_comment(Direction.SELL, minute_ep),
        fadli_timeframes=("M5", "M15"),
    )


def test_comment_format_and_magic() -> None:
    c_buy = format_callisto_comment(Direction.BUY, 29_000_000)
    c_sell = format_callisto_comment(Direction.SELL, 29_000_000)
    assert c_buy.startswith("CFX_F1_B_") and len(c_buy) <= 31
    assert c_sell.startswith("CFX_F1_S_") and len(c_sell) <= 31
    assert CALLISTO_MAGIC == 2002


def test_sync_m1_history_and_idempotency() -> None:
    trader = LiveCallistoTrader()
    base = int(datetime(2026, 3, 2, 0, 0, tzinfo=timezone.utc).timestamp())
    bars = [_mk_bar(base + i * 60, 2500.0, 2501.0, 2499.0, 2500.2) for i in range(120)]
    loaded = trader.sync_m1_history(bars)
    assert loaded == 120
    assert trader.get_radar_state()["status"] == "LIVE_ACTIVE"
    assert trader.get_radar_state()["strategy_id"] == CALLISTO_STRATEGY_ID

    # Re-sending an already ingested bar must be safely ignored
    dup = trader.on_closed_m1_bar(bars[-1])
    assert dup is None
    assert len(trader.m1_candles) == 120


def test_build_order_command_fixed_3r_and_magic_isolation() -> None:
    trader = LiveCallistoTrader()
    adapter = _mk_adapter()
    sig = _mk_candidate()

    # Open Engine 2 AMD v7 position (magic=2001) MUST NOT block CallistoFX (magic=2002)
    cmd = trader.build_order_command(
        signal=sig,
        account_number="123456",
        adapter=adapter,
        equity=10_000.0,
        risk_pct=0.5,
        bid=2500.0,
        ask=2500.2,
        daily_pnl_pct=0.0,
        open_positions=[{"magic": 2001, "ticket": 111}, {"magic": 1001, "ticket": 222}],
    )
    assert cmd is not None
    assert cmd["magic"] == 2002
    assert cmd["side"] == "BUY"
    assert cmd["order_type"] == "MARKET"
    assert cmd["sl"] < cmd["price"] < cmd["tp"]
    # Exact FIXED_3R anchored on ask=2500.2 vs sl=2496.0 -> risk=4.2 -> tp=2512.8
    assert cmd["tp"] == 2512.8
    assert len(cmd["comment"]) <= 31

    # Existing magic=2002 position MUST block duplicate entry
    sig2 = _mk_candidate(minute_ep=sig.minute_epoch + 60)
    blocked = trader.build_order_command(
        signal=sig2,
        account_number="123456",
        adapter=adapter,
        equity=10_000.0,
        risk_pct=0.5,
        bid=2500.0,
        ask=2500.2,
        open_positions=[{"magic": 2002, "ticket": 333}],
    )
    assert blocked is None


def test_daily_breaker_and_closed_trade_isolation() -> None:
    trader = LiveCallistoTrader(daily_max_loss_pct=-1.0)
    adapter = _mk_adapter()
    sig = _mk_candidate(direction=Direction.SELL)

    halted = trader.build_order_command(
        signal=sig,
        account_number="999",
        adapter=adapter,
        equity=10_000.0,
        risk_pct=0.5,
        bid=2500.0,
        ask=2500.2,
        daily_pnl_pct=-1.2,
    )
    assert halted is None

    # Closed trades only tracked when magic == 2002
    trader.record_closed_trade(account_number="999", magic=2001, pnl=150.0)
    trader.record_closed_trade(account_number="999", magic=2002, pnl=-40.0)
    st = trader._get_account_state("999")
    assert st.closed_trades == 1
    assert st.realized_pnl == -40.0


def test_session_gate_blocks_07_and_17_utc() -> None:
    trader = LiveCallistoTrader()
    day0 = int(datetime(2026, 3, 2, 0, 0, tzinfo=timezone.utc).timestamp())
    # Feed 90 Asia bars so asia_locked can trigger at 07:00
    bars = [_mk_bar(day0 + i * 60, 2500.0, 2504.0 if i == 20 else 2502.0, 2496.0 if i == 10 else 2498.0, 2500.0) for i in range(90)]
    trader.sync_m1_history(bars)

    trader.on_closed_m1_bar(_mk_bar(day0 + 7 * 3600, 2500.0, 2501.0, 2499.0, 2500.5))
    assert trader.last_status["in_session_gate"] is False

    trader.on_closed_m1_bar(_mk_bar(day0 + 8 * 3600, 2500.0, 2501.0, 2499.0, 2500.5))
    assert trader.last_status["in_session_gate"] is True

    trader.on_closed_m1_bar(_mk_bar(day0 + 17 * 3600, 2500.0, 2501.0, 2499.0, 2500.5))
    assert trader.last_status["in_session_gate"] is False
