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


def _has_overlapping_same_dir_base(
    existing_controls: Optional[Sequence[ControlZone]],
    ctype: ControlType,
    base_start_bar: int,
    base_end_bar: int,
) -> bool:
    if not existing_controls:
        return False
    for ex in reversed(existing_controls):
        if ex.control_type != ctype:
            continue
        if ex.base_end_bar < base_start_bar:
            continue
        if ex.base_start_bar <= base_end_bar and ex.base_end_bar >= base_start_bar:
            return True
    return False


def _detect_control_multi_at_bar(
    candles: Sequence[Candle],
    idx: int,
    cfg: Engine2Config,
    next_control_id: Callable[[], int],
    existing_controls: Optional[Sequence[ControlZone]] = None,
) -> Optional[ControlZone]:
    """Multi-Candle S&D DetectControl matching PAC_Engine2_Visual.mq5 1:1."""
    if idx < 2 or idx < cfg.atr_period - 1:
        return None
    c0 = candles[idx]
    if c0.atr14 <= 0.0:
        return None

    if c0.close > c0.open:
        ctype = ControlType.RBR
        is_rbr = True
    elif c0.close < c0.open:
        ctype = ControlType.DBD
        is_rbr = False
    else:
        return None

    max_lo = max(1, min(5, cfg.max_leg_out_candles))
    min_b = max(1, cfg.min_base_candles)
    max_b = max(min_b, min(6, cfg.max_base_candles))
    max_li = max(1, min(5, cfg.max_leg_in_candles))

    for lo_len in range(1, max_lo + 1):
        lo_start_pos = idx - lo_len + 1
        if lo_start_pos < min_b + 1:
            break

        lo_min_body = cfg.dominant_body_ratio if lo_len == 1 else cfg.multi_leg_min_body_ratio
        lo_ok = True
        lo_high = -1e18
        lo_low = 1e18
        for k in range(lo_start_pos, idx + 1):
            ck = candles[k]
            br, _, rng = candle_ratios(ck)
            if rng <= 0.0 or br < lo_min_body:
                lo_ok = False
                break
            if is_rbr and not (ck.close > ck.open):
                lo_ok = False
                break
            if not is_rbr and not (ck.close < ck.open):
                lo_ok = False
                break
            if k > lo_start_pos:
                prev_c = candles[k - 1]
                if (is_rbr and ck.close <= prev_c.close) or (not is_rbr and ck.close >= prev_c.close):
                    lo_ok = False
                    break
            if ck.high > lo_high:
                lo_high = ck.high
            if ck.low < lo_low:
                lo_low = ck.low
        if not lo_ok:
            continue

        lo_span = lo_high - lo_low
        lo_disp = (
            c0.close - candles[lo_start_pos].open
            if is_rbr
            else candles[lo_start_pos].open - c0.close
        )
        if lo_span < cfg.min_leg_out_atr * c0.atr14 or lo_disp <= 0.0:
            continue

        for base_len in range(min_b, max_b + 1):
            base_end_pos = lo_start_pos - 1
            base_start_pos = lo_start_pos - base_len
            if base_start_pos < 1:
                break

            b_start_bar = candles[base_start_pos].bar_index
            b_end_bar = candles[base_end_pos].bar_index
            if _has_overlapping_same_dir_base(existing_controls, ctype, b_start_bar, b_end_bar):
                continue

            base_candles = candles[base_start_pos : base_end_pos + 1]
            base_high = max(b.high for b in base_candles)
            base_low = min(b.low for b in base_candles)
            base_height = base_high - base_low
            if base_height <= 0.0:
                continue
            if is_rbr and c0.close <= base_high:
                continue
            if not is_rbr and c0.close >= base_low:
                continue
            if lo_span < cfg.min_departure_base_mult * base_height:
                continue

            for li_len in range(1, max_li + 1):
                li_end_pos = base_start_pos - 1
                li_start_pos = base_start_pos - li_len
                if li_start_pos < 0:
                    break

                li_min_body = cfg.dominant_body_ratio if li_len == 1 else cfg.multi_leg_min_body_ratio
                li_ok = True
                li_high = -1e18
                li_low = 1e18
                for k in range(li_start_pos, li_end_pos + 1):
                    lk = candles[k]
                    br, _, rng = candle_ratios(lk)
                    if rng <= 0.0 or br < li_min_body:
                        li_ok = False
                        break
                    if is_rbr and not (lk.close > lk.open):
                        li_ok = False
                        break
                    if not is_rbr and not (lk.close < lk.open):
                        li_ok = False
                        break
                    if lk.high > li_high:
                        li_high = lk.high
                    if lk.low < li_low:
                        li_low = lk.low
                if not li_ok:
                    continue

                li_span = li_high - li_low
                li_disp = (
                    candles[li_end_pos].close - candles[li_start_pos].open
                    if is_rbr
                    else candles[li_start_pos].open - candles[li_end_pos].close
                )
                if li_span < cfg.min_leg_in_atr * c0.atr14 or li_disp <= 0.0:
                    continue

                li_start = candles[li_start_pos]
                if is_rbr and base_low <= li_start.open:
                    continue
                if not is_rbr and base_high >= li_start.open:
                    continue
                if cfg.require_leg_out_break_leg_in:
                    if is_rbr and c0.close <= li_high:
                        continue
                    if not is_rbr and c0.close >= li_low:
                        continue

                # Hybrid Base check: DomWick OR Small Base
                min_leg_span = min(li_span, lo_span)
                base_ok = True
                for bc in base_candles:
                    if is_dominant_wick(bc, cfg):
                        continue
                    bc_rng = bc.high - bc.low
                    bc_atr = bc.atr14 if bc.atr14 > 0.0 else c0.atr14
                    small_ok = (
                        cfg.allow_small_base
                        and bc_rng > 0.0
                        and bc_atr > 0.0
                        and min_leg_span > 0.0
                        and bc_rng <= cfg.small_base_max_atr * bc_atr
                        and bc_rng <= cfg.small_base_max_leg_ratio * min_leg_span
                    )
                    if not small_ok:
                        base_ok = False
                        break
                if not base_ok:
                    continue

                if is_rbr:
                    proximal = base_high
                    distal = (
                        min(base_low, lo_low)
                        if cfg.control_boundary_rule == ControlBoundaryRule.BASE_PLUS_LEGOUT_DISTAL
                        else base_low
                    )
                else:
                    proximal = base_low
                    distal = (
                        max(base_high, lo_high)
                        if cfg.control_boundary_rule == ControlBoundaryRule.BASE_PLUS_LEGOUT_DISTAL
                        else base_high
                    )

                bwidth = abs(proximal - distal)
                if bwidth <= 0.0:
                    continue

                return ControlZone(
                    control_id=next_control_id(),
                    control_type=ctype,
                    birth_bar=c0.bar_index,
                    birth_minute=c0.minute_epoch,
                    leg_in_bar=li_start.bar_index,
                    base_start_bar=b_start_bar,
                    base_end_bar=b_end_bar,
                    leg_out_bar=c0.bar_index,
                    proximal=proximal,
                    distal=distal,
                    base_width=bwidth,
                    atr_birth=c0.atr14,
                    status=ControlStatus.CANDIDATE,
                    point=distal,
                    leg_in_cnt=li_len,
                    base_cnt=base_len,
                    leg_out_cnt=lo_len,
                )

    return None


def detect_control_at_bar(
    candles: Sequence[Candle],
    idx: int,
    cfg: Engine2Config,
    next_control_id: Callable[[], int],
    existing_controls: Optional[Sequence[ControlZone]] = None,
) -> Optional[ControlZone]:
    """Run DetectControl at c0=candles[idx] as Leg-Out (Q2, R1, R22.1, or Multi-Candle S&D)."""
    if cfg.multi_candle_control:
        return _detect_control_multi_at_bar(
            candles=candles,
            idx=idx,
            cfg=cfg,
            next_control_id=next_control_id,
            existing_controls=existing_controls,
        )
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
