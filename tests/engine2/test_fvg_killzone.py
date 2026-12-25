"""Deterministic unit tests for Style 1 (FVG Anatomy 1a/1b/1c) & Style 2 helpers."""

from __future__ import annotations

from src.engine2.kage_bunshin_fvg_killzone import FVGAnatomyTracker, _SlotBook, _is_engulf
from src.engine2.models import Candle, Direction


def _c(i: int, o: float, h: float, l: float, c: float, sp: float = 0.20) -> Candle:
    return Candle(
        bar_index=i,
        timestamp_ns=i * 60_000_000_000,
        open=o,
        high=h,
        low=l,
        close=c,
        spread=sp,
        atr14=1.5,
        minute_epoch=i,
    )


def test_style_1a_bull_rebalance_to_c2_high() -> None:
    tr = FVGAnatomyTracker("M5", mid_mode="MID_WICK", c1_mode_1c="STRICT_C3", sl_1a_mode="FVG_EDGE", min_gap=0.5)
    # c1: high=102, c2: [101..110] mid=105.5, c3: low=104 (FVG [102,104], 50%=103), close=107.0 (in upper half of c2!)
    assert tr.push_closed(_c(0, 100.0, 102.0, 99.0, 101.5)) == []
    assert tr.push_closed(_c(1, 101.5, 110.0, 101.0, 108.0)) == []
    assert tr.push_closed(_c(2, 107.5, 108.5, 104.0, 107.0)) == []

    # Pullback touches 50% FVG (103.0), closes bearish -> wait for bull candle
    assert tr.push_closed(_c(3, 106.5, 106.8, 102.8, 103.5)) == []

    # Bullish confirmation candle closes 105.0 -> BUY TP = c2.high (110.0)
    sigs = tr.push_closed(_c(4, 103.5, 105.5, 103.2, 105.0))
    assert len(sigs) == 1
    assert sigs[0].strategy == "S1A"
    assert sigs[0].direction == Direction.BUY
    assert sigs[0].tp_price == 110.0
    assert sigs[0].sl_price < 102.0


def test_style_1b_runaway_skipped() -> None:
    tr = FVGAnatomyTracker("M5", mid_mode="MID_WICK", c1_mode_1c="STRICT_C3", min_gap=0.5)
    # c3.close (111.0) > c2.high (110.0) -> runaway, NO setup!
    tr.push_closed(_c(0, 100.0, 102.0, 99.0, 101.5))
    tr.push_closed(_c(1, 101.5, 110.0, 101.0, 108.0))
    tr.push_closed(_c(2, 107.5, 112.0, 104.0, 111.0))
    # Pullback to 50% FVG + bull candle must emit NOTHING
    tr.push_closed(_c(3, 109.0, 109.2, 102.5, 103.0))
    assert tr.push_closed(_c(4, 103.0, 106.0, 102.8, 105.5)) == []


def test_style_1c_ifvg_flip_sell_to_c1_low() -> None:
    tr = FVGAnatomyTracker("M5", mid_mode="MID_WICK", c1_mode_1c="STRICT_C3", min_gap=0.5)
    # c1: low=98, high=102; c2: open=101.5, close=109, high=110 (body_hi=109)
    # c3: low=104 (FVG [102,104]), close=104.5 (< body_hi 109 -> qualifies for strict 1c!)
    tr.push_closed(_c(0, 100.0, 102.0, 98.0, 101.5))
    tr.push_closed(_c(1, 101.5, 110.0, 101.0, 109.0))
    tr.push_closed(_c(2, 108.0, 108.5, 104.0, 104.5))

    # Bar 3: breaks cleanly below fvg_lo (102.0) -> flips to Bearish IFVG
    assert tr.push_closed(_c(3, 104.5, 104.8, 100.5, 101.0)) == []

    # Bar 4: retests IFVG (high=103.0 >= 102.0) & closes BELOW fvg_lo (101.5 < 102.0) -> SELL TP c1.low (98.0)!
    sigs = tr.push_closed(_c(4, 101.0, 103.0, 100.8, 101.5))
    assert len(sigs) == 1
    assert sigs[0].strategy == "S1C"
    assert sigs[0].direction == Direction.SELL
    assert sigs[0].tp_price == 98.0
    assert sigs[0].sl_price > 104.0


def test_style_2_engulf_and_slot_book_invariants() -> None:
    assert _is_engulf(_c(0, 105.0, 105.5, 102.0, 102.5), _c(1, 102.5, 106.5, 102.2, 106.0), Direction.BUY)
    assert not _is_engulf(_c(0, 105.0, 105.5, 102.0, 102.5), _c(1, 102.5, 106.5, 102.2, 104.5), Direction.BUY)

    from src.engine2.kage_bunshin_fvg_killzone import TradeSignal

    bk = _SlotBook("TEST")
    assert bk.submit(TradeSignal("T", Direction.BUY, 98.0, 106.0, 2.0), 0)
    # Bar 1 fills at open=100.0 + spread=0.20 + slip=0.05 = 100.25 (not SL/TP same bar)
    bk.step_bar(_c(1, 100.0, 107.0, 99.5, 105.0, sp=0.20), 1, 2024, 0)
    assert bk.pos is not None  # no same-bar TP!
    # Bar 2 hits TP=106.0
    bk.step_bar(_c(2, 105.0, 106.5, 104.5, 106.2, sp=0.20), 2, 2024, 0)
    assert bk.pos is None
    assert len(bk.records) == 1
    assert bk.records[0][1] > 2.0
