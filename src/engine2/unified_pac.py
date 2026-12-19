"""Unified PAC (Pivot & Control Priority) Deterministic Strategy & Portfolio Engine.

Validates and executes the Stage 3 Wave 3 causal architecture across IS-Train (2016-2024),
IS-Val (2025), and 1x Final Sealed OOS (2026+):
- Uniform Occam constants across timeframes (no per-TF parameter tuning)
- Engine 1 validated macro/anti-chop guards:
    * D1 + H4 EMA50 & EMA50 slope directional alignment (strict closed HTF bars)
    * H4 Kaufman Efficiency Ratio(20) >= 0.24 anti-chop gate
    * Freight-Train Guard (bar range <= 1.8*ATR14, ATR14 / ATR100_mean < 1.45)
    * Session windows & 2-bar Post-SL cooldown
- Entries (1-bar Sweep-Reclaim, next-bar open fill, Control > Pivot > PDHL priority):
    1. M15 Control (RBR/DBD) E3 (leg >= 1.2 ATR, S07-19 UTC, RR 2.0)
    2. M30 Control (RBR/DBD) E3 (leg >= 1.2 ATR, S07-19 UTC, Trail 3.0 ATR)
    3. M15 PAC Pivot Sweep (min_dep >= 1.5 ATR, S07-16 UTC, Trail 3.0 ATR)
    4. M30 PAC Pivot Sweep (min_dep >= 1.5 ATR, S07-16 UTC, Trail 3.0 ATR)
    5. H1 Daily Liquidity (PDH/PDL) Sweep (S07-16 UTC, Trail 3.0 ATR)
- Global exposure hard cap: MAX_2_PER_DIR (max 2R open per direction)
- Simulator invariants: Bid/Ask spread asymmetry, R8 Gap-Open SL fill, SL-before-TP,
  allow_same_bar_exit_after_open_fill=False, Fixed-Risk 1R, broker SL invariants.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from pathlib import Path
import statistics
from typing import Any, Optional, Sequence

import numpy as np
import polars as pl
from pydantic import BaseModel, Field

from src.engine2.detectors import detect_control_at_bar, detect_pivots_at_bar
from src.engine2.indicators import build_candles_from_polars, resample_m1_to_tf
from src.engine2.models import (
    Candle,
    ControlType,
    Direction,
    Engine2Config,
    Pivot,
    validate_broker_order_invariant,
)
from src.engine2.registry import ControlRegistry, PivotRegistry

DEFAULT_PARQUET_PATH = Path("data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet")


class UnifiedPACConfig(BaseModel):
    """Frozen Stage 3 Unified PAC Sweep-Reclaim configuration."""

    slippage_pts: float = Field(default=0.05, ge=0.0)
    max_per_direction: Optional[int] = Field(default=2, ge=1, le=5)
    include_pdhl: bool = True

    # Uniform PAC geometry & indicator thresholds
    ctrl_leg_out_atr: float = Field(default=1.20, gt=0.0)
    piv_min_departure_atr: float = Field(default=1.50, gt=0.0)
    h4_ema_period: int = Field(default=50, ge=10)
    d1_ema_period: int = Field(default=50, ge=10)
    h4_er_period: int = Field(default=20, ge=5)
    h4_er_min: float = Field(default=0.24, ge=0.0, le=1.0)
    atr_baseline_window: int = Field(default=100, ge=20)

    # Anti-spike & cooldown guards
    freight_train_atr_mult: float = Field(default=1.80, gt=0.5)
    atr_shock_ratio_max: float = Field(default=1.45, gt=1.0)
    cooldown_bars_after_sl: int = Field(default=2, ge=0)

    # Sessions (UTC hour inclusive)
    ctrl_session_utc: tuple[int, int] = (7, 19)
    piv_session_utc: tuple[int, int] = (7, 16)

    # SL & Exit rules
    ctrl_sl_atr: float = Field(default=1.50, gt=0.0)
    piv_sl_atr: float = Field(default=2.00, gt=0.0)
    m15_ctrl_rr: float = Field(default=2.00, gt=0.5)
    trail_atr_mult: float = Field(default=3.00, gt=0.5)
    min_risk_atr: float = Field(default=0.80, gt=0.0)
    min_risk_pts: float = Field(default=1.50, ge=0.50)
    min_buffer_pts: float = Field(default=0.50, ge=0.50)
    max_control_age_bars: int = Field(default=240, ge=20)
    max_pivot_age_bars: int = Field(default=200, ge=20)
    max_pivot_sweep_atr: float = Field(default=1.50, gt=0.1)


@dataclass(slots=True)
class UnifiedTrade:
    """Single closed trade record produced causally by Unified PAC."""

    module: str
    priority: int
    timeframe: str
    direction: Direction
    entry_ts_ns: int
    exit_ts_ns: int
    entry_bar: int
    exit_bar: int
    entry_price: float
    exit_price: float
    initial_sl: float
    final_sl: float
    tp_price: Optional[float]
    risk_pts: float
    pnl_r: float
    exit_reason: str
    anchor_level: Optional[float] = None


@dataclass(slots=True)
class UnifiedSummary:
    """Standard Fixed-Risk 1R performance summary."""

    trades: int
    win_rate_pct: float
    sum_r: float
    expectancy_r: float
    t_stat: float
    profit_factor: float
    max_dd_r: float
    max_losing_streak: int
    max_concurrent: int
    worst_trade_r: float
    buy_trades: int
    buy_expectancy_r: float
    sell_trades: int
    sell_expectancy_r: float
    positive_years: int
    total_years: int
    yearly_r: dict[int, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trades": self.trades,
            "win_rate_pct": round(self.win_rate_pct, 2),
            "sum_r": round(self.sum_r, 4),
            "expectancy_r": round(self.expectancy_r, 4),
            "t_stat": round(self.t_stat, 3),
            "profit_factor": round(self.profit_factor, 4),
            "max_dd_r": round(self.max_dd_r, 4),
            "max_losing_streak": self.max_losing_streak,
            "max_concurrent": self.max_concurrent,
            "worst_trade_r": round(self.worst_trade_r, 4),
            "buy_trades": self.buy_trades,
            "buy_expectancy_r": round(self.buy_expectancy_r, 4),
            "sell_trades": self.sell_trades,
            "sell_expectancy_r": round(self.sell_expectancy_r, 4),
            "positive_years": self.positive_years,
            "total_years": self.total_years,
            "yearly_r": {str(k): round(v, 2) for k, v in sorted(self.yearly_r.items())},
        }


@dataclass(slots=True)
class UnifiedPACResult:
    """Full result bundle across all trades & filtered global-cap portfolio."""

    config: UnifiedPACConfig
    all_raw_trades: list[UnifiedTrade]
    trades: list[UnifiedTrade]
    overall: UnifiedSummary
    by_module: dict[str, UnifiedSummary]


def compute_ema(closes: Sequence[float] | np.ndarray, period: int) -> np.ndarray:
    """Causal recursive Exponential Moving Average."""
    arr = np.asarray(closes, dtype=np.float64)
    n = len(arr)
    out = np.empty(n, dtype=np.float64)
    if n == 0:
        return out
    k = 2.0 / (float(period) + 1.0)
    out[0] = arr[0]
    for i in range(1, n):
        out[i] = arr[i] * k + out[i - 1] * (1.0 - k)
    return out


def compute_kaufman_er(closes: Sequence[float] | np.ndarray, period: int = 20) -> np.ndarray:
    """Causal Kaufman Efficiency Ratio |close[i] - close[i-P]| / sum(|delta|)."""
    arr = np.asarray(closes, dtype=np.float64)
    n = len(arr)
    er = np.zeros(n, dtype=np.float64)
    if n <= period:
        return er
    diffs = np.abs(np.diff(arr, prepend=arr[0]))
    for i in range(period, n):
        net = abs(arr[i] - arr[i - period])
        tot = float(np.sum(diffs[i - period + 1 : i + 1]))
        er[i] = (net / tot) if tot > 1e-9 else 0.0
    return er


def compute_rolling_atr_mean(candles: Sequence[Candle], window: int = 100) -> np.ndarray:
    """Causal rolling mean of ATR(14) over the trailing `window` bars."""
    n = len(candles)
    out = np.zeros(n, dtype=np.float64)
    if n == 0:
        return out
    atrs = np.array([c.atr14 for c in candles], dtype=np.float64)
    cs = np.cumsum(atrs)
    for i in range(n):
        if i + 1 < window:
            out[i] = float(cs[i] / float(i + 1))
        else:
            prev = cs[i - window] if i >= window else 0.0
            out[i] = float((cs[i] - prev) / float(window))
    return out


def resample_m1_polars_htf(df_m1: pl.DataFrame, every: str) -> pl.DataFrame:
    """Deterministic UTC :00 resample (`closed='left'`, `label='left'`) for H4 / D1."""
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


class _MacroRegimeCursor:
    """Causal HTF cursor reading ONLY fully closed H4 & D1 bars (`open_min + dur <= ltf_min`)."""

    def __init__(
        self,
        h4_candles: Sequence[Candle],
        d1_candles: Sequence[Candle],
        cfg: UnifiedPACConfig,
    ) -> None:
        self.h4 = h4_candles
        self.d1 = d1_candles
        self.h4_ema = compute_ema([c.close for c in h4_candles], cfg.h4_ema_period)
        self.h4_er = compute_kaufman_er([c.close for c in h4_candles], cfg.h4_er_period)
        self.d1_ema = compute_ema([c.close for c in d1_candles], cfg.d1_ema_period)
        self.h4_idx = 0
        self.d1_idx = 0
        self.h4_bull = False
        self.h4_bear = False
        self.h4_cur_er = 0.0
        self.d1_bull = False
        self.d1_bear = False

    def advance_to(self, ltf_minute_epoch: int) -> None:
        while (
            self.h4_idx < len(self.h4)
            and self.h4[self.h4_idx].minute_epoch + 240 <= ltf_minute_epoch
        ):
            hc = self.h4[self.h4_idx]
            e_now = float(self.h4_ema[self.h4_idx])
            e_prev = float(self.h4_ema[max(0, self.h4_idx - 1)])
            self.h4_bull = (hc.close > e_now) and (e_now >= e_prev)
            self.h4_bear = (hc.close < e_now) and (e_now <= e_prev)
            self.h4_cur_er = float(self.h4_er[self.h4_idx])
            self.h4_idx += 1

        while (
            self.d1_idx < len(self.d1)
            and self.d1[self.d1_idx].minute_epoch + 1440 <= ltf_minute_epoch
        ):
            dc = self.d1[self.d1_idx]
            e_now = float(self.d1_ema[self.d1_idx])
            e_prev = float(self.d1_ema[max(0, self.d1_idx - 1)])
            self.d1_bull = (dc.close > e_now) and (e_now >= e_prev)
            self.d1_bear = (dc.close < e_now) and (e_now <= e_prev)
            self.d1_idx += 1

    @property
    def allow_buy(self) -> bool:
        return self.d1_bull and self.h4_bull

    @property
    def allow_sell(self) -> bool:
        return self.d1_bear and self.h4_bear


def _step_open_position(
    pos: dict[str, Any],
    candle: Candle,
    bar_idx: int,
    module: str,
    priority: int,
    tf: str,
    slip: float,
    trail_atr: Optional[float],
    rr: Optional[float],
) -> Optional[UnifiedTrade]:
    """Manage open position on bar `candle` with R8 Gap-Open & SL-before-TP invariants."""
    d: Direction = pos["dir"]
    risk = float(pos["risk"])
    if d == Direction.BUY:
        if candle.open <= pos["sl"]:
            pnl_r = (candle.open - pos["ent"]) / risk - slip / risk
            return UnifiedTrade(
                module=module, priority=priority, timeframe=tf, direction=d,
                entry_ts_ns=pos["ts"], exit_ts_ns=candle.timestamp_ns,
                entry_bar=pos["entry_bar"], exit_bar=bar_idx,
                entry_price=pos["ent"], exit_price=candle.open - slip,
                initial_sl=pos["init_sl"], final_sl=pos["sl"], tp_price=pos["tp"],
                risk_pts=risk, pnl_r=pnl_r, exit_reason="SL_GAP", anchor_level=pos["anchor"],
            )
        if candle.low <= pos["sl"]:
            pnl_r = (pos["sl"] - pos["ent"]) / risk - slip / risk
            return UnifiedTrade(
                module=module, priority=priority, timeframe=tf, direction=d,
                entry_ts_ns=pos["ts"], exit_ts_ns=candle.timestamp_ns,
                entry_bar=pos["entry_bar"], exit_bar=bar_idx,
                entry_price=pos["ent"], exit_price=pos["sl"] - slip,
                initial_sl=pos["init_sl"], final_sl=pos["sl"], tp_price=pos["tp"],
                risk_pts=risk, pnl_r=pnl_r, exit_reason="SL", anchor_level=pos["anchor"],
            )
        if pos["tp"] is not None and candle.high >= pos["tp"]:
            pnl_r = float(rr) - slip / risk if rr is not None else (pos["tp"] - pos["ent"]) / risk - slip / risk
            return UnifiedTrade(
                module=module, priority=priority, timeframe=tf, direction=d,
                entry_ts_ns=pos["ts"], exit_ts_ns=candle.timestamp_ns,
                entry_bar=pos["entry_bar"], exit_bar=bar_idx,
                entry_price=pos["ent"], exit_price=pos["tp"] - slip,
                initial_sl=pos["init_sl"], final_sl=pos["sl"], tp_price=pos["tp"],
                risk_pts=risk, pnl_r=pnl_r, exit_reason="TP", anchor_level=pos["anchor"],
            )
        if trail_atr is not None:
            if candle.high > pos["best"]:
                pos["best"] = candle.high
            nsl = pos["best"] - trail_atr * candle.atr14
            if nsl > pos["sl"]:
                pos["sl"] = nsl
        return None

    # SELL exits on Ask
    oa = candle.open + candle.spread
    ha = candle.high + candle.spread
    la = candle.low + candle.spread
    if oa >= pos["sl"]:
        pnl_r = (pos["ent"] - oa) / risk - slip / risk
        return UnifiedTrade(
            module=module, priority=priority, timeframe=tf, direction=d,
            entry_ts_ns=pos["ts"], exit_ts_ns=candle.timestamp_ns,
            entry_bar=pos["entry_bar"], exit_bar=bar_idx,
            entry_price=pos["ent"], exit_price=oa + slip,
            initial_sl=pos["init_sl"], final_sl=pos["sl"], tp_price=pos["tp"],
            risk_pts=risk, pnl_r=pnl_r, exit_reason="SL_GAP", anchor_level=pos["anchor"],
        )
    if ha >= pos["sl"]:
        pnl_r = (pos["ent"] - pos["sl"]) / risk - slip / risk
        return UnifiedTrade(
            module=module, priority=priority, timeframe=tf, direction=d,
            entry_ts_ns=pos["ts"], exit_ts_ns=candle.timestamp_ns,
            entry_bar=pos["entry_bar"], exit_bar=bar_idx,
            entry_price=pos["ent"], exit_price=pos["sl"] + slip,
            initial_sl=pos["init_sl"], final_sl=pos["sl"], tp_price=pos["tp"],
            risk_pts=risk, pnl_r=pnl_r, exit_reason="SL", anchor_level=pos["anchor"],
        )
    if pos["tp"] is not None and la <= pos["tp"]:
        pnl_r = float(rr) - slip / risk if rr is not None else (pos["ent"] - pos["tp"]) / risk - slip / risk
        return UnifiedTrade(
            module=module, priority=priority, timeframe=tf, direction=d,
            entry_ts_ns=pos["ts"], exit_ts_ns=candle.timestamp_ns,
            entry_bar=pos["entry_bar"], exit_bar=bar_idx,
            entry_price=pos["ent"], exit_price=pos["tp"] + slip,
            initial_sl=pos["init_sl"], final_sl=pos["sl"], tp_price=pos["tp"],
            risk_pts=risk, pnl_r=pnl_r, exit_reason="TP", anchor_level=pos["anchor"],
        )
    if trail_atr is not None:
        if la < pos["best"]:
            pos["best"] = la
        nsl = pos["best"] + trail_atr * candle.atr14
        if nsl < pos["sl"]:
            pos["sl"] = nsl
    return None


def _fill_pending_at_open(
    pending: Optional[dict[str, Any]],
    direction: Direction,
    candle: Candle,
    bar_idx: int,
    module: str,
    priority: int,
    tf: str,
    cfg: UnifiedPACConfig,
    trail_atr: Optional[float],
    rr: Optional[float],
) -> tuple[Optional[dict[str, Any]], Optional[UnifiedTrade]]:
    """Fill pending market signal at `candle` open with strict no-same-bar-TP and broker SL invariant."""
    if pending is None:
        return None, None
    slip = cfg.slippage_pts
    ent = (candle.open + candle.spread + slip) if direction == Direction.BUY else (candle.open - slip)
    sl = float(pending["sl"])
    risk = (ent - sl) if direction == Direction.BUY else (sl - ent)
    min_risk = max(cfg.min_risk_atr * candle.atr14, cfg.min_risk_pts)
    if risk < min_risk:
        return None, None

    tp = (
        ((ent + float(rr) * risk) if direction == Direction.BUY else (ent - float(rr) * risk))
        if rr is not None
        else None
    )
    validate_broker_order_invariant(direction, ent, sl, tp, min_buffer=cfg.min_buffer_pts)

    # Same entry bar: conservative worst-case SL check ONLY (no same-bar TP allowed)
    if (direction == Direction.BUY and candle.low <= sl) or (
        direction == Direction.SELL and (candle.high + candle.spread) >= sl
    ):
        closed = UnifiedTrade(
            module=module, priority=priority, timeframe=tf, direction=direction,
            entry_ts_ns=candle.timestamp_ns, exit_ts_ns=candle.timestamp_ns,
            entry_bar=bar_idx, exit_bar=bar_idx,
            entry_price=ent, exit_price=(sl - slip) if direction == Direction.BUY else (sl + slip),
            initial_sl=sl, final_sl=sl, tp_price=tp,
            risk_pts=risk, pnl_r=-1.0 - slip / risk, exit_reason="SL_SAME_BAR",
            anchor_level=pending.get("anchor"),
        )
        return None, closed

    best_init = candle.high if direction == Direction.BUY else (candle.low + candle.spread)
    sl_init = sl
    if trail_atr is not None:
        if direction == Direction.BUY:
            sl_init = max(sl, best_init - trail_atr * candle.atr14)
        else:
            sl_init = min(sl, best_init + trail_atr * candle.atr14)

    return {
        "dir": direction,
        "ent": ent,
        "sl": sl_init,
        "init_sl": sl,
        "tp": tp,
        "risk": risk,
        "ts": candle.timestamp_ns,
        "entry_bar": bar_idx,
        "best": best_init,
        "anchor": pending.get("anchor"),
    }, None


def _run_tf_ctrl_and_piv(
    candles: Sequence[Candle],
    tf: str,
    h4_candles: Sequence[Candle],
    d1_candles: Sequence[Candle],
    cfg: UnifiedPACConfig,
    ctrl_prio: int,
    piv_prio: int,
    ctrl_rr: Optional[float],
    ctrl_trail: Optional[float],
) -> list[UnifiedTrade]:
    """Run paired PAC Control E3 (priority) + Structural Pivot Sweep on `tf`."""
    ctrl_cfg = Engine2Config.wave1_locked(timeframe=tf, min_leg_out_atr=cfg.ctrl_leg_out_atr)
    piv_cfg = Engine2Config.wave1_locked(timeframe=tf, min_departure_atr=cfg.piv_min_departure_atr)
    atr100 = compute_rolling_atr_mean(candles, cfg.atr_baseline_window)
    macro = _MacroRegimeCursor(h4_candles, d1_candles, cfg)

    c_pr = PivotRegistry()
    cr = ControlRegistry()
    p_pr = PivotRegistry()
    lp: list[Pivot] = []
    pc = cid = pp = 0

    def apc() -> int:
        nonlocal pc
        pc += 1
        return pc

    def ac() -> int:
        nonlocal cid
        cid += 1
        return cid

    def app() -> int:
        nonlocal pp
        pp += 1
        return pp

    out: list[UnifiedTrade] = []
    pos_c: dict[Direction, dict[str, Any]] = {}
    pend_c: dict[Direction, dict[str, Any]] = {}
    used_c: set[int] = set()
    cd_c = {Direction.BUY: -999, Direction.SELL: -999}

    pos_p: dict[Direction, dict[str, Any]] = {}
    pend_p: dict[Direction, dict[str, Any]] = {}
    swept_p: set[int] = set()
    cd_p = {Direction.BUY: -999, Direction.SELL: -999}

    warmup = max(cfg.atr_baseline_window + 20, 120)
    ctrl_mod = f"{tf}_CTRL"
    piv_mod = f"{tf}_PIV"

    for t, c in enumerate(candles):
        if t < warmup or c.atr14 <= 0.0 or atr100[t] <= 0.0:
            if c.bar_index >= ctrl_cfg.atr_period - 1 and c.atr14 > 0.0:
                cr.step_early_expiry(c, None, None, None, None, lambda _: 0, ctrl_cfg)
                c_pr.update_intactness(c)
                cr.step_visit_state_machine(c, lp, lambda _: 0, ctrl_cfg)
                npivs = c_pr.add_pivots(detect_pivots_at_bar(candles, t, ctrl_cfg, apc))
                lp = npivs
                cr.step_promote_proven(npivs, c, ctrl_cfg)
                nc = detect_control_at_bar(candles, t, ctrl_cfg, ac)
                if nc is not None:
                    cr.add_control(nc, c_pr, ctrl_cfg)
                p_pr.update_intactness(c)
                p_pr.add_pivots(detect_pivots_at_bar(candles, t, piv_cfg, app))
            continue

        macro.advance_to(c.minute_epoch)
        dt = datetime.fromtimestamp(c.timestamp_ns / 1e9, tz=timezone.utc)

        # 1. Step existing open positions & fill pending open orders
        for mod, prio, pend, pos_d, rr_v, trl_v, cd_d in (
            (ctrl_mod, ctrl_prio, pend_c, pos_c, ctrl_rr, ctrl_trail, cd_c),
            (piv_mod, piv_prio, pend_p, pos_p, None, cfg.trail_atr_mult, cd_p),
        ):
            for d in (Direction.BUY, Direction.SELL):
                pos = pos_d.get(d)
                if pos is not None:
                    closed = _step_open_position(pos, c, t, mod, prio, tf, cfg.slippage_pts, trl_v, rr_v)
                    if closed is not None:
                        out.append(closed)
                        pos_d.pop(d)
                        if closed.pnl_r < 0.0:
                            cd_d[d] = t + cfg.cooldown_bars_after_sl

                pm = pend.pop(d, None)
                if pm is not None and d not in pos_d:
                    new_pos, imm_closed = _fill_pending_at_open(
                        pm, d, c, t, mod, prio, tf, cfg, trl_v, rr_v
                    )
                    if imm_closed is not None:
                        out.append(imm_closed)
                        cd_d[d] = t + cfg.cooldown_bars_after_sl
                    elif new_pos is not None:
                        pos_d[d] = new_pos

        # 2. Update Control & Pivot state machines
        cr.step_early_expiry(c, None, None, None, None, lambda _: 0, ctrl_cfg)
        c_pr.update_intactness(c)
        cr.step_visit_state_machine(c, lp, lambda _: 0, ctrl_cfg)

        common_ok = (
            (c.high - c.low) <= cfg.freight_train_atr_mult * c.atr14
            and (c.atr14 / atr100[t]) < cfg.atr_shock_ratio_max
            and macro.h4_cur_er >= cfg.h4_er_min
        )

        # 3a. Priority 1: Control (RBR/DBD) 1-Bar E3 Rejection
        fired_ctrl_dirs: set[Direction] = set()
        if common_ok and cfg.ctrl_session_utc[0] <= dt.hour <= cfg.ctrl_session_utc[1]:
            for ctrl in cr.active_controls.values():
                if (
                    ctrl.control_id in used_c
                    or ctrl.last_touch_bar != t
                    or ctrl.physical_touch > 2
                    or (t - ctrl.birth_bar) > cfg.max_control_age_bars
                ):
                    continue
                is_buy = ctrl.control_type == ControlType.RBR
                if (
                    is_buy
                    and macro.allow_buy
                    and t >= cd_c[Direction.BUY]
                    and Direction.BUY not in pos_c
                    and Direction.BUY not in pend_c
                    and c.low <= ctrl.proximal
                    and c.close > ctrl.proximal
                    and c.close > c.open
                ):
                    sl = min(min(ctrl.distal, c.low) - 0.2 * c.atr14, c.close - cfg.ctrl_sl_atr * c.atr14)
                    pend_c[Direction.BUY] = {"sl": sl, "anchor": ctrl.proximal}
                    used_c.add(ctrl.control_id)
                    fired_ctrl_dirs.add(Direction.BUY)
                elif (
                    (not is_buy)
                    and macro.allow_sell
                    and t >= cd_c[Direction.SELL]
                    and Direction.SELL not in pos_c
                    and Direction.SELL not in pend_c
                    and c.high >= ctrl.proximal
                    and c.close < ctrl.proximal
                    and c.close < c.open
                ):
                    sl = max(
                        max(ctrl.distal, c.high) + c.spread + 0.2 * c.atr14,
                        c.close + c.spread + cfg.ctrl_sl_atr * c.atr14,
                    )
                    pend_c[Direction.SELL] = {"sl": sl, "anchor": ctrl.proximal}
                    used_c.add(ctrl.control_id)
                    fired_ctrl_dirs.add(Direction.SELL)

        # 3b. Priority 2: Structural Pivot Sweep-Reclaim (Control > Pivot dedup on same bar/dir)
        if common_ok and cfg.piv_session_utc[0] <= dt.hour <= cfg.piv_session_utc[1]:
            for pv in p_pr._intact_pivots:
                if (
                    not pv.still_intact
                    or pv.pivot_id in swept_p
                    or (t - pv.c0_bar) > cfg.max_pivot_age_bars
                ):
                    continue
                if (
                    pv.direction == "LOW"
                    and macro.allow_buy
                    and Direction.BUY not in fired_ctrl_dirs
                    and t >= cd_p[Direction.BUY]
                    and Direction.BUY not in pos_p
                    and Direction.BUY not in pend_p
                    and c.low < pv.price
                    and c.close > pv.price
                    and c.close > c.open
                    and (pv.price - c.low) <= cfg.max_pivot_sweep_atr * c.atr14
                ):
                    sl = min(c.low - 0.3 * c.atr14, c.close - cfg.piv_sl_atr * c.atr14)
                    pend_p[Direction.BUY] = {"sl": sl, "anchor": pv.price}
                    swept_p.add(pv.pivot_id)
                elif (
                    pv.direction == "HIGH"
                    and macro.allow_sell
                    and Direction.SELL not in fired_ctrl_dirs
                    and t >= cd_p[Direction.SELL]
                    and Direction.SELL not in pos_p
                    and Direction.SELL not in pend_p
                    and c.high > pv.price
                    and c.close < pv.price
                    and c.close < c.open
                    and (c.high - pv.price) <= cfg.max_pivot_sweep_atr * c.atr14
                ):
                    sl = max(
                        c.high + c.spread + 0.3 * c.atr14,
                        c.close + c.spread + cfg.piv_sl_atr * c.atr14,
                    )
                    pend_p[Direction.SELL] = {"sl": sl, "anchor": pv.price}
                    swept_p.add(pv.pivot_id)

        npivs = c_pr.add_pivots(detect_pivots_at_bar(candles, t, ctrl_cfg, apc))
        lp = npivs
        cr.step_promote_proven(npivs, c, ctrl_cfg)
        nc = detect_control_at_bar(candles, t, ctrl_cfg, ac)
        if nc is not None:
            cr.add_control(nc, c_pr, ctrl_cfg)
        p_pr.update_intactness(c)
        p_pr.add_pivots(detect_pivots_at_bar(candles, t, piv_cfg, app))

    return out


def _run_h1_pdhl(
    h1_candles: Sequence[Candle],
    h4_candles: Sequence[Candle],
    d1_candles: Sequence[Candle],
    cfg: UnifiedPACConfig,
) -> list[UnifiedTrade]:
    """Run H1 Previous Day High / Low 1-bar Sweep-Reclaim under identical macro & anti-chop guards."""
    atr100 = compute_rolling_atr_mean(h1_candles, cfg.atr_baseline_window)
    macro = _MacroRegimeCursor(h4_candles, d1_candles, cfg)
    out: list[UnifiedTrade] = []
    pos_d: dict[Direction, dict[str, Any]] = {}
    pend: dict[Direction, dict[str, Any]] = {}
    cd = {Direction.BUY: -999, Direction.SELL: -999}

    cur_day = None
    day_hi = -1e18
    day_lo = 1e18
    pdh: Optional[float] = None
    pdl: Optional[float] = None
    warmup = max(cfg.atr_baseline_window + 20, 120)

    for t, c in enumerate(h1_candles):
        if t < warmup or c.atr14 <= 0.0 or atr100[t] <= 0.0:
            continue
        macro.advance_to(c.minute_epoch)
        dt = datetime.fromtimestamp(c.timestamp_ns / 1e9, tz=timezone.utc)
        dkey = (dt.year, dt.month, dt.day)
        if dkey != cur_day:
            if cur_day is not None and day_hi > day_lo:
                pdh = day_hi
                pdl = day_lo
            cur_day = dkey
            day_hi = c.high
            day_lo = c.low
        else:
            if c.high > day_hi:
                day_hi = c.high
            if c.low < day_lo:
                day_lo = c.low

        for d in (Direction.BUY, Direction.SELL):
            pos = pos_d.get(d)
            if pos is not None:
                closed = _step_open_position(
                    pos, c, t, "H1_PDHL", 5, "H1", cfg.slippage_pts, cfg.trail_atr_mult, None
                )
                if closed is not None:
                    out.append(closed)
                    pos_d.pop(d)
                    if closed.pnl_r < 0.0:
                        cd[d] = t + cfg.cooldown_bars_after_sl

            pm = pend.pop(d, None)
            if pm is not None and d not in pos_d:
                new_pos, imm_closed = _fill_pending_at_open(
                    pm, d, c, t, "H1_PDHL", 5, "H1", cfg, cfg.trail_atr_mult, None
                )
                if imm_closed is not None:
                    out.append(imm_closed)
                    cd[d] = t + cfg.cooldown_bars_after_sl
                elif new_pos is not None:
                    pos_d[d] = new_pos

        if pdl is None or pdh is None:
            continue
        if not (cfg.piv_session_utc[0] <= dt.hour <= cfg.piv_session_utc[1]):
            continue
        if (
            (c.high - c.low) > cfg.freight_train_atr_mult * c.atr14
            or (c.atr14 / atr100[t]) >= cfg.atr_shock_ratio_max
            or macro.h4_cur_er < cfg.h4_er_min
        ):
            continue

        if (
            macro.allow_buy
            and t >= cd[Direction.BUY]
            and Direction.BUY not in pos_d
            and c.low < pdl
            and c.close > pdl
            and c.close > c.open
        ):
            pend[Direction.BUY] = {
                "sl": min(c.low - 0.3 * c.atr14, c.close - cfg.piv_sl_atr * c.atr14),
                "anchor": pdl,
            }
        elif (
            macro.allow_sell
            and t >= cd[Direction.SELL]
            and Direction.SELL not in pos_d
            and c.high > pdh
            and c.close < pdh
            and c.close < c.open
        ):
            pend[Direction.SELL] = {
                "sl": max(c.high + c.spread + 0.3 * c.atr14, c.close + c.spread + cfg.piv_sl_atr * c.atr14),
                "anchor": pdh,
            }

    return out


def apply_global_exposure_cap(
    trades: Sequence[UnifiedTrade],
    max_per_direction: Optional[int],
) -> list[UnifiedTrade]:
    """Enforce global `max_per_direction` open exposure ordered causally by `(entry_ts_ns, priority)`."""
    ordered = sorted(trades, key=lambda tr: (tr.entry_ts_ns, tr.priority))
    if max_per_direction is None:
        return ordered
    kept: list[UnifiedTrade] = []
    active_exits: dict[Direction, list[int]] = {Direction.BUY: [], Direction.SELL: []}
    for tr in ordered:
        active_exits[tr.direction] = [et for et in active_exits[tr.direction] if et > tr.entry_ts_ns]
        if len(active_exits[tr.direction]) < max_per_direction:
            kept.append(tr)
            active_exits[tr.direction].append(tr.exit_ts_ns)
    return kept


def summarize_unified_trades(trades: Sequence[UnifiedTrade]) -> UnifiedSummary:
    """Compute exact Fixed-Risk 1R portfolio & concurrency statistics."""
    if not trades:
        return UnifiedSummary(
            trades=0, win_rate_pct=0.0, sum_r=0.0, expectancy_r=0.0, t_stat=0.0,
            profit_factor=0.0, max_dd_r=0.0, max_losing_streak=0, max_concurrent=0,
            worst_trade_r=0.0, buy_trades=0, buy_expectancy_r=0.0, sell_trades=0,
            sell_expectancy_r=0.0, positive_years=0, total_years=0, yearly_r={},
        )
    ordered = sorted(trades, key=lambda tr: (tr.entry_ts_ns, tr.priority))
    rs = [tr.pnl_r for tr in ordered]
    n = len(rs)
    mu = statistics.mean(rs)
    sd = statistics.stdev(rs) if n > 1 else 0.0
    t_stat = (mu / (sd / math.sqrt(n))) if sd > 0.0 else 0.0

    eq = peak = dd = 0.0
    gw = gl = 0.0
    wins = streak = max_streak = 0
    buys: list[float] = []
    sells: list[float] = []
    by_year: dict[int, float] = {}
    events: list[tuple[int, int]] = []

    for tr in ordered:
        r = tr.pnl_r
        eq += r
        if eq > peak:
            peak = eq
        if peak - eq > dd:
            dd = peak - eq
        if r > 0.0:
            gw += r
            wins += 1
            streak = 0
        else:
            gl += abs(r)
            streak += 1
            if streak > max_streak:
                max_streak = streak
        if tr.direction == Direction.BUY:
            buys.append(r)
        else:
            sells.append(r)
        yr = datetime.fromtimestamp(tr.entry_ts_ns / 1e9, tz=timezone.utc).year
        by_year[yr] = by_year.get(yr, 0.0) + r
        events.append((tr.entry_ts_ns, 1))
        events.append((tr.exit_ts_ns, -1))

    events.sort(key=lambda x: (x[0], x[1]))
    cur = max_conc = 0
    for _, delta in events:
        cur += delta
        if cur > max_conc:
            max_conc = cur

    pf = (gw / gl) if gl > 0.0 else (999.0 if gw > 0.0 else 0.0)
    pos_yrs = sum(1 for v in by_year.values() if v > 0.0)
    return UnifiedSummary(
        trades=n,
        win_rate_pct=100.0 * wins / n,
        sum_r=sum(rs),
        expectancy_r=mu,
        t_stat=t_stat,
        profit_factor=pf,
        max_dd_r=dd,
        max_losing_streak=max_streak,
        max_concurrent=max_conc,
        worst_trade_r=min(rs),
        buy_trades=len(buys),
        buy_expectancy_r=statistics.mean(buys) if buys else 0.0,
        sell_trades=len(sells),
        sell_expectancy_r=statistics.mean(sells) if sells else 0.0,
        positive_years=pos_yrs,
        total_years=len(by_year),
        yearly_r=by_year,
    )


def run_unified_pac_backtest(
    m15_candles: Sequence[Candle],
    m30_candles: Sequence[Candle],
    h1_candles: Sequence[Candle],
    h4_candles: Sequence[Candle],
    d1_candles: Sequence[Candle],
    cfg: Optional[UnifiedPACConfig] = None,
) -> UnifiedPACResult:
    """Run deterministic Unified PAC portfolio over aligned multi-timeframe candle series."""
    cfg = cfg or UnifiedPACConfig()
    raw: list[UnifiedTrade] = []
    raw.extend(
        _run_tf_ctrl_and_piv(
            m15_candles, "M15", h4_candles, d1_candles, cfg,
            ctrl_prio=1, piv_prio=3, ctrl_rr=cfg.m15_ctrl_rr, ctrl_trail=None,
        )
    )
    raw.extend(
        _run_tf_ctrl_and_piv(
            m30_candles, "M30", h4_candles, d1_candles, cfg,
            ctrl_prio=2, piv_prio=4, ctrl_rr=None, ctrl_trail=cfg.trail_atr_mult,
        )
    )
    if cfg.include_pdhl:
        raw.extend(_run_h1_pdhl(h1_candles, h4_candles, d1_candles, cfg))

    capped = apply_global_exposure_cap(raw, cfg.max_per_direction)
    mods = ("M15_CTRL", "M30_CTRL", "M15_PIV", "M30_PIV", "H1_PDHL")
    by_mod = {
        m: summarize_unified_trades([t for t in capped if t.module == m])
        for m in mods
    }
    return UnifiedPACResult(
        config=cfg,
        all_raw_trades=sorted(raw, key=lambda t: (t.entry_ts_ns, t.priority)),
        trades=capped,
        overall=summarize_unified_trades(capped),
        by_module=by_mod,
    )


def load_unified_candles_from_parquet(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    start_dt: datetime = datetime(2016, 1, 1),
    end_dt: datetime = datetime(2025, 12, 31, 23, 59, 59),
    *,
    allow_oos_2026: bool = False,
) -> dict[str, list[Candle]]:
    """Load M1 parquet strictly bounded and deterministically resample M15/M30/H1/H4/D1."""
    if not allow_oos_2026 and end_dt.year >= 2026:
        raise ValueError(
            f"OOS_SEAL_VIOLATION: Refusing to load >= 2026 data ({end_dt}) without allow_oos_2026=True."
        )
    df = (
        pl.scan_parquet(str(parquet_path))
        .filter(
            (pl.col("timestamp") >= pl.lit(start_dt))
            & (pl.col("timestamp") <= pl.lit(end_dt))
        )
        .collect()
    )
    max_ts = df["timestamp"].max()
    if not allow_oos_2026 and max_ts is not None and max_ts.year >= 2026:
        raise ValueError(f"OOS_SEAL_VIOLATION: Loaded max timestamp {max_ts} >= 2026.")
    return {
        "M15": build_candles_from_polars(resample_m1_to_tf(df, "M15")),
        "M30": build_candles_from_polars(resample_m1_to_tf(df, "M30")),
        "H1": build_candles_from_polars(resample_m1_to_tf(df, "H1")),
        "H4": build_candles_from_polars(resample_m1_polars_htf(df, "4h")),
        "D1": build_candles_from_polars(resample_m1_polars_htf(df, "1d")),
    }
