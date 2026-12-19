from __future__ import annotations

import pytest

from src.engine2.kage_bunshin_amd import (
    AMDPhase,
    AMDVariant,
    CausalAMDClassifier,
    _M5CausalEMA,
    evaluate_all_amd_variants_on_candles,
    evaluate_amd_on_candles,
    run_amd_kage_bunshin,
)
from src.engine2.models import Candle


def _make_m1(
    bar_idx: int,
    open_: float,
    high: float,
    low: float,
    close: float,
    *,
    minute_epoch: int | None = None,
    spread: float = 0.16,
) -> Candle:
    m_ep = bar_idx if minute_epoch is None else minute_epoch
    return Candle(
        bar_index=bar_idx,
        timestamp_ns=m_ep * 60_000_000_000,
        open=open_,
        high=high,
        low=low,
        close=close,
        spread=spread,
        atr14=1.0,
        minute_epoch=m_ep,
    )


def test_oos_2026_seal_rejected() -> None:
    with pytest.raises(ValueError, match="OOS_SEAL_VIOLATION"):
        run_amd_kage_bunshin(years=(2025, 2026), write_outputs=False)


def test_m5_causal_ema_updates_only_on_bucket_close() -> None:
    m5 = _M5CausalEMA()
    # Bucket 0: minutes 0..4
    for i, cpx in enumerate((100.0, 102.0, 104.0, 101.0, 105.0)):
        m5.push_m1(_make_m1(i, cpx, cpx + 0.5, cpx - 0.5, cpx, minute_epoch=i))
        assert not m5.ready
        assert m5.closed_bars == 0

    # Minute 5 starts Bucket 5 -> closes Bucket 0 with close=105.0
    m5.push_m1(_make_m1(5, 105.0, 110.0, 105.0, 109.0, minute_epoch=5))
    assert m5.ready
    assert m5.closed_bars == 1
    assert m5.ema21 == pytest.approx(105.0)
    assert m5.ema125 == pytest.approx(105.0)

    # Intra-bucket updates in minutes 6..9 must not change M5 EMA yet
    for i in range(6, 10):
        m5.push_m1(_make_m1(i, 109.0, 115.0, 108.0, 112.0, minute_epoch=i))
        assert m5.closed_bars == 1
        assert m5.ema21 == pytest.approx(105.0)

    # Minute 10 closes Bucket 5 with close=112.0
    m5.push_m1(_make_m1(10, 112.0, 113.0, 111.0, 112.5, minute_epoch=10))
    assert m5.closed_bars == 2
    expected_ema21 = 112.0 * (2.0 / 22.0) + 105.0 * (20.0 / 22.0)
    assert m5.ema21 == pytest.approx(expected_ema21)


def test_causal_amd_classifier_transitions_acc_manip_dist() -> None:
    for variant in AMDVariant:
        clf = CausalAMDClassifier(variant=variant)
        phases_seen: list[AMDPhase] = []
        events_seen: list[str] = []

        # 1. Warmup + tight oscillation -> ACCUMULATION
        for i in range(45):
            px = 2000.0 + (0.20 if i % 2 == 0 else -0.20)
            snap = clf.step(_make_m1(i, px - 0.1, px + 0.3, px - 0.3, px), atr14=1.0, merged_zones=[])
            phases_seen.append(snap.phase)

        assert phases_seen[-1] == AMDPhase.ACCUMULATION

        # 2. Sweep below acc_low and reclaim inside -> MANIP_SPRING
        acc_lo = clf.acc_low
        snap_sweep = clf.step(
            _make_m1(45, acc_lo + 0.1, acc_lo + 0.2, acc_lo - 0.8, acc_lo - 0.4),
            atr14=1.0,
            merged_zones=[],
        )
        # Reclaim next bar -> SPRING
        snap_spring = clf.step(
            _make_m1(46, acc_lo - 0.3, acc_lo + 0.6, acc_lo - 0.4, acc_lo + 0.3),
            atr14=1.0,
            merged_zones=[],
        )
        if snap_sweep.new_event:
            events_seen.append(snap_sweep.new_event)
        if snap_spring.new_event:
            events_seen.append(snap_spring.new_event)
        assert snap_spring.phase == AMDPhase.MANIP_SPRING
        assert "SPRING" in events_seen

        # 3. Strong upward rally -> EMA bull stack + breakout -> DIST_BULL
        for j in range(47, 75):
            base = 2001.0 + (j - 46) * 0.45
            snap = clf.step(
                _make_m1(j, base - 0.2, base + 0.4, base - 0.25, base + 0.35),
                atr14=1.0,
                merged_zones=[],
            )
            phases_seen.append(snap.phase)

        assert AMDPhase.DIST_BULL in phases_seen


def test_evaluate_all_amd_variants_single_pass_and_parity() -> None:
    candles: list[Candle] = []
    # Build ~220 synthetic M1 bars containing RBR / DBD structures, tight base, sweep, and breakout
    price = 2500.0
    for i in range(220):
        if 30 <= i < 33:  # RBR Leg-In / Base / Leg-Out sequence
            if i == 30:
                o, h, l, c = price, price + 1.8, price - 0.1, price + 1.6
            elif i == 31:
                o, h, l, c = price + 1.6, price + 2.0, price + 1.2, price + 1.65
            else:
                o, h, l, c = price + 1.65, price + 4.0, price + 1.5, price + 3.8
            price = c
        elif 40 <= i < 48:
            # Pullback touching the RBR zone around 2501.2..2502.0 then bounce
            if i < 44:
                o = price
                c = price - 0.6
                h = max(o, c) + 0.1
                l = min(o, c) - 0.1
            else:
                o = price
                c = price + 0.9
                h = max(o, c) + 0.15
                l = min(o, c) - 0.05
            price = c
        else:
            step = 0.25 if (i % 4 in (0, 1)) else -0.22
            if i > 140:
                step = 0.35
            o = price
            c = price + step
            h = max(o, c) + 0.3
            l = min(o, c) - 0.3
            price = c
        candles.append(_make_m1(i, o, h, l, c, spread=0.16))

    all_res = evaluate_all_amd_variants_on_candles(candles, eval_start_bar=25)
    assert set(all_res.keys()) == {v.value for v in AMDVariant}

    v1_single = evaluate_amd_on_candles(candles, AMDVariant.V1_EMA_M1, eval_start_bar=25)
    assert all_res[AMDVariant.V1_EMA_M1.value]["phase_share"] == v1_single["phase_share"]
    assert all_res[AMDVariant.V1_EMA_M1.value]["strategies"] == v1_single["strategies"]
    assert all_res[AMDVariant.V1_EMA_M1.value]["regime_separation"] == v1_single["regime_separation"]

    for v in AMDVariant:
        vr = all_res[v.value]
        total_share = sum(vr["phase_share"].values())
        assert total_share == pytest.approx(1.0, abs=1e-2)
        assert set(vr["strategies"].keys()) == {
            "PAC_RANGE_ALL",
            "PAC_RANGE_ACC",
            "PAC_RANGE_S2_ACC",
            "SNIPER_ALL",
            "SNIPER_DIST",
        }
