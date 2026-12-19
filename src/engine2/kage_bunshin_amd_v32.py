"""Kage Bunshin AMD v3.2: Delayed Asia Manipulation Window (60-90m) & Manip-Before-Dist Gate.

Compares 5 clones of `AMD_V7_HYBRID` on IS-Train (2020-2024) & IS-Val (2025) (`OOS 2026+` sealed):
  1. V7_W6_DIRECT      (30m sweep window, direct breakout allowed — v3.1 winner control)
  2. V7_W12_DIRECT     (60m sweep window, direct breakout allowed)
  3. V7_W18_DIRECT     (90m sweep window, direct breakout allowed)
  4. V7_W12_MANIP_ONLY (60m sweep window + MUST see MANIPULATION before DIST)
  5. V7_W18_MANIP_ONLY (90m sweep window + MUST see MANIPULATION before DIST)
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

from src.engine2.indicators import ALL_MTF_M1_TO_M15, build_candles_from_polars
from src.engine2.kage_bunshin_amd import DEFAULT_PARQUET_PATH, _summarize_r_list
from src.engine2.kage_bunshin_amd_v2 import (
    AMDPhase,
    AMDv2Variant,
    CausalHTFAMDClassifier,
    _AsianRangeTracker,
    _ClosedBucketTracker,
)
from src.engine2.kage_bunshin_amd_v3 import (
    _PendingV3Order,
    _fill_pending_v3,
    _has_s3_m5_overlap,
    _step_open_v3,
)
from src.engine2.models import (
    Candle,
    ControlType,
    Direction,
    Engine2Config,
    compute_r_multiple,
)
from src.engine2.mtf_confluence import MTFConfluenceEngine, MergedControlZone
from src.engine2.unified_pac import (
    UnifiedPACConfig,
    _MacroRegimeCursor,
    resample_m1_polars_htf,
)

AMD_V32_RESULTS_PATH = Path("reports/engine2/amd_v32_results.json")
AMD_V32_OOS_RESULTS_PATH = Path("reports/engine2/amd_v32_oos_results.json")

V32_VARIANTS: dict[str, tuple[int, bool]] = {
    "V7_W6_DIRECT": (6, False),
    "V7_W12_DIRECT": (12, False),
    "V7_W18_DIRECT": (18, False),
    "V7_W12_MANIP_ONLY": (12, True),
    "V7_W18_MANIP_ONLY": (18, True),
}


def evaluate_amd_v32_on_candles(
    m1_candles: Sequence[Candle],
    h4_candles: Optional[Sequence[Candle]] = None,
    d1_candles: Optional[Sequence[Candle]] = None,
    *,
    eval_start_bar: int = 0,
    slippage_pts: float = 0.05,
    trail_atr_mult: float = 3.0,
) -> dict[str, Any]:
    """Single-pass evaluation of the 5 V7_HYBRID sweep/manipulation configurations."""
    eng = MTFConfluenceEngine(
        timeframes=ALL_MTF_M1_TO_M15,
        cfg=Engine2Config.mtf_calibrated(timeframe="M1"),
    )
    m5_tracker = _ClosedBucketTracker(5)
    m15_tracker = _ClosedBucketTracker(15)
    asia = _AsianRangeTracker()

    macro: Optional[_MacroRegimeCursor] = None
    if h4_candles is not None and d1_candles is not None:
        macro = _MacroRegimeCursor(h4_candles, d1_candles, UnifiedPACConfig())

    strat_keys = ("TREND_S3_H4_TR3_G", "JUDAS_S3_H4_TR3_G")
    states: dict[str, dict[str, Any]] = {
        vname: {
            "amd": CausalHTFAMDClassifier(
                AMDv2Variant.V7_HYBRID,
                max_sweep_m5_bars=w_bars,
                require_manip_before_dist=req_manip,
            ),
            "pending": {k: None for k in strat_keys},
            "active": {k: None for k in strat_keys},
            "trades": {k: [] for k in strat_keys},
            "trades_buy": {k: [] for k in strat_keys},
            "trades_sell": {k: [] for k in strat_keys},
            "cooldown": {k: -999 for k in strat_keys},
            "sl_cooldown": {k: -999 for k in strat_keys},
        }
        for vname, (w_bars, req_manip) in V32_VARIANTS.items()
    }
    m15_atr_hist: deque[float] = deque(maxlen=100)

    def _queue(
        st_d: dict[str, Any],
        skey: str,
        idx: int,
        direction: Direction,
        est_entry: float,
        hard_sl: float,
        min_r: float,
        max_r: float,
    ) -> None:
        if st_d["active"][skey] is not None or st_d["pending"][skey] is not None:
            return
        if st_d["cooldown"][skey] >= idx - 10 or idx < st_d["sl_cooldown"][skey]:
            return
        risk = (est_entry - hard_sl) if direction == Direction.BUY else (hard_sl - est_entry)
        if risk < min_r or risk > max_r:
            return
        st_d["pending"][skey] = _PendingV3Order(direction, hard_sl, None, trail_atr_mult)
        st_d["cooldown"][skey] = idx

    for idx, m1 in enumerate(m1_candles):
        cur_m15_atr = m15_tracker.atr14

        for st in states.values():
            for skey, pnd in list(st["pending"].items()):
                if pnd is not None:
                    st["pending"][skey] = None
                    if st["active"][skey] is None:
                        pre_n = len(st["trades"][skey])
                        new_p = _fill_pending_v3(
                            pnd, idx, m1, cur_m15_atr, slippage_pts, eval_start_bar, st["trades"][skey]
                        )
                        st["active"][skey] = new_p
                        if new_p is None and len(st["trades"][skey]) > pre_n:
                            r_imm = st["trades"][skey][-1]
                            if pnd.direction == Direction.BUY:
                                st["trades_buy"][skey].append(r_imm)
                            else:
                                st["trades_sell"][skey].append(r_imm)
                            if r_imm < 0.0:
                                st["sl_cooldown"][skey] = idx + 30
            for skey, pos in list(st["active"].items()):
                if pos is None or idx <= pos.entry_bar:
                    continue
                exit_px = _step_open_v3(pos, m1, cur_m15_atr, slippage_pts)
                if exit_px is not None:
                    if pos.entry_bar >= eval_start_bar:
                        r_val = compute_r_multiple(pos.direction, pos.entry_price, pos.init_sl, exit_px)
                        st["trades"][skey].append(r_val)
                        if pos.direction == Direction.BUY:
                            st["trades_buy"][skey].append(r_val)
                        else:
                            st["trades_sell"][skey].append(r_val)
                        if r_val < 0.0:
                            st["sl_cooldown"][skey] = idx + 30
                    st["active"][skey] = None

        if macro is not None:
            macro.advance_to(m1.minute_epoch)
        asia.push_m1(m1)
        eng.push_m1(m1)
        closed_m5 = m5_tracker.push_m1(m1)
        closed_m15 = m15_tracker.push_m1(m1)
        if closed_m15 is not None and closed_m15.atr14 > 0.0:
            m15_atr_hist.append(closed_m15.atr14)

        m15_controls = list(eng.streams["M15"].control_registry.active_controls.values())
        merged_s2 = eng.merged_zones(min_tf_count=2, include_candidates=True)
        merged_s3_m5 = [z for z in merged_s2 if z.tf_count >= 3 and z.max_tf_minutes >= 5]

        atr_mean_100 = (sum(m15_atr_hist) / float(len(m15_atr_hist))) if m15_atr_hist else 0.0
        vol_spike_ok = (atr_mean_100 > 0.0) and ((m15_tracker.atr14 / atr_mean_100) < 1.45)
        h4_trend_ok = True if macro is None else (macro.h4_cur_er >= 0.24)
        freight_ok_m5 = (closed_m5 is not None and m5_tracker.atr14 > 0.0) and (
            (closed_m5.high - closed_m5.low) <= 1.80 * m5_tracker.atr14
        )
        guard_ok = h4_trend_ok and vol_spike_ok and freight_ok_m5

        utc_hour = (m1.minute_epoch % 1440) // 60
        m5_bounces_s3: list[tuple[MergedControlZone, bool, float, float]] = []
        if idx >= eval_start_bar and closed_m5 is not None and m5_tracker.atr14 > 0.0 and merged_s3_m5:
            c5 = closed_m5
            pad = 0.20 * m5_tracker.atr14
            for z in merged_s3_m5:
                if z.control_type == ControlType.RBR:
                    if c5.low <= z.proximal and c5.close > z.proximal and c5.close > c5.open:
                        m5_bounces_s3.append((z, True, c5.close + c5.spread, min(z.distal, c5.low) - pad))
                else:
                    if (c5.high + c5.spread) >= z.proximal and c5.close < z.proximal and c5.close < c5.open:
                        m5_bounces_s3.append((z, False, c5.close, max(z.distal, c5.high) + c5.spread + pad))

        min_risk = max(0.75, 2.0 * m1.spread)
        max_risk = (6.0 * m15_tracker.atr14) if m15_tracker.atr14 > 0.0 else 25.0
        m5_bull_rib = m5_tracker.ema_ready and m5_tracker.ema8 > m5_tracker.ema21 and m5_tracker.ema21 > m5_tracker.ema125
        m5_bear_rib = m5_tracker.ema_ready and m5_tracker.ema8 < m5_tracker.ema21 and m5_tracker.ema21 < m5_tracker.ema125
        rib_lo = min(m5_tracker.ema8, m5_tracker.ema21)
        rib_hi = max(m5_tracker.ema8, m5_tracker.ema21)
        rib_tol = 0.50 * m5_tracker.atr14 if m5_tracker.atr14 > 0.0 else 1.0

        for vname, st in states.items():
            snap = st["amd"].step(
                m1, m5_tracker, m15_tracker, closed_m5, closed_m15, asia, m15_controls, merged_s2
            )
            if idx < eval_start_bar or m15_tracker.atr14 <= 0.0 or m5_tracker.atr14 <= 0.0 or not guard_ok:
                continue

            if snap.new_event in ("SPRING", "UPTHRUST") and 7 <= utc_hour <= 16:
                is_sp = snap.new_event == "SPRING"
                d = Direction.BUY if is_sp else Direction.SELL
                ref_lvl = snap.box_low if is_sp else snap.box_high
                h4_ok = True if macro is None else ((macro.allow_buy and is_sp) or (macro.allow_sell and not is_sp))
                if h4_ok and _has_s3_m5_overlap(snap.event_extreme, ref_lvl, is_sp, merged_s3_m5, 0.50 * m5_tracker.atr14):
                    pad = 0.20 * m5_tracker.atr14
                    sl = (snap.event_extreme - pad) if is_sp else (snap.event_extreme + m1.spread + pad)
                    est_px = (m1.close + m1.spread) if is_sp else m1.close
                    _queue(st, "JUDAS_S3_H4_TR3_G", idx, d, est_px, sl, min_risk, max_risk)

            if m5_bounces_s3 and 7 <= utc_hour <= 19:
                for z, is_rbr, est_px, sl in m5_bounces_s3:
                    d = Direction.BUY if is_rbr else Direction.SELL
                    if (snap.phase == AMDPhase.DIST_BULL and is_rbr and m5_bull_rib) or (
                        snap.phase == AMDPhase.DIST_BEAR and not is_rbr and m5_bear_rib
                    ):
                        touches_rib = max(z.low, rib_lo - rib_tol) <= min(z.high, rib_hi + rib_tol)
                        h4_ok = True if macro is None else (
                            (macro.allow_buy and is_rbr) or (macro.allow_sell and not is_rbr)
                        )
                        if touches_rib and h4_ok:
                            _queue(st, "TREND_S3_H4_TR3_G", idx, d, est_px, sl, min_risk, max_risk)

    return {
        vname: {
            "strategies": {k: _summarize_r_list(val) for k, val in st["trades"].items()},
            "raw_trades": st["trades"],
            "raw_buy": st["trades_buy"],
            "raw_sell": st["trades_sell"],
        }
        for vname, st in states.items()
    }


def _eval_v32_year_worker(args: tuple[str, int, float]) -> dict[str, Any]:
    parquet_path_str, year, slippage_pts = args
    htf_warmup = datetime(year - 1, 10, 1, 0, 0, 0)
    m1_warmup = datetime(year - 1, 12, 24, 0, 0, 0)
    year_start = datetime(year, 1, 1, 0, 0, 0)
    year_end = datetime(year, 12, 31, 23, 59, 59)

    df_htf = (
        pl.read_parquet(parquet_path_str)
        .filter((pl.col("timestamp") >= pl.lit(htf_warmup)) & (pl.col("timestamp") <= pl.lit(year_end)))
        .sort("timestamp")
    )
    h4_df = resample_m1_polars_htf(df_htf, "4h")
    d1_df = resample_m1_polars_htf(df_htf, "1d")

    df_m1 = df_htf.filter(pl.col("timestamp") >= pl.lit(m1_warmup))
    m1_candles = build_candles_from_polars(df_m1)
    h4_candles = build_candles_from_polars(h4_df)
    d1_candles = build_candles_from_polars(d1_df)

    year_start_min = int(year_start.replace(tzinfo=timezone.utc).timestamp()) // 60
    eval_start_bar = next((i for i, c in enumerate(m1_candles) if c.minute_epoch >= year_start_min), len(m1_candles))

    return {
        "year": year,
        "res": evaluate_amd_v32_on_candles(
            m1_candles,
            h4_candles=h4_candles,
            d1_candles=d1_candles,
            eval_start_bar=eval_start_bar,
            slippage_pts=slippage_pts,
        ),
    }


def run_amd_v32_kage_bunshin(
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    years: Sequence[int] = (2020, 2021, 2022, 2023, 2024, 2025),
    slippage_pts: float = 0.05,
    allow_oos_2026: bool = False,
    write_outputs: bool = True,
) -> dict[str, Any]:
    """Run Kage Bunshin AMD v3.2 on IS-Train (2020-2024) & IS-Val (2025), keeping 2026+ sealed unless unlocked."""
    for y in years:
        if y >= 2026 and not allow_oos_2026:
            raise ValueError(f"OOS_SEAL_VIOLATION: year={y} >= 2026 is strictly sealed")

    tasks = [(str(parquet_path), y, slippage_pts) for y in years]
    year_rows: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=min(6, len(tasks))) as pool:
        for out in pool.map(_eval_v32_year_worker, tasks):
            year_rows.append(out)

    train_rows = [r for r in year_rows if r["year"] <= 2024]
    val_rows = [r for r in year_rows if r["year"] == 2025]
    oos_rows = [r for r in year_rows if r["year"] >= 2026]
    strat_keys = ("TREND_S3_H4_TR3_G", "JUDAS_S3_H4_TR3_G")

    def _agg_v(rows: list[dict[str, Any]], vname: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for sk in strat_keys:
            r_all, r_buy, r_sell = [], [], []
            for r in rows:
                sec = r["res"][vname]
                r_all.extend(sec["raw_trades"][sk])
                r_buy.extend(sec["raw_buy"][sk])
                r_sell.extend(sec["raw_sell"][sk])
            m = _summarize_r_list(r_all)
            m["buy"] = _summarize_r_list(r_buy)
            m["sell"] = _summarize_r_list(r_sell)
            out[sk] = m
        return out

    variants_summary = {}
    for vname in V32_VARIANTS:
        v_entry: dict[str, Any] = {
            "is_train_2020_2024": _agg_v(train_rows, vname),
            "is_val_2025": _agg_v(val_rows, vname),
            "by_year": {
                str(r["year"]): r["res"][vname]["strategies"]
                for r in sorted(year_rows, key=lambda x: x["year"])
            },
        }
        if oos_rows:
            v_entry["oos_2026"] = _agg_v(oos_rows, vname)
        variants_summary[vname] = v_entry

    report = {
        "study": "Engine 2 AMD v3.2 (Extended Sweep Window 60-90m & Manip-Before-Dist Gate)",
        "years": list(years),
        "slippage_pts": slippage_pts,
        "variants": variants_summary,
    }
    if write_outputs:
        AMD_V32_RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        AMD_V32_RESULTS_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def run_amd_v32_oos_check(
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    slippages: Sequence[float] = (0.05, 0.15, 0.30),
    allow_oos_2026: bool = True,
    write_outputs: bool = True,
) -> dict[str, Any]:
    """Check V7_W6_DIRECT vs V7_W12_DIRECT on frozen OOS 2026 across 0.05/0.15/0.30 slippage."""
    if not allow_oos_2026:
        raise ValueError("OOS_SEAL_VIOLATION: allow_oos_2026=True required to open sealed 2026 OOS")

    tasks = [(str(parquet_path), 2026, sp) for sp in slippages]
    by_slip: dict[str, Any] = {}
    with ProcessPoolExecutor(max_workers=min(3, len(tasks))) as pool:
        for sp, out in zip(slippages, pool.map(_eval_v32_year_worker, tasks)):
            res = out["res"]
            by_slip[f"{sp:.2f}"] = {
                vname: {
                    sk: {
                        **res[vname]["strategies"][sk],
                        "buy": _summarize_r_list(res[vname]["raw_buy"][sk]),
                        "sell": _summarize_r_list(res[vname]["raw_sell"][sk]),
                    }
                    for sk in ("TREND_S3_H4_TR3_G", "JUDAS_S3_H4_TR3_G")
                }
                for vname in V32_VARIANTS
            }

    report = {
        "study": "Engine 2 AMD v3.2 Frozen OOS 2026 Check (Post-M5-Boundary-Fix, 0.05/0.15/0.30)",
        "year": 2026,
        "by_slippage": by_slip,
    }
    if write_outputs:
        AMD_V32_OOS_RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        AMD_V32_OOS_RESULTS_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    import sys

    if "--oos" in sys.argv:
        rep = run_amd_v32_oos_check()
        print(json.dumps({sp: {"W6": d["V7_W6_DIRECT"]["TREND_S3_H4_TR3_G"], "W12": d["V7_W12_DIRECT"]["TREND_S3_H4_TR3_G"]} for sp, d in rep["by_slippage"].items()}, indent=2))
    else:
        rep = run_amd_v32_kage_bunshin()
        print(json.dumps({k: {"train": v["is_train_2020_2024"], "val25": v["is_val_2025"]} for k, v in rep["variants"].items()}, indent=2))
