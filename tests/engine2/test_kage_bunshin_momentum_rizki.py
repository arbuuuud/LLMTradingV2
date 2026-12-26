"""Unit tests for Kage Bunshin Study A (Rizki Aditama Momentum Candle)."""

from __future__ import annotations

import pytest

from src.engine2.kage_bunshin_momentum_rizki import (
    CausalEMA,
    CausalMomentumDetector,
    _build_rizki_clones,
    _make_momentum_pending,
    run_rizki_momentum_study,
)
from src.engine2.models import Candle, Direction, validate_broker_order_invariant


def _bar(i: int, o: float, h: float, l: float, c: float, sp: float = 0.20) -> Candle:
    return Candle(
        bar_index=i,
        timestamp_ns=i * 60_000_000_000,
        open=o,
        high=h,
        low=l,
        close=c,
        spread=sp,
        minute_epoch=i,
    )


def test_causal_ema_sma_seed_and_update() -> None:
    ema = CausalEMA(3)
    assert ema.push_closed(10.0) == pytest.approx(10.0)
    assert not ema.ready
    assert ema.push_closed(20.0) == pytest.approx(15.0)
    assert not ema.ready
    assert ema.push_closed(30.0) == pytest.approx(20.0)
    assert ema.ready
    # k = 2/(3+1) = 0.5 -> (40 - 20)*0.5 + 20 = 30
    assert ema.push_closed(40.0) == pytest.approx(30.0)


def test_momentum_detector_bull_and_bear_strict_causal() -> None:
    det = CausalMomentumDetector(
        body_ratio_min=0.65,
        range_atr_mult=1.50,
        break_lookback=5,
        comp_avg_atr_mult=0.90,
        sl_atr_buf=0.15,
        min_sl_buf_pts=0.50,
    )
    # 5 tight consolidation bars around 2000 (range 0.50 each, ATR=1.0 -> compressed=True)
    for i in range(5):
        assert det.push_closed(_bar(i, 2000.0, 2000.4, 1999.9, 2000.1), atr14=1.0) is None

    # Weak candle breaking high (small body ratio 0.30) must be rejected
    assert det.push_closed(_bar(5, 2000.1, 2002.1, 2000.1, 2000.7), atr14=1.0) is None

    # Strong bullish momentum candle (body=1.8, range=2.0 -> 0.90, range/ATR=2.0) breaking prior 5 highs
    sig = det.push_closed(_bar(6, 2000.6, 2002.6, 2000.5, 2002.4), atr14=1.0)
    assert sig is not None
    assert sig.direction == Direction.BUY
    assert sig.body_ratio == pytest.approx(1.8 / 2.1, rel=1e-4)
    assert sig.pullback_50 == pytest.approx(2001.5)
    assert sig.sl_anchor == pytest.approx(2000.0)  # 2000.5 - max(0.5, 0.15)
    assert det.last_bull_bar == 6

    # Mirror bearish momentum candle
    det2 = CausalMomentumDetector(body_ratio_min=0.65, range_atr_mult=1.50, break_lookback=3)
    for i in range(3):
        assert det2.push_closed(_bar(i, 2000.0, 2000.4, 1999.8, 2000.0), atr14=1.0) is None
    sig_b = det2.push_closed(_bar(3, 2000.2, 2000.3, 1998.0, 1998.2), atr14=1.0)
    assert sig_b is not None
    assert sig_b.direction == Direction.SELL
    assert sig_b.sl_anchor == pytest.approx(2000.8)  # 2000.3 + 0.50


def test_make_momentum_pending_enforces_invariants_and_risk_floor() -> None:
    # Inverted SL must be rejected
    assert (
        _make_momentum_pending(
            direction=Direction.BUY,
            entry_ref=2000.0,
            sl_price=2001.0,
            rr=2.0,
            spread=0.20,
            tf_atr=1.0,
            pullback_50=False,
            created_bar=1,
            expiry_m1=5,
        )
        is None
    )
    # Too-tight SL below min_risk floor rejected
    assert (
        _make_momentum_pending(
            direction=Direction.BUY,
            entry_ref=2000.0,
            sl_price=1999.5,
            rr=2.0,
            spread=0.20,
            tf_atr=1.0,
            pullback_50=False,
            created_bar=1,
            expiry_m1=5,
        )
        is None
    )
    # Valid BUY order passes broker invariant
    p = _make_momentum_pending(
        direction=Direction.BUY,
        entry_ref=2002.0,
        sl_price=2000.0,
        rr=2.0,
        spread=0.20,
        tf_atr=1.0,
        pullback_50=True,
        created_bar=10,
        expiry_m1=30,
    )
    assert p is not None
    assert p.expires_bar == 40
    validate_broker_order_invariant(p.direction, p.limit_price, p.hard_sl, p.tp2_price, min_buffer=0.50)


def test_oos_2026_seal_and_clone_matrix() -> None:
    clones = _build_rizki_clones()
    names = {c.name for c in clones}
    assert "PLACEBO_M_BUY_2R" in names
    assert "PLACEBO_M_SELL_2R" in names
    assert "M0_RAW_M5_2R" in names
    assert "M1_CTX_M5_2R" in names
    assert "M2_PLB50_M5_2R" in names
    assert "M3_HYB_F4_MOM_REP" in names
    with pytest.raises(ValueError, match="OOS SEAL"):
        run_rizki_momentum_study(start_year=2025, end_year=2026, allow_oos_2026=False, output_path=None)
