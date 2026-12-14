"""Deterministic causal chart replay generator for Engine 2 Stage 2 visual sanity checks.

Strictly enforces the R11/R20 OOS seal: dates in 2026 or later are rejected.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

from src.engine2.detectors import detect_control_at_bar, detect_pivots_at_bar
from src.engine2.indicators import build_candles_from_polars, resample_m1_to_tf
from src.engine2.models import (
    Candle,
    CloselyFiboRule,
    ControlStatus,
    ControlZone,
    Direction,
    Engine2Config,
    EntryMode,
    JalurARule,
    OppActionRule,
    ResetRule,
    TradeRecord,
)
from src.engine2.naruto import find_live_opposing_control, update_runner_trailing, check_reversal_guardian
from src.engine2.simulator import Engine2Simulator
from src.engine2.trading_area import (
    build_cycle_orders,
    build_trading_area,
    compute_hard_sl_prices,
    should_cancel_pending_on_layer_change,
)

DEFAULT_PARQUET_PATH = Path("data/parquet/XAUUSD/M1/XAUUSD_M1_2003_2026.parquet")
DEFAULT_REPLAY_OUTPUT_PATH = Path("reports/engine2_replay_state.json")
MAX_RANGE_DISPLAY_BARS = 5000
AUTO_WARMUP_TIERS = (1440, 4320, 10080, 21600, 43200, 75000)

_TF_MINUTES = {"M1": 1, "M3": 3, "M5": 5, "M15": 15, "M30": 30}


def _validate_pre_oos_date(target_date: date) -> None:
    if target_date.year >= 2026:
        raise ValueError(
            f"OOS_SEAL_VIOLATION: Date {target_date.isoformat()} >= 2026-01-01 is strictly sealed until Stage 3 final verification."
        )


def _serialize_zone(
    zone: Optional[ControlZone],
    candles: Sequence[Candle],
) -> Optional[dict[str, Any]]:
    if zone is None:
        return None
    birth_ts = candles[zone.birth_bar].timestamp_ns // 1_000_000_000 if zone.birth_bar < len(candles) else 0
    return {
        "control_id": zone.control_id,
        "control_type": zone.control_type.value,
        "status": zone.status.value,
        "birth_bar": zone.birth_bar,
        "birth_time": int(birth_ts),
        "leg_in_bar": zone.leg_in_bar,
        "base_start_bar": zone.base_start_bar,
        "base_end_bar": zone.base_end_bar,
        "leg_out_bar": zone.leg_out_bar,
        "proximal": round(zone.proximal, 3),
        "distal": round(zone.distal, 3),
        "point": round(zone.point, 3),
        "base_width": round(zone.base_width, 3),
        "physical_touch": zone.physical_touch,
        "in_zone": zone.in_zone,
        "has_extreme_swing_close": zone.has_extreme_swing_close,
        "extreme_swing_price": round(zone.extreme_swing_price, 3) if zone.extreme_swing_price is not None else None,
        "proving_bar": zone.proving_bar,
        "proving_pivot_id": zone.proving_pivot_id,
        "has_pending_proving_pivot": zone.pending_proving_pivot_id is not None,
        "pending_proving_ext_price": round(zone.pending_proving_ext_price, 3)
        if zone.pending_proving_ext_price is not None
        else None,
        "expired_bar": zone.expired_bar,
        "expired_reason": zone.expired_reason,
    }


def _serialize_trade(tr: TradeRecord, candles: Sequence[Candle]) -> dict[str, Any]:
    return {
        "cycle_id": tr.cycle_id,
        "control_id": tr.control_id,
        "position_id": tr.position_id,
        "direction": tr.direction.value,
        "layer_idx": tr.layer_idx,
        "touch_number": tr.touch_number,
        "entry_bar": tr.entry_bar,
        "exit_bar": tr.exit_bar,
        "entry_time": int(candles[tr.entry_bar].timestamp_ns // 1_000_000_000),
        "exit_time": int(candles[tr.exit_bar].timestamp_ns // 1_000_000_000),
        "entry_price": round(tr.entry_price, 3),
        "exit_price": round(tr.exit_price, 3),
        "cl_price": round(tr.cl_price, 3),
        "initial_hard_sl": round(tr.initial_hard_sl, 3),
        "hard_sl": round(tr.hard_sl, 3),
        "fraction_closed": round(tr.fraction_closed, 4),
        "risk_deployed_r": round(tr.risk_deployed_r, 4),
        "pnl_r": round(tr.pnl_r, 4),
        "exit_reason": tr.exit_reason,
        "comment": tr.comment,
    }


def load_replay_candles(
    parquet_path: Path,
    target_date: str | date,
    timeframe: str = "M1",
    display_bars: int = 160,
    warmup_bars: int = 1440,
    end_date: Optional[str | date] = None,
) -> tuple[list[Candle], int]:
    """Load warmup + display window candles strictly <= 2025-12-31."""
    if not parquet_path.exists():
        raise FileNotFoundError(f"Parquet file not found: {parquet_path}")

    d = date.fromisoformat(target_date) if isinstance(target_date, str) else target_date
    _validate_pre_oos_date(d)

    d_end: Optional[date] = None
    if end_date is not None and str(end_date).strip():
        d_end = date.fromisoformat(end_date) if isinstance(end_date, str) else end_date
        _validate_pre_oos_date(d_end)
        if d_end < d:
            raise ValueError(
                f"INVALID_DATE_RANGE: end_date {d_end.isoformat()} cannot be earlier than start_date {d.isoformat()}"
            )

    tf = timeframe.upper()
    if tf not in _TF_MINUTES:
        raise ValueError(f"Unsupported replay timeframe: {timeframe}")

    mult = _TF_MINUTES[tf]
    if d_end is not None:
        cal_days_back = max(10, ((warmup_bars * mult) // 800) + 10)
        window_start = datetime(d.year, d.month, d.day) - timedelta(days=cal_days_back)
        window_end = datetime(d_end.year, d_end.month, d_end.day, 23, 59, 59)
    else:
        total_tf_bars = warmup_bars + display_bars
        # Add calendar padding (weekends/holidays) so warmup + display are well-covered
        cal_days_back = max(10, ((total_tf_bars * mult) // 800) + 10)
        window_start = datetime(d.year, d.month, d.day) - timedelta(days=cal_days_back)
        window_end = datetime(d.year, d.month, d.day) + timedelta(days=max(3, (display_bars * mult) // 900 + 2))
        if window_end >= datetime(2026, 1, 1):
            window_end = datetime(2025, 12, 31, 23, 59, 59)

    lf = pl.scan_parquet(parquet_path).filter(
        (pl.col("timestamp") >= pl.lit(window_start))
        & (pl.col("timestamp") <= pl.lit(window_end))
    )
    df_m1 = lf.collect()
    if df_m1.height == 0:
        raise ValueError(f"No M1 rows found around {d.isoformat()}")

    df_tf = resample_m1_to_tf(df_m1, tf) if tf != "M1" else df_m1.sort("timestamp")

    # Find first bar >= target_date 00:00 UTC
    target_dt = datetime(d.year, d.month, d.day)
    ts_list = df_tf["timestamp"].to_list()
    anchor_idx = 0
    for idx, ts in enumerate(ts_list):
        if ts >= target_dt:
            anchor_idx = idx
            break
    else:
        if d_end is not None:
            raise ValueError(f"No {tf} bars found in range {d.isoformat()} .. {d_end.isoformat()}")
        anchor_idx = max(0, len(ts_list) - display_bars)

    start_idx = max(0, anchor_idx - warmup_bars)
    if d_end is not None:
        end_dt_limit = datetime(d_end.year, d_end.month, d_end.day, 23, 59, 59)
        end_idx = anchor_idx
        while end_idx < len(ts_list) and ts_list[end_idx] <= end_dt_limit:
            end_idx += 1
        if end_idx <= anchor_idx:
            raise ValueError(f"No {tf} bars found in range {d.isoformat()} .. {d_end.isoformat()}")
        if end_idx - anchor_idx > MAX_RANGE_DISPLAY_BARS:
            end_idx = anchor_idx + MAX_RANGE_DISPLAY_BARS
    else:
        end_idx = min(len(ts_list), anchor_idx + display_bars)

    sliced = df_tf.slice(start_idx, end_idx - start_idx)
    display_offset = anchor_idx - start_idx
    candles = build_candles_from_polars(sliced)
    return candles, display_offset


def _warmup_has_2_plus_2_layers(candles_prefix: Sequence[Candle], cfg: Engine2Config) -> bool:
    """Check whether causal simulation over warmup prefix yields F0, F1, R0, R1 before display starts."""
    if not candles_prefix:
        return False
    sim = Engine2Simulator(cfg)
    sim.run(candles_prefix)
    last_c = candles_prefix[-1]
    if last_c.atr14 <= 0.0:
        return False
    snap_buy = sim.snapshots.get(Direction.BUY)
    snap_sell = sim.snapshots.get(Direction.SELL)
    eff_f0 = (
        snap_buy.anchor_control_id
        if snap_buy is not None and sim._open_positions_for_direction(Direction.BUY)
        else sim._prev_floor_0_id
    )
    eff_r0 = (
        snap_sell.anchor_control_id
        if snap_sell is not None and sim._open_positions_for_direction(Direction.SELL)
        else sim._prev_roof_0_id
    )
    f0, f1, r0, r1 = sim.control_registry.select_layers(
        close_price=last_c.close,
        atr14=last_c.atr14,
        cfg=cfg,
        prev_floor_0_id=eff_f0,
        prev_roof_0_id=eff_r0,
        floor_open_positions=len(sim._open_positions_for_direction(Direction.BUY)),
        roof_open_positions=len(sim._open_positions_for_direction(Direction.SELL)),
    )
    return all(x is not None for x in (f0, f1, r0, r1))


def load_auto_warmup_replay_candles(
    parquet_path: Path,
    target_date: str | date,
    cfg: Engine2Config,
    display_bars: int = 160,
    min_warmup_bars: int = 1440,
    end_date: Optional[str | date] = None,
) -> tuple[list[Candle], int, bool]:
    """Incrementally expand warmup lookback until F0, F1, R0, R1 are found or cap/ATH reached."""
    tiers = [t for t in AUTO_WARMUP_TIERS if t >= min_warmup_bars]
    if not tiers or tiers[0] > min_warmup_bars:
        tiers = [min_warmup_bars] + tiers

    best_candles: list[Candle] = []
    best_offset = 0
    prev_offset = -1
    for tier in tiers:
        candles, display_offset = load_replay_candles(
            parquet_path=parquet_path,
            target_date=target_date,
            timeframe=cfg.timeframe,
            display_bars=display_bars,
            warmup_bars=tier,
            end_date=end_date,
        )
        best_candles, best_offset = candles, display_offset
        if _warmup_has_2_plus_2_layers(candles[:display_offset], cfg):
            return candles, display_offset, True
        # Stop early if dataset history is exhausted and expanding tier adds no new bars
        if prev_offset >= 0 and display_offset <= prev_offset:
            break
        prev_offset = display_offset
    return best_candles, best_offset, False


def build_engine2_replay_payload(
    *,
    parquet_path: Path = DEFAULT_PARQUET_PATH,
    target_date: str | date = "2024-01-15",
    end_date: Optional[str | date] = None,
    timeframe: str = "M1",
    display_bars: int = 160,
    warmup_bars: int = 1440,
    auto_warmup: bool = False,
    entry_mode: str = "E1_GRID",
    reset_rule: str = "R1",
    opp_action: str = "P2_PARTIAL_BEP",
    closely_rule: str = "K4_F38_382",
    jalur_a: str = "A_STRICT",
    r3_free: bool = False,
    min_leg_out_atr: float = 0.50,
    candles_override: Optional[Sequence[Candle]] = None,
    display_offset_override: int = 0,
) -> dict[str, Any]:
    """Run causal bar-by-bar simulation and emit frame-by-frame visual sanity payload."""
    enable_closely = closely_rule != "OFF"
    closely_enum = (
        CloselyFiboRule(closely_rule)
        if enable_closely and closely_rule in {e.value for e in CloselyFiboRule}
        else CloselyFiboRule.K4_F38_382
    )
    jalur_a_enum = (
        JalurARule(jalur_a)
        if jalur_a in {e.value for e in JalurARule}
        else JalurARule.A_STRICT
    )
    cfg = Engine2Config(
        timeframe=timeframe.upper(),
        jalur_a_rule=jalur_a_enum,
        r3_require_dominant_body=not r3_free,
        min_leg_out_atr=max(0.0, float(min_leg_out_atr)),
        entry_mode=EntryMode(entry_mode),
        reset_rule=ResetRule(reset_rule),
        opp_action_rule=OppActionRule(opp_action),
        enable_closely=enable_closely,
        closely_fibo_rule=closely_enum,
    )

    layers_ready_at_start = False
    if candles_override is not None:
        candles = list(candles_override)
        display_offset = max(0, min(display_offset_override, max(0, len(candles) - 1)))
        date_label = str(target_date)
    else:
        d = date.fromisoformat(target_date) if isinstance(target_date, str) else target_date
        _validate_pre_oos_date(d)
        d_end = None
        if end_date is not None and str(end_date).strip():
            d_end = date.fromisoformat(end_date) if isinstance(end_date, str) else end_date
            _validate_pre_oos_date(d_end)
            date_label = f"{d.isoformat()}..{d_end.isoformat()}" if d_end != d else d.isoformat()
        else:
            date_label = d.isoformat()
        if auto_warmup:
            candles, display_offset, layers_ready_at_start = load_auto_warmup_replay_candles(
                parquet_path=parquet_path,
                target_date=d,
                cfg=cfg,
                display_bars=display_bars,
                min_warmup_bars=warmup_bars,
                end_date=d_end,
            )
        else:
            candles, display_offset = load_replay_candles(
                parquet_path=parquet_path,
                target_date=d,
                timeframe=cfg.timeframe,
                display_bars=display_bars,
                warmup_bars=warmup_bars,
                end_date=d_end,
            )
            layers_ready_at_start = _warmup_has_2_plus_2_layers(candles[:display_offset], cfg)

    sim = Engine2Simulator(cfg)
    frames: list[dict[str, Any]] = []
    bars_json: list[dict[str, Any]] = []
    all_pivots_json: list[dict[str, Any]] = []
    seen_pivot_ids: set[int] = set()
    display_min_keep = max(0, display_offset - 200)

    for t, candle in enumerate(candles):
        prev_candle = candles[t - 1] if t > 0 else None
        prev_trades_len = len(sim.trades)
        events_at_bar: list[dict[str, Any]] = []

        # Step 1
        sim._step_1_orders_and_positions(candle)
        for tr in sim.trades[prev_trades_len:]:
            events_at_bar.append({
                "kind": tr.exit_reason,
                "msg": f"{tr.direction.value} L{tr.layer_idx} {tr.exit_reason} @ {tr.exit_price:.2f} ({tr.pnl_r:+.2f}R)",
            })

        floor_0 = roof_0 = floor_1 = roof_1 = None
        if candle.bar_index >= cfg.atr_period - 1 and candle.atr14 > 0.0:
            # Step 2
            snap_buy = sim.snapshots.get(Direction.BUY)
            snap_sell = sim.snapshots.get(Direction.SELL)
            cl_buy = snap_buy.cl_price if snap_buy else (sim.current_area.cl_buy if sim.current_area else None)
            cl_sell = snap_sell.cl_price if snap_sell else (sim.current_area.cl_sell if sim.current_area else None)
            eff_f0 = (
                snap_buy.anchor_control_id
                if snap_buy is not None and sim._open_positions_for_direction(Direction.BUY)
                else sim._prev_floor_0_id
            )
            eff_r0 = (
                snap_sell.anchor_control_id
                if snap_sell is not None and sim._open_positions_for_direction(Direction.SELL)
                else sim._prev_roof_0_id
            )
            prev_arch_ids = set(sim.control_registry.archived_controls.keys())
            sim.control_registry.step_early_expiry(
                candle, eff_f0, eff_r0, cl_buy, cl_sell, sim._open_positions_for_control, cfg
            )
            for exp_id in sorted(set(sim.control_registry.archived_controls.keys()) - prev_arch_ids):
                c_exp = sim.control_registry.archived_controls[exp_id]
                events_at_bar.append({
                    "kind": "EXPIRED",
                    "msg": f"{c_exp.control_type.value}#{c_exp.control_id} {c_exp.expired_reason}",
                })
            sim.pivot_registry.update_intactness(candle)

            # Step 3
            sim.control_registry.step_visit_state_machine(
                candle, sim._latest_pivots_prev_bar, sim._open_positions_for_control, cfg
            )

            # Step 4
            new_pivots = sim.pivot_registry.add_pivots(
                detect_pivots_at_bar(candles, t, cfg, sim._alloc_pivot_id)
            )
            sim._latest_pivots_prev_bar = new_pivots
            for p in new_pivots:
                if p.direction == "LOW":
                    sim._recent_swing_low_bar = p.c_ext_bar
                else:
                    sim._recent_swing_high_bar = p.c_ext_bar
                if p.pivot_id not in seen_pivot_ids:
                    seen_pivot_ids.add(p.pivot_id)
                    if p.c_ext_bar >= display_min_keep:
                        all_pivots_json.append({
                            "pivot_id": p.pivot_id,
                            "direction": p.direction,
                            "c_ext_bar": p.c_ext_bar,
                            "c0_bar": p.c0_bar,
                            "price": round(p.price, 3),
                            "jalur": p.jalur,
                            "pattern": p.pattern,
                        })
                events_at_bar.append({
                    "kind": "PIVOT",
                    "msg": f"Pivot {p.direction} ({p.pattern}) c_ext={p.c_ext_bar} @ {p.price:.2f}",
                })

            newly_proven = sim.control_registry.step_promote_proven(new_pivots, candle, cfg)
            newly_proven_ids = {c.control_id for c in newly_proven}
            for c_pro in newly_proven:
                events_at_bar.append({
                    "kind": "PROVEN",
                    "msg": f"{c_pro.control_type.value}#{c_pro.control_id} promoted PROVEN",
                })

            for direction in (Direction.BUY, Direction.SELL):
                snap = sim.snapshots.get(direction)
                if snap is not None:
                    dir_pos = sim._open_positions_for_direction(direction)
                    if dir_pos:
                        update_runner_trailing(snap, dir_pos, candle, new_pivots, newly_proven, cfg)

            # Step 5
            new_ctrl = detect_control_at_bar(candles, t, cfg, sim._alloc_control_id)
            if new_ctrl is not None:
                sim.control_registry.add_control(new_ctrl, sim.pivot_registry, cfg)
                events_at_bar.append({
                    "kind": "BIRTH",
                    "msg": f"{new_ctrl.control_type.value}#{new_ctrl.control_id} born [{new_ctrl.distal:.2f}..{new_ctrl.proximal:.2f}]"
                    + (" +Closely" if new_ctrl.has_extreme_swing_close else ""),
                })

            for direction in list(sim.snapshots.keys()):
                snap = sim.snapshots[direction]
                dir_pos = sim._open_positions_for_direction(direction)
                if dir_pos and check_reversal_guardian(dir_pos, prev_candle, candle, new_ctrl, cfg):
                    sim._close_cycle_positions(
                        snap.cycle_id,
                        candle.close - cfg.slippage_market_pts,
                        candle.close + candle.spread + cfg.slippage_market_pts,
                        candle.bar_index,
                        f"NARUTO_{cfg.reversal_guard_rule.value}",
                    )
                    sim.open_positions = [p for p in sim.open_positions if p.remaining_fraction > 1e-12]
                    del sim.snapshots[direction]
                    events_at_bar.append({
                        "kind": "NARUTO",
                        "msg": f"Naruto {cfg.reversal_guard_rule.value} exit {direction.value}",
                    })

            floor_open = len(sim._open_positions_for_direction(Direction.BUY))
            roof_open = len(sim._open_positions_for_direction(Direction.SELL))
            floor_0, floor_1, roof_0, roof_1 = sim.control_registry.select_layers(
                candle.close,
                candle.atr14,
                sim._prev_floor_0_id,
                sim._prev_roof_0_id,
                floor_open,
                roof_open,
                cfg,
            )
            sim._prev_floor_0_id = floor_0.control_id if floor_0 else None
            sim._prev_roof_0_id = roof_0.control_id if roof_0 else None

            sim.current_area = build_trading_area(
                candle.bar_index, floor_0, roof_0, floor_1, roof_1, candle.spread, cfg
            )

            for direction in (Direction.BUY, Direction.SELL):
                cur_0 = floor_0 if direction == Direction.BUY else roof_0
                open_cnt = floor_open if direction == Direction.BUY else roof_open
                snap = sim.snapshots.get(direction)
                if snap is not None and should_cancel_pending_on_layer_change(
                    open_cnt, snap, cur_0, newly_proven_ids, cfg
                ):
                    sim._cancel_pending_for_direction(direction)
                    if open_cnt == 0:
                        sim.snapshots.pop(direction, None)
                        snap = None

                has_pending = any(o.direction == direction for o in sim.pending_orders)
                if snap is None and not has_pending and sim.current_area is not None and sim.current_area.is_valid:
                    e3_ok = False
                    if cfg.entry_mode == EntryMode.E3_REACTION:
                        target_pdir = "LOW" if direction == Direction.BUY else "HIGH"
                        e3_ok = any(p.direction == target_pdir for p in new_pivots)
                    new_cid = sim._alloc_cycle_id()
                    new_snap, new_orders = build_cycle_orders(
                        sim.current_area,
                        direction,
                        candle,
                        new_cid,
                        sim._alloc_order_id,
                        cfg,
                        e3_pivot_confirmed_now=e3_ok,
                    )
                    if new_snap is not None and new_orders:
                        sim.snapshots[direction] = new_snap
                        sim.pending_orders.extend(new_orders)
                        events_at_bar.append({
                            "kind": "ORDERS",
                            "msg": f"Armed {len(new_orders)} {direction.value} orders (T{new_snap.touch_number})",
                        })

        t_sec = int(candle.timestamp_ns // 1_000_000_000)
        if t >= display_min_keep:
            bars_json.append({
                "bar_index": candle.bar_index,
                "time": t_sec,
                "open": round(candle.open, 3),
                "high": round(candle.high, 3),
                "low": round(candle.low, 3),
                "close": round(candle.close, 3),
                "spread": round(candle.spread, 3),
                "atr14": round(candle.atr14, 3),
            })

        # Capture display frames strictly from display_offset onward
        if t >= display_offset:
            # Include active controls + controls that expired inside display window
            visible_controls = [
                _serialize_zone(c, candles)
                for c in list(sim.control_registry.active_controls.values())
                + [
                    ac
                    for ac in sim.control_registry.archived_controls.values()
                    if ac.expired_bar is not None and ac.expired_bar >= display_offset
                ]
            ]
            ta = sim.current_area
            if ta is not None:
                if ta.is_valid:
                    hsl_buy, hsl_sell = compute_hard_sl_prices(
                        ta.floor_point, ta.roof_point, ta.area_width, cfg.hard_sl_rule
                    )
                else:
                    hsl_buy, hsl_sell = ta.cl_buy, ta.cl_sell
                ta_payload = {
                    "is_valid": ta.is_valid,
                    "invalid_reason": ta.invalid_reason,
                    "floor_point": round(ta.floor_point, 3),
                    "roof_point": round(ta.roof_point, 3),
                    "area_width": round(ta.area_width, 3),
                    "buy_top_25": round(ta.buy_zone_top, 3),
                    "sell_bot_75": round(ta.sell_zone_bottom, 3),
                    "mid_50": round(ta.tp50, 3),
                    "cl_buy": round(ta.cl_buy, 3),
                    "cl_sell": round(ta.cl_sell, 3),
                    "hard_sl_buy": round(hsl_buy, 3),
                    "hard_sl_sell": round(hsl_sell, 3),
                }
            else:
                ta_payload = None
            frames.append({
                "bar_index": candle.bar_index,
                "time": t_sec,
                "floor_0": _serialize_zone(floor_0, candles),
                "floor_1": _serialize_zone(floor_1, candles),
                "roof_0": _serialize_zone(roof_0, candles),
                "roof_1": _serialize_zone(roof_1, candles),
                "trading_area": ta_payload,
                "controls": [c for c in visible_controls if c is not None],
                "pending_orders": [
                    {
                        "order_id": o.order_id,
                        "direction": o.direction.value,
                        "order_kind": o.order_kind,
                        "layer_idx": o.layer_idx,
                        "entry_price": round(o.entry_price, 3),
                        "cl_price": round(o.cl_price, 3),
                        "hard_sl": round(o.hard_sl, 3),
                        "tp_price": round(o.tp_price, 3) if o.tp_price is not None else None,
                        "comment": o.comment,
                    }
                    for o in sim.pending_orders
                ],
                "open_positions": [
                    {
                        "position_id": p.position_id,
                        "direction": p.direction.value,
                        "layer_idx": p.layer_idx,
                        "entry_bar": p.entry_bar,
                        "entry_price": round(p.entry_price, 3),
                        "cl_price": round(p.cl_price, 3),
                        "hard_sl": round(p.hard_sl, 3),
                        "tp_price": round(p.tp_price, 3) if p.tp_price is not None else None,
                        "bep_moved": p.bep_moved,
                        "remaining_fraction": round(p.remaining_fraction, 3),
                        "comment": p.comment,
                    }
                    for p in sim.open_positions
                ],
                "snapshots": {
                    d_k.value: {
                        "cycle_id": s.cycle_id,
                        "anchor_control_id": s.anchor_control_id,
                        "touch_number": s.touch_number,
                        "cl_price": round(s.cl_price, 3),
                        "hard_sl_anchor": round(s.hard_sl_anchor, 3),
                        "tp50": round(s.tp50, 3),
                        "tp75": round(s.tp75, 3),
                        "runner_mode": s.runner_mode,
                        "opposing_action_done": s.opposing_action_done,
                    }
                    for d_k, s in sim.snapshots.items()
                },
                "events": events_at_bar,
            })

    summary = sim._summarize()
    disp_trades = [tr for tr in sim.trades if tr.exit_bar >= display_offset or tr.entry_bar >= display_offset]
    disp_cycles = len({tr.cycle_id for tr in disp_trades})
    disp_net_r = sum(tr.pnl_r for tr in disp_trades)
    disp_risk_r = sum(tr.risk_deployed_r for tr in disp_trades)
    disp_exp_1r = (disp_net_r / disp_risk_r) if disp_risk_r > 0.0 else 0.0

    return {
        "mode": "OFFLINE_RESEARCH_REPLAY",
        "oos_seal_enforced": True,
        "engine_id": "engine2_pac",
        "symbol": "XAUUSD",
        "timeframe": cfg.timeframe,
        "target_date": date_label,
        "entry_mode": cfg.entry_mode.value,
        "reset_rule": cfg.reset_rule.value,
        "opp_action": cfg.opp_action_rule.value,
        "closely_rule": "OFF" if not cfg.enable_closely else cfg.closely_fibo_rule.value,
        "jalur_a": cfg.jalur_a_rule.value,
        "r3_free": not cfg.r3_require_dominant_body,
        "min_leg_out_atr": cfg.min_leg_out_atr,
        "auto_warmup": auto_warmup,
        "warmup_bars_used": display_offset,
        "layers_ready_at_start": layers_ready_at_start,
        "display_offset": display_offset,
        "total_bars": len(bars_json),
        "bars": bars_json,
        "pivots": all_pivots_json,
        "frames": frames,
        "trades": [_serialize_trade(tr, candles) for tr in sim.trades],
        "display_summary": {
            "total_cycles": disp_cycles,
            "total_trades": len(disp_trades),
            "net_pnl_r": round(disp_net_r, 4),
            "total_risk_deployed_r": round(disp_risk_r, 4),
            "expectancy_per_1r_deployed": round(disp_exp_1r, 4),
        },
        "summary": {
            "total_cycles": summary.total_cycles,
            "total_trades": summary.total_trades,
            "net_pnl_r": round(summary.net_pnl_r, 4),
            "total_risk_deployed_r": round(summary.total_risk_deployed_r, 4),
            "expectancy_per_cycle_r": round(summary.expectancy_per_cycle_r, 4),
            "expectancy_per_1r_deployed": round(summary.expectancy_per_1r_deployed, 4),
            "profit_factor": round(summary.profit_factor, 4) if summary.profit_factor != float("inf") else 999.0,
            "max_dd_r": round(summary.max_dd_r, 4),
            "pivots_count": summary.pivots_count,
            "controls_count": summary.controls_count,
            "proven_count": summary.proven_count,
        },
    }


def save_replay_json(
    payload: dict[str, Any],
    output_path: Path = DEFAULT_REPLAY_OUTPUT_PATH,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return output_path
