"""Causal ATR(14) Wilder RMA, spread sanitizer, UTC resampler, and R25 daily TF selector."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import math
from statistics import median
from typing import Iterable, Sequence

import numpy as np
import polars as pl

from src.engine2.models import Candle

_TF_POLARS_EVERY: dict[str, str] = {
    "M1": "1m",
    "M2": "2m",
    "M3": "3m",
    "M4": "4m",
    "M5": "5m",
    "M6": "6m",
    "M7": "7m",
    "M8": "8m",
    "M9": "9m",
    "M10": "10m",
    "M11": "11m",
    "M12": "12m",
    "M13": "13m",
    "M14": "14m",
    "M15": "15m",
    "M30": "30m",
    "H1": "1h",
}

ALL_MTF_M1_TO_M15: tuple[str, ...] = tuple(f"M{m}" for m in range(1, 16))


def tf_to_minutes(timeframe: str) -> int:
    """Convert Engine 2 timeframe label (e.g. 'M1'..'M15', 'M30', 'H1') to minutes."""
    tf = timeframe.upper().strip()
    if tf.startswith("M") and tf[1:].isdigit():
        mins = int(tf[1:])
        if mins >= 1:
            return mins
    if tf.startswith("H") and tf[1:].isdigit():
        hrs = int(tf[1:])
        if hrs >= 1:
            return hrs * 60
    raise ValueError(f"Unsupported timeframe: {timeframe!r}")

_R25_DEFAULT_CANDIDATE_TFS: tuple[str, ...] = ("M1", "M3", "M5", "M15", "M30")


def compute_causal_atr14_wilder_rma(
    high: Sequence[float] | np.ndarray,
    low: Sequence[float] | np.ndarray,
    close: Sequence[float] | np.ndarray,
    period: int = 14,
) -> np.ndarray:
    """Compute strictly causal Wilder RMA ATR(period).

    Bars 0..period-2 return 0.0 (warmup guard R22.1). Bar period-1 is seeded
    with SMA(TR[0:period]), and bar t >= period uses:
        ATR[t] = (ATR[t-1] * (period - 1) + TR[t]) / period
    """
    n = len(high)
    if not (len(low) == n and len(close) == n):
        raise ValueError("high, low, close lengths must match")
    if period < 1:
        raise ValueError(f"period must be >= 1, got {period}")

    atr = np.zeros(n, dtype=np.float64)
    if n == 0:
        return atr

    h_arr = np.asarray(high, dtype=np.float64)
    l_arr = np.asarray(low, dtype=np.float64)
    c_arr = np.asarray(close, dtype=np.float64)

    tr = np.empty(n, dtype=np.float64)
    tr[0] = max(0.0, float(h_arr[0] - l_arr[0]))
    if n > 1:
        hl = h_arr[1:] - l_arr[1:]
        hc = np.abs(h_arr[1:] - c_arr[:-1])
        lc = np.abs(l_arr[1:] - c_arr[:-1])
        tr[1:] = np.maximum(0.0, np.maximum(hl, np.maximum(hc, lc)))

    if n < period:
        return atr

    seed = float(np.mean(tr[:period]))
    atr[period - 1] = seed
    inv_p = 1.0 / float(period)
    pm1 = float(period - 1)
    prev = seed
    for i in range(period, n):
        prev = (prev * pm1 + float(tr[i])) * inv_p
        atr[i] = prev
    return atr


def sanitize_spreads(
    raw_spreads: Sequence[float] | np.ndarray,
    window: int = 100,
    fallback_spread: float = 0.20,
) -> np.ndarray:
    """Replace <= 0 or non-finite spreads with causal rolling median of last `window` valid spreads (R18.4)."""
    n = len(raw_spreads)
    out = np.empty(n, dtype=np.float64)
    hist: deque[float] = deque(maxlen=window)

    for i, val in enumerate(raw_spreads):
        fval = float(val)
        if math.isfinite(fval) and fval > 0.0:
            hist.append(fval)
            out[i] = fval
        else:
            if hist:
                out[i] = float(median(hist))
            else:
                out[i] = float(fallback_spread)
    return out


def resample_m1_to_tf(df_m1: pl.DataFrame, timeframe: str) -> pl.DataFrame:
    """Deterministic UTC :00 resample from M1 Parquet schema (R20.3, R21.5)."""
    tf = timeframe.upper().strip()
    if tf == "M1":
        return df_m1.sort("timestamp")
    if tf not in _TF_POLARS_EVERY:
        raise ValueError(f"Unsupported timeframe: {timeframe!r}")

    every = _TF_POLARS_EVERY[tf]
    df_sorted = df_m1.sort("timestamp")
    aggs = [
        pl.col("open").first(),
        pl.col("high").max(),
        pl.col("low").min(),
        pl.col("close").last(),
    ]
    if "tick_volume" in df_sorted.columns:
        aggs.append(pl.col("tick_volume").sum())
    if "mean_spread" in df_sorted.columns:
        aggs.append(pl.col("mean_spread").mean())
    if "max_spread" in df_sorted.columns:
        aggs.append(pl.col("max_spread").max())

    return df_sorted.group_by_dynamic(
        "timestamp", every=every, closed="left", label="left"
    ).agg(aggs)


def _timestamp_to_epoch_ns_and_minute(ts_val: object) -> tuple[int, int]:
    if isinstance(ts_val, datetime):
        dt = ts_val if ts_val.tzinfo is not None else ts_val.replace(tzinfo=timezone.utc)
        sec = int(dt.timestamp())
        return sec * 1_000_000_000, sec // 60
    if isinstance(ts_val, (int, float, np.integer, np.floating)):
        ival = int(ts_val)
        # Heuristic: Polars Datetime('us') -> epoch microseconds
        if ival > 10**16:
            sec = ival // 1_000_000_000
            return ival, sec // 60
        if ival > 10**13:
            sec = ival // 1_000_000
            return ival * 1_000, sec // 60
        if ival > 10**10:
            sec = ival // 1_000
            return ival * 1_000_000, sec // 60
        return ival * 1_000_000_000, ival // 60
    raise TypeError(f"Unsupported timestamp type: {type(ts_val)}")


def build_candles_from_polars(
    df: pl.DataFrame,
    atr_period: int = 14,
    spread_window: int = 100,
    fallback_spread: float = 0.20,
) -> list[Candle]:
    """Convert a Polars OHLC+spread DataFrame into causal Engine 2 Candle objects."""
    if df.is_empty():
        return []

    df_sorted = df.sort("timestamp")
    opens = df_sorted["open"].to_numpy()
    highs = df_sorted["high"].to_numpy()
    lows = df_sorted["low"].to_numpy()
    closes = df_sorted["close"].to_numpy()

    if "mean_spread" in df_sorted.columns:
        raw_spreads = df_sorted["mean_spread"].to_numpy()
    elif "spread" in df_sorted.columns:
        raw_spreads = df_sorted["spread"].to_numpy()
    else:
        raw_spreads = np.full(len(df_sorted), fallback_spread, dtype=np.float64)

    spreads = sanitize_spreads(raw_spreads, window=spread_window, fallback_spread=fallback_spread)
    atrs = compute_causal_atr14_wilder_rma(highs, lows, closes, period=atr_period)
    timestamps = df_sorted["timestamp"].to_list()

    candles: list[Candle] = []
    for idx in range(len(df_sorted)):
        ts_ns, minute_epoch = _timestamp_to_epoch_ns_and_minute(timestamps[idx])
        candles.append(
            Candle(
                bar_index=idx,
                timestamp_ns=ts_ns,
                open=float(opens[idx]),
                high=float(highs[idx]),
                low=float(lows[idx]),
                close=float(closes[idx]),
                spread=float(spreads[idx]),
                atr14=float(atrs[idx]),
                minute_epoch=minute_epoch,
            )
        )
    return candles


def select_daily_timeframe_r25(
    tf_daily_medians: dict[str, dict[object, tuple[float, int]]],
    current_utc_date: object,
    candidate_tfs: Iterable[str] = _R25_DEFAULT_CANDIDATE_TFS,
    min_atr_spread_ratio: float = 1.5,
    rolling_days: int = 10,
    min_m1_bars_per_day: int = 60,
    fallback_tf: str = "M30",
) -> str:
    """Select active TF once daily at 00:00 UTC using purely causal [D-10..D-1] days (R25).

    `tf_daily_medians[tf][utc_date] = (daily_median_atr_over_spread, m1_bars_count_on_day)`
    Excludes short Sunday UTC open sessions (`m1_bars_count < min_m1_bars_per_day`) and avoids
    any fixed-dollar thresholds (R19.2 scale invariance).
    """
    for tf in candidate_tfs:
        day_map = tf_daily_medians.get(tf)
        if not day_map:
            continue
        eligible_days = sorted(
            d
            for d, (ratio_med, m1_count) in day_map.items()
            if d < current_utc_date and m1_count >= min_m1_bars_per_day and math.isfinite(ratio_med)
        )
        if len(eligible_days) < rolling_days:
            continue
        recent_ratios = [day_map[d][0] for d in eligible_days[-rolling_days:]]
        if median(recent_ratios) >= min_atr_spread_ratio:
            return tf
    return fallback_tf
