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
from src.engine2.models import (
    Candle,
    ControlBoundaryRule,
    ControlType,
    Engine2Config,
    JalurARule,
)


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


def test_detect_control_q2_kage_bunshin_boundary_and_legin_break_variants() -> None:
    base = [_c(i, 2600.0, 2601.0, 2599.0, 2600.5) for i in range(14)]
    # RBR where Leg-In has a high upper wick (2605.0 > base_high=2604.0),
    # Leg-Out sweeps below base_low=2602.5 (low=2602.0) and closes at 2604.6 (> base_high, <= leg_in.high)
    seq_rbr = base + [
        _c(14, 2600.0, 2605.0, 2599.9, 2603.1),  # body=3.1 / rng=5.1 = 0.6078 (dom body)
        _c(15, 2603.0, 2604.0, 2602.5, 2603.1),  # body=0.1 / rng=1.5 -> wick=0.933 (dom wick)
        _c(16, 2603.1, 2604.8, 2602.0, 2604.6),  # body=1.5 / rng=2.8? wait -> 1.9/2.8=0.678
    ]
    # Ensure Leg-Out has >= 0.60 body ratio: open=2602.2, close=2604.6 -> body=2.4, low=2602.0, high=2604.8 -> rng=2.8 -> 2.4/2.8=0.857
    seq_rbr[-1] = _c(16, 2602.2, 2604.8, 2602.0, 2604.6)

    cfg_base = Engine2Config(
        control_boundary_rule=ControlBoundaryRule.BASE_ONLY,
        require_leg_out_break_leg_in=False,
        atr_period=14,
    )
    cfg_legout_dis = Engine2Config(
        control_boundary_rule=ControlBoundaryRule.BASE_PLUS_LEGOUT_DISTAL,
        require_leg_out_break_leg_in=False,
        atr_period=14,
    )
    cfg_strict_break = Engine2Config(
        control_boundary_rule=ControlBoundaryRule.BASE_ONLY,
        require_leg_out_break_leg_in=True,
        atr_period=14,
    )

    c_base = detect_control_at_bar(seq_rbr, 16, cfg_base, lambda: 1)
    assert c_base is not None
    assert c_base.proximal == pytest.approx(2604.0)
    assert c_base.distal == pytest.approx(2602.5)
    assert c_base.point == pytest.approx(2602.5)

    c_lo = detect_control_at_bar(seq_rbr, 16, cfg_legout_dis, lambda: 2)
    assert c_lo is not None
    assert c_lo.proximal == pytest.approx(2604.0)  # proximal stays on Base
    assert c_lo.distal == pytest.approx(2602.0)    # distal extends to Leg-Out sweep low
    assert c_lo.point == pytest.approx(2602.0)

    assert detect_control_at_bar(seq_rbr, 16, cfg_strict_break, lambda: 3) is None

    # DBD mirror check
    seq_dbd = base + [
        _c(14, 2610.0, 2610.1, 2605.0, 2606.9),  # body=3.1 / rng=5.1 = 0.6078, low=2605.0
        _c(15, 2607.0, 2607.5, 2606.0, 2606.9),  # base: [2606.0..2607.5]
        _c(16, 2607.8, 2608.0, 2605.2, 2605.4),  # high=2608.0 (>2607.5), close=2605.4 (<2606.0, >=2605.0)
    ]
    d_lo = detect_control_at_bar(seq_dbd, 16, cfg_legout_dis, lambda: 4)
    assert d_lo is not None
    assert d_lo.control_type == ControlType.DBD
    assert d_lo.proximal == pytest.approx(2606.0)
    assert d_lo.distal == pytest.approx(2608.0)
    assert detect_control_at_bar(seq_dbd, 16, cfg_strict_break, lambda: 5) is None


def test_detect_pivot_rejects_monotonic_staircase_and_dedups_registry() -> None:
    """Consecutive green climbing candles must NOT emit repeated Pivot LOW icons along the staircase."""
    from src.engine2.registry import PivotRegistry

    cfg = Engine2Config(jalur_a_rule=JalurARule.A_STRICT, atr_period=14)
    base = [_c(i, 2600.0, 2601.0, 2599.0, 2600.5) for i in range(14)]
    # Bar 14 is true lowest turning point (2595.0), followed by 6 consecutive rising green candles
    seq = base + [
        _c(14, 2598.0, 2598.5, 2595.0, 2596.0),  # true swing low
        _c(15, 2596.0, 2597.5, 2595.8, 2597.2),
        _c(16, 2597.2, 2598.8, 2597.0, 2598.5),
        _c(17, 2598.5, 2600.0, 2598.2, 2599.8),
        _c(18, 2599.8, 2601.2, 2599.5, 2601.0),
        _c(19, 2601.0, 2602.5, 2600.8, 2602.2),
        _c(20, 2602.2, 2603.8, 2602.0, 2603.5),
    ]
    preg = PivotRegistry()
    pid = [0]

    def next_id() -> int:
        pid[0] += 1
        return pid[0]

    for i in range(len(seq)):
        preg.add_pivots(detect_pivots_at_bar(seq, i, cfg, next_id))

    low_pivs = [p for p in preg.pivots if p.direction == "LOW"]
    assert len(low_pivs) == 1
    assert low_pivs[0].c_ext_bar == 14
    assert low_pivs[0].c0_bar == 16


def test_detect_pivot_left_k2_blocks_bear_impulse_dbd_and_interleaved_picks_highest() -> None:
    """bull -> bear(highest) -> bull_kecil -> bear_impulse(wick>bull_kecil) -> bear -> bear:
    left_k=2 must block false Pivot HIGH on bear_impulse; A_INTERLEAVED picks highest bear bar 15.
    """
    from src.engine2.registry import PivotRegistry

    base = [_c(i, 2600.0, 2601.0, 2599.0, 2600.5) for i in range(14)]
    seq = base + [
        _c(14, 2600.5, 2604.5, 2600.0, 2604.0),  # bull
        _c(15, 2604.0, 2606.0, 2602.5, 2602.8),  # bear (highest=2606.0)
        _c(16, 2602.8, 2603.4, 2602.6, 2603.0),  # small bull (DBD base)
        _c(17, 2603.0, 2603.8, 2600.5, 2600.8),  # bear impulse (high=2603.8 > bar 16, < bar 15!)
        _c(18, 2600.8, 2601.2, 2599.0, 2599.4),  # bear
        _c(19, 2599.4, 2599.8, 2597.5, 2598.0),  # bear
    ]

    for rule, expected_bars in ((JalurARule.A_STRICT, []), (JalurARule.A_INTERLEAVED, [15])):
        cfg = Engine2Config(jalur_a_rule=rule, atr_period=14)
        preg = PivotRegistry()
        pid = [0]

        def next_id() -> int:
            pid[0] += 1
            return pid[0]

        for i in range(len(seq)):
            preg.add_pivots(detect_pivots_at_bar(seq, i, cfg, next_id))
        highs = [p.c_ext_bar for p in preg.pivots if p.direction == "HIGH"]
        assert highs == expected_bars


def test_detect_pivot_r3_free_allows_2c_engulf_with_wick_but_rejects_wick_only() -> None:
    """When r3_require_dominant_body=False:
    - 2-candle close break (close < c1.low) with long upper wick (body < 60%) MUST become B_2C_ENGULF pivot.
    - Wick-only sweep without close breaking c1.low MUST still be rejected.
    """
    base = [_c(i, 2600.0, 2601.0, 2599.0, 2600.5) for i in range(14)]
    # Bar 14: bullish peak (2602..2605, low=2602.0)
    # Bar 15: bearish with upper wick (open=2604.5, high=2604.9, low=2601.2, close=2601.5 -> body=3.0/rng=3.7? wait make body=45%:
    # open=2603.2, high=2604.9, low=2601.2, close=2601.5 -> body=1.7, rng=3.7 -> 45.9% < 60%, close < bar14.low(2602.0))
    seq_close_break = base + [
        _c(14, 2602.2, 2605.0, 2602.0, 2604.5),
        _c(15, 2603.2, 2604.9, 2601.2, 2601.5),
    ]
    cfg_strict = Engine2Config(jalur_a_rule=JalurARule.A_INTERLEAVED, r3_require_dominant_body=True, atr_period=14)
    cfg_r3_free = Engine2Config(jalur_a_rule=JalurARule.A_INTERLEAVED, r3_require_dominant_body=False, atr_period=14)

    assert detect_pivots_at_bar(seq_close_break, 15, cfg_strict, lambda: 1) == []
    pivs = detect_pivots_at_bar(seq_close_break, 15, cfg_r3_free, lambda: 1)
    assert len(pivs) == 1
    assert pivs[0].direction == "HIGH"
    assert pivs[0].pattern == "B_2C_ENGULF"

    # Wick-only (low sweeps 2601.0 < bar14.low=2602.0, but close=2602.5 >= bar14.low) must NOT become pivot
    seq_wick_only = base + [
        _c(14, 2602.2, 2605.0, 2602.0, 2604.5),
        _c(15, 2604.0, 2604.8, 2601.0, 2602.5),
    ]
    assert detect_pivots_at_bar(seq_wick_only, 15, cfg_r3_free, lambda: 1) == []


