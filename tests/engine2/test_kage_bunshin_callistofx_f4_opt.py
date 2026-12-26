"""Unit tests for Kage Bunshin Study B (CallistoFX F4_FRESH_POI_24 Optimization)."""

from __future__ import annotations

import pytest

from src.engine2.callistofx import CallistoZone, ZoneKind
from src.engine2.kage_bunshin_callistofx_f4_opt import (
    _build_f4_clones,
    has_fresh_poi_ttl,
    is_displacement_candle,
    run_f4_opt_study,
)
from src.engine2.models import Candle, Direction


def _bar(i: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(
        bar_index=i,
        timestamp_ns=i * 60_000_000_000,
        open=o,
        high=h,
        low=l,
        close=c,
        spread=0.20,
        minute_epoch=i,
    )


def test_has_fresh_poi_ttl_respects_ifvg_age_and_mitigation() -> None:
    stale_ifvg = CallistoZone(
        zone_id=1,
        timeframe="M5",
        kind=ZoneKind.IFVG,
        direction=Direction.BUY,
        low=1999.0,
        high=2001.0,
        created_bar=10,
        inverted_from_fvg=True,
    )
    assert not has_fresh_poi_ttl(
        direction=Direction.BUY,
        lo_b=2000.0,
        hi_b=2002.0,
        smc_m5=[stale_ifvg],
        smc_m15=[],
        c5_bar_index=30,
        c15_bar_index=10,
        m5_ttl=12,
        m15_ttl=4,
    )
    assert has_fresh_poi_ttl(
        direction=Direction.BUY,
        lo_b=2000.0,
        hi_b=2002.0,
        smc_m5=[stale_ifvg],
        smc_m15=[],
        c5_bar_index=30,
        c15_bar_index=10,
        m5_ttl=24,
        m15_ttl=8,
    )
    mitigated_fvg = CallistoZone(
        zone_id=2,
        timeframe="M5",
        kind=ZoneKind.FVG,
        direction=Direction.BUY,
        low=1999.0,
        high=2001.0,
        created_bar=29,
        mitigated=True,
    )
    assert not has_fresh_poi_ttl(
        direction=Direction.BUY,
        lo_b=2000.0,
        hi_b=2002.0,
        smc_m5=[mitigated_fvg],
        smc_m15=[],
        c5_bar_index=30,
        c15_bar_index=10,
        m5_ttl=24,
        m15_ttl=8,
    )


def test_is_displacement_candle() -> None:
    bull = _bar(1, 2000.0, 2002.0, 1999.8, 2001.8)  # body=1.8, range=2.2 (0.818)
    assert is_displacement_candle(bull, Direction.BUY, atr14=1.0, body_ratio_min=0.65, range_atr_mult=1.5)
    assert not is_displacement_candle(bull, Direction.SELL, atr14=1.0, body_ratio_min=0.65)
    assert not is_displacement_candle(bull, Direction.BUY, atr14=2.0, body_ratio_min=0.65, range_atr_mult=1.5)


def test_f4_clone_matrix_and_oos_seal() -> None:
    names = {c.name for c in _build_f4_clones()}
    assert "B0_F1_CTRL_3R" in names
    assert "B1_F4_24_CTRL_3R" in names
    assert "PLACEBO_F4_BUY_3R" in names
    assert "PLACEBO_F4_SELL_3R" in names
    assert "B3_F4_DISP_065_3R" in names
    assert "B5_F4_H4EMA_BOTH_3R" in names
    assert "B8_F4_DISP15_SELL_3R" in names
    assert "B8_F4_DISP15_BUY_3R" in names
    with pytest.raises(ValueError, match="OOS SEAL"):
        run_f4_opt_study(start_year=2025, end_year=2026, allow_oos_2026=False, output_path=None)
