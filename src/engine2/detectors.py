"""Deterministic PAC Core Detectors: DetectPIVOT & DetectControl (Q1, Q2, R1-R3, R22)."""

from __future__ import annotations

from typing import Callable, Optional, Sequence

from src.engine2.models import (
    Candle,
    ControlBoundaryRule,
    ControlStatus,
    ControlType,
    ControlZone,
    Engine2Config,
    JalurARule,
    Pivot,
)


def candle_ratios(c: Candle) -> tuple[float, float, float]:
    """Return (body_ratio, wick_ratio, range) with R22.1 zero-range safety."""
    rng = c.high - c.low
    if rng <= 0.0:
        return 0.0, 0.0, 0.0
    body = abs(c.close - c.open)
    body_ratio = body / rng
    wick_ratio = (rng - body) / rng
    return body_ratio, wick_ratio, rng


def is_dominant_body(c: Candle, cfg: Engine2Config) -> bool:
    body_ratio, _, rng = candle_ratios(c)
    return rng > 0.0 and body_ratio >= cfg.dominant_body_ratio


def is_dominant_wick(c: Candle, cfg: Engine2Config) -> bool:
    _, wick_ratio, rng = candle_ratios(c)
    return rng > 0.0 and wick_ratio >= cfg.dominant_wick_ratio


def _newest_extreme_offset(
    window: Sequence[Candle], is_high: bool
) -> tuple[int, Candle]:
    """Find extreme candle in [c4, c3, c2, c1, c0] with R22.2 newest-tie-breaker.

    Returns (offset_from_c0, candle) where offset 0 == c0, 4 == c4.
    """
    if is_high:
        extreme_val = max(c.high for c in window)
        for back_idx in range(len(window) - 1, -1, -1):
            if window[back_idx].high == extreme_val:
                return (len(window) - 1) - back_idx, window[back_idx]
    else:
        extreme_val = min(c.low for c in window)
        for back_idx in range(len(window) - 1, -1, -1):
            if window[back_idx].low == extreme_val:
                return (len(window) - 1) - back_idx, window[back_idx]
    raise RuntimeError("unreachable extreme search")


def detect_pivots_at_bar(
    candles: Sequence[Candle],
    idx: int,
    cfg: Engine2Config,
    next_pivot_id: Callable[[], int],
) -> list[Pivot]:
    """Run DetectPIVOT(window=5) strictly on closed candle c0=candles[idx] (no lookahead)."""
    if idx < 4 or idx < cfg.atr_period - 1:
        return []
    c0 = candles[idx]
    if c0.atr14 <= 0.0:
        return []

    window = candles[idx - 4 : idx + 1]  # [c4, c3, c2, c1, c0]
    c4, c3, c2, c1, _ = window
    pivots: list[Pivot] = []

    # 1. Check Pivot High (uniform >=2-bar left check across c4..c0)
    off_h, c_ext_h = _newest_extreme_offset(window, is_high=True)
    c_ext_idx_h = idx - off_h
    left_ok_h = off_h not in (3, 4) or all(
        c_ext_h.high >= candles[k].high
        for k in range(max(0, c_ext_idx_h - 2), c_ext_idx_h)
    )
    dep_ok_h = (
        cfg.min_departure_atr <= 0.0
        or (c_ext_h.high - c0.close) >= cfg.min_departure_atr * c0.atr14
    )
    if left_ok_h and dep_ok_h:
        pivot_h = _eval_pivot_high(window, off_h, c_ext_h, c0, c1, c2, cfg, next_pivot_id)
        if pivot_h is not None:
            pivots.append(pivot_h)

    # 2. Check Pivot Low (uniform >=2-bar left check across c4..c0)
    off_l, c_ext_l = _newest_extreme_offset(window, is_high=False)
    c_ext_idx_l = idx - off_l
    left_ok_l = off_l not in (3, 4) or all(
        c_ext_l.low <= candles[k].low
        for k in range(max(0, c_ext_idx_l - 2), c_ext_idx_l)
    )
    dep_ok_l = (
        cfg.min_departure_atr <= 0.0
        or (c0.close - c_ext_l.low) >= cfg.min_departure_atr * c0.atr14
    )
    if left_ok_l and dep_ok_l:
        pivot_l = _eval_pivot_low(window, off_l, c_ext_l, c0, c1, c2, cfg, next_pivot_id)
        if pivot_l is not None:
            pivots.append(pivot_l)

    return pivots


def _eval_pivot_high(
    window: Sequence[Candle],
    off_from_c0: int,
    c_ext: Candle,
    c0: Candle,
    c1: Candle,
    c2: Candle,
    cfg: Engine2Config,
    next_pivot_id: Callable[[], int],
) -> Optional[Pivot]:
    # Jalur A: c_ext in {c4, c3, c2} (offset 4, 3, 2)
    if off_from_c0 in (2, 3, 4):
        after_ext = window[len(window) - off_from_c0 :]  # bars strictly after c_ext up to c0
        if cfg.jalur_a_rule == JalurARule.A_STRICT:
            if all(b.close < b.open for b in after_ext):
                return Pivot(
                    pivot_id=next_pivot_id(),
                    direction="HIGH",
                    c_ext_bar=c_ext.bar_index,
                    c0_bar=c0.bar_index,
                    price=c_ext.high,
                    c_ext_open=c_ext.open,
                    c_ext_close=c_ext.close,
                    c_ext_high=c_ext.high,
                    c_ext_low=c_ext.low,
                    jalur="A",
                    pattern="A_STRICT",
                    atr_at_c0=c0.atr14,
                )
        else:  # A_INTERLEAVED
            if c0.close < c0.open and sum(1 for b in after_ext if b.close < b.open) >= 2:
                return Pivot(
                    pivot_id=next_pivot_id(),
                    direction="HIGH",
                    c_ext_bar=c_ext.bar_index,
                    c0_bar=c0.bar_index,
                    price=c_ext.high,
                    c_ext_open=c_ext.open,
                    c_ext_close=c_ext.close,
                    c_ext_high=c_ext.high,
                    c_ext_low=c_ext.low,
                    jalur="A",
                    pattern="A_INTERLEAVED",
                    atr_at_c0=c0.atr14,
                )

    # Jalur B: c0 must be strictly bearish (reject doji R22.3) and close < c1.low
    if not (c0.close < c0.open and c0.close < c1.low):
        return None

    c0_dom = is_dominant_body(c0, cfg)
    # B1: 2-candle engulfing / sweep (honors r3_require_dominant_body, still requires c0.close < c1.low)
    if off_from_c0 == 1 and (c0_dom or not cfg.r3_require_dominant_body):
        return Pivot(
            pivot_id=next_pivot_id(),
            direction="HIGH",
            c_ext_bar=c_ext.bar_index,
            c0_bar=c0.bar_index,
            price=c_ext.high,
            c_ext_open=c_ext.open,
            c_ext_close=c_ext.close,
            c_ext_high=c_ext.high,
            c_ext_low=c_ext.low,
            jalur="B",
            pattern="B_2C_ENGULF",
            atr_at_c0=c0.atr14,
        )
    if off_from_c0 == 0 and (c0_dom or not cfg.r3_require_dominant_body):
        return Pivot(
            pivot_id=next_pivot_id(),
            direction="HIGH",
            c_ext_bar=c_ext.bar_index,
            c0_bar=c0.bar_index,
            price=c_ext.high,
            c_ext_open=c_ext.open,
            c_ext_close=c_ext.close,
            c_ext_high=c_ext.high,
            c_ext_low=c_ext.low,
            jalur="B",
            pattern="B_1C_SWEEP",
            atr_at_c0=c0.atr14,
        )

    # B2: 3-candle RBD (c2 bullish dominant body, c1.low > c2.open, c0 bearish dominant body)
    if off_from_c0 in (1, 2) and c0_dom:
        if c2.close > c2.open and is_dominant_body(c2, cfg) and c1.low > c2.open:
            return Pivot(
                pivot_id=next_pivot_id(),
                direction="HIGH",
                c_ext_bar=c_ext.bar_index,
                c0_bar=c0.bar_index,
                price=c_ext.high,
                c_ext_open=c_ext.open,
                c_ext_close=c_ext.close,
                c_ext_high=c_ext.high,
                c_ext_low=c_ext.low,
                jalur="B",
                pattern="B_3C_RBD",
                atr_at_c0=c0.atr14,
            )
    return None


def _eval_pivot_low(
    window: Sequence[Candle],
    off_from_c0: int,
    c_ext: Candle,
    c0: Candle,
    c1: Candle,
    c2: Candle,
    cfg: Engine2Config,
    next_pivot_id: Callable[[], int],
) -> Optional[Pivot]:
    # Jalur A: c_ext in {c4, c3, c2}
    if off_from_c0 in (2, 3, 4):
        after_ext = window[len(window) - off_from_c0 :]
        if cfg.jalur_a_rule == JalurARule.A_STRICT:
            if all(b.close > b.open for b in after_ext):
                return Pivot(
                    pivot_id=next_pivot_id(),
                    direction="LOW",
                    c_ext_bar=c_ext.bar_index,
                    c0_bar=c0.bar_index,
                    price=c_ext.low,
                    c_ext_open=c_ext.open,
                    c_ext_close=c_ext.close,
                    c_ext_high=c_ext.high,
                    c_ext_low=c_ext.low,
                    jalur="A",
                    pattern="A_STRICT",
                    atr_at_c0=c0.atr14,
                )
        else:
            if c0.close > c0.open and sum(1 for b in after_ext if b.close > b.open) >= 2:
                return Pivot(
                    pivot_id=next_pivot_id(),
                    direction="LOW",
                    c_ext_bar=c_ext.bar_index,
                    c0_bar=c0.bar_index,
                    price=c_ext.low,
                    c_ext_open=c_ext.open,
                    c_ext_close=c_ext.close,
                    c_ext_high=c_ext.high,
                    c_ext_low=c_ext.low,
                    jalur="A",
                    pattern="A_INTERLEAVED",
                    atr_at_c0=c0.atr14,
                )

    # Jalur B: c0 must be strictly bullish (reject doji R22.3) and close > c1.high
    if not (c0.close > c0.open and c0.close > c1.high):
        return None

    c0_dom = is_dominant_body(c0, cfg)
    if off_from_c0 == 1 and (c0_dom or not cfg.r3_require_dominant_body):
        return Pivot(
            pivot_id=next_pivot_id(),
            direction="LOW",
            c_ext_bar=c_ext.bar_index,
            c0_bar=c0.bar_index,
            price=c_ext.low,
            c_ext_open=c_ext.open,
            c_ext_close=c_ext.close,
            c_ext_high=c_ext.high,
            c_ext_low=c_ext.low,
            jalur="B",
            pattern="B_2C_ENGULF",
            atr_at_c0=c0.atr14,
        )
    if off_from_c0 == 0 and (c0_dom or not cfg.r3_require_dominant_body):
        return Pivot(
            pivot_id=next_pivot_id(),
            direction="LOW",
            c_ext_bar=c_ext.bar_index,
            c0_bar=c0.bar_index,
            price=c_ext.low,
            c_ext_open=c_ext.open,
            c_ext_close=c_ext.close,
            c_ext_high=c_ext.high,
            c_ext_low=c_ext.low,
            jalur="B",
            pattern="B_1C_SWEEP",
            atr_at_c0=c0.atr14,
        )

    # B2: 3-candle DBR (c2 bearish dominant body, c1.high < c2.open, c0 bullish dominant body)
    if off_from_c0 in (1, 2) and c0_dom:
        if c2.close < c2.open and is_dominant_body(c2, cfg) and c1.high < c2.open:
            return Pivot(
                pivot_id=next_pivot_id(),
                direction="LOW",
                c_ext_bar=c_ext.bar_index,
                c0_bar=c0.bar_index,
                price=c_ext.low,
                c_ext_open=c_ext.open,
                c_ext_close=c_ext.close,
                c_ext_high=c_ext.high,
                c_ext_low=c_ext.low,
                jalur="B",
                pattern="B_3C_DBR",
                atr_at_c0=c0.atr14,
            )
    return None


def detect_control_at_bar(
    candles: Sequence[Candle],
    idx: int,
    cfg: Engine2Config,
    next_control_id: Callable[[], int],
) -> Optional[ControlZone]:
    """Run DetectControl(window=5) at c0=candles[idx] as Leg-Out (Q2, R1, R22.1)."""
    if idx < cfg.atr_period - 1:
        return None
    leg_out = candles[idx]
    if leg_out.atr14 <= 0.0:
        return None

    _, _, leg_out_rng = candle_ratios(leg_out)
    if leg_out_rng <= 0.0 or not is_dominant_body(leg_out, cfg):
        return None
    if leg_out_rng < cfg.min_leg_out_atr * leg_out.atr14:
        return None

    if leg_out.close > leg_out.open:
        ctype = ControlType.RBR
    elif leg_out.close < leg_out.open:
        ctype = ControlType.DBD
    else:
        return None

    # R1: shortest Base (1 -> 2 -> 3) wins if multiple match
    for base_len in range(cfg.min_base_candles, cfg.max_base_candles + 1):
        leg_in_idx = idx - base_len - 1
        if leg_in_idx < 0:
            break
        leg_in = candles[leg_in_idx]
        base_candles = candles[leg_in_idx + 1 : idx]

        if not is_dominant_body(leg_in, cfg):
            continue
        if not all(is_dominant_wick(b, cfg) for b in base_candles):
            continue

        base_high = max(b.high for b in base_candles)
        base_low = min(b.low for b in base_candles)

        if ctype == ControlType.RBR:
            if not (leg_in.close > leg_in.open):
                continue
            if not (base_low > leg_in.open and leg_out.close > base_high):
                continue
            if cfg.require_leg_out_break_leg_in and leg_out.close <= leg_in.high:
                continue
            proximal = base_high
            distal = (
                min(base_low, leg_out.low)
                if cfg.control_boundary_rule == ControlBoundaryRule.BASE_PLUS_LEGOUT_DISTAL
                else base_low
            )
        else:
            if not (leg_in.close < leg_in.open):
                continue
            if not (base_high < leg_in.open and leg_out.close < base_low):
                continue
            if cfg.require_leg_out_break_leg_in and leg_out.close >= leg_in.low:
                continue
            proximal = base_low
            distal = (
                max(base_high, leg_out.high)
                if cfg.control_boundary_rule == ControlBoundaryRule.BASE_PLUS_LEGOUT_DISTAL
                else base_high
            )

        base_width = abs(proximal - distal)
        if base_width <= 0.0:
            continue

        return ControlZone(
            control_id=next_control_id(),
            control_type=ctype,
            birth_bar=leg_out.bar_index,
            birth_minute=leg_out.minute_epoch,
            leg_in_bar=leg_in.bar_index,
            base_start_bar=base_candles[0].bar_index,
            base_end_bar=base_candles[-1].bar_index,
            leg_out_bar=leg_out.bar_index,
            proximal=proximal,
            distal=distal,
            base_width=base_width,
            atr_birth=leg_out.atr14,
            status=ControlStatus.CANDIDATE,
            point=distal,
        )

    return None
