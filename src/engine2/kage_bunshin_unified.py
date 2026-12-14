"""Stage 3 Wave 3 Official Runner: Unified PAC (Control > Pivot > PDHL, MAX_2_PER_DIR).

Supports:
1. Standard Pre-OOS Validation (`2016-2024 IS-Train` + `2025 IS-Val` + `Cost Sensitivity 0.05/0.15/0.30 pt`)
2. Optional `--final-oos-2026`: Single-shot Final Sealed OOS (2026+) Examination on frozen config
   (runs causally from 2016-2026 with zero resets, isolating 2026+ OOS metrics).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from src.engine2.unified_pac import (
    DEFAULT_PARQUET_PATH,
    UnifiedPACConfig,
    UnifiedSummary,
    UnifiedTrade,
    load_unified_candles_from_parquet,
    run_unified_pac_backtest,
    summarize_unified_trades,
)

RESULTS_PATH = Path("reports/engine2/unified_pac_results.json")
HISTORY_PATH = Path("reports/engine2_kage_bunshin_history.json")
STATE_PATH = Path("data/project_state_engine2.json")


def _partition_by_regime(
    trades: list[UnifiedTrade],
) -> dict[str, UnifiedSummary]:
    is_train = [
        t for t in trades if datetime.fromtimestamp(t.entry_ts_ns / 1e9, tz=timezone.utc).year <= 2024
    ]
    is_val = [
        t for t in trades if datetime.fromtimestamp(t.entry_ts_ns / 1e9, tz=timezone.utc).year == 2025
    ]
    oos_2026 = [
        t for t in trades if datetime.fromtimestamp(t.entry_ts_ns / 1e9, tz=timezone.utc).year >= 2026
    ]
    out = {
        "is_train": summarize_unified_trades(is_train),
        "is_val_2025": summarize_unified_trades(is_val),
    }
    if oos_2026:
        out["oos_2026"] = summarize_unified_trades(oos_2026)
    return out


def run_unified_pac_evaluation(
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    allow_oos_2026: bool = False,
    write_outputs: bool = True,
) -> dict[str, Any]:
    """Run Unified PAC (MAX_2_PER_DIR) + PURE_PAC_4 (MAX_1_PER_DIR) + cost stress & export reports."""
    end_dt = datetime(2026, 12, 31, 23, 59, 59) if allow_oos_2026 else datetime(2025, 12, 31, 23, 59, 59)
    candles_by_tf = load_unified_candles_from_parquet(
        parquet_path=parquet_path,
        start_dt=datetime(2016, 1, 1),
        end_dt=end_dt,
        allow_oos_2026=allow_oos_2026,
    )

    slip_tiers: dict[str, Any] = {}
    base_res = None
    for slip in (0.05, 0.15, 0.30):
        cfg = UnifiedPACConfig(slippage_pts=slip, max_per_direction=2, include_pdhl=True)
        res = run_unified_pac_backtest(
            candles_by_tf["M15"],
            candles_by_tf["M30"],
            candles_by_tf["H1"],
            candles_by_tf["H4"],
            candles_by_tf["D1"],
            cfg=cfg,
        )
        if abs(slip - 0.05) < 1e-9:
            base_res = res
        regimes = _partition_by_regime(res.trades)
        slip_tiers[f"{slip:.2f}"] = {k: v.to_dict() for k, v in regimes.items()}

    # Pure PAC comparison (100% Control + Pivot, MAX_1_PER_DIR, no PDHL)
    pure_cfg = UnifiedPACConfig(slippage_pts=0.05, max_per_direction=1, include_pdhl=False)
    pure_res = run_unified_pac_backtest(
        candles_by_tf["M15"],
        candles_by_tf["M30"],
        candles_by_tf["H1"],
        candles_by_tf["H4"],
        candles_by_tf["D1"],
        cfg=pure_cfg,
    )
    pure_regimes = _partition_by_regime(pure_res.trades)

    assert base_res is not None
    per_mod: dict[str, Any] = {}
    for mod in ("M15_CTRL", "M30_CTRL", "M15_PIV", "M30_PIV", "H1_PDHL"):
        mtr = [t for t in base_res.trades if t.module == mod]
        mreg = _partition_by_regime(mtr)
        per_mod[mod] = {k: v.to_dict() for k, v in mreg.items()}

    max_ts_str = str(
        datetime.fromtimestamp(candles_by_tf["M15"][-1].timestamp_ns / 1e9, tz=timezone.utc)
    )
    payload: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "architecture": "UNIFIED_PAC_5_MAX_2_PER_DIR",
        "oos_2026_evaluated": allow_oos_2026,
        "max_loaded_bar_utc": max_ts_str,
        "config": base_res.config.model_dump(),
        "unified_pac_5_cost_tiers": slip_tiers,
        "pure_pac_4_max1": {k: v.to_dict() for k, v in pure_regimes.items()},
        "by_module_base_005": per_mod,
    }

    if write_outputs:
        RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        RESULTS_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        _update_history_and_state(payload)

    return payload


def _update_history_and_state(payload: dict[str, Any]) -> None:
    base = payload["unified_pac_5_cost_tiers"]["0.05"]
    is_tr = base["is_train"]
    val_25 = base["is_val_2025"]
    oos_26 = base.get("oos_2026")
    pure = payload["pure_pac_4_max1"]

    if HISTORY_PATH.exists():
        hist = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        if not isinstance(hist, list):
            hist = []
    else:
        hist = []

    hist = [h for h in hist if h.get("decision_ref") != "E2-W3-UNIFIED-PAC"]
    oos_note = (
        f"OOS 2026+ ({oos_26['trades']}t): {oos_26['sum_r']:+.2f}R (Exp {oos_26['expectancy_r']:+.4f}R, PF {oos_26['profit_factor']:.2f}, WR {oos_26['win_rate_pct']:.1f}%)"
        if oos_26
        else "OOS 2026+ masih disegel"
    )
    entry = {
        "wave": 3,
        "decision_ref": "E2-W3-UNIFIED-PAC",
        "title": "Wave 3 Unified PAC: Control (RBR/DBD Priority) + Pivot + PDHL Sweep-Reclaim",
        "clones_count": 2,
        "dataset_bars": f"IS-Train 2016-2024 + IS-Val 2025 | Max bar {payload['max_loaded_bar_utc']}",
        "objective": "Evaluasi arsitektur final Unified PAC (D1+H4 EMA50+Slope + H4 ER>=0.24 + Freight-Train + R8 Gap-Open + MAX_2_PER_DIR).",
        "hypothesis_tested": "1-Bar Sweep-Reclaim berurutan Control > Pivot > PDHL pada tren H4 efisien lolos IS-Train, Cost Stress 6x, IS-Val 2025, & OOS 2026+.",
        "methodology_architecture": "R8 Gap-Open, No Same-Bar TP, Bid/Ask Spread + 0.05..0.30 pt Slippage, Fixed-Risk 1R, Hard Cap 2R/Arah.",
        "champion_id": "UNIFIED_PAC_5_MAX_2_PER_DIR",
        "champion_desc": "M15/M30 Control E3 (leg=1.2) + M15/M30 Pivot Sweep (dep=1.5) + H1 PDHL Sweep | D1+H4 EMA50 & ER>=0.24 | Cap 2R",
        "champion_metrics": {
            "is_train_sum_r": f"{is_tr['sum_r']:+.2f}R",
            "is_train_exp_r": f"{is_tr['expectancy_r']:+.4f}R (t={is_tr['t_stat']:+.2f})",
            "is_val_2025_sum_r": f"{val_25['sum_r']:+.2f}R",
            "is_val_2025_pf": f"{val_25['profit_factor']:.2f}",
            "oos_2026_summary": oos_note,
        },
        "key_findings": [
            f"IS-Train (2016-24): {is_tr['trades']} trades ({is_tr['trades']/9:.1f}/y), {is_tr['sum_r']:+.2f}R, Exp {is_tr['expectancy_r']:+.4f}R, PF {is_tr['profit_factor']:.2f}, DD {is_tr['max_dd_r']:.2f}R, {is_tr['positive_years']}/{is_tr['total_years']} thn positif.",
            f"IS-Val (2025 frozen): {val_25['trades']} trades, {val_25['sum_r']:+.2f}R, Exp {val_25['expectancy_r']:+.4f}R, PF {val_25['profit_factor']:.2f}, DD {val_25['max_dd_r']:.2f}R.",
            oos_note,
        ],
        "full_leaderboard": [
            {
                "rank": 1,
                "clone_id": "UNIFIED_PAC_5_MAX_2_PER_DIR",
                "description": f"Train {is_tr['sum_r']:+.1f}R (PF {is_tr['profit_factor']:.2f}) | Val25 {val_25['sum_r']:+.1f}R | {oos_note}",
                "net_pnl": f"{val_25['sum_r']:+.2f}R (Val25)",
                "max_dd": f"{is_tr['max_dd_r']:.1f}R (Train)",
                "win_rate": f"{is_tr['win_rate_pct']:.1f}%",
                "max_streak": str(is_tr["max_losing_streak"]),
                "trades": is_tr["trades"] + val_25["trades"] + (oos_26["trades"] if oos_26 else 0),
                "status": "CHAMPION" if (oos_26 and oos_26["expectancy_r"] > 0) else ("CANDIDATE" if not oos_26 else "HOLD"),
            },
            {
                "rank": 2,
                "clone_id": "PURE_PAC_4_MAX_1_PER_DIR",
                "description": f"M15/M30 Control+Pivot Only | Train {pure['is_train']['sum_r']:+.1f}R (PF {pure['is_train']['profit_factor']:.2f}) | Val25 {pure['is_val_2025']['sum_r']:+.1f}R",
                "net_pnl": f"{pure['is_val_2025']['sum_r']:+.2f}R (Val25)",
                "max_dd": f"{pure['is_train']['max_dd_r']:.1f}R (Train)",
                "win_rate": f"{pure['is_train']['win_rate_pct']:.1f}%",
                "max_streak": str(pure["is_train"]["max_losing_streak"]),
                "trades": pure["is_train"]["trades"] + pure["is_val_2025"]["trades"] + (pure.get("oos_2026", {}).get("trades", 0)),
                "status": "RUNNER_UP",
            },
        ],
    }
    hist.append(entry)
    HISTORY_PATH.write_text(json.dumps(hist, indent=2), encoding="utf-8")

    if STATE_PATH.exists():
        st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        passed_oos = bool(oos_26 and oos_26["expectancy_r"] > 0 and oos_26["profit_factor"] >= 1.05)
        if oos_26:
            st["current_stage"] = (
                f"Stage 3 SELESAI ({'GRADUATED TO STAGE 4' if passed_oos else 'OOS HOLD'}): Unified PAC 5 "
                f"OOS 2026 {oos_26['sum_r']:+.2f}R (PF {oos_26['profit_factor']:.2f})"
            )
            st["overall_progress_pct"] = 72 if passed_oos else 65
        else:
            st["current_stage"] = "Stage 3: Unified PAC 5 Terkunci (IS-Train + IS-Val 2025 LOLOS, Siap OOS 2026)"
            st["overall_progress_pct"] = 65
        for task in st.get("tasks", []):
            if task.get("id") == "E2-S3":
                task["status"] = "COMPLETED" if passed_oos else "IN_PROGRESS"
                task["details"] = (
                    f"Wave 1 & Wave 2 grid HOLD pasca-perbaikan lookahead touch_bar+1. "
                    f"Wave 3 UNIFIED_PAC_5 (MAX_2_PER_DIR): IS-Train {is_tr['sum_r']:+.2f}R (PF {is_tr['profit_factor']:.2f}, t={is_tr['t_stat']:+.2f}), "
                    f"IS-Val 2025 {val_25['sum_r']:+.2f}R (PF {val_25['profit_factor']:.2f}); {oos_note}."
                )
        STATE_PATH.write_text(json.dumps(st, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Engine 2 Wave 3 Unified PAC Runner")
    parser.add_argument(
        "--final-oos-2026",
        action="store_true",
        help="Run single-shot final sealed OOS 2026+ examination.",
    )
    args = parser.parse_args()
    res = run_unified_pac_evaluation(allow_oos_2026=bool(args.final_oos_2026), write_outputs=True)
    print(json.dumps({
        "max_loaded_bar_utc": res["max_loaded_bar_utc"],
        "oos_2026_evaluated": res["oos_2026_evaluated"],
        "unified_005": res["unified_pac_5_cost_tiers"]["0.05"],
        "unified_015": res["unified_pac_5_cost_tiers"]["0.15"],
        "unified_030": res["unified_pac_5_cost_tiers"]["0.30"],
        "pure_pac_005": res["pure_pac_4_max1"],
    }, indent=2))


if __name__ == "__main__":
    main()
