"""Unit tests for DetectPIVOT, DetectControl, zero-range bars, ATR(14), spread sanitize, & anti-repaint."""

from __future__ import annotations

import numpy as np
import pytest

from src.engine2.detectors import (
    candle_ratios,
    detect_control_at_bar,
    detect_pivots_at_bar,
)
from src.engine2.indicators import compute_causal_atr14_wilder_rma, sanitize_spreads
from src.engine2.models import Candle, ControlType, Engine2Config, JalurARule


def _c(
    idx: int,
    o: float,
    h: float,
    l: float,
    cl: float,
    spread: float = 0.25,
    atr: float = 2.0,
) -> Candle:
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


def test_zero_range_bar_and_warmup_guard_r22_1() -> None:
    cfg = Engine2Config(atr_period=14)
    zr = _c(15, 2600.0, 2600.0, 2600.0, 2600.0)
    br, wr, rng = candle_ratios(zr)
    assert (br, wr, rng) == (0.0, 0.0, 0.0)

    # Warmup guard: idx < 13 or atr14 == 0.0 must emit no pivots/controls
    candles = [_c(i, 2600.0, 2602.0, 2599.0, 2601.5, atr=0.0) for i in range(15)]
    pid = [1]
    assert detect_pivots_at_bar(candles, 14, cfg, lambda: pid[0]) == []
    assert detect_control_at_bar(candles, 14, cfg, lambda: pid[0]) is None


def test_detect_pivot_jalur_a_strict_vs_interleaved_and_tie_breaker_r22() -> None:
    cfg_strict = Engine2Config(jalur_a_rule=JalurARule.A_STRICT, atr_period=14)
    cfg_inter = Engine2Config(jalur_a_rule=JalurARule.A_INTERLEAVED, atr_period=14)

    # Pad 14 warmup bars
    base = [_c(i, 2600.0, 2601.0, 2599.0, 2600.5) for i in range(14)]
    # c4=14 (High=2610), c3=15 (bullish interleave), c2=16 (bearish), c1=17 (bearish), c0=18 (bearish)
    seq = base + [
        _c(14, 2605.0, 2610.0, 2604.0, 2609.0),  # c_ext = c4
        _c(15, 2607.0, 2608.5, 2606.5, 2608.0),  # bullish! breaks A-Strict
        _c(16, 2608.0, 2608.2, 2606.0, 2606.2),
        _c(17, 2606.2, 2606.5, 2604.5, 2604.8),
        _c(18, 2604.8, 2605.0, 2603.0, 2603.2),
    ]
    pid = [0]

    def next_id() -> int:
        pid[0] += 1
        return pid[0]

    assert [p for p in detect_pivots_at_bar(seq, 18, cfg_strict, next_id) if p.direction == "HIGH"] == []
    inter_p = [p for p in detect_pivots_at_bar(seq, 18, cfg_inter, next_id) if p.direction == "HIGH"]
    assert len(inter_p) == 1
    assert inter_p[0].c_ext_bar == 14

    # R22.2 tie-breaker: equal High at bar 14 and bar 16 -> c_ext must pick newer bar 16
    seq_tie = base + [
        _c(14, 2605.0, 2610.0, 2604.0, 2609.0),
        _c(15, 2609.0, 2609.5, 2608.0, 2608.5),
        _c(16, 2608.5, 2610.0, 2608.0, 2608.2),  # tie High=2610 -> newer!
        _c(17, 2608.2, 2608.5, 2606.5, 2606.8),
        _c(18, 2606.8, 2607.0, 2605.0, 2605.2),
    ]
    strict_p = [p for p in detect_pivots_at_bar(seq_tie, 18, cfg_strict, next_id) if p.direction == "HIGH"]
    assert len(strict_p) == 1
    assert strict_p[0].c_ext_bar == 16


def test_detect_pivot_jalur_b_rejects_doji_r22_3() -> None:
    cfg = Engine2Config(r3_require_dominant_body=False, atr_period=14)
    base = [_c(i, 2600.0, 2601.0, 2599.0, 2600.5) for i in range(14)]
    # c0 is a doji (close == open) even though close < c1.low? Impossible for bullish/bearish,
    # test exact doji at c1.low: c0.open = 2602.0, c0.close = 2602.0, c1.low = 2603.0
    seq = base + [
        _c(14, 2601.0, 2603.0, 2600.0, 2602.5),
        _c(15, 2602.5, 2604.0, 2602.0, 2603.5),
        _c(16, 2603.5, 2605.0, 2603.0, 2604.5),
        _c(17, 2604.5, 2606.0, 2603.0, 2605.5),
        _c(18, 2602.0, 2607.0, 2601.5, 2602.0),  # Doji c0 with highest high, close < c1.low
    ]
    pid = [0]
    res = detect_pivots_at_bar(seq, 18, cfg, lambda: pid[0])
    assert [p for p in res if p.direction == "HIGH"] == []


def test_detect_control_rbr_strict_boundaries_and_no_repaint() -> None:
    cfg = Engine2Config(
        dominant_body_ratio=0.60,
        dominant_wick_ratio=0.60,
        min_leg_out_atr=0.50,
        atr_period=14,
    )
    base = [_c(i, 2600.0, 2601.0, 2599.0, 2600.5) for i in range(14)]
    # Leg-In (bar 14): open=2600, close=2603, body=3.0 / rng=3.2 = 0.9375 (dom body)
    # Base (bar 15): low=2602.5 (> leg_in.open=2600), high=2604.0, open=2603.0, close=2603.2 (wick ratio = 1.3/1.5 = 0.867)
    # Leg-Out (bar 16): open=2603.2, close=2606.0 (> base_high=2604.0), rng=3.0 >= 0.5*2.0
    seq = base + [
        _c(14, 2600.0, 2603.1, 2599.9, 2603.0),
        _c(15, 2603.0, 2604.0, 2602.5, 2603.2),
        _c(16, 2603.2, 2606.1, 2603.1, 2606.0),
    ]
    cid = [0]

    def next_cid() -> int:
        cid[0] += 1
        return cid[0]

    ctrl = detect_control_at_bar(seq, 16, cfg, next_cid)
    assert ctrl is not None
    assert ctrl.control_type == ControlType.RBR
    assert ctrl.proximal == pytest.approx(2604.0)
    assert ctrl.distal == pytest.approx(2602.5)
    assert ctrl.birth_bar == 16

    # Anti-repaint: detection at bar 16 must be identical if future bar 17 crashes
    seq_future = seq + [_c(17, 2606.0, 2606.0, 2580.0, 2581.0)]
    ctrl_prefix = detect_control_at_bar(seq, 16, cfg, lambda: 99)
    ctrl_full = detect_control_at_bar(seq_future, 16, cfg, lambda: 99)
    assert ctrl_prefix == ctrl_full


def test_causal_atr_and_spread_sanitizer() -> None:
    highs = np.array([10.0 + i for i in range(20)], dtype=np.float64)
    lows = highs - 2.0
    closes = highs - 0.5
    atr = compute_causal_atr14_wilder_rma(highs, lows, closes, period=14)
    assert all(atr[i] == 0.0 for i in range(13))
    assert atr[13] > 0.0
    # Future modification at index 19 must not alter atr[14]
    highs2 = highs.copy()
    highs2[19] = 999.0
    atr2 = compute_causal_atr14_wilder_rma(highs2, lows, closes, period=14)
    assert atr[14] == pytest.approx(atr2[14])

    raw = np.array([0.20, 0.30, 0.40, 0.0, -0.1, 0.50], dtype=np.float64)
    clean = sanitize_spreads(raw, window=100)
    assert clean[3] == pytest.approx(0.30)  # median([0.20, 0.30, 0.40])
    assert clean[4] == pytest.approx(0.30)
    assert clean[5] == pytest.approx(0.50)
