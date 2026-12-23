"""Kage Bunshin CallistoFX Ablation Backtest Runner (C0..C5, M5/M1 Trigger).

RETROSPEKTIF.md Protocol Declaration:
- Hypothesis: Adding CallistoFX HTF 2/3 structure, Discount/Premium OB/FVG/IFVG zones,
  CiSD confirmation, and Fadli MTF RBR/DBD confluence incrementally improves expectancy
  and lowers drawdown vs raw Asian Sweep & Reclaim.
- 1 Primary Objective: Total Net Expectancy (mean_r) / Profit Factor on Fixed-Risk 1R
  non-compounding net of realistic spread + slippage.
- Hard Guardrails: zero inverted SL/TP (`validate_broker_order_invariant`), no same-bar TP,
  OOS 2026+ strictly sealed by default (`allow_oos_2026=False`).
- Stability & Simplicity Rule: compare C0..C5 across sub-periods; prefer simpler clone
  if edge difference is negligible.
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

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
from src.engine2.indicators import ALL_MTF_M1_TO_M15, build_candles_from_polars
from src.engine2.kage_bunshin_amd import DEFAULT_PARQUET_PATH
from src.engine2.kage_bunshin_amd_v2 import _ClosedBucketTracker
from src.engine2.models import (
    Candle,
    ControlType,
    Direction,
    Engine2Config,
    MathAnomalyError,
    compute_r_multiple,
    validate_broker_order_invariant,
)
from src.engine2.mtf_confluence import MTFConfluenceEngine, merge_mtf_zones_intersection

CALLISTO_RESULTS_PATH = Path("reports/engine2/kage_bunshin_callistofx_results.json")


@dataclass
class _PendingRetestOrder:
    signal: CallistoSignal
    created_bar: int
    expires_bar: int


@dataclass
class _OpenCallistoTrade:
    direction: Direction
    entry_bar: int
    entry_price: float
    init_sl: float
    active_sl: float
    tp1_price: float
    tp2_price: float
    remaining: float
    realized_r: float
    partial_done: bool
    grade: str
    score: int
    trigger_minute: int


def summarize_r_metrics(r_values: Sequence[float]) -> dict[str, Any]:
    """Summarize Fixed-Risk 1R trade results deterministically."""
    n = len(r_values)
    if n == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": 0.0,
            "total_r": 0.0,
            "mean_r": 0.0,
            "profit_factor": 0.0,
            "max_dd_r": 0.0,
        }
    wins = sum(1 for r in r_values if r > 0.0)
    losses = sum(1 for r in r_values if r < 0.0)
    gross_win = sum(r for r in r_values if r > 0.0)
    gross_loss = abs(sum(r for r in r_values if r < 0.0))
    total_r = sum(r_values)
    pf = (gross_win / gross_loss) if gross_loss > 1e-12 else (99.0 if gross_win > 0.0 else 0.0)

    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in r_values:
        equity += r
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd

    return {
        "trades": n,
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / float(n), 4),
        "total_r": round(total_r, 4),
        "mean_r": round(total_r / float(n), 4),
        "profit_factor": round(pf, 4),
        "max_dd_r": round(max_dd, 4),
    }


def _try_fill_retest(
    pending: _PendingRetestOrder,
    m1: Candle,
    bar_idx: int,
    slippage_pts: float,
    cfg: CallistoConfig,
) -> Optional[_OpenCallistoTrade]:
    """Check if M1 bar fills a pending retest limit order with Bid/Ask realism."""
    sig = pending.signal
    sp = max(0.01, m1.spread)

    if sig.direction == Direction.BUY:
        # Ask touches or trades below retest limit
        ask_low = m1.low + sp
        if ask_low > sig.retest_entry:
            return None
        fill_px = min(sig.retest_entry, m1.open + sp) + slippage_pts
        try:
            validate_broker_order_invariant(
                Direction.BUY, fill_px, sig.hard_sl, sig.tp1_price, min_buffer=cfg.min_sl_buffer_pts
            )
        except MathAnomalyError:
            return None
    else:
        # Bid touches or trades above retest limit
        if m1.high < sig.retest_entry:
            return None
        fill_px = max(sig.retest_entry, m1.open) - slippage_pts
        try:
            validate_broker_order_invariant(
                Direction.SELL, fill_px, sig.hard_sl, sig.tp1_price, min_buffer=cfg.min_sl_buffer_pts
            )
        except MathAnomalyError:
            return None

    return _OpenCallistoTrade(
        direction=sig.direction,
        entry_bar=bar_idx,
        entry_price=fill_px,
        init_sl=sig.hard_sl,
        active_sl=sig.hard_sl,
        tp1_price=sig.tp1_price,
        tp2_price=sig.tp2_price,
        remaining=1.0,
        realized_r=0.0,
        partial_done=False,
        grade=sig.grade,
        score=sig.score,
        trigger_minute=sig.trigger_minute,
    )


def _step_open_trade(
    tr: _OpenCallistoTrade,
    m1: Candle,
    bar_idx: int,
    slippage_pts: float,
    partial_ratio: float,
) -> Optional[float]:
    """Advance open trade conservatively (SL checked before TP; no same-bar TP)."""
    if bar_idx <= tr.entry_bar:
        return None
    sp = max(0.01, m1.spread)

    if tr.direction == Direction.BUY:
        # Exit checks strictly on Bid
        if m1.low <= tr.active_sl:
            exit_px = min(tr.active_sl, m1.open) - slippage_pts
            tr.realized_r += compute_r_multiple(
                Direction.BUY, tr.entry_price, tr.init_sl, exit_px, risk_slice=tr.remaining
            )
            tr.remaining = 0.0
            return tr.realized_r

        if not tr.partial_done and m1.high >= tr.tp1_price:
            close_slice = min(tr.remaining, max(0.0, min(1.0, partial_ratio)))
            if close_slice > 0.0:
                tr.realized_r += compute_r_multiple(
                    Direction.BUY, tr.entry_price, tr.init_sl, tr.tp1_price, risk_slice=close_slice
                )
                tr.remaining -= close_slice
            tr.partial_done = True
            # Move SL to breakeven (protected above entry or entry itself)
            tr.active_sl = max(tr.active_sl, tr.entry_price)
            if tr.remaining <= 1e-9:
                return tr.realized_r

        if tr.partial_done and m1.high >= tr.tp2_price:
            tr.realized_r += compute_r_multiple(
                Direction.BUY, tr.entry_price, tr.init_sl, tr.tp2_price, risk_slice=tr.remaining
            )
            tr.remaining = 0.0
            return tr.realized_r
    else:
        # Exit checks strictly on Ask (= Bid + spread)
        ask_high = m1.high + sp
        ask_low = m1.low + sp
        ask_open = m1.open + sp

        if ask_high >= tr.active_sl:
            exit_px = max(tr.active_sl, ask_open) + slippage_pts
            tr.realized_r += compute_r_multiple(
                Direction.SELL, tr.entry_price, tr.init_sl, exit_px, risk_slice=tr.remaining
            )
            tr.remaining = 0.0
            return tr.realized_r

        if not tr.partial_done and ask_low <= tr.tp1_price:
            close_slice = min(tr.remaining, max(0.0, min(1.0, partial_ratio)))
            if close_slice > 0.0:
                tr.realized_r += compute_r_multiple(
                    Direction.SELL, tr.entry_price, tr.init_sl, tr.tp1_price, risk_slice=close_slice
                )
                tr.remaining -= close_slice
            tr.partial_done = True
            tr.active_sl = min(tr.active_sl, tr.entry_price)
            if tr.remaining <= 1e-9:
                return tr.realized_r

        if tr.partial_done and ask_low <= tr.tp2_price:
            tr.realized_r += compute_r_multiple(
                Direction.SELL, tr.entry_price, tr.init_sl, tr.tp2_price, risk_slice=tr.remaining
            )
            tr.remaining = 0.0
            return tr.realized_r

    return None


def evaluate_callistofx_ablation(
    m1_candles: Sequence[Candle],
    *,
    modes: Sequence[AblationMode] = tuple(AblationMode),
    trigger_tf: str = "M5",
    cfg: CallistoConfig = CallistoConfig(),
    eval_start_bar: int = 0,
    slippage_pts: float = 0.05,
    include_fadli_mtf: bool = True,
    cooldown_bars: int = 30,
    return_raw_r: bool = False,
) -> dict[str, Any]:
    """Single-pass strictly causal ablation evaluation across CallistoFX modes (C0..C5)."""
    tf_trig = trigger_tf.upper().strip()
    if tf_trig not in ("M1", "M5"):
        raise ValueError(f"trigger_tf must be 'M1' or 'M5', got {trigger_tf!r}")

    htf_struct = CausalHTFStructureTracker(left=cfg.swing_left, right=cfg.swing_right)
    ltf_struct_m5 = CausalTFStructureState(left=cfg.swing_left, right=cfg.swing_right)
    ltf_struct_m1 = CausalTFStructureState(left=cfg.swing_left, right=cfg.swing_right)

    asia_tracker = CausalAsianSweepTracker(cfg=cfg)
    fvg_m15 = CausalFVGAndOBTracker("M15", cfg=cfg)
    fvg_m5 = CausalFVGAndOBTracker("M5", cfg=cfg)
    fvg_m1 = CausalFVGAndOBTracker("M1", cfg=cfg)

    cisd_m5 = CausalCiSDDetector(max_lookback=cfg.max_cisd_lookback_bars)
    cisd_m1 = CausalCiSDDetector(max_lookback=cfg.max_cisd_lookback_bars)

    zone_eval_engine = CallistoZoneEvaluator(cfg=cfg)
    setup_eval_engine = CallistoAPlusSetupEvaluator(cfg=cfg)

    # Higher timeframe causal aggregators
    tr_m5 = _ClosedBucketTracker(5)
    tr_m15 = _ClosedBucketTracker(15)
    tr_h1 = _ClosedBucketTracker(60)
    tr_h4 = _ClosedBucketTracker(240)

    mtf_fadli: Optional[MTFConfluenceEngine] = None
    if include_fadli_mtf and AblationMode.C5_APLUS_PLUS_RBR_DBD in modes:
        mtf_fadli = MTFConfluenceEngine(
            timeframes=ALL_MTF_M1_TO_M15,
            cfg=Engine2Config.mtf_calibrated(timeframe="M1"),
        )

    states: dict[str, dict[str, Any]] = {
        m.value: {
            "mode": m,
            "pending": None,
            "open": None,
            "r_list": [],
            "signals": 0,
            "last_signal_bar": -10**9,
        }
        for m in modes
    }

    last_m1_struct = ltf_struct_m1.current_snapshot()
    last_m5_struct = ltf_struct_m5.current_snapshot()

    for idx, m1 in enumerate(m1_candles):
        # 1. Step open / pending orders FIRST against current M1 bar
        for st in states.values():
            op: Optional[_OpenCallistoTrade] = st["open"]
            if op is not None:
                res_r = _step_open_trade(op, m1, idx, slippage_pts, cfg.partial_ratio)
                if res_r is not None:
                    if op.entry_bar >= eval_start_bar:
                        st["r_list"].append(res_r)
                    st["open"] = None
            else:
                pend: Optional[_PendingRetestOrder] = st["pending"]
                if pend is not None:
                    sig_p = pend.signal
                    sp = max(0.01, m1.spread)
                    if idx > pend.expires_bar:
                        st["pending"] = None
                    elif idx > pend.created_bar:
                        # Realistic limit lifecycle: try fill first (conservative if same bar hits SL),
                        # otherwise cancel if price already ran to TP1 without filling.
                        filled = _try_fill_retest(pend, m1, idx, slippage_pts, cfg)
                        if filled is not None:
                            if filled.direction == Direction.BUY and m1.low <= filled.active_sl:
                                exit_px = min(filled.active_sl, m1.open) - slippage_pts
                                r_sl = compute_r_multiple(
                                    Direction.BUY, filled.entry_price, filled.init_sl, exit_px, risk_slice=1.0
                                )
                                if filled.entry_bar >= eval_start_bar:
                                    st["r_list"].append(r_sl)
                            elif filled.direction == Direction.SELL and m1.high + sp >= filled.active_sl:
                                exit_px = max(filled.active_sl, m1.open + sp) + slippage_pts
                                r_sl = compute_r_multiple(
                                    Direction.SELL, filled.entry_price, filled.init_sl, exit_px, risk_slice=1.0
                                )
                                if filled.entry_bar >= eval_start_bar:
                                    st["r_list"].append(r_sl)
                            else:
                                st["open"] = filled
                            st["pending"] = None
                        elif sig_p.direction == Direction.BUY and m1.high >= sig_p.tp1_price:
                            st["pending"] = None
                        elif sig_p.direction == Direction.SELL and m1.low + sp <= sig_p.tp1_price:
                            st["pending"] = None

        # 2. Update strictly causal TF streams & SMC/structure trackers
        closed_m5 = tr_m5.push_m1(m1)
        closed_m15 = tr_m15.push_m1(m1)
        closed_h1 = tr_h1.push_m1(m1)
        closed_h4 = tr_h4.push_m1(m1)

        if closed_h4 is not None:
            htf_struct.push_closed("H4", closed_h4)
        if closed_h1 is not None:
            htf_struct.push_closed("H1", closed_h1)
        if closed_m15 is not None:
            htf_struct.push_closed("M15", closed_m15)
            fvg_m15.push_closed(closed_m15)

        if closed_m5 is not None:
            last_m5_struct = ltf_struct_m5.push_closed(closed_m5)
            fvg_m5.push_closed(closed_m5)
            cisd_m5.push_closed(closed_m5)

        last_m1_struct = ltf_struct_m1.push_closed(m1)
        fvg_m1.push_closed(m1)
        cisd_m1.push_closed(m1)

        asia_snap = asia_tracker.push_m1(m1)
        if mtf_fadli is not None:
            mtf_fadli.push_m1(m1)

        if idx < eval_start_bar or not asia_snap.asia_locked:
            continue

        # Only evaluate new setups on trigger TF close bar
        trig_bar: Optional[Candle] = m1 if tf_trig == "M1" else closed_m5
        if trig_bar is None:
            continue

        # Evaluate candidate directions FIRST before expensive MTF zone merge
        cand_dirs: list[tuple[Direction, float, float]] = []
        if asia_snap.reclaimed_low and asia_snap.sweep_low_age <= cfg.max_sweep_bars:
            cand_dirs.append((Direction.BUY, asia_snap.sweep_low_extreme, max(trig_bar.high, asia_snap.asia_low)))
        if asia_snap.reclaimed_high and asia_snap.sweep_high_age <= cfg.max_sweep_bars:
            cand_dirs.append((Direction.SELL, min(trig_bar.low, asia_snap.asia_high), asia_snap.sweep_high_extreme))

        if not cand_dirs:
            continue

        htf_snap = htf_struct.snapshot()
        ltf_struct = last_m1_struct if tf_trig == "M1" else last_m5_struct
        ltf_atr = tr_m5.atr14 if tf_trig == "M5" else max(0.20, m1.high - m1.low)
        cisd_det = cisd_m1 if tf_trig == "M1" else cisd_m5

        smc_zones = list(fvg_m15.active_zones) + list(fvg_m5.active_zones)
        if tf_trig == "M1":
            smc_zones.extend(fvg_m1.active_zones)

        raw_fadli_items = mtf_fadli.active_zones(include_candidates=True) if mtf_fadli is not None else ()

        for direction, probe_lo, probe_hi in cand_dirs:
            cisd_trig = cisd_det.check_trigger(direction, sweep_context_valid=True)
            if raw_fadli_items:
                tol = cfg.zone_overlap_tol_pts
                lo_b = min(probe_lo, probe_hi) - tol
                hi_b = max(probe_lo, probe_hi) + tol
                target_ctype = ControlType.RBR if direction == Direction.BUY else ControlType.DBD
                near_items = [
                    it
                    for it in raw_fadli_items
                    if it.zone.control_type == target_ctype and max(it.low, lo_b) <= min(it.high, hi_b)
                ]
                fadli_zones = (
                    merge_mtf_zones_intersection(near_items, min_tf_count=1, include_candidates=True)
                    if near_items
                    else ()
                )
            else:
                fadli_zones = ()
            zeval = zone_eval_engine.evaluate(
                direction,
                probe_lo,
                probe_hi,
                htf_eq=htf_snap.equilibrium,
                asia_eq=asia_snap.asia_eq,
                smc_zones=smc_zones,
                fadli_zones=fadli_zones,
            )
            retest_anchor = (
                0.5 * (zeval.matched_zone_low + zeval.matched_zone_high)
                if zeval.has_smc_poi or zeval.has_rbr_dbd_fadli
                else None
            )

            for st in states.values():
                if st["open"] is not None or st["pending"] is not None:
                    continue
                if idx - st["last_signal_bar"] < cooldown_bars:
                    continue
                sig = setup_eval_engine.evaluate(
                    mode=st["mode"],
                    direction=direction,
                    trigger_bar=trig_bar,
                    htf=htf_snap,
                    asia=asia_snap,
                    zone_eval=zeval,
                    cisd=cisd_trig,
                    ltf_structure=ltf_struct,
                    ltf_atr=ltf_atr,
                    retest_anchor=retest_anchor,
                )
                if sig is not None:
                    st["signals"] += 1
                    st["last_signal_bar"] = idx
                    st["pending"] = _PendingRetestOrder(
                        signal=sig,
                        created_bar=idx,
                        expires_bar=idx + cfg.retest_validity_bars * (5 if tf_trig == "M5" else 1),
                    )

    summary: dict[str, Any] = {
        "trigger_tf": tf_trig,
        "slippage_pts": slippage_pts,
        "modes": {},
    }
    for key, st in states.items():
        m = summarize_r_metrics(st["r_list"])
        m["signals"] = st["signals"]
        if return_raw_r:
            m["raw_r"] = list(st["r_list"])
        summary["modes"][key] = m
    return summary


def _run_quarter_worker(args: tuple[str, str, str, str, str, int, float, bool]) -> dict[str, Any]:
    parquet_s, warm_s, eval_s, end_s, trigger_tf, _unused, slippage_pts, include_fadli_mtf = args
    df = pl.read_parquet(parquet_s)
    ts_col = "timestamp" if "timestamp" in df.columns else "time"
    ts_dtype = df.schema[ts_col]
    warm_dt = datetime.fromisoformat(warm_s)
    eval_dt = datetime.fromisoformat(eval_s)
    end_dt = datetime.fromisoformat(end_s)
    if getattr(ts_dtype, "time_zone", None) is not None:
        warm_dt = warm_dt.replace(tzinfo=timezone.utc)
        eval_dt = eval_dt.replace(tzinfo=timezone.utc)
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    sub = df.filter((pl.col(ts_col) >= warm_dt) & (pl.col(ts_col) < end_dt))
    if sub.is_empty():
        return {"bars": 0, "eval_bars": 0, "modes": {}}
    if ts_col != "timestamp":
        sub = sub.rename({ts_col: "timestamp"})
    sub = sub.sort("timestamp")
    eval_mask = sub.filter(pl.col("timestamp") < eval_dt)
    eval_start_bar = len(eval_mask)
    candles = build_candles_from_polars(sub)
    res = evaluate_callistofx_ablation(
        candles,
        trigger_tf=trigger_tf,
        eval_start_bar=eval_start_bar,
        slippage_pts=slippage_pts,
        include_fadli_mtf=include_fadli_mtf,
        return_raw_r=True,
    )
    res["bars"] = len(candles)
    res["eval_bars"] = max(0, len(candles) - eval_start_bar)
    return res


def run_ablation_from_parquet(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    *,
    start_year: int = 2024,
    end_year: int = 2025,
    trigger_tf: str = "M5",
    slippage_pts: float = 0.05,
    include_fadli_mtf: bool = True,
    warmup_days: int = 10,
    max_workers: Optional[int] = None,
    allow_oos_2026: bool = False,
    output_path: Optional[Path] = CALLISTO_RESULTS_PATH,
) -> dict[str, Any]:
    """Run CallistoFX ablation study across quarterly chunks in parallel (OOS 2026+ strictly sealed)."""
    if end_year >= 2026 and not allow_oos_2026:
        raise ValueError("RETROSPEKTIF OOS SEAL: years >= 2026 are sealed unless allow_oos_2026=True")

    tasks: list[tuple[str, str, str, str, str, int, float, bool]] = []
    for y in range(start_year, end_year + 1):
        for q_start_m in (1, 4, 7, 10):
            eval_dt = datetime(y, q_start_m, 1)
            end_y = y + 1 if q_start_m == 10 else y
            end_m = 1 if q_start_m == 10 else q_start_m + 3
            end_dt = datetime(end_y, end_m, 1)
            warm_dt = eval_dt - timedelta(days=warmup_days)
            tasks.append(
                (
                    str(parquet_path),
                    warm_dt.isoformat(),
                    eval_dt.isoformat(),
                    end_dt.isoformat(),
                    trigger_tf,
                    0,
                    slippage_pts,
                    include_fadli_mtf,
                )
            )

    workers = max_workers or min(4, max(1, (os.cpu_count() or 2)))
    if len(tasks) == 1 or workers == 1:
        chunk_results = [_run_quarter_worker(t) for t in tasks]
    else:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            chunk_results = list(ex.map(_run_quarter_worker, tasks))

    combined_r: dict[str, list[float]] = {m.value: [] for m in AblationMode}
    combined_sig: dict[str, int] = {m.value: 0 for m in AblationMode}
    total_eval_bars = 0
    for ch in chunk_results:
        total_eval_bars += int(ch.get("eval_bars", 0))
        for k, v in ch.get("modes", {}).items():
            combined_sig[k] = combined_sig.get(k, 0) + int(v.get("signals", 0))
            combined_r.setdefault(k, []).extend(v.get("raw_r", []))

    result: dict[str, Any] = {
        "trigger_tf": trigger_tf.upper().strip(),
        "slippage_pts": slippage_pts,
        "period": f"{start_year}-{end_year}",
        "m1_bars": total_eval_bars,
        "chunking": f"quarterly_{warmup_days}d_warmup",
        "modes": {},
    }
    for m in AblationMode:
        k = m.value
        metrics = summarize_r_metrics(combined_r[k])
        metrics["signals"] = combined_sig[k]
        result["modes"][k] = metrics

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run CallistoFX Kage Bunshin ablation backtest")
    parser.add_argument("--start-year", type=int, default=2024)
    parser.add_argument("--end-year", type=int, default=2025)
    parser.add_argument("--trigger-tf", type=str, default="M5", choices=("M1", "M5"))
    parser.add_argument("--parquet", type=Path, default=DEFAULT_PARQUET_PATH)
    parser.add_argument("--allow-oos-2026", action="store_true")
    args = parser.parse_args()

    out = run_ablation_from_parquet(
        parquet_path=args.parquet,
        start_year=args.start_year,
        end_year=args.end_year,
        trigger_tf=args.trigger_tf,
        allow_oos_2026=args.allow_oos_2026,
    )
    print(json.dumps(out, indent=2))
