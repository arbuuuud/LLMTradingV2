from __future__ import annotations

import pytest

from src.engine2.kage_bunshin_amd_v3 import (
    _OpenV3Pos,
    _PendingV3Order,
    _fill_pending_v3,
    _step_open_v3,
    evaluate_amd_v3_multi_slippage_on_candles,
    evaluate_amd_v3_on_candles,
    run_amd_v3_kage_bunshin,
    run_amd_v3_oos_and_cost_stress,
)
from src.engine2.models import Candle, Direction


def _c(m_epoch: int, o: float, h: float, l: float, c: float, *, idx: int = 0, spread: float = 0.16) -> Candle:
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


def test_oos_2026_seal_rejected_v3() -> None:
    with pytest.raises(ValueError, match="OOS_SEAL_VIOLATION"):
        run_amd_v3_kage_bunshin(years=(2025, 2026), write_outputs=False)
    with pytest.raises(ValueError, match="OOS_SEAL_VIOLATION"):
        run_amd_v3_oos_and_cost_stress(allow_oos_2026=False, write_outputs=False)


def test_v3_trailing_atr_monotonic_and_no_same_bar_exit() -> None:
    trades: list[float] = []
    pnd = _PendingV3Order(Direction.BUY, hard_sl=2598.0, tp_price=None, trail_mult=3.0)
    fill_bar = _c(10, 2600.0, 2605.0, 2599.0, 2604.0, idx=10, spread=0.16)
    pos = _fill_pending_v3(pnd, 10, fill_bar, m15_atr=1.0, slippage_pts=0.05, eval_start_bar=0, trades_out=trades)
    assert pos is not None
    assert pos.entry_price == pytest.approx(2600.21)
    assert pos.init_sl == pytest.approx(2598.0)
    # Initial trailing SL ratcheted to max(2598.0, 2605.0 - 3.0*1.0) = 2602.0 for next bar
    assert pos.hard_sl == pytest.approx(2602.0)
    assert trades == []

    # Bar 11 pushes higher -> SL trails up to 2608.0 - 3.0 = 2605.0 (strictly monotonic)
    exit_11 = _step_open_v3(pos, _c(11, 2604.0, 2608.0, 2603.0, 2607.0, idx=11), m15_atr=1.0, slippage_pts=0.05)
    assert exit_11 is None
    assert pos.hard_sl == pytest.approx(2605.0)

    # Bar 12 hits trailing SL at 2605.0 -> exits with positive profit > +2R
    exit_12 = _step_open_v3(pos, _c(12, 2606.0, 2606.5, 2604.5, 2605.2, idx=12), m15_atr=1.0, slippage_pts=0.05)
    assert exit_12 == pytest.approx(2604.95)


def test_v3_evaluate_smoke_synthetic_stream() -> None:
    base_day = 28900 * 1440
    candles = []
    for i in range(1800):
        px = 2600.0 + (0.5 if (i % 18) < 9 else -0.45) + i * 0.002
        candles.append(_c(base_day + i, px - 0.1, px + 0.35, px - 0.35, px, idx=i))
    res = evaluate_amd_v3_on_candles(candles, eval_start_bar=1440)
    assert set(res["variants"].keys()) == {"AMD_V6_HTF_M15", "AMD_V7_HYBRID"}
    assert set(res["baseline"]["strategies"].keys()) == {
        "BASE_S3_20R",
        "BASE_S3_H4_20R",
        "BASE_S3_H4_TR3",
        "BASE_S3_H4_TR3_G",
    }
    for vn in ("AMD_V6_HTF_M15", "AMD_V7_HYBRID"):
        assert "TREND_S3_H4_TR3_G" in res["variants"][vn]["strategies"]
        assert "TREND_S3_H4_PROV_G" in res["variants"][vn]["strategies"]

    multi = evaluate_amd_v3_multi_slippage_on_candles(
        candles, eval_start_bar=1440, slippages=(0.05, 0.15, 0.30)
    )
    assert set(multi.keys()) == {0.05, 0.15, 0.30}
    assert multi[0.05]["variants"]["AMD_V7_HYBRID"]["strategies"] == res["variants"]["AMD_V7_HYBRID"]["strategies"]
