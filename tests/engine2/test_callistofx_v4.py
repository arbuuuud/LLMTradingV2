"""Unit tests for CallistoFX v4 multi-engine liquidity sweep primitives."""

from __future__ import annotations

from src.engine2.kage_bunshin_callistofx_v4 import (
    ALL_ENGINES,
    LevelSweepTracker,
    build_v4_clones,
)
from src.engine2.models import Candle


def _c(i: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(bar_index=i, timestamp_ns=i * 60_000_000_000, open=o, high=h, low=l, close=c, spread=0.2, minute_epoch=i)


def test_low_sweep_reclaim_and_window_expiry() -> None:
    tr = LevelSweepTracker(is_low=True, max_bars=5)
    tr.set_level(100.0)
    tr.push(_c(0, 101, 101.5, 100.5, 101), 0, True)
    assert not tr.swept
    tr.push(_c(1, 100.5, 100.6, 99.2, 99.5), 1, True)  # wick + close below
    assert tr.swept and not tr.reclaimed and tr.ext == 99.2
    tr.push(_c(2, 100.1, 100.8, 100.0, 100.3), 2, True)  # reclaim without new sweep bar
    assert tr.reclaimed and tr.valid(2)
    assert tr.valid(6) and not tr.valid(7)  # window measured from last sweep bar (1)


def test_high_sweep_inactive_hours_and_level_reset() -> None:
    tr = LevelSweepTracker(is_low=False, max_bars=10)
    tr.set_level(200.0)
    tr.push(_c(0, 199, 201, 198, 199.5), 0, False)  # inactive -> ignored
    assert not tr.swept
    tr.push(_c(1, 199, 201, 198, 199.5), 1, True)  # sweep + immediate reclaim same bar
    assert tr.swept and tr.reclaimed and tr.ext == 201
    tr.set_level(205.0)  # new level resets lifecycle
    assert not tr.swept and not tr.reclaimed
    tr.set_level(205.0)  # same level keeps state
    assert tr.level == 205.0


def test_no_reclaim_after_window() -> None:
    tr = LevelSweepTracker(is_low=True, max_bars=2)
    tr.set_level(50.0)
    tr.push(_c(0, 50.5, 50.6, 49.0, 49.2), 0, True)
    tr.push(_c(5, 50.1, 50.5, 50.0, 50.2), 5, True)  # reclaim too late (no new sweep)
    assert tr.swept and not tr.reclaimed and not tr.valid(5)


def test_clone_matrix_contains_controls_and_unions() -> None:
    names = {c.name: c for c in build_v4_clones()}
    assert "A_ASIA" in names and "PLACEBO_U_ALL" in names
    assert names["U_ALL"].engines == ALL_ENGINES
    assert names["PLACEBO_U_ALL"].is_placebo
    assert names["U_ALL_MAX2"].max_open == 2
