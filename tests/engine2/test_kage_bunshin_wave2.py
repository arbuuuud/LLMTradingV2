"""Tests for Stage 3 Wave 2 Kage Bunshin (Q5 Entry, Risk 1R, Stability Gate, & Anti-Leakage)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

import polars as pl
import pytest

from src.engine2.indicators import build_candles_from_polars, resample_m1_to_tf
from src.engine2.kage_bunshin_wave1 import CandidateSpec, OOS_SEALED_START_UTC, _assert_anti_leakage
from src.engine2.kage_bunshin_wave2 import (
    BENCHMARK_TPS,
    _WAVE2_RANGE_DEFS,
    _build_step2a_cl_closely_specs,
    _build_step2b_hsl_specs,
    _build_step2c_virgin_specs,
    _build_step2d_entry_specs,
    compute_regime_trade_metrics,
    evaluate_is_train_candidate,
    export_wave2_dashboard_history,
    rank_and_select_wave2,
    run_specs_across_benchmarks_and_regimes,
)
from src.engine2.models import Direction, Engine2Config, TradeRecord
from src.engine2.simulator import Engine2Simulator, SimulationResult


def test_wave2_ranges_strictly_pre_2026_oos() -> None:
    for key, (_, s_dt, e_dt) in _WAVE2_RANGE_DEFS.items():
        _assert_anti_leakage(s_dt, e_dt)
        assert e_dt < OOS_SEALED_START_UTC, f"{key} touches sealed OOS!"

    with pytest.raises(ValueError, match="ANTI_LEAKAGE_VIOLATION"):
        _assert_anti_leakage(
            datetime(2025, 12, 1, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
        )


def test_step2_builders_unique_and_valid() -> None:
    base = Engine2Config.wave1_locked(timeframe="M5")
    s2a = _build_step2a_cl_closely_specs(base)
    s2b = _build_step2b_hsl_specs(s2a[0].cfg_dict)
    s2c = _build_step2c_virgin_specs(s2b[0].cfg_dict)
    s2d = _build_step2d_entry_specs(s2c[0].cfg_dict)

    assert len(s2a) == 15
    assert len(s2b) == 3
    assert len(s2c) == 3
    assert len(s2d) == 17

    for group in (s2a, s2b, s2c, s2d):
        labels = [sp.label for sp in group]
        assert len(labels) == len(set(labels))
        for sp in group:
            cfg = Engine2Config.model_validate(sp.cfg_dict)
            assert cfg.min_leg_out_atr == 1.50


def test_compute_regime_trade_metrics_and_worst_cycle() -> None:
    from src.engine2.models import Candle

    candles = [
        Candle(i, int(datetime(2024, 1, 2 + i, tzinfo=timezone.utc).timestamp() * 1e9), 2000.0, 2005.0, 1995.0, 2002.0, 0.2, 2.0, i)
        for i in range(10)
    ]
    trades = [
        TradeRecord(1, 1, 1, Direction.BUY, 1, 1, 1, 3, 2000.0, 2004.0, 1998.0, 1995.0, 1995.0, 1.0, 0.5, 1.0, "TP", "c1"),
        TradeRecord(2, 2, 2, Direction.SELL, 1, 3, 2, 4, 2010.0, 2013.0, 2012.0, 2015.0, 2015.0, 1.0, 0.5, -0.75, "CLOSE_CL", "c2"),
        TradeRecord(2, 2, 3, Direction.SELL, 2, 3, 2, 4, 2011.0, 2013.0, 2012.0, 2015.0, 2015.0, 1.0, 0.5, -1.0, "CLOSE_CL", "c2"),
    ]
    res = SimulationResult(
        trades=trades,
        total_cycles=2,
        total_trades=3,
        net_pnl_r=-0.75,
        total_risk_deployed_r=1.5,
        expectancy_per_cycle_r=-0.375,
        expectancy_per_1r_deployed=-0.5,
        profit_factor=1.0 / 1.75,
        max_dd_r=1.75,
        return_to_dd=-0.75 / 1.75,
        buy_net_r=1.0,
        sell_net_r=-1.75,
        pivots_count=5,
        controls_count=2,
        proven_count=2,
        worst_cycle_loss_r=-1.75,
        buy_cycles=1,
        sell_cycles=1,
        buy_expectancy_r=1.0,
        sell_expectancy_r=-1.75,
        cl_exit_cycles=1,
        win_cycles=1,
    )
    m = compute_regime_trade_metrics(res, candles)
    assert m["worst_cycle_loss_r"] == pytest.approx(-1.75)
    assert m["touch3_cycles"] == 1
    assert m["touch3_cl_hit_rate"] == pytest.approx(1.0)
    assert m["save_and_recover_rate"] == pytest.approx(0.5)
    assert "2024" in m["yearly"]
    assert m["yearly"]["2024"]["cycles"] == 2


def test_wave2_mp_parity_and_invariants_on_real_parquet() -> None:
    pq = Path("data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet")
    if not pq.exists():
        pytest.skip("Parquet dataset not available")

    lf = pl.scan_parquet(str(pq))
    df_jan24 = lf.filter(
        (pl.col("timestamp") >= pl.lit(datetime(2024, 1, 1)))
        & (pl.col("timestamp") <= pl.lit(datetime(2024, 2, 15)))
    ).collect()
    m5 = build_candles_from_polars(resample_m1_to_tf(df_jan24, "M5"))
    m3 = build_candles_from_polars(resample_m1_to_tf(df_jan24, "M3"))
    m1 = build_candles_from_polars(df_jan24.head(6000))

    slices = {"train_m5": m5, "train_m3": m3, "train_m1": m1}
    base = Engine2Config.wave1_locked(timeframe="M5")
    from src.engine2.models import EntryMode

    specs = [
        CandidateSpec("s_e1", 1, base.model_dump()),
        CandidateSpec("s_e2", 0, base.model_copy(update={"entry_mode": EntryMode.E2_SINGLE}).model_dump()),
    ]
    out_seq = run_specs_across_benchmarks_and_regimes(specs, slices, max_workers=1)
    out_mp = run_specs_across_benchmarks_and_regimes(specs, slices, max_workers=2)
    assert out_seq == out_mp

    evals = [evaluate_is_train_candidate(sp, out_seq[sp.label]) for sp in specs]
    win, ranked = rank_and_select_wave2(evals)
    assert win["label"] in {"s_e1", "s_e2"}
    assert len(ranked) == 2

    # Broker invariant spot-check across all 3 benchmarks on M5
    for bname, bparams in BENCHMARK_TPS.items():
        cfg = Engine2Config.wave1_locked(timeframe="M5", **bparams)
        sim_res = Engine2Simulator(cfg).run(m5)
        for tr in sim_res.trades:
            if tr.direction == Direction.BUY:
                assert tr.initial_hard_sl <= tr.entry_price - 0.50 + 1e-9
            else:
                assert tr.initial_hard_sl >= tr.entry_price + 0.50 - 1e-9


def test_export_wave2_dashboard_history_preserves_wave1(tmp_path: Path) -> None:
    kb_path = tmp_path / "kb.json"
    kb_path.write_text(json.dumps([{"wave": 1, "decision_ref": "E2-W1-Q2"}]), encoding="utf-8")

    dummy_m5 = {"win_rate_cycles": 0.55, "closed_cycles": 100}
    dummy_cand = {
        "label": "s2_win",
        "complexity_rank": 0,
        "cfg": Engine2Config.wave1_locked().model_dump(),
        "benchmarks": {"bench1_tp50_opp_close": {"train_m5": dummy_m5}},
        "summary": {
            "mean_eq_exp_r": 0.12,
            "mean_eq_exp_1r": 0.25,
            "mean_eq_ret_dd": 3.5,
            "mean_eq_max_dd_r": 5.0,
            "worst_cycle_loss_r": -1.2,
            "benchmarks_positive": 3,
            "benchmarks_stable": 3,
            "passes_bench_gate": True,
            "passes_stability_gate": True,
        },
    }
    dummy_step = {"winner": dummy_cand, "ranked": [dummy_cand]}
    report = {
        "bar_counts": {"train_m5": 1000, "train_m3": 1000, "train_m1": 1000},
        "step_2a_cl_closely": dummy_step,
        "step_2b_hsl": dummy_step,
        "step_2c_virgin": dummy_step,
        "step_2d_entry": dummy_step,
        "top3_finalists_verified": [dummy_cand],
    }
    export_wave2_dashboard_history(report, output_path=kb_path)
    loaded = json.loads(kb_path.read_text(encoding="utf-8"))
    assert len(loaded) == 5
    assert loaded[0]["wave"] == 1
    assert sum(1 for e in loaded if e["wave"] == 2) == 4
