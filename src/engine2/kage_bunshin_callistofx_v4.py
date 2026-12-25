"""Kage Bunshin CallistoFX v4: Multi-Engine Intraday Frequency Study (2020-2025, OOS 2026+ Sealed).

Goal: raise trade frequency (~0.25/day in F1) toward CallistoFX's live 1-3+/day WITHOUT
loosening the proven quality gates. Every engine shares the frozen F1 gates:
  - Session 08:00-16:59 UTC, HTF (H4/H1/M15) 2/3 aligned
  - Discount/Premium + FVG/IFVG + Fadli MTF RBR/DBD overlap
  - M5 CiSD or CHoCH/BOS body-close trigger
  - NEXT_OPEN entry, SL = liquidity extreme -/+ max(0.50, 0.35*M15_ATR),
    risk >= max(3.5*spread, 0.60*M5_ATR, 1.0), FIXED_3R

Liquidity engines (only the "where" changes):
  - A_ASIA : Asian Low/High sweep & reclaim (F1 champion replica)
  - B_PDHL : Previous Day High/Low sweep & reclaim
  - B_LON  : London (07:00-11:59 UTC) High/Low sweep & reclaim during NY (>= 12:00 UTC)
  - D_M15SW: Latest confirmed M15 swing High/Low sweep & reclaim
  - C_TRC  : T.R.C. continuation - pullback tap into aligned M5/M15 FVG/IFVG/OB (no sweep needed)

RETROSPEKTIF protocol:
  - Hypothesis: additional liquidity engines add positive-expectancy trades (frequency up, PF >= 1.10).
  - Primary objective: mean_r (Fixed-Risk 1R, net spread + slippage).
  - Guardrails: n >= 60, beat PLACEBO_U_ALL, positive in both 2020-2023 and 2024-2025, OOS sealed.
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Any, Optional

import polars as pl

from src.engine2.callistofx import (
    CallistoBias,
    CallistoConfig,
    CallistoZoneEvaluator,
    CausalAsianSweepTracker,
    CausalCiSDDetector,
    CausalFVGAndOBTracker,
    CausalHTFStructureTracker,
    CausalTFStructureState,
    StructureEventType,
    ZoneKind,
)
from src.engine2.indicators import ALL_MTF_M1_TO_M15, build_candles_from_polars
from src.engine2.kage_bunshin_amd import DEFAULT_PARQUET_PATH
from src.engine2.kage_bunshin_amd_v2 import _ClosedBucketTracker
from src.engine2.kage_bunshin_callistofx import summarize_r_metrics
from src.engine2.kage_bunshin_callistofx_v2 import (
    EntryStyle,
    ExitStyle,
    _OpenV2,
    _PendingV2,
    _fill_v2,
    _placebo_flip,
    _step_open_v2,
)
from src.engine2.models import Candle, ControlType, Direction, Engine2Config, compute_r_multiple
from src.engine2.mtf_confluence import MTFConfluenceEngine, merge_mtf_zones_intersection

V4_RESULTS_PATH = Path("reports/engine2/kage_bunshin_callistofx_v4_2020_2025.json")

ENG_A = "A_ASIA"
ENG_B_PD = "B_PDHL"
ENG_B_LON = "B_LON"
ENG_C_TRC = "C_TRC"
ENG_D_M15 = "D_M15SW"
ENGINE_PRIORITY: tuple[str, ...] = (ENG_A, ENG_B_PD, ENG_B_LON, ENG_D_M15, ENG_C_TRC)
ALL_ENGINES = ENGINE_PRIORITY

TRC_TAP_WINDOW_M5 = 6  # pullback tap must be within last 6 M5 bars (30m)


class LevelSweepTracker:
    """Causal sweep & reclaim tracker for a single liquidity level (same semantics as Asian tracker)."""

    def __init__(self, is_low: bool, max_bars: int) -> None:
        self.is_low = is_low
        self.max_bars = int(max_bars)
        self.level: Optional[float] = None
        self._reset()

    def _reset(self) -> None:
        self.swept = False
        self.reclaimed = False
        self.ext = 0.0
        self.sweep_bar = -(10**9)

    def set_level(self, level: Optional[float]) -> None:
        if level != self.level:
            self.level = level
            self._reset()

    def push(self, m1: Candle, bar_idx: int, active: bool) -> None:
        if self.level is None or not active:
            return
        lvl = self.level
        if self.is_low:
            if m1.low < lvl:
                if not self.swept:
                    self.swept, self.reclaimed = True, False
                    self.ext, self.sweep_bar = m1.low, bar_idx
                else:
                    self.ext = min(self.ext, m1.low)
                    if not self.reclaimed:
                        self.sweep_bar = bar_idx
            if self.swept and not self.reclaimed and m1.close >= lvl and (bar_idx - self.sweep_bar) <= self.max_bars:
                self.reclaimed = True
        else:
            if m1.high > lvl:
                if not self.swept:
                    self.swept, self.reclaimed = True, False
                    self.ext, self.sweep_bar = m1.high, bar_idx
                else:
                    self.ext = max(self.ext, m1.high)
                    if not self.reclaimed:
                        self.sweep_bar = bar_idx
            if self.swept and not self.reclaimed and m1.close <= lvl and (bar_idx - self.sweep_bar) <= self.max_bars:
                self.reclaimed = True

    def valid(self, bar_idx: int) -> bool:
        return self.reclaimed and (bar_idx - self.sweep_bar) <= self.max_bars


@dataclass(frozen=True)
class V4Clone:
    name: str
    engines: tuple[str, ...]
    max_open: int = 1
    exit_style: ExitStyle = ExitStyle.FIXED_3R
    is_placebo: bool = False


def build_v4_clones() -> list[V4Clone]:
    return [
        V4Clone("A_ASIA", (ENG_A,)),
        V4Clone("B_PDHL", (ENG_B_PD,)),
        V4Clone("B_LON", (ENG_B_LON,)),
        V4Clone("C_TRC", (ENG_C_TRC,)),
        V4Clone("D_M15SW", (ENG_D_M15,)),
        V4Clone("U_AB", (ENG_A, ENG_B_PD, ENG_B_LON)),
        V4Clone("U_ABD", (ENG_A, ENG_B_PD, ENG_B_LON, ENG_D_M15)),
        V4Clone("U_ABD_MAX2", (ENG_A, ENG_B_PD, ENG_B_LON, ENG_D_M15), max_open=2),
        V4Clone("U_ALL", ALL_ENGINES),
        V4Clone("U_ALL_MAX2", ALL_ENGINES, max_open=2),
        V4Clone("U_ALL_2R", ALL_ENGINES, exit_style=ExitStyle.FIXED_2R),
        V4Clone("PLACEBO_U_ALL", ALL_ENGINES, is_placebo=True),
        V4Clone("PLACEBO_U_ALL_MAX2", ALL_ENGINES, max_open=2, is_placebo=True),
    ]


def _run_v4_quarter(args: tuple[str, str, str, str, int, float]) -> dict[str, Any]:
    parquet_s, warm_s, eval_s, end_s, year_tag, slippage_pts = args
    df = pl.read_parquet(parquet_s)
    ts_col = "timestamp" if "timestamp" in df.columns else "time"
    warm_dt = datetime.fromisoformat(warm_s)
    eval_dt = datetime.fromisoformat(eval_s)
    end_dt = datetime.fromisoformat(end_s)
    if getattr(df.schema[ts_col], "time_zone", None) is not None:
        warm_dt, eval_dt, end_dt = (x.replace(tzinfo=timezone.utc) for x in (warm_dt, eval_dt, end_dt))
    sub = df.filter((pl.col(ts_col) >= warm_dt) & (pl.col(ts_col) < end_dt))
    if sub.is_empty():
        return {"year": year_tag, "eval_bars": 0, "eval_days": 0, "clones": {}}
    if ts_col != "timestamp":
        sub = sub.rename({ts_col: "timestamp"})
    sub = sub.sort("timestamp")
    eval_start_bar = len(sub.filter(pl.col("timestamp") < eval_dt))
    candles = build_candles_from_polars(sub)

    cfg = CallistoConfig()
    clones = build_v4_clones()
    tol = cfg.zone_overlap_tol_pts

    htf = CausalHTFStructureTracker(left=cfg.swing_left, right=cfg.swing_right)
    m5_struct = CausalTFStructureState(left=cfg.swing_left, right=cfg.swing_right)
    asia = CausalAsianSweepTracker(cfg=cfg)
    fvg_m15 = CausalFVGAndOBTracker("M15", cfg=cfg)
    fvg_m5 = CausalFVGAndOBTracker("M5", cfg=cfg)
    cisd = {e: CausalCiSDDetector(max_lookback=cfg.max_cisd_lookback_bars) for e in ALL_ENGINES}
    zone_eval = CallistoZoneEvaluator(cfg=cfg)
    t5, t15, t60, t240 = (_ClosedBucketTracker(n) for n in (5, 15, 60, 240))
    mtf = MTFConfluenceEngine(timeframes=ALL_MTF_M1_TO_M15, cfg=Engine2Config.mtf_calibrated(timeframe="M1"))

    pd_lo, pd_hi = LevelSweepTracker(True, cfg.max_sweep_bars), LevelSweepTracker(False, cfg.max_sweep_bars)
    lon_lo, lon_hi = LevelSweepTracker(True, cfg.max_sweep_bars), LevelSweepTracker(False, cfg.max_sweep_bars)
    m15_lo, m15_hi = LevelSweepTracker(True, cfg.max_sweep_bars), LevelSweepTracker(False, cfg.max_sweep_bars)

    cur_day: Optional[int] = None
    day_hi = day_lo = 0.0
    prev_day_hi: Optional[float] = None
    prev_day_lo: Optional[float] = None
    lon_hi_run: Optional[float] = None
    lon_lo_run: Optional[float] = None
    lon_locked = False
    # TRC tap state per direction: (tap_m5_bar, extreme, zone_lo, zone_hi)
    tap: dict[Direction, Optional[tuple[int, float, float, float]]] = {Direction.BUY: None, Direction.SELL: None}

    states: dict[str, dict[str, Any]] = {
        c.name: {"spec": c, "pending": None, "opens": [], "records": [], "signals": 0, "last_sig_bar": -(10**9)}
        for c in clones
    }
    eval_days: set[int] = set()
    last_s5 = m5_struct.current_snapshot()

    for idx, m1 in enumerate(candles):
        sp = max(0.01, m1.spread)
        cur_a15 = t15.atr14

        # 1. Advance open positions & pending orders (strictly before new information)
        for st in states.values():
            still: list[tuple[_OpenV2, str]] = []
            for op, tag in st["opens"]:
                res_r = _step_open_v2(op, m1, idx, slippage_pts, cur_a15)
                if res_r is None:
                    still.append((op, tag))
                elif op.entry_bar >= eval_start_bar:
                    st["records"].append((res_r, op.direction.value, tag))
            st["opens"] = still

            pend = st["pending"]
            if pend is None:
                continue
            plan, tag = pend
            if idx > plan.expires_bar:
                st["pending"] = None
            elif idx > plan.created_bar:
                filled = _fill_v2(plan, m1, idx, slippage_pts, cfg)
                if filled is not None:
                    hit_sl = (filled.direction == Direction.BUY and m1.low <= filled.active_sl) or (
                        filled.direction == Direction.SELL and m1.high + sp >= filled.active_sl
                    )
                    if hit_sl:
                        exit_px = (
                            min(filled.active_sl, m1.open) - slippage_pts
                            if filled.direction == Direction.BUY
                            else max(filled.active_sl, m1.open + sp) + slippage_pts
                        )
                        r_sl = compute_r_multiple(filled.direction, filled.entry_price, filled.init_sl, exit_px, 1.0)
                        if filled.entry_bar >= eval_start_bar:
                            st["records"].append((r_sl, filled.direction.value, tag))
                    else:
                        st["opens"].append((filled, tag))
                    st["pending"] = None

        # 2. Update causal streams
        c5 = t5.push_m1(m1)
        c15 = t15.push_m1(m1)
        c60 = t60.push_m1(m1)
        c240 = t240.push_m1(m1)
        if c240 is not None:
            htf.push_closed("H4", c240)
        if c60 is not None:
            htf.push_closed("H1", c60)
        if c15 is not None:
            htf.push_closed("M15", c15)
            fvg_m15.push_closed(c15)
        if c5 is not None:
            last_s5 = m5_struct.push_closed(c5)
            fvg_m5.push_closed(c5)
            for det in cisd.values():
                det.push_closed(c5)
        asia_snap = asia.push_m1(m1)
        mtf.push_m1(m1)

        utc_day = m1.minute_epoch // 1440
        hr = (m1.minute_epoch % 1440) // 60
        if idx >= eval_start_bar:
            eval_days.add(utc_day)

        # 3. Liquidity levels: PDH/PDL, London range, M15 swing
        if cur_day is None or utc_day > cur_day:
            if cur_day is not None:
                prev_day_hi, prev_day_lo = day_hi, day_lo
            cur_day = utc_day
            day_hi, day_lo = m1.high, m1.low
            lon_hi_run = lon_lo_run = None
            lon_locked = False
            lon_lo.set_level(None)
            lon_hi.set_level(None)
            pd_lo.set_level(prev_day_lo)
            pd_hi.set_level(prev_day_hi)
        else:
            day_hi = max(day_hi, m1.high)
            day_lo = min(day_lo, m1.low)

        if 7 <= hr < 12:
            lon_hi_run = m1.high if lon_hi_run is None else max(lon_hi_run, m1.high)
            lon_lo_run = m1.low if lon_lo_run is None else min(lon_lo_run, m1.low)
        elif hr >= 12 and not lon_locked and lon_hi_run is not None:
            lon_locked = True
            lon_lo.set_level(lon_lo_run)
            lon_hi.set_level(lon_hi_run)

        st15 = htf.states["M15"]
        m15_lo.set_level(st15.last_sl.price if st15.last_sl is not None else None)
        m15_hi.set_level(st15.last_sh.price if st15.last_sh is not None else None)

        active = 7 <= hr < 20
        pd_lo.push(m1, idx, active)
        pd_hi.push(m1, idx, active)
        lon_lo.push(m1, idx, active and hr >= 12)
        lon_hi.push(m1, idx, active and hr >= 12)
        m15_lo.push(m1, idx, active)
        m15_hi.push(m1, idx, active)

        if c5 is None or idx < eval_start_bar:
            continue

        # 4. T.R.C. pullback tap tracking into aligned M5/M15 FVG/IFVG/OB
        for d in (Direction.BUY, Direction.SELL):
            hit_lo: Optional[float] = None
            hit_hi: Optional[float] = None
            for z in list(fvg_m5.active_zones) + list(fvg_m15.active_zones):
                if z.direction != d or z.kind not in (ZoneKind.FVG, ZoneKind.IFVG, ZoneKind.OB):
                    continue
                if z.timeframe == "M5" and z.created_bar >= c5.bar_index:
                    continue
                if d == Direction.BUY:
                    tapped = c5.low <= z.high + tol and c5.close >= z.low
                else:
                    tapped = c5.high >= z.low - tol and c5.close <= z.high
                if tapped:
                    hit_lo = z.low if hit_lo is None else min(hit_lo, z.low)
                    hit_hi = z.high if hit_hi is None else max(hit_hi, z.high)
            if hit_lo is not None and hit_hi is not None:
                prev = tap[d]
                bar_ext = c5.low if d == Direction.BUY else c5.high
                if prev is not None and (c5.bar_index - prev[0]) <= TRC_TAP_WINDOW_M5:
                    ext = min(prev[1], bar_ext) if d == Direction.BUY else max(prev[1], bar_ext)
                    tap[d] = (c5.bar_index, ext, min(prev[2], hit_lo), max(prev[3], hit_hi))
                else:
                    tap[d] = (c5.bar_index, bar_ext, hit_lo, hit_hi)

        # 5. Build engine candidates: (engine, direction, extreme, probe_lo, probe_hi)
        cands: list[tuple[str, Direction, float, float, float]] = []
        if asia_snap.asia_locked:
            if asia_snap.reclaimed_low and asia_snap.sweep_low_age <= cfg.max_sweep_bars:
                ext = asia_snap.sweep_low_extreme
                cands.append((ENG_A, Direction.BUY, ext, ext, max(c5.high, asia_snap.asia_low)))
            if asia_snap.reclaimed_high and asia_snap.sweep_high_age <= cfg.max_sweep_bars:
                ext = asia_snap.sweep_high_extreme
                cands.append((ENG_A, Direction.SELL, ext, min(c5.low, asia_snap.asia_high), ext))
        for eng, lo_sw, hi_sw in ((ENG_B_PD, pd_lo, pd_hi), (ENG_B_LON, lon_lo, lon_hi), (ENG_D_M15, m15_lo, m15_hi)):
            if lo_sw.valid(idx) and lo_sw.level is not None:
                cands.append((eng, Direction.BUY, lo_sw.ext, lo_sw.ext, max(c5.high, lo_sw.level)))
            if hi_sw.valid(idx) and hi_sw.level is not None:
                cands.append((eng, Direction.SELL, hi_sw.ext, min(c5.low, hi_sw.level), hi_sw.ext))
        for d in (Direction.BUY, Direction.SELL):
            tp = tap[d]
            if tp is not None and (c5.bar_index - tp[0]) <= TRC_TAP_WINDOW_M5:
                if d == Direction.BUY:
                    cands.append((ENG_C_TRC, d, tp[1], tp[1], tp[3]))
                else:
                    cands.append((ENG_C_TRC, d, tp[1], tp[2], tp[1]))
        if not cands:
            continue

        # 6. Shared frozen F1 quality gates
        hs = htf.snapshot()
        m5_atr = t5.atr14 if t5.atr14 > 0.0 else max(0.5, m1.high - m1.low)
        m15_atr = t15.atr14 if t15.atr14 > 0.0 else 1.5 * m5_atr
        in_session = 8 <= hr <= 16
        smc_all = list(fvg_m15.active_zones) + list(fvg_m5.active_zones)
        raw_fadli: Optional[list[Any]] = None
        valid_sigs: dict[str, tuple[Direction, float, float]] = {}

        for eng, d, ext, plo, phi in cands:
            ci = cisd[eng].check_trigger(d, sweep_context_valid=True)
            if not in_session or eng in valid_sigs:
                continue
            exp_bias = CallistoBias.BULLISH if d == Direction.BUY else CallistoBias.BEARISH
            if hs.bias != exp_bias:
                continue
            choch_ev = StructureEventType.CHOCH_BULL if d == Direction.BUY else StructureEventType.CHOCH_BEAR
            bos_ev = StructureEventType.BOS_BULL if d == Direction.BUY else StructureEventType.BOS_BEAR
            has_choch = last_s5.last_event in (choch_ev, bos_ev) and last_s5.last_event_bar >= c5.bar_index - cfg.max_choch_bars
            if ci is None and not has_choch:
                continue

            if raw_fadli is None:
                raw_fadli = mtf.active_zones(include_candidates=True)
            lo_b, hi_b = min(plo, phi) - tol, max(plo, phi) + tol
            target_ct = ControlType.RBR if d == Direction.BUY else ControlType.DBD
            near = [it for it in raw_fadli if it.zone.control_type == target_ct and max(it.low, lo_b) <= min(it.high, hi_b)]
            fz = merge_mtf_zones_intersection(near, min_tf_count=1, include_candidates=True) if near else ()
            z = zone_eval.evaluate(
                d, plo, phi, htf_eq=hs.equilibrium, asia_eq=asia_snap.asia_eq, smc_zones=smc_all, fadli_zones=fz
            )
            if not (z.in_discount_or_premium and (z.has_fvg or z.has_ifvg) and z.has_rbr_dbd_fadli):
                continue

            if ci is not None:
                ext = min(ext, ci.run_extreme) if d == Direction.BUY else max(ext, ci.run_extreme)
            buf = max(cfg.min_sl_buffer_pts, 0.35 * m15_atr)
            sl = ext - buf if d == Direction.BUY else ext + buf
            risk = (c5.close - sl) if d == Direction.BUY else (sl - c5.close)
            min_risk = max(3.5 * max(0.05, m1.spread), 0.60 * m5_atr, 1.0)
            if risk < min_risk:
                continue
            valid_sigs[eng] = (d, sl, risk)

        if not valid_sigs:
            continue

        # 7. Dispatch to clones (priority A > B_PD > B_LON > D > C)
        for st in states.values():
            spec: V4Clone = st["spec"]
            if st["pending"] is not None or len(st["opens"]) >= spec.max_open:
                continue
            if idx - st["last_sig_bar"] < 30:
                continue
            chosen: Optional[tuple[str, Direction, float, float]] = None
            for eng in ENGINE_PRIORITY:
                if eng in spec.engines and eng in valid_sigs:
                    d, sl, risk = valid_sigs[eng]
                    chosen = (eng, d, sl, risk)
                    break
            if chosen is None:
                continue
            eng, d, sl, risk = chosen
            if spec.is_placebo:
                d = _placebo_flip(m1.minute_epoch, "callisto_v4")
                sl = c5.close - risk if d == Direction.BUY else c5.close + risk
            sign = 1.0 if d == Direction.BUY else -1.0
            plan = _PendingV2(
                direction=d,
                entry_style=EntryStyle.NEXT_OPEN,
                exit_style=spec.exit_style,
                limit_price=c5.close,
                hard_sl=sl,
                tp1_price=c5.close + sign * risk,
                tp2_price=c5.close + sign * 3.0 * risk,
                risk_pts=risk,
                m15_atr=max(0.5, m15_atr),
                created_bar=idx,
                expires_bar=idx + 5,
            )
            st["pending"] = (plan, eng)
            st["signals"] += 1
            st["last_sig_bar"] = idx

    return {
        "year": year_tag,
        "eval_bars": max(0, len(candles) - eval_start_bar),
        "eval_days": len(eval_days),
        "clones": {name: {"signals": st["signals"], "records": st["records"]} for name, st in states.items()},
    }


def run_v4_validation(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    *,
    start_year: int = 2020,
    end_year: int = 2025,
    slippage_pts: float = 0.05,
    warmup_days: int = 10,
    max_workers: Optional[int] = None,
    allow_oos_2026: bool = False,
    output_path: Optional[Path] = V4_RESULTS_PATH,
) -> dict[str, Any]:
    if end_year >= 2026 and not allow_oos_2026:
        raise ValueError("RETROSPEKTIF OOS SEAL: years >= 2026 are sealed unless allow_oos_2026=True")

    tasks: list[tuple[str, str, str, str, int, float]] = []
    for y in range(start_year, end_year + 1):
        for q_m in (1, 4, 7, 10):
            ev_dt = datetime(y, q_m, 1)
            en_dt = datetime(y + 1, 1, 1) if q_m == 10 else datetime(y, q_m + 3, 1)
            wm_dt = ev_dt - timedelta(days=warmup_days)
            tasks.append((str(parquet_path), wm_dt.isoformat(), ev_dt.isoformat(), en_dt.isoformat(), y, slippage_pts))

    workers = max_workers or min(6, max(1, os.cpu_count() or 2))
    with ProcessPoolExecutor(max_workers=workers) as ex:
        chunks = list(ex.map(_run_v4_quarter, tasks))

    recs: dict[str, list[tuple[int, float, str, str]]] = {}
    sigs: dict[str, int] = {}
    total_bars = 0
    total_days = 0
    for ch in chunks:
        yr = int(ch["year"])
        total_bars += int(ch["eval_bars"])
        total_days += int(ch["eval_days"])
        for name, data in ch["clones"].items():
            sigs[name] = sigs.get(name, 0) + int(data["signals"])
            recs.setdefault(name, []).extend((yr, float(r), dr, tag) for r, dr, tag in data["records"])

    rows: list[dict[str, Any]] = []
    for name, lst in recs.items():
        all_r = [r for _, r, _, _ in lst]
        m = summarize_r_metrics(all_r)
        m["name"] = name
        m["signals"] = sigs[name]
        m["trades_per_day"] = round(len(all_r) / float(max(1, total_days)), 3)
        m["early_2020_2023"] = summarize_r_metrics([r for y, r, _, _ in lst if y <= 2023])
        m["late_2024_2025"] = summarize_r_metrics([r for y, r, _, _ in lst if y >= 2024])
        m["buy_r"] = round(sum(r for _, r, d, _ in lst if d == "BUY"), 2)
        m["sell_r"] = round(sum(r for _, r, d, _ in lst if d == "SELL"), 2)
        m["by_year"] = {str(y): round(sum(r for yr, r, _, _ in lst if yr == y), 2) for y in range(start_year, end_year + 1)}
        m["pos_years"] = sum(1 for v in m["by_year"].values() if v > 0.0)
        m["by_engine"] = {
            eng: {
                "n": sum(1 for _, _, _, t in lst if t == eng),
                "total_r": round(sum(r for _, r, _, t in lst if t == eng), 2),
            }
            for eng in ALL_ENGINES
            if any(t == eng for _, _, _, t in lst)
        }
        rows.append(m)

    rows.sort(key=lambda r: (r["trades"] >= 60, r["mean_r"], r["profit_factor"]), reverse=True)
    result = {
        "period": f"{start_year}-{end_year}",
        "m1_bars": total_bars,
        "trading_days": total_days,
        "slippage_pts": slippage_pts,
        "leaderboard": rows,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    out = run_v4_validation()
    print(f"=== CallistoFX v4 Multi-Engine ({out['period']}, bars={out['m1_bars']}, days={out['trading_days']}) ===")
    for r in out["leaderboard"]:
        e, l = r["early_2020_2023"], r["late_2024_2025"]
        print(
            f"{r['name']:20s} n={r['trades']:5d} tpd={r['trades_per_day']:.2f} wr={r['win_rate']:.3f} "
            f"totR={r['total_r']:+8.2f} meanR={r['mean_r']:+.4f} pf={r['profit_factor']:.2f} dd={r['max_dd_r']:7.2f} | "
            f"20-23={e['total_r']:+7.1f}({e['profit_factor']:.2f}) 24-25={l['total_r']:+7.1f}({l['profit_factor']:.2f}) | "
            f"B={r['buy_r']:+7.1f} S={r['sell_r']:+7.1f} +{r['pos_years']}/6y"
        )
    for r in out["leaderboard"]:
        if r["name"] in ("U_ALL", "U_ALL_MAX2", "U_ABD_MAX2"):
            print(f"  [{r['name']}] by_engine: {r['by_engine']}")
