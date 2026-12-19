from __future__ import annotations

import pytest

from src.engine2.kage_bunshin_amd_v2 import (
    AMDPhase,
    AMDv2Variant,
    CausalHTFAMDClassifier,
    _AsianRangeTracker,
    _ClosedBucketTracker,
    evaluate_amd_v2_on_candles,
    run_amd_v2_kage_bunshin,
)
from src.engine2.models import Candle


def _bar(m_epoch: int, o: float, h: float, l: float, c: float, *, idx: int = 0, spread: float = 0.16) -> Candle:
    return Candle(
        bar_index=idx,
        timestamp_ns=m_epoch * 60_000_000_000,
        open=o,
        high=h,
        low=l,
        close=c,
        spread=spread,
        atr14=1.0,
        minute_epoch=m_epoch,
    )


def test_oos_2026_seal_rejected_v2() -> None:
    with pytest.raises(ValueError, match="OOS_SEAL_VIOLATION"):
        run_amd_v2_kage_bunshin(years=(2025, 2026), write_outputs=False)


def test_asian_range_tracker_strictly_causal_cutoff_07utc() -> None:
    asia = _AsianRangeTracker()
    day0 = 28900 * 1440  # Arbitrary UTC midnight

    # 00:00..06:59 UTC (420 mins) -> in_asia=True, asia_locked=False (cannot peek final AL/AH!)
    for m in range(420):
        px = 2600.0 + (2.0 if m == 120 else (-1.5 if m == 300 else 0.1))
        asia.push_m1(_bar(day0 + m, px, px + 0.5, px - 0.5, px, idx=m))
        assert asia.in_asia
        assert not asia.asia_locked

    # 07:00 UTC -> Asia session ends and locks AL..AH
    asia.push_m1(_bar(day0 + 420, 2600.0, 2600.5, 2599.5, 2600.2, idx=420))
    assert not asia.in_asia
    assert asia.asia_locked
    assert asia.asia_high == pytest.approx(2602.5)
    assert asia.asia_low == pytest.approx(2598.0)

    # Next UTC day 00:00 resets lock
    asia.push_m1(_bar(day0 + 1440, 2605.0, 2605.5, 2604.5, 2605.0, idx=421))
    assert asia.day_just_reset
    assert asia.in_asia
    assert not asia.asia_locked


def test_closed_bucket_tracker_m15_non_repaint() -> None:
    m15 = _ClosedBucketTracker(15)
    for m in range(15):
        closed = m15.push_m1(_bar(m, 100.0 + m, 101.0 + m, 99.0 + m, 100.5 + m, idx=m))
        assert closed is None
        assert m15.closed_count == 0
        assert not m15.ema_ready

    # Minute 15 opens new bucket -> emits closed 15m bar for bucket 0
    closed_0 = m15.push_m1(_bar(15, 114.5, 115.0, 114.0, 114.8, idx=15))
    assert closed_0 is not None
    assert closed_0.minute_epoch == 0
    assert closed_0.open == pytest.approx(100.0)
    assert closed_0.high == pytest.approx(115.0)
    assert closed_0.low == pytest.approx(99.0)
    assert closed_0.close == pytest.approx(114.5)
    assert m15.closed_count == 1
    assert m15.ema_ready


def test_htf_amd_v2_asia_sweep_spring_and_distribution() -> None:
    # Build 2 days of synthetic 1m data: Day 0 warms up M15(25+) & M5(30+), Day 1 tests Asia -> Spring -> Dist Bull
    base_day = 28900 * 1440
    candles: list[Candle] = []
    idx = 0

    # Day 0: 1440 bars oscillating gently around 2600
    for m in range(1440):
        px = 2600.0 + (0.6 if (m % 20) < 10 else -0.6)
        candles.append(_bar(base_day + m, px - 0.1, px + 0.4, px - 0.4, px, idx=idx))
        idx += 1

    # Day 1 Asia 00:00..06:59 UTC (420 bars) range [2598.0 .. 2602.0]
    day1 = base_day + 1440
    for m in range(420):
        px = 2600.0 + (1.5 if (m % 30) < 15 else -1.5)
        hi = 2602.0 if m == 100 else px + 0.3
        lo = 2598.0 if m == 200 else px - 0.3
        candles.append(_bar(day1 + m, px, hi, lo, px, idx=idx))
        idx += 1

    # London 07:00..07:09 UTC: dip below AL=2598.0 and reclaim at 07:05 M5 close
    for m in range(420, 425):
        lo = 2596.5 if m == 422 else 2598.2
        c = 2598.6 if m == 424 else 2597.8
        candles.append(_bar(day1 + m, 2598.2, 2598.8, lo, c, idx=idx))
        idx += 1

    # Trigger bucket roll at 07:05 -> closes [07:00..07:04] M5 bar with close=2598.6 >= AL(2598.0) -> SPRING
    # Then rally sharply past AH=2602.0 through 10:00 UTC to establish M15 bull EMA & DIST_BULL
    for m in range(425, 620):
        base = 2599.0 + (m - 424) * 0.15
        candles.append(_bar(day1 + m, base - 0.1, base + 0.3, base - 0.2, base + 0.2, idx=idx))
        idx += 1

    # Run CausalHTFAMDClassifier(V5_ASIA_BOX) step by step
    asia = _AsianRangeTracker()
    m5 = _ClosedBucketTracker(5)
    m15 = _ClosedBucketTracker(15)
    clf_v5 = CausalHTFAMDClassifier(AMDv2Variant.V5_ASIA_BOX)

    events: list[str] = []
    phases: list[AMDPhase] = []
    for c in candles:
        asia.push_m1(c)
        cm5 = m5.push_m1(c)
        cm15 = m15.push_m1(c)
        snap = clf_v5.step(c, m5, m15, cm5, cm15, asia, [], [])
        phases.append(snap.phase)
        if snap.new_event:
            events.append(snap.new_event)

    assert "SPRING" in events
    assert AMDPhase.MANIP_SPRING in phases
    assert AMDPhase.DIST_BULL in phases

    # Also verify full single-pass evaluation engine runs cleanly without errors
    res = evaluate_amd_v2_on_candles(candles, eval_start_bar=1440)
    assert set(res["variants"].keys()) == {v.value for v in AMDv2Variant}
    assert set(res["baseline"]["strategies"].keys()) == {
        "BASE_M5_CONF_15R",
        "BASE_M5_CONF_20R",
        "BASE_M5_CONF_20R_H4",
    }
