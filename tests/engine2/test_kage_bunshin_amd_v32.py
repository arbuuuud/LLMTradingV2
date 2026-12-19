from __future__ import annotations

import pytest

from src.engine2.kage_bunshin_amd_v2 import (
    AMDPhase,
    AMDv2Variant,
    CausalHTFAMDClassifier,
    _AsianRangeTracker,
    _ClosedBucketTracker,
)
from src.engine2.kage_bunshin_amd_v32 import (
    V32_VARIANTS,
    evaluate_amd_v32_on_candles,
    run_amd_v32_kage_bunshin,
    run_amd_v32_oos_check,
)
from src.engine2.models import Candle


def _bar(m_epoch: int, o: float, h: float, l: float, c: float, *, idx: int = 0) -> Candle:
    return Candle(
        bar_index=idx,
        timestamp_ns=m_epoch * 60_000_000_000,
        open=o,
        high=h,
        low=l,
        close=c,
        spread=0.16,
        atr14=1.0,
        minute_epoch=m_epoch,
    )


def test_oos_2026_seal_rejected_v32() -> None:
    with pytest.raises(ValueError, match="OOS_SEAL_VIOLATION"):
        run_amd_v32_kage_bunshin(years=(2025, 2026), write_outputs=False)
    with pytest.raises(ValueError, match="OOS_SEAL_VIOLATION"):
        run_amd_v32_oos_check(allow_oos_2026=False, write_outputs=False)


def test_delayed_sweep_window_12_and_manip_before_dist_gate() -> None:
    base_day = 28900 * 1440
    candles: list[Candle] = []
    idx = 0
    for m in range(1440):
        px = 2600.0 + (0.6 if (m % 20) < 10 else -0.6)
        candles.append(_bar(base_day + m, px - 0.1, px + 0.4, px - 0.4, px, idx=idx))
        idx += 1

    # Day 1 Asia range [2598.0 .. 2602.0]
    day1 = base_day + 1440
    for m in range(420):
        px = 2600.0 + (1.5 if (m % 30) < 15 else -1.5)
        hi = 2602.0 if m == 100 else px + 0.3
        lo = 2598.0 if m == 200 else px - 0.3
        candles.append(_bar(day1 + m, px, hi, lo, px, idx=idx))
        idx += 1

    # Stay below AL=2598.0 for 8 M5 bars (40 mins > W6 30m!) then reclaim on bar 9 -> W12 catches SPRING, W6 flips DIST_BEAR!
    for m in range(420, 470):
        if m < 460:
            candles.append(_bar(day1 + m, 2597.4, 2597.6, 2596.8, 2597.1, idx=idx))
        else:
            candles.append(_bar(day1 + m, 2597.8, 2599.2, 2597.5, 2598.9, idx=idx))
        idx += 1

    def _run_clf(w_bars: int, req_manip: bool) -> tuple[list[str], list[AMDPhase]]:
        asia = _AsianRangeTracker()
        m5 = _ClosedBucketTracker(5)
        m15 = _ClosedBucketTracker(15)
        clf = CausalHTFAMDClassifier(
            AMDv2Variant.V7_HYBRID,
            max_sweep_m5_bars=w_bars,
            require_manip_before_dist=req_manip,
        )
        evs, phs = [], []
        for c in candles:
            asia.push_m1(c)
            cm5 = m5.push_m1(c)
            cm15 = m15.push_m1(c)
            sn = clf.step(c, m5, m15, cm5, cm15, asia, [], [])
            phs.append(sn.phase)
            if sn.new_event:
                evs.append(sn.new_event)
        return evs, phs

    ev_w6, ph_w6 = _run_clf(6, False)
    ev_w12, ph_w12 = _run_clf(12, False)
    ev_w12_m, ph_w12_m = _run_clf(12, True)
    ev_w6_m, ph_w6_m = _run_clf(6, True)

    assert "DIST_BEAR" in ev_w6
    assert "SPRING" in ev_w12
    assert AMDPhase.MANIP_SPRING in ph_w12
    assert AMDPhase.MANIP_SPRING in ph_w12_m
    # W6 with manip_only refuses direct breakout to DIST_BEAR without prior manipulation
    assert AMDPhase.DIST_BEAR not in ph_w6_m


def test_v32_evaluate_smoke() -> None:
    base_day = 28900 * 1440
    candles = [_bar(base_day + i, 2600.0, 2600.3, 2599.7, 2600.1, idx=i) for i in range(1600)]
    res = evaluate_amd_v32_on_candles(candles, eval_start_bar=1440)
    assert set(res.keys()) == set(V32_VARIANTS.keys())
