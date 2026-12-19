"""Multi-Timeframe (M1..M15) RBR/DBD Aggregation, Intersection Merge, & Strength Scoring.

Provides:
1. Causal M1 -> M1..M15 streaming candle aggregator (with Wilder RMA ATR14) matching MT5.
2. Synchronous multi-TF ControlRegistry runner across M1..M15 (anti-lookahead).
3. Exact 1D Maximal-Clique Intersection Merge for overlapping RBR / DBD zones.
4. Deterministic Strength Score & Tier calculation shared 1:1 with PAC_Engine2_Visual.mq5.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import heapq
from typing import Optional, Sequence

from src.engine2.detectors import detect_control_at_bar, detect_pivots_at_bar
from src.engine2.indicators import ALL_MTF_M1_TO_M15, tf_to_minutes
from src.engine2.models import (
    Candle,
    ControlStatus,
    ControlType,
    ControlZone,
    Engine2Config,
)
from src.engine2.registry import ControlRegistry, PivotRegistry

_EPS = 1e-9


@dataclass(frozen=True)
class MTFZoneItem:
    """Single active ControlZone tagged with its source timeframe."""

    timeframe: str
    tf_minutes: int
    zone: ControlZone

    @property
    def low(self) -> float:
        return min(self.zone.proximal, self.zone.distal)

    @property
    def high(self) -> float:
        return max(self.zone.proximal, self.zone.distal)


@dataclass(frozen=True)
class MergedControlZone:
    """Intersection of overlapping same-direction MTF RBR/DBD zones with Strength metrics."""

    merge_id: int
    control_type: ControlType
    low: float
    high: float
    proximal: float
    distal: float
    width: float
    timeframes: tuple[str, ...]
    tf_minutes: tuple[int, ...]
    constituent_ids: tuple[tuple[str, int], ...]
    tf_count: int
    proven_count: int
    candidate_count: int
    max_tf_minutes: int
    strength_score: float
    strength_tier: str


class _CausalTFStream:
    """Incremental M1 -> Mk candle builder + causal Wilder RMA ATR(14) + Engine 2 registries."""

    def __init__(self, timeframe: str, cfg: Engine2Config) -> None:
        self.timeframe = timeframe
        self.tf_minutes = tf_to_minutes(timeframe)
        self.cfg = cfg

        self.candles: list[Candle] = []
        self.pivot_registry = PivotRegistry()
        self.control_registry = ControlRegistry()
        self._next_pid = 1
        self._next_cid = 1

        # Current forming bucket
        self._cur_bucket: Optional[int] = None
        self._cur_open: float = 0.0
        self._cur_high: float = 0.0
        self._cur_low: float = 0.0
        self._cur_close: float = 0.0
        self._cur_ts_ns: int = 0
        self._cur_spread_sum: float = 0.0
        self._cur_m1_count: int = 0

        # Causal Wilder RMA ATR(14) state
        self._prev_close: Optional[float] = None
        self._tr_seed: list[float] = []
        self._atr14: float = 0.0
        self._last_m1_minute: Optional[int] = None
        self._prev_floor_0_id: Optional[int] = None
        self._prev_roof_0_id: Optional[int] = None
        self._recent_controls: deque[ControlZone] = deque(maxlen=128)

    def _alloc_pid(self) -> int:
        pid = self._next_pid
        self._next_pid += 1
        return pid

    def _alloc_cid(self) -> int:
        cid = self._next_cid
        self._next_cid += 1
        return cid

    def _update_atr(self, high: float, low: float, close: float) -> float:
        if self._prev_close is None:
            tr = max(0.0, high - low)
        else:
            tr = max(
                0.0,
                high - low,
                abs(high - self._prev_close),
                abs(low - self._prev_close),
            )
        self._prev_close = close

        p = self.cfg.atr_period
        if len(self._tr_seed) < p:
            self._tr_seed.append(tr)
            if len(self._tr_seed) == p:
                self._atr14 = sum(self._tr_seed) / float(p)
                return self._atr14
            return 0.0

        self._atr14 = (self._atr14 * float(p - 1) + tr) / float(p)
        return self._atr14

    def _finalize_bucket(self) -> Optional[Candle]:
        if self._cur_bucket is None or self._cur_m1_count <= 0:
            return None

        atr = self._update_atr(self._cur_high, self._cur_low, self._cur_close)
        bar_idx = len(self.candles)
        candle = Candle(
            bar_index=bar_idx,
            timestamp_ns=self._cur_ts_ns,
            open=self._cur_open,
            high=self._cur_high,
            low=self._cur_low,
            close=self._cur_close,
            spread=self._cur_spread_sum / float(self._cur_m1_count),
            atr14=atr,
            minute_epoch=self._cur_bucket,
        )
        self.candles.append(candle)
        self._step_engine2_on_closed_bar(candle)
        return candle

    def _step_engine2_on_closed_bar(self, candle: Candle) -> None:
        idx = candle.bar_index
        self.pivot_registry.update_intactness(candle)

        # Determine current [0] Floor / Roof for CL / Wick checks
        floor_0, _, roof_0, _ = self.control_registry.select_layers(
            close_price=candle.close,
            atr14=candle.atr14,
            prev_floor_0_id=self._prev_floor_0_id,
            prev_roof_0_id=self._prev_roof_0_id,
            floor_open_positions=0,
            roof_open_positions=0,
            cfg=self.cfg,
        )
        f0_id = floor_0.control_id if floor_0 is not None else None
        r0_id = roof_0.control_id if roof_0 is not None else None
        self._prev_floor_0_id = f0_id
        self._prev_roof_0_id = r0_id

        # Step 2: Early Expiry
        self.control_registry.step_early_expiry(
            candle=candle,
            active_floor_0_id=f0_id,
            active_roof_0_id=r0_id,
            cl_buy=None,
            cl_sell=None,
            open_positions_count=lambda _cid: 0,
            cfg=self.cfg,
        )

        # Step 3: Visit State Machine (tail-scan pivots sorted monotonically by c0_bar)
        prev_pivots = []
        target_c0 = idx - 1
        for p in reversed(self.pivot_registry.pivots):
            if p.c0_bar == target_c0:
                prev_pivots.append(p)
            elif p.c0_bar < target_c0:
                break
        prev_pivots.reverse()
        self.control_registry.step_visit_state_machine(
            candle=candle,
            latest_pivots_prev_bar=prev_pivots,
            open_positions_count=lambda _cid: 0,
            cfg=self.cfg,
        )

        # Step 4: DetectPIVOT + Promote PROVEN
        new_pivots_raw = detect_pivots_at_bar(
            self.candles, idx, self.cfg, self._alloc_pid
        )
        added_pivots = self.pivot_registry.add_pivots(new_pivots_raw)
        self.control_registry.step_promote_proven(
            new_pivots=added_pivots,
            candle=candle,
            cfg=self.cfg,
        )

        # Step 5: DetectControl
        new_ctrl = detect_control_at_bar(
            self.candles,
            idx,
            self.cfg,
            self._alloc_cid,
            existing_controls=list(self._recent_controls),
        )
        if new_ctrl is not None:
            self._recent_controls.append(new_ctrl)
            self.control_registry.add_control(
                new_ctrl, self.pivot_registry, self.cfg
            )

    def push_m1(self, m1: Candle) -> Optional[Candle]:
        """Push a closed M1 candle; returns a closed TF candle if the previous bucket completed."""
        if self._last_m1_minute is not None and m1.minute_epoch <= self._last_m1_minute:
            raise ValueError(
                f"Non-monotonic M1 bar pushed to {self.timeframe}: {m1.minute_epoch} <= {self._last_m1_minute}"
            )
        self._last_m1_minute = m1.minute_epoch

        if self.tf_minutes == 1:
            self._start_bucket(m1.minute_epoch, m1)
            closed_candle = self._finalize_bucket()
            self._cur_bucket = None
            return closed_candle

        bucket = (m1.minute_epoch // self.tf_minutes) * self.tf_minutes
        closed_candle: Optional[Candle] = None

        if self._cur_bucket is None:
            self._start_bucket(bucket, m1)
            return None

        if bucket > self._cur_bucket:
            closed_candle = self._finalize_bucket()
            self._start_bucket(bucket, m1)
            return closed_candle

        # Accumulate within active bucket
        self._cur_high = max(self._cur_high, m1.high)
        self._cur_low = min(self._cur_low, m1.low)
        self._cur_close = m1.close
        self._cur_spread_sum += m1.spread
        self._cur_m1_count += 1
        return None

    def _start_bucket(self, bucket: int, m1: Candle) -> None:
        self._cur_bucket = bucket
        self._cur_open = m1.open
        self._cur_high = m1.high
        self._cur_low = m1.low
        self._cur_close = m1.close
        self._cur_ts_ns = bucket * 60 * 1_000_000_000
        self._cur_spread_sum = m1.spread
        self._cur_m1_count = 1


def classify_strength_tier(tf_count: int, strength_score: float) -> str:
    """Classify merged zone strength consistently across Python and MQL5."""
    if tf_count >= 7 or strength_score >= 8.0:
        return "INSTITUTIONAL"
    if tf_count >= 4:
        return "STRONG"
    if tf_count >= 2:
        return "MODERATE"
    return "WEAK"


def compute_zone_strength(
    items: Sequence[MTFZoneItem],
    strength_mode: str = "tf_count",
) -> tuple[float, int, int, int, int, str]:
    """Compute (strength_score, tf_count, proven_count, candidate_count, max_tf_minutes, tier).

    Modes:
      - 'tf_count' (MT5 calibrated): integer count of unique overlapping TFs (S=1..15).
      - 'weighted': sum(1.0 + tf_minutes/15.0 + (0.5 if PROVEN)).
    """
    per_tf_proven: dict[int, bool] = {}
    proven_count = 0
    candidate_count = 0

    for it in items:
        is_proven = it.zone.status == ControlStatus.PROVEN
        if is_proven:
            proven_count += 1
        else:
            candidate_count += 1
        prev = per_tf_proven.get(it.tf_minutes, False)
        per_tf_proven[it.tf_minutes] = prev or is_proven

    tf_count = len(per_tf_proven)
    max_tf_minutes = max(per_tf_proven.keys()) if per_tf_proven else 0

    if strength_mode == "weighted":
        score = 0.0
        for tf_min, has_proven in per_tf_proven.items():
            score += 1.0 + (float(tf_min) / 15.0) + (0.5 if has_proven else 0.0)
        score_rounded = round(score, 4)
    else:
        score_rounded = float(tf_count)

    tier = classify_strength_tier(tf_count, score_rounded)
    return score_rounded, tf_count, proven_count, candidate_count, max_tf_minutes, tier


def merge_mtf_zones_intersection(
    zones: Sequence[MTFZoneItem],
    min_tf_count: int = 1,
    min_width: float = 0.0,
    include_candidates: bool = True,
    strength_mode: str = "tf_count",
) -> list[MergedControlZone]:
    """Find all maximal overlap cliques per direction and compute their price intersections.

    Proof of completeness (1D interval graph):
      Every maximal clique M has intersection [L, R] where L = max(z.low for z in M)
      must equal z_i.low for some i in M, with L < R. Therefore M == C(z_i.low),
      the set of all intervals covering [z_i.low, z_i.low + eps). Filtering out
      proper subsets yields the exact set of maximal overlap cliques.
    """
    filtered = [
        z
        for z in zones
        if z.zone.status != ControlStatus.EXPIRED
        and (include_candidates or z.zone.status == ControlStatus.PROVEN)
        and z.high > z.low + _EPS
    ]

    merged: list[MergedControlZone] = []
    next_mid = 1

    for ctype in (ControlType.RBR, ControlType.DBD):
        dir_items = sorted(
            (z for z in filtered if z.zone.control_type == ctype),
            key=lambda z: (z.low, z.high, z.tf_minutes, z.zone.control_id),
        )
        if not dir_items:
            continue

        # Collect candidate cliques C(z_i.low) using heap + Python int bitmask (O(n log n))
        n = len(dir_items)
        lows = [z.low for z in dir_items]
        highs = [z.high for z in dir_items]
        heap: list[tuple[float, int]] = []
        active_mask = 0
        add_ptr = 0
        masks: list[int] = []
        seen_masks: set[int] = set()
        prev_x: Optional[float] = None

        for i in range(n):
            x = lows[i]
            if prev_x is not None and x == prev_x:
                continue
            prev_x = x
            lim = x + _EPS
            while heap and heap[0][0] <= lim:
                _, j_rem = heapq.heappop(heap)
                active_mask &= ~(1 << j_rem)
            added = False
            while add_ptr < n and lows[add_ptr] <= lim:
                if highs[add_ptr] > lim:
                    heapq.heappush(heap, (highs[add_ptr], add_ptr))
                    active_mask |= 1 << add_ptr
                    added = True
                add_ptr += 1
            if added and active_mask and active_mask not in seen_masks:
                if add_ptr < n and heap[0][0] > lows[add_ptr] + _EPS:
                    continue
                seen_masks.add(active_mask)
                masks.append(active_mask)

        # Keep only maximal cliques via exact bitmask subset check
        k_masks = len(masks)
        maximal_indices_list: list[list[int]] = []
        for a in range(k_masks):
            ma = masks[a]
            is_sub = False
            for b in range(k_masks):
                if a != b and (ma & masks[b]) == ma:
                    is_sub = True
                    break
            if not is_sub:
                members_idx: list[int] = []
                mm = ma
                while mm:
                    lsb = mm & -mm
                    members_idx.append(lsb.bit_length() - 1)
                    mm ^= lsb
                maximal_indices_list.append(members_idx)

        for member_idxs in maximal_indices_list:
            members = [dir_items[k] for k in member_idxs]
            inter_low = max(m.low for m in members)
            inter_high = min(m.high for m in members)
            width = inter_high - inter_low
            if width <= max(_EPS, min_width):
                continue

            unique_tfs_sorted = sorted(
                {(m.tf_minutes, m.timeframe) for m in members},
                key=lambda x: x[0],
            )
            tf_count = len(unique_tfs_sorted)
            if tf_count < min_tf_count:
                continue

            score, tf_cnt, prov_cnt, cand_cnt, max_tf_min, tier = compute_zone_strength(
                members, strength_mode=strength_mode
            )
            proximal = inter_high if ctype == ControlType.RBR else inter_low
            distal = inter_low if ctype == ControlType.RBR else inter_high

            constituent_ids = tuple(
                (tf, cid)
                for _, cid, tf in sorted(
                    ((m.tf_minutes, m.zone.control_id, m.timeframe) for m in members),
                    key=lambda x: (x[0], x[1]),
                )
            )

            merged.append(
                MergedControlZone(
                    merge_id=next_mid,
                    control_type=ctype,
                    low=inter_low,
                    high=inter_high,
                    proximal=proximal,
                    distal=distal,
                    width=width,
                    timeframes=tuple(tf for _, tf in unique_tfs_sorted),
                    tf_minutes=tuple(m for m, _ in unique_tfs_sorted),
                    constituent_ids=constituent_ids,
                    tf_count=tf_cnt,
                    proven_count=prov_cnt,
                    candidate_count=cand_cnt,
                    max_tf_minutes=max_tf_min,
                    strength_score=score,
                    strength_tier=tier,
                )
            )
            next_mid += 1

    # Sort strongest first for consumption/visual priority
    merged.sort(key=lambda m: (-m.strength_score, -m.tf_count, m.control_type.value, m.low))
    return merged


class MTFConfluenceEngine:
    """Runs causal M1..M15 RBR/DBD detection and produces intersection-merged zones."""

    def __init__(
        self,
        timeframes: Sequence[str] = ALL_MTF_M1_TO_M15,
        cfg: Optional[Engine2Config] = None,
    ) -> None:
        self.cfg = cfg or Engine2Config.mtf_calibrated()
        self.timeframes = tuple(timeframes)
        self.streams: dict[str, _CausalTFStream] = {
            tf: _CausalTFStream(tf, self.cfg) for tf in self.timeframes
        }
        self._merged_cache_key: Optional[tuple] = None
        self._merged_cache_val: list[MergedControlZone] = []

    def push_m1(self, m1_candle: Candle) -> dict[str, Optional[Candle]]:
        """Advance all TFs causally on one closed M1 bar."""
        closed: dict[str, Optional[Candle]] = {}
        for tf in self.timeframes:
            closed[tf] = self.streams[tf].push_m1(m1_candle)
        return closed

    def active_zones(self, include_candidates: bool = True) -> list[MTFZoneItem]:
        """Collect all active (non-EXPIRED) ControlZones across all tracked TFs."""
        items: list[MTFZoneItem] = []
        for tf in self.timeframes:
            stream = self.streams[tf]
            for ctrl in stream.control_registry.active_controls.values():
                if ctrl.status == ControlStatus.EXPIRED:
                    continue
                if not include_candidates and ctrl.status != ControlStatus.PROVEN:
                    continue
                items.append(
                    MTFZoneItem(
                        timeframe=tf,
                        tf_minutes=stream.tf_minutes,
                        zone=ctrl,
                    )
                )
        return items

    def merged_zones(
        self,
        min_tf_count: int = 1,
        min_width: float = 0.0,
        include_candidates: bool = True,
        strength_mode: str = "tf_count",
    ) -> list[MergedControlZone]:
        """Compute current intersection-merged zones and their Strength scores."""
        sig_parts: list[tuple[int, int, bool]] = []
        for tf_idx, tf in enumerate(self.timeframes):
            for ctrl in self.streams[tf].control_registry.active_controls.values():
                if ctrl.status == ControlStatus.EXPIRED:
                    continue
                if not include_candidates and ctrl.status != ControlStatus.PROVEN:
                    continue
                sig_parts.append((tf_idx, ctrl.control_id, ctrl.status == ControlStatus.PROVEN))
        cache_key = (min_tf_count, min_width, include_candidates, strength_mode, tuple(sig_parts))
        if cache_key == self._merged_cache_key:
            return list(self._merged_cache_val)

        res = merge_mtf_zones_intersection(
            self.active_zones(include_candidates=include_candidates),
            min_tf_count=min_tf_count,
            min_width=min_width,
            include_candidates=include_candidates,
            strength_mode=strength_mode,
        )
        self._merged_cache_key = cache_key
        self._merged_cache_val = res
        return list(res)
