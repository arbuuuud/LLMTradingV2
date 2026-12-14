"""PivotRegistry, ControlRegistry, Visit State Machine, Proving Pivot & Layering (Q3, Q4, R4, R17, R22-R24, R26)."""

from __future__ import annotations

from typing import Callable, Optional

from src.engine2.models import (
    Candle,
    CloselyFiboRule,
    ClusterRule,
    ControlStatus,
    ControlType,
    ControlZone,
    Engine2Config,
    FiboFilterRule,
    LayerShiftRule,
    NearMissRule,
    Pivot,
    ResetRule,
    WickRule,
)


class PivotRegistry:
    """Stores all DetectPIVOT results and tracks structural intactness."""

    def __init__(self) -> None:
        self.pivots: list[Pivot] = []
        self._intact_pivots: list[Pivot] = []
        self.by_id: dict[int, Pivot] = {}
        self._seen_keys: set[tuple[str, int]] = set()

    def add_pivots(self, new_pivots: list[Pivot]) -> list[Pivot]:
        """Register pivots once per (direction, c_ext_bar) and return newly added items."""
        added: list[Pivot] = []
        for p in new_pivots:
            key = (p.direction, p.c_ext_bar)
            if key in self._seen_keys:
                continue
            self._seen_keys.add(key)
            self.pivots.append(p)
            if p.still_intact:
                self._intact_pivots.append(p)
            self.by_id[p.pivot_id] = p
            added.append(p)
        return added

    def update_intactness(self, candle: Candle) -> None:
        """Mark prior pivots broken if price strictly exceeds their extreme on a subsequent bar."""
        bar_idx = candle.bar_index
        hi = candle.high
        lo = candle.low
        still: list[Pivot] = []
        for p in self._intact_pivots:
            if not p.still_intact:
                continue
            if bar_idx <= p.c_ext_bar:
                still.append(p)
                continue
            if p.direction == "HIGH" and hi > p.price:
                p.still_intact = False
            elif p.direction == "LOW" and lo < p.price:
                p.still_intact = False
            else:
                still.append(p)
        self._intact_pivots = still

    def latest_pair_before(self, birth_bar: int) -> Optional[tuple[Pivot, Pivot]]:
        """Return (last_low, last_high) confirmed strictly before birth_bar with swing_high > swing_low (R24.1)."""
        last_high: Optional[Pivot] = None
        last_low: Optional[Pivot] = None
        for p in reversed(self.pivots):
            if p.c0_bar >= birth_bar:
                continue
            if p.direction == "HIGH" and last_high is None:
                last_high = p
            elif p.direction == "LOW" and last_low is None:
                last_low = p
            if last_high is not None and last_low is not None:
                break
        if last_high is None or last_low is None:
            return None
        if last_high.price <= last_low.price:
            return None
        return last_low, last_high

    def latest_prior_swing_for_closely(
        self,
        control_type: ControlType,
        leg_in_bar: int,
        distal: float,
    ) -> Optional[Pivot]:
        """Find 1 last intact pivot strictly before Leg-In.bar and more extreme outside distal (R23.1)."""
        target_dir = "LOW" if control_type == ControlType.RBR else "HIGH"
        for p in reversed(self.pivots):
            if p.direction != target_dir:
                continue
            if p.c_ext_bar >= leg_in_bar:
                continue
            if not p.still_intact:
                continue
            if control_type == ControlType.RBR and p.price < distal:
                return p
            if control_type == ControlType.DBD and p.price > distal:
                return p
            return None
        return None


def compute_fibo_depth(
    control_type: ControlType,
    proximal: float,
    swing_low: float,
    swing_high: float,
) -> Optional[float]:
    """Compute R24.1 discount_depth (Floor) / premium_depth (Roof)."""
    span = swing_high - swing_low
    if span <= 0.0:
        return None
    if control_type == ControlType.RBR:
        return (swing_high - proximal) / span
    return (proximal - swing_low) / span


def passes_fibo_filter(depth: Optional[float], rule: FiboFilterRule) -> bool:
    if rule == FiboFilterRule.F0_OFF:
        return True
    if depth is None:
        return False
    if rule in (FiboFilterRule.F_382_618, FiboFilterRule.F_618_PREF):
        return depth >= 0.382
    if rule == FiboFilterRule.F_618_ONLY:
        return depth >= 0.618
    if rule == FiboFilterRule.F_382_ONLY:
        return 0.382 <= depth <= 0.618
    return True


def passes_closely_fibo(depth: Optional[float], rule: CloselyFiboRule) -> bool:
    if rule == CloselyFiboRule.K4_F0_OFF:
        return True
    if depth is None:
        return False
    if rule == CloselyFiboRule.K4_F20_236:
        return depth <= 0.236
    if rule == CloselyFiboRule.K4_F38_382:
        return depth <= 0.382
    return True


class ControlRegistry:
    """Lifecycle registry with active/archived isolation & bit-for-bit parity (R16, R17, R22-R24)."""

    def __init__(self) -> None:
        self.active_controls: dict[int, ControlZone] = {}
        self.archived_controls: dict[int, ControlZone] = {}
        self.all_controls_order: list[int] = []

    def add_control(
        self,
        ctrl: ControlZone,
        pivot_registry: PivotRegistry,
        cfg: Engine2Config,
    ) -> None:
        # Increment intervening_controls count on existing active same-type controls
        for existing in self.active_controls.values():
            if existing.control_type == ctrl.control_type:
                existing.intervening_controls += 1

        # Evaluate K4-E Fibo depth against completed swing strictly before birth_bar
        pair = pivot_registry.latest_pair_before(ctrl.birth_bar)
        if pair is not None:
            s_low, s_high = pair
            ctrl.fibo_depth = compute_fibo_depth(
                ctrl.control_type, ctrl.proximal, s_low.price, s_high.price
            )

        # Evaluate Closely (R19.4, R23.1 Step 5: c_ext_bar < Leg-In.bar)
        if cfg.enable_closely:
            prior_pivot = pivot_registry.latest_prior_swing_for_closely(
                ctrl.control_type, ctrl.leg_in_bar, ctrl.distal
            )
            if prior_pivot is not None:
                # Prevent hijacking a swing across another active same-type control
                blocked_by_intervening = False
                for existing in self.active_controls.values():
                    if existing.control_type != ctrl.control_type:
                        continue
                    if ctrl.control_type == ControlType.RBR:
                        if prior_pivot.price < existing.distal < ctrl.distal:
                            blocked_by_intervening = True
                            break
                    else:
                        if ctrl.distal < existing.distal < prior_pivot.price:
                            blocked_by_intervening = True
                            break

                c_fibo_ok = not blocked_by_intervening
                if c_fibo_ok and pair is not None and cfg.closely_fibo_rule != CloselyFiboRule.K4_F0_OFF:
                    s_low, s_high = pair
                    span = s_high.price - s_low.price
                    if span > 0.0:
                        if ctrl.control_type == ControlType.RBR:
                            c_depth = (ctrl.distal - prior_pivot.price) / span
                        else:
                            c_depth = (prior_pivot.price - ctrl.distal) / span
                        ctrl.closely_fibo_depth = c_depth
                        c_fibo_ok = c_depth >= 0.0 and passes_closely_fibo(
                            c_depth, cfg.closely_fibo_rule
                        )
                    else:
                        c_fibo_ok = False
                elif c_fibo_ok and cfg.closely_fibo_rule != CloselyFiboRule.K4_F0_OFF:
                    c_fibo_ok = False

                if c_fibo_ok:
                    ctrl.has_extreme_swing_close = True
                    ctrl.extreme_swing_price = prior_pivot.price
                    ctrl.extreme_swing_pivot_id = prior_pivot.pivot_id
                    ctrl.point = prior_pivot.price

        self.active_controls[ctrl.control_id] = ctrl
        self.all_controls_order.append(ctrl.control_id)

    def get(self, control_id: int) -> Optional[ControlZone]:
        if control_id in self.active_controls:
            return self.active_controls[control_id]
        return self.archived_controls.get(control_id)

    def expire_control(self, control_id: int, bar_index: int, reason: str) -> None:
        ctrl = self.active_controls.pop(control_id, None)
        if ctrl is None:
            return
        ctrl.status = ControlStatus.EXPIRED
        ctrl.in_zone = False
        ctrl.expired_bar = bar_index
        ctrl.expired_reason = reason
        self.archived_controls[control_id] = ctrl

    def step_early_expiry(
        self,
        candle: Candle,
        active_floor_0_id: Optional[int],
        active_roof_0_id: Optional[int],
        cl_buy: Optional[float],
        cl_sell: Optional[float],
        open_positions_count: Callable[[int], int],
        cfg: Engine2Config,
    ) -> None:
        """Step 2 of R23.1: Invalidate Close/Wick breaks BEFORE PROVEN promotion."""
        for cid in list(self.active_controls.keys()):
            ctrl = self.active_controls[cid]
            is_active_0 = cid in (active_floor_0_id, active_roof_0_id)

            if ctrl.control_type == ControlType.RBR:
                if is_active_0 and cl_buy is not None:
                    if candle.close < cl_buy:
                        self.expire_control(cid, candle.bar_index, "CL_CLOSE_BREAK")
                        continue
                    if cfg.wick_rule == WickRule.W_STRICT and candle.low < ctrl.point:
                        if open_positions_count(cid) == 0:
                            self.expire_control(cid, candle.bar_index, "WICK_STRICT_POINT")
                            continue
                else:
                    # CANDIDATE & reserve [1] expire immediately on close beyond distal (R17.5A)
                    if candle.close < ctrl.distal:
                        self.expire_control(cid, candle.bar_index, "DISTAL_CLOSE_BREAK")
                        continue
                    if cfg.wick_rule == WickRule.W_STRICT and candle.low < ctrl.distal:
                        self.expire_control(cid, candle.bar_index, "WICK_STRICT_DISTAL")
                        continue
            else:
                if is_active_0 and cl_sell is not None:
                    if candle.close > cl_sell:
                        self.expire_control(cid, candle.bar_index, "CL_CLOSE_BREAK")
                        continue
                    if cfg.wick_rule == WickRule.W_STRICT and candle.high > ctrl.point:
                        if open_positions_count(cid) == 0:
                            self.expire_control(cid, candle.bar_index, "WICK_STRICT_POINT")
                            continue
                else:
                    if candle.close > ctrl.distal:
                        self.expire_control(cid, candle.bar_index, "DISTAL_CLOSE_BREAK")
                        continue
                    if cfg.wick_rule == WickRule.W_STRICT and candle.high > ctrl.distal:
                        self.expire_control(cid, candle.bar_index, "WICK_STRICT_DISTAL")
                        continue

            # State-condition check for Max Touch (handles delayed close after visit ended)
            if (
                ctrl.status == ControlStatus.PROVEN
                and ctrl.physical_touch >= cfg.max_touch
                and not ctrl.in_zone
                and open_positions_count(cid) == 0
            ):
                self.expire_control(cid, candle.bar_index, "MAX_TOUCH_EXPIRED")

    def step_visit_state_machine(
        self,
        candle: Candle,
        latest_pivots_prev_bar: list[Pivot],
        open_positions_count: Callable[[int], int],
        cfg: Engine2Config,
    ) -> None:
        """Step 3 of R23.1: Update Bid touch, Ask/Bid execution depth, R1..R4 reset, & Max Touch."""
        for cid in list(self.active_controls.keys()):
            ctrl = self.active_controls[cid]
            if candle.bar_index < ctrl.birth_bar + 1:
                continue

            is_rbr = ctrl.control_type == ControlType.RBR
            # Excursion tracking from proximal
            if ctrl.atr_birth > 0.0:
                exc = (
                    (candle.high - ctrl.proximal) / ctrl.atr_birth
                    if is_rbr
                    else (ctrl.proximal - candle.low) / ctrl.atr_birth
                )
                if exc > ctrl.max_excursion_atr:
                    ctrl.max_excursion_atr = exc

            # Check physical zone touch (Bid OHLC)
            touched = (
                candle.low <= ctrl.proximal if is_rbr else candle.high >= ctrl.proximal
            )

            # Check R4 cooldown (anti-double-count R17.2)
            r4_blocked = (
                ctrl.r4_ready_bar is not None and candle.bar_index < ctrl.r4_ready_bar
            )

            if touched and not ctrl.in_zone and not r4_blocked:
                ctrl.in_zone = True
                ctrl.visit_start_bar = candle.bar_index
                ctrl.last_touch_bar = candle.bar_index
                ctrl.physical_touch += 1

            # Track near-miss outside zone when not currently touching
            if not touched and not ctrl.in_zone:
                if is_rbr:
                    dist_to_prox = candle.low - ctrl.proximal
                else:
                    dist_to_prox = ctrl.proximal - candle.high
                if 0.0 < dist_to_prox <= 0.5 * ctrl.base_width:
                    ctrl.near_miss_count += 1
                    ctrl.near_miss_proving += 1
                elif (
                    cfg.near_miss_rule == NearMissRule.M3_ATR
                    and 0.0 < dist_to_prox <= cfg.near_miss_atr_k * candle.atr14
                ):
                    ctrl.near_miss_proving += 1

            # Update Bid deepest_touch & R18.3 execution depth while visiting
            if touched or ctrl.in_zone:
                if is_rbr:
                    if ctrl.deepest_touch is None or candle.low < ctrl.deepest_touch:
                        ctrl.deepest_touch = candle.low
                    exec_low_ask = candle.low + candle.spread
                    if exec_low_ask <= ctrl.proximal:
                        if (
                            ctrl.virgin_execution_depth is None
                            or exec_low_ask < ctrl.virgin_execution_depth
                        ):
                            ctrl.virgin_execution_depth = exec_low_ask
                    # K4-A2 dynamic point update on deeper wick without CL close break
                    if (
                        cfg.dynamic_point_update
                        and ctrl.status == ControlStatus.PROVEN
                        and candle.low < ctrl.point
                    ):
                        ctrl.point = candle.low
                        ctrl.wick_swept_point = True
                else:
                    if ctrl.deepest_touch is None or candle.high > ctrl.deepest_touch:
                        ctrl.deepest_touch = candle.high
                    exec_high_bid = candle.high
                    if exec_high_bid >= ctrl.proximal:
                        if (
                            ctrl.virgin_execution_depth is None
                            or exec_high_bid > ctrl.virgin_execution_depth
                        ):
                            ctrl.virgin_execution_depth = exec_high_bid
                    if (
                        cfg.dynamic_point_update
                        and ctrl.status == ControlStatus.PROVEN
                        and candle.high > ctrl.point
                    ):
                        ctrl.point = candle.high
                        ctrl.wick_swept_point = True

            # Record active visit bar BEFORE checking exit reset (needed for R22.4 c_ext_bar check)
            if ctrl.in_zone:
                ctrl.in_zone_bars.add(candle.bar_index)

            # Evaluate in_zone reset rules (R1..R4)
            if ctrl.in_zone:
                should_reset = False
                if cfg.reset_rule == ResetRule.R1:
                    # Strictly bounce-side full candle outside proximal
                    should_reset = (
                        candle.low > ctrl.proximal
                        if is_rbr
                        else candle.high < ctrl.proximal
                    )
                elif cfg.reset_rule == ResetRule.R2:
                    should_reset = (
                        (candle.close - ctrl.proximal) >= ctrl.base_width
                        if is_rbr
                        else (ctrl.proximal - candle.close) >= ctrl.base_width
                    )
                elif cfg.reset_rule == ResetRule.R3:
                    should_reset = (
                        (candle.close - ctrl.proximal) >= candle.atr14
                        if is_rbr
                        else (ctrl.proximal - candle.close) >= candle.atr14
                    )
                elif cfg.reset_rule == ResetRule.R4:
                    # Arm R4 pivot confirmation from prior/confirmed pivot during visit
                    target_pdir = "LOW" if is_rbr else "HIGH"
                    for p in latest_pivots_prev_bar:
                        if p.direction == target_pdir and (
                            ctrl.visit_start_bar is None or p.c_ext_bar >= ctrl.visit_start_bar
                        ):
                            if (
                                ctrl.r4_pending_reset_pivot_c0 is None
                                or p.c0_bar > ctrl.r4_pending_reset_pivot_c0
                            ):
                                ctrl.r4_pending_reset_pivot_c0 = p.c0_bar
                    if (
                        ctrl.r4_pending_reset_pivot_c0 is not None
                        and candle.bar_index > ctrl.r4_pending_reset_pivot_c0
                    ):
                        outside_close = (
                            candle.close > ctrl.proximal
                            if is_rbr
                            else candle.close < ctrl.proximal
                        )
                        if outside_close:
                            should_reset = True
                            ctrl.r4_ready_bar = candle.bar_index + 1  # R17.2 active t+1
                            ctrl.r4_pending_reset_pivot_c0 = None

                if should_reset:
                    ctrl.in_zone = False

            # State-condition Max Touch check (R23.2)
            if (
                ctrl.status == ControlStatus.PROVEN
                and ctrl.physical_touch >= cfg.max_touch
                and not ctrl.in_zone
                and open_positions_count(cid) == 0
            ):
                self.expire_control(cid, candle.bar_index, "MAX_TOUCH_EXPIRED")

    def step_promote_proven(
        self,
        new_pivots: list[Pivot],
        candle: Candle,
        cfg: Engine2Config,
    ) -> list[ControlZone]:
        """Step 4 of R23.1: Promote CANDIDATE -> PROVEN only when R17.1 + R22.4 + Close Outside Proximal hold."""
        promoted: list[ControlZone] = []

        for cid in list(self.active_controls.keys()):
            ctrl = self.active_controls[cid]
            if ctrl.status != ControlStatus.CANDIDATE:
                continue

            is_rbr = ctrl.control_type == ControlType.RBR
            close_outside = (
                candle.close > ctrl.proximal
                if is_rbr
                else candle.close < ctrl.proximal
            )

            # 1) Check any armed pending proving pivot first
            if ctrl.pending_proving_pivot_id is not None:
                ext_broken = (
                    ctrl.pending_proving_ext_price is not None
                    and (
                        candle.low < ctrl.pending_proving_ext_price
                        if is_rbr
                        else candle.high > ctrl.pending_proving_ext_price
                    )
                )
                if ext_broken:
                    ctrl.pending_proving_pivot_id = None
                    ctrl.pending_proving_ext_price = None
                elif close_outside:
                    ctrl.status = ControlStatus.PROVEN
                    ctrl.proving_pivot_id = ctrl.pending_proving_pivot_id
                    ctrl.proving_bar = candle.bar_index
                    ctrl.pending_proving_pivot_id = None
                    ctrl.pending_proving_ext_price = None
                    promoted.append(ctrl)
                    continue

            if not new_pivots:
                continue

            target_dir = "LOW" if is_rbr else "HIGH"

            for p in new_pivots:
                if p.direction != target_dir:
                    continue
                if p.c_ext_bar < ctrl.birth_bar + 1:
                    continue
                if cfg.near_miss_rule == NearMissRule.M1_STRICT_OVERLAP:
                    if ctrl.last_touch_bar is None or p.c_ext_bar < ctrl.last_touch_bar:
                        continue

                # R22.4 Geometric binding:
                # (b) formed during active visit OR (a) c_ext itself meets proximity rule
                in_active_visit = p.c_ext_bar in ctrl.in_zone_bars
                overlaps_zone = (
                    p.c_ext_low <= ctrl.proximal and p.c_ext_high >= ctrl.distal
                )
                if cfg.near_miss_rule == NearMissRule.M1_STRICT_OVERLAP:
                    geom_ok = in_active_visit or overlaps_zone
                elif cfg.near_miss_rule == NearMissRule.M2_HALF_BASE:
                    dist_ext = (
                        max(0.0, p.c_ext_low - ctrl.proximal)
                        if is_rbr
                        else max(0.0, ctrl.proximal - p.c_ext_high)
                    )
                    geom_ok = in_active_visit or overlaps_zone or (dist_ext <= 0.5 * ctrl.base_width)
                else:  # M3_ATR
                    dist_ext = (
                        max(0.0, p.c_ext_low - ctrl.proximal)
                        if is_rbr
                        else max(0.0, ctrl.proximal - p.c_ext_high)
                    )
                    geom_ok = (
                        in_active_visit
                        or overlaps_zone
                        or (dist_ext <= cfg.near_miss_atr_k * candle.atr14)
                    )

                if geom_ok:
                    if close_outside:
                        ctrl.status = ControlStatus.PROVEN
                        ctrl.proving_pivot_id = p.pivot_id
                        ctrl.proving_bar = candle.bar_index
                        ctrl.pending_proving_pivot_id = None
                        ctrl.pending_proving_ext_price = None
                        promoted.append(ctrl)
                    else:
                        # Opsi A: Hold as pending until close exits proximal on bounce side
                        ctrl.pending_proving_pivot_id = p.pivot_id
                        ctrl.pending_proving_ext_price = p.price
                    break

        return promoted

    def select_layers(
        self,
        close_price: float,
        atr14: float,
        prev_floor_0_id: Optional[int],
        prev_roof_0_id: Optional[int],
        floor_open_positions: int,
        roof_open_positions: int,
        cfg: Engine2Config,
    ) -> tuple[
        Optional[ControlZone],
        Optional[ControlZone],
        Optional[ControlZone],
        Optional[ControlZone],
    ]:
        """Select Floor[0], Floor[1], Roof[0], Roof[1] per R23.3 sorting + K4-D1/D2/D3 + K4-E."""
        floors = [
            c
            for c in self.active_controls.values()
            if c.status == ControlStatus.PROVEN
            and c.control_type == ControlType.RBR
            and (c.distal < close_price or c.in_zone)
            and passes_fibo_filter(c.fibo_depth, cfg.fibo_filter_rule)
        ]
        roofs = [
            c
            for c in self.active_controls.values()
            if c.status == ControlStatus.PROVEN
            and c.control_type == ControlType.DBD
            and (c.distal > close_price or c.in_zone)
            and passes_fibo_filter(c.fibo_depth, cfg.fibo_filter_rule)
        ]

        # R23.3: Floor sorted by highest proximal (closest to price), tie-breaker newest birth_bar
        floors.sort(key=lambda c: (-c.proximal, -c.birth_bar))
        # R23.3: Roof sorted by lowest proximal (closest to price), tie-breaker newest birth_bar
        roofs.sort(key=lambda c: (c.proximal, -c.birth_bar))

        floors = _apply_cluster_rule(floors, is_floor=True, atr14=atr14, cfg=cfg)
        roofs = _apply_cluster_rule(roofs, is_floor=False, atr14=atr14, cfg=cfg)

        floors = _apply_layer_shift_rule(
            floors, prev_floor_0_id, floor_open_positions, atr14, cfg.layer_shift_rule
        )
        roofs = _apply_layer_shift_rule(
            roofs, prev_roof_0_id, roof_open_positions, atr14, cfg.layer_shift_rule
        )

        if cfg.require_2_plus_2 and (len(floors) < 2 or len(roofs) < 2):
            return None, None, None, None

        floor_0 = floors[0] if len(floors) >= 1 else None
        floor_1 = floors[1] if len(floors) >= 2 else None
        roof_0 = roofs[0] if len(roofs) >= 1 else None
        roof_1 = roofs[1] if len(roofs) >= 2 else None
        return floor_0, floor_1, roof_0, roof_1


def _apply_cluster_rule(
    sorted_ctrls: list[ControlZone],
    is_floor: bool,
    atr14: float,
    cfg: Engine2Config,
) -> list[ControlZone]:
    if len(sorted_ctrls) < 2 or cfg.cluster_rule == ClusterRule.C1_NEAREST:
        return sorted_ctrls
    if cfg.cluster_rule == ClusterRule.C2_DEEPEST:
        out: list[ControlZone] = []
        i = 0
        while i < len(sorted_ctrls):
            cur = sorted_ctrls[i]
            if i + 1 < len(sorted_ctrls):
                nxt = sorted_ctrls[i + 1]
                gap = (
                    cur.distal - nxt.proximal
                    if is_floor
                    else nxt.proximal - cur.distal
                )
                if 0.0 <= gap <= 0.25 * atr14:
                    out.append(nxt)
                    out.append(cur)
                    i += 2
                    continue
            out.append(cur)
            i += 1
        return out
    if cfg.cluster_rule == ClusterRule.C3_MERGE:
        from copy import copy

        out = []
        i = 0
        while i < len(sorted_ctrls):
            cur = sorted_ctrls[i]
            if i + 1 < len(sorted_ctrls):
                nxt = sorted_ctrls[i + 1]
                gap = (
                    cur.distal - nxt.proximal
                    if is_floor
                    else nxt.proximal - cur.distal
                )
                if 0.0 <= gap <= 0.25 * atr14:
                    merged = copy(cur)
                    merged.distal = nxt.distal
                    merged.point = min(cur.point, nxt.point) if is_floor else max(cur.point, nxt.point)
                    merged.base_width = abs(merged.proximal - merged.distal)
                    out.append(merged)
                    i += 2
                    continue
            out.append(cur)
            i += 1
        return out
    return sorted_ctrls


def _apply_layer_shift_rule(
    sorted_ctrls: list[ControlZone],
    prev_0_id: Optional[int],
    open_positions: int,
    atr14: float,
    rule: LayerShiftRule,
) -> list[ControlZone]:
    if not sorted_ctrls or prev_0_id is None:
        return sorted_ctrls
    prev_idx = next(
        (i for i, c in enumerate(sorted_ctrls) if c.control_id == prev_0_id), None
    )
    if prev_idx is None or prev_idx == 0:
        return sorted_ctrls

    prev_0 = sorted_ctrls[prev_idx]
    cand_0 = sorted_ctrls[0]

    # When positions are open, Snapshot Siklus governs; when 0 open positions:
    if open_positions == 0:
        if rule == LayerShiftRule.K4_D2_ANCHOR:
            # Anchor-Until-Expired: keep prev_0 at index 0
            return [prev_0] + [c for c in sorted_ctrls if c.control_id != prev_0_id]
        if rule == LayerShiftRule.K4_D3_DISTANCE_GATED:
            dist = abs(cand_0.proximal - prev_0.proximal)
            if dist < 1.0 * atr14 and prev_0.physical_touch > 0:
                return [prev_0] + [c for c in sorted_ctrls if c.control_id != prev_0_id]
    return sorted_ctrls
