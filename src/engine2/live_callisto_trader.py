"""Live Causal Runner for CallistoFX Champion Strategy: F1_SESS_08_16 (magic=2002).

Exact 1:1 causal parity with the 6-year IS (2020-2025: +33.46R, PF=1.13, BUY+SELL+)
and locked 1x OOS 2026+ PASS (+3.49R, PF=1.13, +0.392R/trade vs Placebo) specification:
  - HTF Bias (H4/H1/M15): >= 2/3 aligned (strict body-close BOS/CHoCH)
  - Asian Range (00:00-06:59 UTC): sweep & reclaim (<= 90m)
  - Session Gate: 08:00-16:59 UTC (London Real Open + NY Overlap)
  - Buy/Sell Zone: Discount/Premium 50% + OB/FVG/IFVG + Fadli MTF RBR/DBD (M1..M15)
  - Trigger: M5 closed candle CiSD or CHoCH body-close
  - Entry / Risk / Exit: Market (NEXT_OPEN), SL = sweep extreme +/- max(0.50, 0.35*M15_ATR),
    risk >= max(3.5*spread, 0.60*M5_ATR, 1.0), FIXED_3R (no premature BEP).

Strictly isolated from Engine 1 and Engine 2 AMD v7 (magic=2001) via `magic=2002`
and comment prefix `CFX_F1_`.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from typing import Any, Optional, Sequence

from src.data.adapter import BrokerAdapter
from src.engine2.callistofx import (
    AblationMode,
    CallistoAPlusSetupEvaluator,
    CallistoConfig,
    CallistoSignal,
    CallistoZoneEvaluator,
    CausalAsianSweepTracker,
    CausalCiSDDetector,
    CausalFVGAndOBTracker,
    CausalHTFStructureTracker,
    CausalTFStructureState,
)
from src.engine2.indicators import ALL_MTF_M1_TO_M15
from src.engine2.kage_bunshin_amd_v2 import _ClosedBucketTracker
from src.engine2.models import (
    Candle,
    ControlType,
    Direction,
    Engine2Config,
    MathAnomalyError,
    validate_broker_order_invariant,
)
from src.engine2.mtf_confluence import MTFConfluenceEngine, merge_mtf_zones_intersection

logger = logging.getLogger("LiveCallistoFX")

CALLISTO_MAGIC = 2002
CALLISTO_STRATEGY_ID = "CALLISTO_F1_SESS_08_16"
MAX_MT5_COMMENT_LEN = 31


def _normalize_utc_epoch_sec(
    raw_ts: Any,
    *,
    broker_utc_offset_sec: int = 0,
    is_utc: bool = False,
) -> int:
    val = int(float(raw_ts))
    if val > 1_000_000_000_000:
        val //= 1000
    if not is_utc and broker_utc_offset_sec:
        val -= int(broker_utc_offset_sec)
    return val


def build_candle_from_bar(
    bar: dict[str, Any],
    *,
    bar_index: int = 0,
    broker_utc_offset_sec: int = 0,
    default_spread: float = 0.20,
) -> Candle:
    """Build an immutable UTC-aligned Engine 2 `Candle` from bridge JSON bar dict."""
    if "time_utc" in bar and bar["time_utc"]:
        ts_sec = _normalize_utc_epoch_sec(bar["time_utc"], is_utc=True)
    else:
        ts_sec = _normalize_utc_epoch_sec(
            bar["time"],
            broker_utc_offset_sec=broker_utc_offset_sec,
            is_utc=bool(bar.get("is_utc", False)),
        )
    minute_epoch = ts_sec // 60
    return Candle(
        bar_index=int(bar_index),
        timestamp_ns=(minute_epoch * 60) * 1_000_000_000,
        open=float(bar["open"]),
        high=float(bar["high"]),
        low=float(bar["low"]),
        close=float(bar["close"]),
        spread=max(0.01, float(bar.get("spread", default_spread) or default_spread)),
        atr14=0.0,
        minute_epoch=minute_epoch,
    )


def compute_lot_with_hard_ceiling(
    adapter: BrokerAdapter,
    *,
    equity: float,
    risk_pct: float,
    entry_price: float,
    hard_sl: float,
    max_risk_multiplier: float = 2.0,
) -> float:
    """Compute % Equity risk lot using hard SL distance with ceiling & min_lot floor."""
    sl_dist = abs(entry_price - hard_sl)
    if equity <= 0.0 or risk_pct <= 0.0 or sl_dist <= 0.0:
        return 0.0
    point = adapter.spec.point if adapter.spec.point > 0 else 0.01
    sl_points = sl_dist / point
    base_lot = adapter.calculate_lot(equity=equity, risk_pct=risk_pct, sl_distance_points=sl_points)
    ceiling_lot = adapter.calculate_lot(
        equity=equity,
        risk_pct=risk_pct * max_risk_multiplier,
        sl_distance_points=sl_points,
    )
    if ceiling_lot <= 0.0:
        ceiling_lot = adapter.spec.min_lot
    bounded = min(max(base_lot, adapter.spec.min_lot), ceiling_lot, adapter.spec.max_lot)
    lot = adapter.normalize_lot(bounded)
    return max(lot, adapter.spec.min_lot)


def format_callisto_comment(direction: Direction, minute_epoch: int) -> str:
    """Format compact <= 31 char MT5 comment for CallistoFX F1 attribution."""
    dir_code = "B" if direction == Direction.BUY else "S"
    stamp = datetime.fromtimestamp(minute_epoch * 60, tz=timezone.utc).strftime("%m%d%H%M")
    return f"CFX_F1_{dir_code}_{stamp}"[:MAX_MT5_COMMENT_LEN]


@dataclass(frozen=True)
class CallistoLiveCandidate:
    """Validated F1_SESS_08_16 market entry candidate emitted on closed M5 bar."""

    minute_epoch: int
    direction: Direction
    est_entry: float
    hard_sl: float
    tp_price: float
    risk_pts: float
    m5_atr14: float
    m15_atr14: float
    grade: str
    score: int
    session: str
    comment: str
    fadli_timeframes: tuple[str, ...] = ()


@dataclass
class CallistoAccountState:
    last_order_minute: int = -10**9
    closed_trades: int = 0
    realized_pnl: float = 0.0


class LiveCallistoTrader:
    """Stateful causal runner for frozen champion `F1_SESS_08_16` (`magic=2002`).

    Usage:
    1. `sync_m1_history(bars, broker_utc_offset_sec=...)` on `BAR_SYNC` (warms up, emits None).
    2. `on_closed_m1_bar(bar, broker_utc_offset_sec=...)` on each closed M1 `BAR`.
    3. `build_order_command(...)` per `callisto_active` account to emit validated `ORDER` packet.
    4. `record_closed_trade(...)` when MT5 sends `CLOSED_TRADE` with `magic == 2002`.
    """

    def __init__(
        self,
        *,
        cfg: CallistoConfig = CallistoConfig(),
        max_m1_bars: int = 15_000,
        session_start_utc: int = 8,
        session_end_utc: int = 16,  # inclusive -> 08:00..16:59 UTC
        tp_rr: float = 3.0,
        cooldown_minutes: int = 30,
        daily_max_loss_pct: float = -1.0,
        magic: int = CALLISTO_MAGIC,
    ) -> None:
        self.cfg = cfg
        self.max_m1_bars = max(2000, int(max_m1_bars))
        self.session_start_utc = int(session_start_utc)
        self.session_end_utc = int(session_end_utc)
        self.tp_rr = float(tp_rr)
        self.cooldown_minutes = int(cooldown_minutes)
        self.daily_max_loss_pct = float(daily_max_loss_pct)
        self.magic = int(magic)

        self.broker_utc_offset_sec: int = 0
        self.m1_candles: deque[Candle] = deque(maxlen=self.max_m1_bars)
        self._bar_counter: int = 0
        self.last_m1_minute: int = -1
        self.last_signal_minute: int = -10**9

        self.account_states: dict[str, CallistoAccountState] = {}
        self.last_candidate: Optional[CallistoLiveCandidate] = None
        self.last_status: dict[str, Any] = {
            "strategy_id": CALLISTO_STRATEGY_ID,
            "magic": self.magic,
            "session": "OFF_HOURS",
            "in_session_gate": False,
            "asia_locked": False,
            "asia_low": 0.0,
            "asia_high": 0.0,
            "htf_bias": "NEUTRAL",
            "m5_atr14": 0.0,
            "m15_atr14": 0.0,
            "bars_loaded": 0,
        }

        self._reset_streams()

    def _reset_streams(self) -> None:
        self.htf_struct = CausalHTFStructureTracker(
            left=self.cfg.swing_left, right=self.cfg.swing_right
        )
        self.m5_struct = CausalTFStructureState(
            left=self.cfg.swing_left, right=self.cfg.swing_right
        )
        self.asia_tracker = CausalAsianSweepTracker(cfg=self.cfg)
        self.fvg_m15 = CausalFVGAndOBTracker("M15", cfg=self.cfg)
        self.fvg_m5 = CausalFVGAndOBTracker("M5", cfg=self.cfg)
        self.cisd_m5 = CausalCiSDDetector(max_lookback=self.cfg.max_cisd_lookback_bars)
        self.zone_eval = CallistoZoneEvaluator(cfg=self.cfg)
        self.setup_eval = CallistoAPlusSetupEvaluator(cfg=self.cfg)

        self.t5 = _ClosedBucketTracker(5)
        self.t15 = _ClosedBucketTracker(15)
        self.t60 = _ClosedBucketTracker(60)
        self.t240 = _ClosedBucketTracker(240)
        self.mtf_fadli = MTFConfluenceEngine(
            timeframes=ALL_MTF_M1_TO_M15,
            cfg=Engine2Config.mtf_calibrated(timeframe="M1"),
        )
        self._last_s5 = self.m5_struct.current_snapshot()
        self._bar_counter = 0
        self.last_m1_minute = -1

    def _get_account_state(self, account_number: str) -> CallistoAccountState:
        st = self.account_states.get(account_number)
        if st is None:
            st = CallistoAccountState()
            self.account_states[account_number] = st
        return st

    def set_broker_utc_offset(self, offset_sec: int) -> None:
        self.broker_utc_offset_sec = int(offset_sec)

    def sync_m1_history(
        self,
        bars: Sequence[dict[str, Any]],
        *,
        broker_utc_offset_sec: Optional[int] = None,
    ) -> int:
        """Warm up causal trackers on historical M1 bars without emitting trade signals."""
        if broker_utc_offset_sec is not None:
            self.broker_utc_offset_sec = int(broker_utc_offset_sec)
        if not bars:
            return 0

        self.m1_candles.clear()
        self._reset_streams()

        # Deduplicate & sort strictly by UTC minute
        by_min: dict[int, Candle] = {}
        for raw in bars:
            c = build_candle_from_bar(raw, bar_index=0, broker_utc_offset_sec=self.broker_utc_offset_sec)
            by_min[c.minute_epoch] = c

        ordered_mins = sorted(by_min.keys())[-self.max_m1_bars :]
        for m_ep in ordered_mins:
            src = by_min[m_ep]
            c = Candle(
                bar_index=self._bar_counter,
                timestamp_ns=src.timestamp_ns,
                open=src.open,
                high=src.high,
                low=src.low,
                close=src.close,
                spread=src.spread,
                atr14=0.0,
                minute_epoch=src.minute_epoch,
            )
            self._bar_counter += 1
            self.m1_candles.append(c)
            self.last_m1_minute = c.minute_epoch
            self._advance_streams(c, emit_signal=False)

        return len(self.m1_candles)

    def on_closed_m1_bar(
        self,
        bar: dict[str, Any],
        *,
        broker_utc_offset_sec: Optional[int] = None,
    ) -> Optional[CallistoLiveCandidate]:
        """Process one newly closed M1 bar and emit `CallistoLiveCandidate` on M5 trigger."""
        if broker_utc_offset_sec is not None:
            self.broker_utc_offset_sec = int(broker_utc_offset_sec)

        src = build_candle_from_bar(bar, bar_index=self._bar_counter, broker_utc_offset_sec=self.broker_utc_offset_sec)
        if src.minute_epoch <= self.last_m1_minute:
            return None  # idempotent duplicate bar guard

        self._bar_counter += 1
        self.m1_candles.append(src)
        self.last_m1_minute = src.minute_epoch
        return self._advance_streams(src, emit_signal=True)

    def _advance_streams(self, m1: Candle, *, emit_signal: bool) -> Optional[CallistoLiveCandidate]:
        c5 = self.t5.push_m1(m1)
        c15 = self.t15.push_m1(m1)
        c60 = self.t60.push_m1(m1)
        c240 = self.t240.push_m1(m1)

        if c240 is not None:
            self.htf_struct.push_closed("H4", c240)
        if c60 is not None:
            self.htf_struct.push_closed("H1", c60)
        if c15 is not None:
            self.htf_struct.push_closed("M15", c15)
            self.fvg_m15.push_closed(c15)
        if c5 is not None:
            self._last_s5 = self.m5_struct.push_closed(c5)
            self.fvg_m5.push_closed(c5)
            self.cisd_m5.push_closed(c5)

        asia_snap = self.asia_tracker.push_m1(m1)
        self.mtf_fadli.push_m1(m1)

        utc_hr = (m1.minute_epoch % 1440) // 60
        in_session = self.session_start_utc <= utc_hr <= self.session_end_utc
        hs = self.htf_struct.snapshot()
        m5_atr = self.t5.atr14
        m15_atr = self.t15.atr14

        self.last_status.update(
            {
                "session": asia_snap.session.value,
                "in_session_gate": in_session,
                "asia_locked": asia_snap.asia_locked,
                "asia_low": round(asia_snap.asia_low, 2),
                "asia_high": round(asia_snap.asia_high, 2),
                "htf_bias": hs.bias.value,
                "m5_atr14": round(m5_atr, 3),
                "m15_atr14": round(m15_atr, 3),
                "bars_loaded": len(self.m1_candles),
                "last_bar_utc": datetime.fromtimestamp(m1.minute_epoch * 60, tz=timezone.utc).isoformat(),
            }
        )

        if not emit_signal or c5 is None or not asia_snap.asia_locked or not in_session:
            return None
        if m1.minute_epoch - self.last_signal_minute < self.cooldown_minutes:
            return None

        cand_dirs: list[tuple[Direction, float, float]] = []
        if asia_snap.reclaimed_low and asia_snap.sweep_low_age <= self.cfg.max_sweep_bars:
            cand_dirs.append((Direction.BUY, asia_snap.sweep_low_extreme, max(c5.high, asia_snap.asia_low)))
        if asia_snap.reclaimed_high and asia_snap.sweep_high_age <= self.cfg.max_sweep_bars:
            cand_dirs.append((Direction.SELL, min(c5.low, asia_snap.asia_high), asia_snap.sweep_high_extreme))
        if not cand_dirs:
            return None

        m5_atr_eff = m5_atr if m5_atr > 0.0 else max(0.5, m1.high - m1.low)
        m15_atr_eff = m15_atr if m15_atr > 0.0 else 1.5 * m5_atr_eff
        smc_all = list(self.fvg_m15.active_zones) + list(self.fvg_m5.active_zones)
        raw_fadli = self.mtf_fadli.active_zones(include_candidates=True)
        tol = self.cfg.zone_overlap_tol_pts

        for direction, probe_lo, probe_hi in cand_dirs:
            cisd_trig = self.cisd_m5.check_trigger(direction, sweep_context_valid=True)
            lo_b = min(probe_lo, probe_hi) - tol
            hi_b = max(probe_lo, probe_hi) + tol
            target_ct = ControlType.RBR if direction == Direction.BUY else ControlType.DBD
            near_items = [
                it
                for it in raw_fadli
                if it.zone.control_type == target_ct and max(it.low, lo_b) <= min(it.high, hi_b)
            ]
            fadli_zones = (
                merge_mtf_zones_intersection(near_items, min_tf_count=1, include_candidates=True)
                if near_items
                else ()
            )
            zeval = self.zone_eval.evaluate(
                direction,
                probe_lo,
                probe_hi,
                htf_eq=hs.equilibrium,
                asia_eq=asia_snap.asia_eq,
                smc_zones=smc_all,
                fadli_zones=fadli_zones,
            )
            sig: Optional[CallistoSignal] = self.setup_eval.evaluate(
                mode=AblationMode.C5_APLUS_PLUS_RBR_DBD,
                direction=direction,
                trigger_bar=c5,
                htf=hs,
                asia=asia_snap,
                zone_eval=zeval,
                cisd=cisd_trig,
                ltf_structure=self._last_s5,
                ltf_atr=m5_atr_eff,
            )
            if sig is None:
                continue

            # Frozen F1_SESS_08_16 ATR-Gated SL & FIXED_3R TP anchored on NEXT_OPEN est. close
            buf = max(self.cfg.min_sl_buffer_pts, 0.35 * m15_atr_eff)
            min_risk = max(3.5 * max(0.05, m1.spread), 0.60 * m5_atr_eff, 1.0)
            entry_est = (c5.close + max(0.01, m1.spread)) if direction == Direction.BUY else c5.close

            if direction == Direction.BUY:
                raw_ext = sig.hard_sl + max(self.cfg.min_sl_buffer_pts, self.cfg.sl_atr_buffer * m5_atr_eff)
                hard_sl = raw_ext - buf
                risk = entry_est - hard_sl
                tp_price = entry_est + self.tp_rr * risk
            else:
                raw_ext = sig.hard_sl - max(self.cfg.min_sl_buffer_pts, self.cfg.sl_atr_buffer * m5_atr_eff)
                hard_sl = raw_ext + buf
                risk = hard_sl - entry_est
                tp_price = entry_est - self.tp_rr * risk

            if risk < min_risk:
                continue

            try:
                validate_broker_order_invariant(
                    direction, entry_est, hard_sl, tp_price, min_buffer=self.cfg.min_sl_buffer_pts
                )
            except MathAnomalyError:
                continue

            cand = CallistoLiveCandidate(
                minute_epoch=m1.minute_epoch,
                direction=direction,
                est_entry=round(entry_est, 2),
                hard_sl=round(hard_sl, 2),
                tp_price=round(tp_price, 2),
                risk_pts=round(risk, 2),
                m5_atr14=round(m5_atr_eff, 3),
                m15_atr14=round(m15_atr_eff, 3),
                grade=sig.grade,
                score=sig.score,
                session=asia_snap.session.value,
                comment=format_callisto_comment(direction, m1.minute_epoch),
                fadli_timeframes=sig.fadli_timeframes,
            )
            self.last_candidate = cand
            self.last_signal_minute = m1.minute_epoch
            return cand

        return None

    def build_order_command(
        self,
        *,
        signal: CallistoLiveCandidate,
        account_number: str,
        adapter: BrokerAdapter,
        equity: float,
        risk_pct: float,
        bid: float,
        ask: float,
        daily_pnl_pct: float = 0.0,
        open_positions: Sequence[dict[str, Any]] = (),
        symbol: str = "XAUUSD",
    ) -> Optional[dict[str, Any]]:
        """Build broker-safe MT5 ORDER command strictly isolated on `magic=2002`."""
        acc_num = str(account_number)
        if daily_pnl_pct <= self.daily_max_loss_pct:
            logger.warning("🛑 [CALLISTO CB] Account %s halted (daily %.2f%% <= %.2f%%)", acc_num, daily_pnl_pct, self.daily_max_loss_pct)
            return None

        # Only block on open positions belonging to CallistoFX (magic=2002) — never Engine 1 / AMD v7!
        if any(int(p.get("magic", 0) or 0) == self.magic for p in open_positions):
            return None

        st = self._get_account_state(acc_num)
        if signal.minute_epoch - st.last_order_minute < self.cooldown_minutes:
            return None

        mkt_px = ask if signal.direction == Direction.BUY else bid
        if mkt_px <= 0.0:
            return None

        # Re-anchor FIXED_3R TP against live executable Bid/Ask
        risk = (mkt_px - signal.hard_sl) if signal.direction == Direction.BUY else (signal.hard_sl - mkt_px)
        min_risk = max(3.5 * max(0.05, ask - bid), 0.60 * signal.m5_atr14, 1.0)
        if risk < min_risk:
            return None

        tp_px = (mkt_px + self.tp_rr * risk) if signal.direction == Direction.BUY else (mkt_px - self.tp_rr * risk)
        sl_round = round(signal.hard_sl, 2)
        tp_round = round(tp_px, 2)

        try:
            validate_broker_order_invariant(
                signal.direction, mkt_px, sl_round, tp_round, min_buffer=self.cfg.min_sl_buffer_pts
            )
        except MathAnomalyError as exc:
            logger.error("🚫 [CALLISTO INVARIANT] Rejected %s: %s", signal.comment, exc)
            return None

        lots = compute_lot_with_hard_ceiling(
            adapter,
            equity=equity,
            risk_pct=risk_pct,
            entry_price=mkt_px,
            hard_sl=sl_round,
        )
        if lots <= 0.0:
            return None

        st.last_order_minute = signal.minute_epoch
        return {
            "action": "ORDER",
            "symbol": symbol,
            "side": signal.direction.value,
            "order_type": "MARKET",
            "lots": lots,
            "price": round(mkt_px, 2),
            "sl": sl_round,
            "tp": tp_round,
            "magic": self.magic,
            "comment": signal.comment[:MAX_MT5_COMMENT_LEN],
            "strategy_id": CALLISTO_STRATEGY_ID,
        }

    def record_closed_trade(
        self,
        *,
        account_number: str,
        magic: int,
        pnl: float,
    ) -> None:
        if int(magic) != self.magic:
            return
        st = self._get_account_state(str(account_number))
        st.closed_trades += 1
        st.realized_pnl += float(pnl)

    def get_radar_state(self, open_positions: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
        c_open = [p for p in open_positions if int(p.get("magic", 0) or 0) == self.magic]
        sig = self.last_candidate
        return {
            "engine_id": "callistofx_f1",
            "strategy_id": CALLISTO_STRATEGY_ID,
            "magic": self.magic,
            "status": "LIVE_ACTIVE" if self.m1_candles else "WARMING_UP",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "broker_utc_offset_sec": self.broker_utc_offset_sec,
            "state": dict(self.last_status),
            "last_signal": {
                "minute_epoch": sig.minute_epoch,
                "direction": sig.direction.value,
                "est_entry": sig.est_entry,
                "hard_sl": sig.hard_sl,
                "tp_price": sig.tp_price,
                "risk_pts": sig.risk_pts,
                "grade": sig.grade,
                "score": sig.score,
                "comment": sig.comment,
                "timeframes": list(sig.fadli_timeframes),
            }
            if sig
            else None,
            "open_positions": c_open,
        }
