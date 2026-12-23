"""Kage Bunshin CallistoFX v3: 6-Year Multi-Regime Validation (2020-2025, OOS 2026+ Sealed).

Tests structural improvements derived from v2's trade dissection WITHOUT cherry-picking
hours or directions from 2024-2025 alone:
  - Session Gate: 08:00-16:59 UTC (real London Open + NY Overlap) vs 07:00-19:59 UTC (v2)
  - Fadli MTF Tier: S1+ (v2) vs S2+ vs S3+
  - Trigger Strictness: CISD_OR_CHOCH (v2) vs CHOCH_ONLY vs CHOCH_AND_CISD
  - Fresh FVG/IFVG: ignore stale IFVGs older than 24 M5 bars (2h)
  - Sweep Maturity: require sweep_age >= 30m (avoid instant fake reclaim)
  - Exit: FIXED_3R (primary) + FIXED_2R check + Placebo Coin-Flip control

Reports explicitly:
  - IS-Early (2020-2023: mixed/rates/sideways) vs IS-Late (2024-2025: bull)
  - Per-year Total R and Profit Factor (2020..2025)
  - BUY vs SELL breakdown (checks regime direction bias)
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
import os
from pathlib import Path
from typing import Any, Optional

import polars as pl

from src.engine2.callistofx import (
    AblationMode,
    CallistoAPlusSetupEvaluator,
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
    RiskProfile,
    _OpenV2,
    _PendingV2,
    _fill_v2,
    _make_plan,
    _placebo_flip,
    _step_open_v2,
)
from src.engine2.models import (
    ControlType,
    Direction,
    Engine2Config,
    compute_r_multiple,
)
from src.engine2.mtf_confluence import MTFConfluenceEngine, merge_mtf_zones_intersection

V3_RESULTS_PATH = Path("reports/engine2/kage_bunshin_callistofx_v3_2020_2025.json")


class TrigRule(str, Enum):
    CISD_OR_CHOCH = "ANY"
    CHOCH_ONLY = "CHOCH"
    CHOCH_AND_CISD = "BOTH"


@dataclass(frozen=True)
class V3Clone:
    name: str
    hr_start: int = 7
    hr_end: int = 19  # inclusive
    min_fadli_s: int = 1
    trig_rule: TrigRule = TrigRule.CISD_OR_CHOCH
    require_fresh_poi: bool = False
    min_sweep_age: int = 0
    exit_style: ExitStyle = ExitStyle.FIXED_3R
    is_placebo: bool = False
    use_c0_raw: bool = False


def _build_v3_clones() -> list[V3Clone]:
    return [
        # Controls
        V3Clone("V2_BASELINE_C5", hr_start=7, hr_end=19, min_fadli_s=1),
        V3Clone("PLACEBO_07_19_3R", hr_start=7, hr_end=19, is_placebo=True, use_c0_raw=True),
        V3Clone("PLACEBO_08_16_3R", hr_start=8, hr_end=16, is_placebo=True, use_c0_raw=True),
        V3Clone("C0_RAW_08_16_3R", hr_start=8, hr_end=16, use_c0_raw=True),
        # Single-factor ablations vs V2_BASELINE_C5
        V3Clone("F1_SESS_08_16", hr_start=8, hr_end=16),
        V3Clone("F2_FADLI_S2", min_fadli_s=2),
        V3Clone("F2_FADLI_S3", min_fadli_s=3),
        V3Clone("F3_TRIG_CHOCH", trig_rule=TrigRule.CHOCH_ONLY),
        V3Clone("F3_TRIG_BOTH", trig_rule=TrigRule.CHOCH_AND_CISD),
        V3Clone("F4_FRESH_POI_24", require_fresh_poi=True),
        V3Clone("F5_MATURE_30M", min_sweep_age=30),
        # Structured combinations
        V3Clone("COMBO_SESS_S2", hr_start=8, hr_end=16, min_fadli_s=2),
        V3Clone("COMBO_SESS_S3", hr_start=8, hr_end=16, min_fadli_s=3),
        V3Clone("COMBO_SESS_S2_CHOCH", hr_start=8, hr_end=16, min_fadli_s=2, trig_rule=TrigRule.CHOCH_ONLY),
        V3Clone("COMBO_SESS_S2_BOTH", hr_start=8, hr_end=16, min_fadli_s=2, trig_rule=TrigRule.CHOCH_AND_CISD),
        V3Clone("COMBO_SESS_S3_CHOCH", hr_start=8, hr_end=16, min_fadli_s=3, trig_rule=TrigRule.CHOCH_ONLY),
        V3Clone("COMBO_SESS_S2_FRESH", hr_start=8, hr_end=16, min_fadli_s=2, require_fresh_poi=True),
        V3Clone("COMBO_FULL_S2", hr_start=8, hr_end=16, min_fadli_s=2, trig_rule=TrigRule.CHOCH_ONLY, require_fresh_poi=True),
        V3Clone("COMBO_FULL_S2_MAT30", hr_start=8, hr_end=16, min_fadli_s=2, trig_rule=TrigRule.CHOCH_ONLY, require_fresh_poi=True, min_sweep_age=30),
        V3Clone("COMBO_FULL_S3", hr_start=8, hr_end=16, min_fadli_s=3, trig_rule=TrigRule.CHOCH_ONLY, require_fresh_poi=True),
        # Exit sanity check on top structural combos (2R vs 3R)
        V3Clone("COMBO_SESS_S2_2R", hr_start=8, hr_end=16, min_fadli_s=2, exit_style=ExitStyle.FIXED_2R),
        V3Clone("COMBO_SESS_S2_CHOCH_2R", hr_start=8, hr_end=16, min_fadli_s=2, trig_rule=TrigRule.CHOCH_ONLY, exit_style=ExitStyle.FIXED_2R),
    ]


def _run_v3_quarter(args: tuple[str, str, str, str, int, float]) -> dict[str, Any]:
    parquet_s, warm_s, eval_s, end_s, year_tag, slippage_pts = args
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
        return {"year": year_tag, "eval_bars": 0, "clones": {}}
    if ts_col != "timestamp":
        sub = sub.rename({ts_col: "timestamp"})
    sub = sub.sort("timestamp")
    eval_start_bar = len(sub.filter(pl.col("timestamp") < eval_dt))
    candles = build_candles_from_polars(sub)

    cfg = CallistoConfig()
    clones = _build_v3_clones()

    htf_struct = CausalHTFStructureTracker(left=cfg.swing_left, right=cfg.swing_right)
    m5_struct = CausalTFStructureState(left=cfg.swing_left, right=cfg.swing_right)
    asia_tracker = CausalAsianSweepTracker(cfg=cfg)
    fvg_m15 = CausalFVGAndOBTracker("M15", cfg=cfg)
    fvg_m5 = CausalFVGAndOBTracker("M5", cfg=cfg)
    cisd_m5 = CausalCiSDDetector(max_lookback=cfg.max_cisd_lookback_bars)
    zone_eval = CallistoZoneEvaluator(cfg=cfg)
    setup_eval = CallistoAPlusSetupEvaluator(cfg=cfg)

    t5 = _ClosedBucketTracker(5)
    t15 = _ClosedBucketTracker(15)
    t60 = _ClosedBucketTracker(60)
    t240 = _ClosedBucketTracker(240)
    mtf = MTFConfluenceEngine(timeframes=ALL_MTF_M1_TO_M15, cfg=Engine2Config.mtf_calibrated(timeframe="M1"))

    states: dict[str, dict[str, Any]] = {
        c.name: {
            "spec": c,
            "pending": None,
            "open": None,
            "records": [],  # list of (r_val, dir_str)
            "signals": 0,
            "last_sig_bar": -10**9,
        }
        for c in clones
    }
    last_s5 = m5_struct.current_snapshot()

    for idx, m1 in enumerate(candles):
        sp = max(0.01, m1.spread)
        cur_a15 = t15.atr14

        for st in states.values():
            op: Optional[_OpenV2] = st["open"]
            if op is not None:
                res_r = _step_open_v2(op, m1, idx, slippage_pts, cur_a15)
                if res_r is not None:
                    if op.entry_bar >= eval_start_bar:
                        st["records"].append((res_r, op.direction.value))
                    st["open"] = None
            else:
                pend: Optional[_PendingV2] = st["pending"]
                if pend is not None:
                    if idx > pend.expires_bar:
                        st["pending"] = None
                    elif idx > pend.created_bar:
                        filled = _fill_v2(pend, m1, idx, slippage_pts, cfg)
                        if filled is not None:
                            if filled.direction == Direction.BUY and m1.low <= filled.active_sl:
                                exit_px = min(filled.active_sl, m1.open) - slippage_pts
                                r_sl = compute_r_multiple(Direction.BUY, filled.entry_price, filled.init_sl, exit_px, 1.0)
                                if filled.entry_bar >= eval_start_bar:
                                    st["records"].append((r_sl, filled.direction.value))
                            elif filled.direction == Direction.SELL and m1.high + sp >= filled.active_sl:
                                exit_px = max(filled.active_sl, m1.open + sp) + slippage_pts
                                r_sl = compute_r_multiple(Direction.SELL, filled.entry_price, filled.init_sl, exit_px, 1.0)
                                if filled.entry_bar >= eval_start_bar:
                                    st["records"].append((r_sl, filled.direction.value))
                            else:
                                st["open"] = filled
                            st["pending"] = None

        c5 = t5.push_m1(m1)
        c15 = t15.push_m1(m1)
        c60 = t60.push_m1(m1)
        c240 = t240.push_m1(m1)
        if c240 is not None:
            htf_struct.push_closed("H4", c240)
        if c60 is not None:
            htf_struct.push_closed("H1", c60)
        if c15 is not None:
            htf_struct.push_closed("M15", c15)
            fvg_m15.push_closed(c15)
        if c5 is not None:
            last_s5 = m5_struct.push_closed(c5)
            fvg_m5.push_closed(c5)
            cisd_m5.push_closed(c5)
        asia_snap = asia_tracker.push_m1(m1)
        mtf.push_m1(m1)

        if idx < eval_start_bar or not asia_snap.asia_locked or c5 is None:
            continue

        cand_dirs: list[tuple[Direction, float, float, int]] = []
        if asia_snap.reclaimed_low and asia_snap.sweep_low_age <= cfg.max_sweep_bars:
            cand_dirs.append((Direction.BUY, asia_snap.sweep_low_extreme, max(c5.high, asia_snap.asia_low), asia_snap.sweep_low_age))
        if asia_snap.reclaimed_high and asia_snap.sweep_high_age <= cfg.max_sweep_bars:
            cand_dirs.append((Direction.SELL, min(c5.low, asia_snap.asia_high), asia_snap.sweep_high_extreme, asia_snap.sweep_high_age))
        if not cand_dirs:
            continue

        utc_hr = (m1.minute_epoch % 1440) // 60
        hs = htf_struct.snapshot()
        m5_atr = t5.atr14 if t5.atr14 > 0.0 else max(0.5, m1.high - m1.low)
        m15_atr = t15.atr14 if t15.atr14 > 0.0 else 1.5 * m5_atr
        smc_m15 = list(fvg_m15.active_zones)
        smc_m5 = list(fvg_m5.active_zones)
        smc_all = smc_m15 + smc_m5
        raw_f = mtf.active_zones(True)

        # Fresh M5 POI check (FVG always allowed if unmitigated; IFVG must be created within 24 M5 bars)
        for direction, probe_lo, probe_hi, sweep_age in cand_dirs:
            cisd_trig = cisd_m5.check_trigger(direction, sweep_context_valid=True)
            tol = cfg.zone_overlap_tol_pts
            lo_b = min(probe_lo, probe_hi) - tol
            hi_b = max(probe_lo, probe_hi) + tol
            target_ct = ControlType.RBR if direction == Direction.BUY else ControlType.DBD
            near = [it for it in raw_f if it.zone.control_type == target_ct and max(it.low, lo_b) <= min(it.high, hi_b)]
            fz = merge_mtf_zones_intersection(near, 1, include_candidates=True) if near else ()
            zeval = zone_eval.evaluate(direction, probe_lo, probe_hi, htf_eq=hs.equilibrium, asia_eq=asia_snap.asia_eq, smc_zones=smc_all, fadli_zones=fz)

            has_fresh_poi = False
            for z in smc_m5:
                if z.invalidated or z.direction != direction:
                    continue
                if max(z.low, lo_b) <= min(z.high, hi_b):
                    if z.kind == ZoneKind.FVG and not z.mitigated:
                        has_fresh_poi = True
                        break
                    if z.kind == ZoneKind.IFVG and (c5.bar_index - z.created_bar) <= 24:
                        has_fresh_poi = True
                        break
            if not has_fresh_poi:
                for z in smc_m15:
                    if z.invalidated or z.direction != direction:
                        continue
                    if max(z.low, lo_b) <= min(z.high, hi_b):
                        if z.kind == ZoneKind.FVG and not z.mitigated:
                            has_fresh_poi = True
                            break
                        if z.kind == ZoneKind.IFVG and (c15.bar_index if c15 is not None else t15.closed_count - 1) - z.created_bar <= 8:
                            has_fresh_poi = True
                            break

            sig_c0 = setup_eval.evaluate(
                mode=AblationMode.C0_RAW_SWEEP,
                direction=direction,
                trigger_bar=c5,
                htf=hs,
                asia=asia_snap,
                zone_eval=zeval,
                cisd=cisd_trig,
                ltf_structure=last_s5,
                ltf_atr=m5_atr,
            )
            sig_c5 = setup_eval.evaluate(
                mode=AblationMode.C5_APLUS_PLUS_RBR_DBD,
                direction=direction,
                trigger_bar=c5,
                htf=hs,
                asia=asia_snap,
                zone_eval=zeval,
                cisd=cisd_trig,
                ltf_structure=last_s5,
                ltf_atr=m5_atr,
            )

            fadli_score = int(zeval.fadli_strength_score)
            has_cisd = cisd_trig is not None and cisd_trig.direction == direction
            choch_ev = StructureEventType.CHOCH_BULL if direction == Direction.BUY else StructureEventType.CHOCH_BEAR
            bos_ev = StructureEventType.BOS_BULL if direction == Direction.BUY else StructureEventType.BOS_BEAR
            has_choch = last_s5.last_event in (choch_ev, bos_ev) and last_s5.last_event_bar >= c5.bar_index - cfg.max_choch_bars

            for st in states.values():
                if st["open"] is not None or st["pending"] is not None:
                    continue
                if idx - st["last_sig_bar"] < 30:
                    continue
                spec: V3Clone = st["spec"]
                if not (spec.hr_start <= utc_hr <= spec.hr_end):
                    continue
                if sweep_age < spec.min_sweep_age:
                    continue

                if spec.use_c0_raw:
                    sig = sig_c0
                else:
                    sig = sig_c5
                    if sig is None:
                        continue
                    if fadli_score < spec.min_fadli_s:
                        continue
                    if spec.trig_rule == TrigRule.CHOCH_ONLY and not has_choch:
                        continue
                    if spec.trig_rule == TrigRule.CHOCH_AND_CISD and not (has_choch and has_cisd):
                        continue
                    if spec.require_fresh_poi and not has_fresh_poi:
                        continue

                if sig is None:
                    continue
                eff_dir = _placebo_flip(m1.minute_epoch, "callisto_v3") if spec.is_placebo else direction
                from src.engine2.kage_bunshin_callistofx_v2 import CloneSpec as _V2Spec

                v2_spec = _V2Spec(
                    name=spec.name,
                    mode=AblationMode.C0_RAW_SWEEP if spec.use_c0_raw else AblationMode.C5_APLUS_PLUS_RBR_DBD,
                    entry_style=EntryStyle.NEXT_OPEN,
                    exit_style=spec.exit_style,
                    risk_profile=RiskProfile.ATR_GATED,
                    is_placebo=spec.is_placebo,
                )
                plan = _make_plan(
                    spec=v2_spec,
                    sig=sig,
                    direction=eff_dir,
                    trig_close=c5.close,
                    m5_atr=m5_atr,
                    m15_atr=m15_atr,
                    spread=m1.spread,
                    cfg=cfg,
                )
                if plan is not None:
                    plan.created_bar = idx
                    plan.expires_bar = idx + 5
                    st["pending"] = plan
                    st["signals"] += 1
                    st["last_sig_bar"] = idx

    return {
        "year": year_tag,
        "eval_bars": max(0, len(candles) - eval_start_bar),
        "clones": {
            name: {"signals": st["signals"], "records": st["records"]}
            for name, st in states.items()
        },
    }


def run_v3_validation(
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    *,
    start_year: int = 2020,
    end_year: int = 2025,
    slippage_pts: float = 0.05,
    warmup_days: int = 10,
    max_workers: Optional[int] = None,
    allow_oos_2026: bool = False,
    output_path: Optional[Path] = V3_RESULTS_PATH,
) -> dict[str, Any]:
    if end_year >= 2026 and not allow_oos_2026:
        raise ValueError("RETROSPEKTIF OOS SEAL: years >= 2026 are sealed unless allow_oos_2026=True")

    tasks: list[tuple[str, str, str, str, int, float]] = []
    for y in range(start_year, end_year + 1):
        for q_m in (1, 4, 7, 10):
            ev_dt = datetime(y, q_m, 1)
            end_y = y + 1 if q_m == 10 else y
            end_m = 1 if q_m == 10 else q_m + 3
            en_dt = datetime(end_y, end_m, 1)
            wm_dt = ev_dt - timedelta(days=warmup_days)
            tasks.append((str(parquet_path), wm_dt.isoformat(), ev_dt.isoformat(), en_dt.isoformat(), y, slippage_pts))

    workers = max_workers or min(6, max(1, os.cpu_count() or 2))
    with ProcessPoolExecutor(max_workers=workers) as ex:
        chunks = list(ex.map(_run_v3_quarter, tasks))

    recs: dict[str, list[tuple[int, float, str]]] = {}
    sigs: dict[str, int] = {}
    total_bars = 0
    for ch in chunks:
        yr = int(ch["year"])
        total_bars += int(ch["eval_bars"])
        for name, data in ch["clones"].items():
            sigs[name] = sigs.get(name, 0) + int(data["signals"])
            recs.setdefault(name, []).extend((yr, float(r), d) for r, d in data["records"])

    rows: list[dict[str, Any]] = []
    for name, lst in recs.items():
        all_r = [r for _, r, _ in lst]
        early_r = [r for y, r, _ in lst if y <= 2023]
        late_r = [r for y, r, _ in lst if y >= 2024]
        buy_r = [r for _, r, d in lst if d == "BUY"]
        sell_r = [r for _, r, d in lst if d == "SELL"]
        by_yr: dict[str, float] = {}
        for y in range(start_year, end_year + 1):
            by_yr[str(y)] = round(sum(r for yr, r, _ in lst if yr == y), 2)

        m = summarize_r_metrics(all_r)
        m["name"] = name
        m["signals"] = sigs[name]
        m["early_2020_2023"] = summarize_r_metrics(early_r)
        m["late_2024_2025"] = summarize_r_metrics(late_r)
        m["buy_r"] = round(sum(buy_r), 2)
        m["sell_r"] = round(sum(sell_r), 2)
        m["by_year"] = by_yr
        m["pos_years"] = sum(1 for v in by_yr.values() if v > 0.0)
        rows.append(m)

    rows.sort(key=lambda r: (r["trades"] >= 60, r["mean_r"], r["profit_factor"]), reverse=True)
    result = {
        "period": f"{start_year}-{end_year}",
        "m1_bars": total_bars,
        "slippage_pts": slippage_pts,
        "leaderboard": rows,
    }
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    out = run_v3_validation()
    print(f"=== CallistoFX v3 Multi-Regime ({out['period']}, bars={out['m1_bars']}) ===")
    for r in out["leaderboard"]:
        e = r["early_2020_2023"]
        l = r["late_2024_2025"]
        print(
            f"{r['name']:24s} n={r['trades']:4d} wr={r['win_rate']:.3f} totR={r['total_r']:+7.2f} "
            f"meanR={r['mean_r']:+.4f} pf={r['profit_factor']:.2f} dd={r['max_dd_r']:6.2f} | "
            f"20-23={e['total_r']:+6.1f}({e['profit_factor']:.2f}) 24-25={l['total_r']:+6.1f}({l['profit_factor']:.2f}) | "
            f"B={r['buy_r']:+6.1f} S={r['sell_r']:+6.1f} +{r['pos_years']}/6y"
        )
