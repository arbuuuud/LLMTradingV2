"""Unit tests for M1..M15 resampling, causal MTF confluence, intersection merge, and strength scoring."""

from __future__ import annotations

from datetime import datetime, timezone

import polars as pl
import pytest

from src.engine2.detectors import detect_control_at_bar
from src.engine2.indicators import (
    ALL_MTF_M1_TO_M15,
    compute_causal_atr14_wilder_rma,
    resample_m1_to_tf,
    tf_to_minutes,
)
from src.engine2.models import (
    Candle,
    ControlStatus,
    ControlType,
    ControlZone,
    Engine2Config,
)
from src.engine2.mtf_confluence import (
    MTFConfluenceEngine,
    MTFZoneItem,
    merge_mtf_zones_intersection,
)


def _mk_zone(
    cid: int,
    ctype: ControlType,
    low: float,
    high: float,
    status: ControlStatus = ControlStatus.CANDIDATE,
) -> ControlZone:
    proximal = high if ctype == ControlType.RBR else low
    distal = low if ctype == ControlType.RBR else high
    return ControlZone(
        control_id=cid,
        control_type=ctype,
        birth_bar=20,
        birth_minute=2000,
        leg_in_bar=17,
        base_start_bar=18,
        base_end_bar=19,
        leg_out_bar=20,
        proximal=proximal,
        distal=distal,
        base_width=high - low,
        atr_birth=1.0,
        status=status,
        point=distal,
    )


def _mk_m1_candle(bar_idx: int, minute_epoch: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(
        bar_index=bar_idx,
        timestamp_ns=minute_epoch * 60 * 1_000_000_000,
        open=o,
        high=h,
        low=l,
        close=c,
        spread=0.20,
        atr14=1.0,
        minute_epoch=minute_epoch,
    )


def test_resample_all_m1_to_m15_timeframes() -> None:
    assert ALL_MTF_M1_TO_M15 == tuple(f"M{m}" for m in range(1, 16))
    for tf in ALL_MTF_M1_TO_M15:
        mins = tf_to_minutes(tf)
        assert 1 <= mins <= 15

    # 30 consecutive M1 bars starting 2025-01-02 00:00 UTC
    base_ts = datetime(2025, 1, 2, 0, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(30):
        rows.append(
            {
                "timestamp": base_ts.replace(minute=i),
                "open": 2650.0 + i * 0.1,
                "high": 2651.0 + i * 0.1,
                "low": 2649.5 + i * 0.1,
                "close": 2650.5 + i * 0.1,
                "mean_spread": 0.2,
            }
        )
    df_m1 = pl.DataFrame(rows)

    for tf in ("M4", "M6", "M7", "M8", "M9", "M11", "M13", "M14", "M15"):
        df_tf = resample_m1_to_tf(df_m1, tf)
        assert not df_tf.is_empty()
        mins = tf_to_minutes(tf)
        expected_bars = len(set(((int(r["timestamp"].timestamp()) // 60) // mins) for r in rows))
        assert len(df_tf) == expected_bars


def test_causal_m7_aggregator_no_repaint_and_atr_parity() -> None:
    engine = MTFConfluenceEngine(timeframes=("M1", "M7"), cfg=Engine2Config.wave1_locked())
    # Epoch minute aligned cleanly to 7: 28000000 % 7 == 0
    start_min = 28_000_000
    assert start_min % 7 == 0

    for i in range(140):  # 20 M7 bars
        o = 2650.0 + (i % 5) * 0.2
        c = o + (0.4 if i % 2 == 0 else -0.3)
        h = max(o, c) + 0.3
        l = min(o, c) - 0.3
        m1 = _mk_m1_candle(i, start_min + i, o, h, l, c)
        closed = engine.push_m1(m1)
        assert closed["M1"] is not None
        # M7 only closes on the first M1 bar of the NEXT 7-minute bucket (i % 7 == 0 and i > 0)
        if i > 0 and i % 7 == 0:
            assert closed["M7"] is not None
            assert closed["M7"].minute_epoch == start_min + ((i // 7) - 1) * 7
        else:
            assert closed["M7"] is None

    m7_candles = engine.streams["M7"].candles
    assert len(m7_candles) == 19  # 20th bucket still open (no lookahead)

    expected_atr = compute_causal_atr14_wilder_rma(
        [c.high for c in m7_candles],
        [c.low for c in m7_candles],
        [c.close for c in m7_candles],
        period=14,
    )
    for idx, c in enumerate(m7_candles):
        assert c.atr14 == pytest.approx(float(expected_atr[idx]), abs=1e-9)


def test_intersection_merge_3way_overlap_and_strength() -> None:
    items = [
        MTFZoneItem("M3", 3, _mk_zone(1, ControlType.RBR, 100.0, 102.0, ControlStatus.PROVEN)),
        MTFZoneItem("M5", 5, _mk_zone(2, ControlType.RBR, 100.5, 103.0, ControlStatus.PROVEN)),
        MTFZoneItem("M15", 15, _mk_zone(3, ControlType.RBR, 100.8, 102.5, ControlStatus.CANDIDATE)),
    ]
    # Default calibrated mode: integer tf_count (S=3)
    merged_tf = merge_mtf_zones_intersection(items, min_tf_count=1)
    assert len(merged_tf) == 1
    mtf = merged_tf[0]
    assert mtf.control_type == ControlType.RBR
    assert mtf.low == pytest.approx(100.8)
    assert mtf.high == pytest.approx(102.0)
    assert mtf.proximal == pytest.approx(102.0)
    assert mtf.distal == pytest.approx(100.8)
    assert mtf.timeframes == ("M3", "M5", "M15")
    assert mtf.tf_count == 3
    assert mtf.proven_count == 2
    assert mtf.candidate_count == 1
    assert mtf.strength_score == pytest.approx(3.0)
    assert mtf.strength_tier == "MODERATE"

    # Weighted mode still supported explicitly
    merged_w = merge_mtf_zones_intersection(items, min_tf_count=2, strength_mode="weighted")
    assert merged_w[0].strength_score == pytest.approx(5.5333, abs=1e-4)


def test_intersection_merge_splits_non_mutual_chain_and_isolates_directions() -> None:
    # 1 M2 containing 2 separate M1s -> 2 separate S=2 boxes; plus solo DBD S=1; EXPIRED excluded.
    items = [
        MTFZoneItem("M1", 1, _mk_zone(1, ControlType.RBR, 100.2, 101.5, ControlStatus.PROVEN)),
        MTFZoneItem("M1", 1, _mk_zone(2, ControlType.RBR, 103.0, 104.2, ControlStatus.PROVEN)),
        MTFZoneItem("M2", 2, _mk_zone(3, ControlType.RBR, 100.0, 105.0, ControlStatus.PROVEN)),
        MTFZoneItem("M5", 5, _mk_zone(4, ControlType.DBD, 100.5, 102.5, ControlStatus.PROVEN)),
        MTFZoneItem("M15", 15, _mk_zone(5, ControlType.RBR, 100.5, 102.5, ControlStatus.EXPIRED)),
    ]
    merged_all = merge_mtf_zones_intersection(items, min_tf_count=1)
    assert len(merged_all) == 3  # 2x RBR S=2 ([M1,M2]) + 1x DBD S=1 ([M5])

    rbr_merged = [m for m in merged_all if m.control_type == ControlType.RBR]
    assert len(rbr_merged) == 2
    assert rbr_merged[0].low == pytest.approx(100.2) and rbr_merged[0].high == pytest.approx(101.5)
    assert rbr_merged[1].low == pytest.approx(103.0) and rbr_merged[1].high == pytest.approx(104.2)
    assert all(m.strength_score == pytest.approx(2.0) and m.timeframes == ("M1", "M2") for m in rbr_merged)

    dbd_solo = [m for m in merged_all if m.control_type == ControlType.DBD]
    assert len(dbd_solo) == 1
    assert dbd_solo[0].strength_score == pytest.approx(1.0)

    # include_candidates=False filters CANDIDATE zones out
    items_cand = [
        MTFZoneItem("M1", 1, _mk_zone(1, ControlType.RBR, 100.0, 102.0, ControlStatus.PROVEN)),
        MTFZoneItem("M5", 5, _mk_zone(2, ControlType.RBR, 100.5, 102.5, ControlStatus.CANDIDATE)),
    ]
    assert len(merge_mtf_zones_intersection(items_cand, min_tf_count=2, include_candidates=False)) == 0


def test_multi_candle_dbd_small_base_and_anti_duplicate() -> None:
    cfg = Engine2Config.mtf_calibrated(timeframe="M1")
    candles: list[Candle] = []
    # 15 warmup bars with ATR14 = 1.0
    for i in range(15):
        candles.append(
            Candle(
                bar_index=i,
                timestamp_ns=i * 60 * 1_000_000_000,
                open=2660.0,
                high=2660.5,
                low=2659.5,
                close=2660.0,
                spread=0.2,
                atr14=1.0,
                minute_epoch=i,
            )
        )

    # 2-candle bearish Leg-In (each < 0.8*ATR, combined >= 0.8*ATR), 1 small full-body Base, 2-candle bearish Leg-Out
    seq = [
        (2660.0, 2660.05, 2659.55, 2659.60),  # bar 15: LI1 (bear, rng=0.50, body=0.40 -> br=0.80)
        (2659.6, 2659.65, 2659.10, 2659.15),  # bar 16: LI2 (bear, rng=0.55 < 0.8*ATR, combined span=0.95 >= 0.8*ATR)
        (2659.15, 2659.45, 2659.05, 2659.40),  # bar 17: Small full-body Base (rng=0.40 <= 0.6*ATR, body=0.25 -> wick=0.375 < 0.60!)
        (2659.4, 2659.45, 2658.35, 2658.45),  # bar 18: LO1 (rng=1.1 < 1.5*ATR -> not detected yet)
        (2658.45, 2658.50, 2657.40, 2657.50),  # bar 19: LO2 (rng=1.1, combined span=2.05 >= 1.5*ATR -> detected [2-1-2]!)
        (2657.50, 2657.55, 2656.50, 2656.60),  # bar 20: LO3 -> must NOT duplicate same Base!
    ]
    for offset, (o, h, l, c) in enumerate(seq):
        idx = 15 + offset
        candles.append(
            Candle(
                bar_index=idx,
                timestamp_ns=idx * 60 * 1_000_000_000,
                open=o,
                high=h,
                low=l,
                close=c,
                spread=0.2,
                atr14=1.0,
                minute_epoch=idx,
            )
        )

    detected: list[ControlZone] = []
    cid = 1
    for idx in range(len(candles)):
        ctrl = detect_control_at_bar(
            candles, idx, cfg, lambda: cid, existing_controls=detected
        )
        if ctrl is not None:
            detected.append(ctrl)
            cid += 1

    assert len(detected) == 1
    z = detected[0]
    assert z.control_type == ControlType.DBD
    assert z.birth_bar == 19
    assert z.leg_in_cnt == 2 and z.base_cnt == 1 and z.leg_out_cnt == 2
    assert z.proximal == pytest.approx(2659.05)  # base_low (wick-to-wick)
    assert z.distal == pytest.approx(2659.45)    # base_high (wick-to-wick)


def test_mtf_confluence_engine_end_to_end_m1_to_m3() -> None:
    cfg = Engine2Config.wave1_locked().model_copy(update={"min_leg_out_atr": 0.5})
    engine = MTFConfluenceEngine(timeframes=("M1", "M2", "M3"), cfg=cfg)
    start_min = 28_000_002  # aligned cleanly to 6 (divisible by 1, 2, 3)
    assert start_min % 6 == 0

    # Warmup 60 M1 bars (20 M3 bars -> ATR14 ready on M1, M2, M3)
    price = 2650.0
    bar_idx = 0
    for i in range(60):
        o = price
        c = price + (0.2 if i % 2 == 0 else -0.2)
        h = max(o, c) + 0.3
        l = min(o, c) - 0.3
        engine.push_m1(_mk_m1_candle(bar_idx, start_min + bar_idx, o, h, l, c))
        bar_idx += 1

    # Construct 3-bar M3-aligned RBR (each M3 bar = 3 M1 bars):
    # Bar 0..2 (M3 Leg-In): strong bullish candle 2650.0 -> 2652.0
    # Bar 3..5 (M3 Base): small wick-dominant candle 2652.0..2652.8 (low=2651.2 > 2650.0)
    # Bar 6..8 (M3 Leg-Out): strong bullish candle 2652.2 -> 2655.0 (close > 2652.8)
    # Plus M1 bar 8 also forms M1 RBR inside/near [2651.2, 2652.8]!
    scripted = [
        # M3 Leg-In (minutes 0,1,2)
        (2650.0, 2650.9, 2649.9, 2650.8),
        (2650.8, 2651.5, 2650.7, 2651.4),
        (2651.4, 2652.1, 2651.3, 2652.0),
        # M3 Base (minutes 3,4,5)
        (2652.0, 2652.6, 2651.5, 2652.1),
        (2652.1, 2652.8, 2651.2, 2652.2),
        (2652.2, 2652.7, 2651.8, 2652.2),
        # M3 Leg-Out (minutes 6,7,8): also creates an M1 RBR at minute 6->7->8!
        (2652.2, 2653.4, 2652.1, 2653.3),  # M1 Leg-In (body 1.1 / rng 1.3 = 0.85)
        (2653.3, 2653.9, 2652.5, 2653.4),  # M1 Base (body 0.1 / rng 1.4 -> wick=0.93, low=2652.5 > 2652.2)
        (2653.4, 2655.1, 2653.3, 2655.0),  # M1 Leg-Out (close 2655.0 > 2653.9)
        # Minute 9 closes M3 Leg-Out bucket
        (2655.0, 2655.3, 2654.8, 2655.1),
    ]
    for o, h, l, c in scripted:
        engine.push_m1(_mk_m1_candle(bar_idx, start_min + bar_idx, o, h, l, c))
        bar_idx += 1

    active = engine.active_zones(include_candidates=True)
    tfs_detected = {z.timeframe for z in active if z.zone.control_type == ControlType.RBR}
    assert "M1" in tfs_detected
    assert "M3" in tfs_detected
    # Ensure merged_zones runs cleanly without error
    merged = engine.merged_zones(min_tf_count=1)
    assert len(merged) >= 1
    assert all(m.high > m.low for m in merged)
