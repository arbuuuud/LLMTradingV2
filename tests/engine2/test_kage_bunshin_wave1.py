"""Tests for Stage 3 Wave 1 evaluator extensions, anti-leakage guard, Occam selector, and multiprocessing."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import polars as pl
import pytest

from src.engine2.indicators import build_candles_from_polars, resample_m1_to_tf
from src.engine2.kage_bunshin_wave1 import (
    CandidateSpec,
    OOS_SEALED_START_UTC,
    _assert_anti_leakage,
    eval_specs_in_slices,
    load_wave1_candle_slices,
    select_occam_winner,
)
from src.engine2.models import CloselyFiboRule, Engine2Config, JalurARule, ResetRule, WickRule
from src.engine2.simulator import evaluate_wave1_zone_physics, run_placebo_mc_controls


def test_anti_leakage_blocks_2026_oos() -> None:
    # 2025 boundary allowed
    _assert_anti_leakage(
        datetime(2025, 1, 1, tzinfo=timezone.utc),
        datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    )
    # Any touch of 2026-01-01+ raises
    with pytest.raises(ValueError, match="ANTI_LEAKAGE_VIOLATION"):
        _assert_anti_leakage(
            datetime(2025, 12, 1, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
        )
    with pytest.raises(ValueError, match="ANTI_LEAKAGE_VIOLATION"):
        _assert_anti_leakage(
            OOS_SEALED_START_UTC,
            datetime(2026, 6, 1, tzinfo=timezone.utc),
        )


def test_occam_simplicity_gate_prefers_simpler_within_2pct() -> None:
    def _mk(label: str, rank: int, val_s: float, train_s: float) -> dict:
        return {
            "label": label,
            "complexity_rank": rank,
            "cfg": {"label": label},
            "regimes": {
                "is_train_a": {"score": train_s, "cnt": 100},
                "is_train_b": {"score": train_s, "cnt": 100},
                "is_val": {"score": val_s, "cnt": 100},
            },
        }

    # Difference is 0.015 (< 0.02) -> Occam selects rank=0 simple rule
    cands = [
        _mk("complex_rule", rank=3, val_s=0.615, train_s=0.615),
        _mk("simple_rule", rank=0, val_s=0.600, train_s=0.600),
    ]
    win, _ = select_occam_winner(cands, "score", "cnt", occam_delta=0.02, min_samples_per_regime=30)
    assert win["label"] == "simple_rule"

    # Difference is 0.030 (>= 0.02) -> selects higher-scoring complex rule
    cands2 = [
        _mk("complex_rule", rank=3, val_s=0.630, train_s=0.630),
        _mk("simple_rule", rank=0, val_s=0.600, train_s=0.600),
    ]
    win2, _ = select_occam_winner(cands2, "score", "cnt", occam_delta=0.02, min_samples_per_regime=30)
    assert win2["label"] == "complex_rule"


def test_wave1_extended_stats_and_multiprocessing_on_real_parquet() -> None:
    pq = Path("data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet")
    if not pq.exists():
        pytest.skip("Parquet dataset not available")

    # Load 1 month of 2024 M15 for fast integration verification
    lf = pl.scan_parquet(str(pq))
    df_jan24 = lf.filter(
        (pl.col("timestamp") >= pl.lit(datetime(2024, 1, 1)))
        & (pl.col("timestamp") <= pl.lit(datetime(2024, 2, 15)))
    ).collect()
    candles = build_candles_from_polars(resample_m1_to_tf(df_jan24, "M15"))

    cfg = Engine2Config(timeframe="M15")
    stats = evaluate_wave1_zone_physics(candles, cfg, max_horizon_bars=240)
    assert stats.total_controls > 0
    assert 0 < stats.proven_controls <= stats.total_controls
    assert stats.candidate_touches > 0
    assert stats.proven_touches > 0
    assert stats.selected_layer0_touches <= stats.proven_touches
    assert len(stats.reference_controls) == stats.total_controls
    assert 1 in stats.touch_counts_by_num

    # Verify ProcessPoolExecutor pickling & determinism
    slices = {"is_train_a": candles, "is_train_b": candles, "is_val": candles}
    specs = [
        CandidateSpec("base", 0, cfg.model_dump()),
        CandidateSpec("leg1", 1, cfg.model_copy(update={"min_leg_out_atr": 1.0}).model_dump()),
    ]
    out_mp = eval_specs_in_slices(specs, slices, max_horizon_bars=120, max_workers=2)
    out_seq = eval_specs_in_slices(specs, slices, max_horizon_bars=120, max_workers=1)
    assert out_mp == out_seq

    p95_dist = run_placebo_mc_controls(candles, stats.reference_controls[:25], n_mc=10, use_point=False)
    p95_pt = run_placebo_mc_controls(candles, stats.reference_controls[:25], n_mc=10, use_point=True)
    assert 0.0 <= p95_dist <= 1.0
    assert 0.0 <= p95_pt <= 1.0


def test_wave1_locked_preset_and_dashboard_kb_export(tmp_path: Path) -> None:
    cfg = Engine2Config.wave1_locked(timeframe="M5")
    assert cfg.timeframe == "M5"
    assert cfg.min_leg_out_atr == 1.50
    assert cfg.jalur_a_rule == JalurARule.A_STRICT
    assert cfg.r3_require_dominant_body is True
    assert cfg.reset_rule == ResetRule.R3
    assert cfg.max_touch == 3
    assert cfg.wick_rule == WickRule.W_LOOSE
    assert cfg.enable_closely is True
    assert cfg.closely_fibo_rule == CloselyFiboRule.K4_F0_OFF

    from src.engine2.kage_bunshin_wave1 import export_wave1_dashboard_history

    src_rep = Path("reports/engine2/wave1_results.json")
    if src_rep.exists():
        import json
        out = export_wave1_dashboard_history(json.loads(src_rep.read_text()), output_path=tmp_path / "kb.json")
        entries = json.loads(out.read_text())
        assert len(entries) == 4
        assert all(e["wave"] == 1 and len(e["full_leaderboard"]) > 0 for e in entries)


def test_load_wave1_slices_never_exceeds_2025() -> None:
    pq = Path("data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet")
    if not pq.exists():
        pytest.skip("Parquet dataset not available")

    slices = load_wave1_candle_slices(parquet_path=pq, timeframe="M30")
    cutoff_ns = int(OOS_SEALED_START_UTC.timestamp()) * 1_000_000_000
    for name, candles in slices.items():
        assert len(candles) > 1000, f"{name} should have substantial bars"
        assert max(c.timestamp_ns for c in candles) < cutoff_ns, f"Leakage in {name}!"
