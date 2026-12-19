"""Unit tests for Stage 3 Wave 3 Unified PAC (Control > Pivot > PDHL, MAX_2_PER_DIR)."""

from __future__ import annotations

from datetime import datetime
import pytest

from src.engine2.models import Candle, Direction
from src.engine2.unified_pac import (
    UnifiedPACConfig,
    UnifiedTrade,
    _fill_pending_at_open,
    _MacroRegimeCursor,
    _step_open_position,
    apply_global_exposure_cap,
    load_unified_candles_from_parquet,
    run_unified_pac_backtest,
    summarize_unified_trades,
)


def _mk_candle(
    bar_idx: int,
    minute_epoch: int,
    o: float,
    h: float,
    l: float,
    c: float,
    spread: float = 0.20,
    atr14: float = 2.0,
) -> Candle:
    return Candle(
        bar_index=bar_idx,
        timestamp_ns=minute_epoch * 60 * 1_000_000_000,
        open=o,
        high=h,
        low=l,
        close=c,
        spread=spread,
        atr14=atr14,
        minute_epoch=minute_epoch,
    )


def test_macro_regime_cursor_never_peeks_unclosed_htf_bars() -> None:
    cfg = UnifiedPACConfig(h4_ema_period=10, d1_ema_period=10, h4_er_period=5)
    # Two D1 bars at 00:00 and 1440; H4 bars at 00:00, 04:00, 08:00
    t0 = 28_000_000  # arbitrary epoch minute aligned
    d1 = [
        _mk_candle(0, t0, 2000.0, 2010.0, 1990.0, 2005.0),
        _mk_candle(1, t0 + 1440, 2005.0, 2020.0, 2000.0, 2015.0),
    ]
    h4 = [
        _mk_candle(0, t0, 2000.0, 2005.0, 1995.0, 2002.0),
        _mk_candle(1, t0 + 240, 2002.0, 2012.0, 2000.0, 2010.0),
    ]
    cur = _MacroRegimeCursor(h4, d1, cfg)

    # At LTF minute t0 + 200 (03:20): neither H4(t0) nor D1(t0) has closed yet!
    cur.advance_to(t0 + 200)
    assert cur.h4_idx == 0
    assert cur.d1_idx == 0
    assert cur.allow_buy is False

    # At LTF minute t0 + 240 (04:00): H4(00:00) closed, H4(04:00) still open, D1(00:00) still open!
    cur.advance_to(t0 + 240)
    assert cur.h4_idx == 1
    assert cur.d1_idx == 0

    # At LTF minute t0 + 1440: D1(00:00) closed & both H4 closed!
    cur.advance_to(t0 + 1440)
    assert cur.h4_idx == 2
    assert cur.d1_idx == 1


def test_r8_gap_open_sl_and_no_same_bar_tp_on_fill() -> None:
    cfg = UnifiedPACConfig(slippage_pts=0.05, min_risk_atr=0.5, min_risk_pts=1.0)
    t0 = 28_400_000
    # Entry bar: open=2600.0, spread=0.20 => ent=2600.25. High rockets to 2620 (beyond 2R TP 2608.75),
    # low=2599.5 (> SL=2596.0). Same-bar TP must NOT trigger!
    c_fill = _mk_candle(0, t0, 2600.0, 2620.0, 2599.5, 2615.0, spread=0.20, atr14=2.0)
    pos, imm = _fill_pending_at_open(
        {"sl": 2596.0, "anchor": 2599.0},
        Direction.BUY,
        c_fill,
        bar_idx=0,
        module="M15_CTRL",
        priority=1,
        tf="M15",
        cfg=cfg,
        trail_atr=None,
        rr=2.0,
    )
    assert imm is None
    assert pos is not None
    assert pos["ent"] == pytest.approx(2600.25)

    # Next bar gaps below SL (open=2590 < sl=2596) -> must close at R8 Gap Open 2590, NOT 2596!
    c_gap = _mk_candle(1, t0 + 15, 2590.0, 2597.0, 2589.0, 2595.0, spread=0.20, atr14=2.0)
    closed = _step_open_position(pos, c_gap, 1, "M15_CTRL", 1, "M15", cfg.slippage_pts, None, 2.0)
    assert closed is not None
    assert closed.exit_reason == "SL_GAP"
    expected_r = (2590.0 - 2600.25) / 4.25 - 0.05 / 4.25
    assert closed.pnl_r == pytest.approx(expected_r)


def test_global_exposure_cap_prioritizes_control_over_pivot_and_pdhl() -> None:
    def _tr(mod: str, prio: int, d: Direction, ent_min: int, ext_min: int, r: float) -> UnifiedTrade:
        return UnifiedTrade(
            module=mod, priority=prio, timeframe="M15", direction=d,
            entry_ts_ns=ent_min * 60 * 1_000_000_000,
            exit_ts_ns=ext_min * 60 * 1_000_000_000,
            entry_bar=1, exit_bar=5, entry_price=2600.0, exit_price=2602.0,
            initial_sl=2595.0, final_sl=2595.0, tp_price=None, risk_pts=5.0,
            pnl_r=r, exit_reason="SL",
        )

    raw = [
        _tr("H1_PDHL", 5, Direction.BUY, 100, 500, 1.0),
        _tr("M15_CTRL", 1, Direction.BUY, 100, 300, 2.0),
        _tr("M30_PIV", 4, Direction.BUY, 120, 400, -1.0),
        _tr("M15_PIV", 3, Direction.SELL, 150, 250, 1.5),
        _tr("M30_CTRL", 2, Direction.BUY, 300, 450, 1.2),  # M15_CTRL exited exactly at 300 -> slot freed!
    ]
    capped = apply_global_exposure_cap(raw, max_per_direction=2)
    mods = [(t.module, t.entry_ts_ns // (60 * 1_000_000_000)) for t in capped]
    # At 100: M15_CTRL (prio 1) & H1_PDHL (prio 5) fill 2 BUY slots; M30_PIV at 120 dropped;
    # M15_PIV SELL at 150 allowed (separate direction); M30_CTRL at 300 allowed since M15_CTRL exited at 300!
    assert mods == [("M15_CTRL", 100), ("H1_PDHL", 100), ("M15_PIV", 150), ("M30_CTRL", 300)]
    summary = summarize_unified_trades(capped)
    assert summary.max_concurrent <= 3  # 2 BUY + 1 SELL


def test_oos_2026_seal_blocks_without_flag() -> None:
    with pytest.raises(ValueError, match="OOS_SEAL_VIOLATION"):
        load_unified_candles_from_parquet(
            start_dt=datetime(2025, 1, 1),
            end_dt=datetime(2026, 3, 1),
            allow_oos_2026=False,
        )


def test_unified_pac_determinism_on_synthetic_stream() -> None:
    # Build deterministic 300-bar M15, M30, H1, H4, D1 streams -> backtest runs twice identically
    base_min = 28_400_000
    def _series(step: int, count: int) -> list[Candle]:
        out = []
        p = 2000.0
        for i in range(count):
            drift = 0.4 if i % 4 != 0 else -0.6
            o = p
            c = p + drift
            h = max(o, c) + 0.8
            l = min(o, c) - 0.8
            out.append(_mk_candle(i, base_min + i * step, o, h, l, c, spread=0.20, atr14=2.0))
            p = c
        return out

    m15 = _series(15, 400)
    m30 = _series(30, 200)
    h1 = _series(60, 150)
    h4 = _series(240, 60)
    d1 = _series(1440, 20)

    r1 = run_unified_pac_backtest(m15, m30, h1, h4, d1, UnifiedPACConfig())
    r2 = run_unified_pac_backtest(m15, m30, h1, h4, d1, UnifiedPACConfig())
    assert r1.trades == r2.trades
    assert r1.overall.sum_r == r2.overall.sum_r
