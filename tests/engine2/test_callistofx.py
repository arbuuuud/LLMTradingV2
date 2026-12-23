"""Deterministic unit tests for CallistoFX + CiSD + RBR/DBD Fadli engine & ablation runner."""

from __future__ import annotations

import pytest

from src.engine2.callistofx import (
    AblationMode,
    AsianSweepSnapshot,
    CallistoAPlusSetupEvaluator,
    CallistoBias,
    CallistoConfig,
    CallistoZone,
    CallistoZoneEvaluator,
    CausalAsianSweepTracker,
    CausalCiSDDetector,
    CausalFVGAndOBTracker,
    CausalHTFStructureTracker,
    CausalTFStructureState,
    HTFBiasSnapshot,
    SessionName,
    StructureEventType,
    ZoneKind,
    classify_utc_session,
)
from src.engine2.kage_bunshin_callistofx import evaluate_callistofx_ablation, summarize_r_metrics
from src.engine2.models import Candle, ControlType, Direction
from src.engine2.mtf_confluence import MergedControlZone


def _bar(
    idx: int,
    minute_epoch: int,
    o: float,
    h: float,
    l: float,
    c: float,
    spread: float = 0.20,
) -> Candle:
    return Candle(
        bar_index=idx,
        timestamp_ns=minute_epoch * 60 * 1_000_000_000,
        open=o,
        high=h,
        low=l,
        close=c,
        spread=spread,
        atr14=1.5,
        minute_epoch=minute_epoch,
    )


def test_structure_body_close_vs_wick_sweep() -> None:
    st = CausalTFStructureState(left=1, right=1)
    # Create swing high at bar 1 (high=110.0), confirmed when bar 2 closes
    bars = [
        _bar(0, 0, 100, 105, 99, 104),
        _bar(1, 5, 104, 110, 103, 106),
        _bar(2, 10, 106, 107, 101, 102),
    ]
    for b in bars:
        snap = st.push_closed(b)
    assert snap.last_swing_high is not None
    assert snap.last_swing_high.price == 110.0
    assert snap.bias == CallistoBias.NEUTRAL

    # Wick pierces 110.0 (high=112.0) but closes inside (close=109.0) -> NOT a BOS/CHoCH
    wick_bar = _bar(3, 15, 102, 112, 101, 109)
    snap_wick = st.push_closed(wick_bar)
    assert snap_wick.wick_sweep_high is True
    assert snap_wick.bias == CallistoBias.NEUTRAL
    assert snap_wick.last_event is None

    # Body close strictly above 110.0 -> valid CHoCH_BULL
    close_bar = _bar(4, 20, 109, 113, 108, 111.5)
    snap_brk = st.push_closed(close_bar)
    assert snap_brk.bias == CallistoBias.BULLISH
    assert snap_brk.last_event == StructureEventType.CHOCH_BULL


def test_htf_two_of_three_alignment_rule() -> None:
    htf = CausalHTFStructureTracker(left=1, right=1)
    # Drive H4 and H1 bullish; leave M15 neutral -> 2/3 BULLISH
    for tf in ("H4", "H1"):
        seq = [
            _bar(0, 0, 100, 104, 99, 103),
            _bar(1, 60, 103, 110, 102, 105),
            _bar(2, 120, 105, 106, 100, 101),
            _bar(3, 180, 101, 113, 100, 112),
        ]
        for b in seq:
            htf.push_closed(tf, b)
    snap = htf.snapshot()
    assert snap.bias == CallistoBias.BULLISH
    assert snap.bullish_count == 2
    assert snap.bearish_count == 0
    assert snap.neutral_count == 1

    # Push M15 bearish -> still 2/3 BULLISH
    bear_seq = [
        _bar(0, 0, 110, 111, 106, 107),
        _bar(1, 15, 107, 108, 100, 104),
        _bar(2, 30, 104, 109, 103, 108),
        _bar(3, 45, 108, 109, 97, 98),
    ]
    for b in bear_seq:
        htf.push_closed("M15", b)
    snap2 = htf.snapshot()
    assert snap2.bias == CallistoBias.BULLISH
    assert snap2.bullish_count == 2
    assert snap2.bearish_count == 1


def test_asian_sweep_and_reclaim_lifecycle() -> None:
    cfg = CallistoConfig(max_sweep_bars=10)
    tracker = CausalAsianSweepTracker(cfg=cfg)
    day0 = 20_000 * 1440  # aligned UTC midnight

    # Feed 90 minutes during Asia session (00:00..01:29 UTC), range [100, 110]
    for m in range(90):
        lo = 100.0 if m == 10 else 102.0
        hi = 110.0 if m == 20 else 108.0
        s = tracker.push_m1(_bar(m, day0 + m, 104.0, hi, lo, 105.0))
        assert s.session == SessionName.ASIAN
        assert s.asia_locked is False

    # First London bar (07:00 UTC) locks Asian box
    lon_open = day0 + 7 * 60
    s_lock = tracker.push_m1(_bar(90, lon_open, 105.0, 106.0, 104.0, 105.0))
    assert s_lock.asia_locked is True
    assert s_lock.session == SessionName.LONDON
    assert s_lock.asia_low == 100.0
    assert s_lock.asia_high == 110.0

    # Sweep Asian Low to 98.5, close below at 99.2 -> swept=True, reclaimed=False
    s_swp = tracker.push_m1(_bar(91, lon_open + 1, 101.0, 101.5, 98.5, 99.2))
    assert s_swp.swept_low is True
    assert s_swp.reclaimed_low is False
    assert s_swp.sweep_low_extreme == 98.5

    # Reclaim closes back inside (>= 100.0) -> new_reclaim_buy=True
    s_rec = tracker.push_m1(_bar(92, lon_open + 2, 99.2, 102.0, 99.0, 101.2))
    assert s_rec.reclaimed_low is True
    assert s_rec.new_reclaim_buy is True

    # Classify NY overlap
    assert classify_utc_session(day0 + 13 * 60) == SessionName.NY_OVERLAP


def test_fvg_ifvg_and_engulfing_ob_lifecycle() -> None:
    cfg = CallistoConfig(min_fvg_pts=0.5, min_body_ratio=0.6)
    tr = CausalFVGAndOBTracker("M5", cfg=cfg)

    # Bar 0: bearish candle (OB candidate) [100..104] open=103 close=100.5
    # Bar 1: strong bullish displacement engulfing bar 0 [100.5..109.0] open=100.5 close=108.5
    # Bar 2: opens higher, low=106.0 > bar0.high=104.0 -> Bullish FVG [104.0, 106.0]
    c0 = _bar(0, 0, 103.0, 104.0, 100.0, 100.5)
    c1 = _bar(1, 5, 100.5, 109.0, 100.4, 108.5)
    c2 = _bar(2, 10, 108.0, 110.0, 106.0, 109.5)

    tr.push_closed(c0)
    tr.push_closed(c1)
    created = tr.push_closed(c2)

    kinds = {(z.kind, z.direction) for z in created}
    assert (ZoneKind.FVG, Direction.BUY) in kinds
    assert (ZoneKind.OB, Direction.BUY) in kinds
    ob = next(z for z in created if z.kind == ZoneKind.OB)
    assert ob.has_fvg_confluence is True

    # Bar 3: body close strictly below bullish FVG low (104.0) -> flips to bearish IFVG!
    c3 = _bar(3, 15, 107.0, 107.5, 102.0, 102.5)
    flipped = tr.push_closed(c3)
    assert any(z.kind == ZoneKind.IFVG and z.direction == Direction.SELL for z in flipped)


def test_cisd_bullish_and_bearish_strict_body_close() -> None:
    det = CausalCiSDDetector(max_lookback=10)
    # Bullish setup: run of 2 down-close candles -> first open is 105.0
    det.push_closed(_bar(0, 0, 103.0, 104.0, 102.0, 103.5))  # up-close spacer
    det.push_closed(_bar(1, 5, 105.0, 105.2, 102.5, 103.0))  # down-close #1 (open=105.0)
    det.push_closed(_bar(2, 10, 103.0, 103.2, 99.5, 100.0))  # down-close #2 (low=99.5)

    # Wick above 105.0 but body close 104.2 -> NO CiSD
    det.push_closed(_bar(3, 15, 100.0, 106.0, 99.8, 104.2))
    assert det.check_trigger(Direction.BUY, sweep_context_valid=True) is None

    # Body close 105.6 > 105.0 without sweep context -> NO CiSD
    det2 = CausalCiSDDetector(max_lookback=10)
    for b in [
        _bar(0, 0, 103.0, 104.0, 102.0, 103.5),
        _bar(1, 5, 105.0, 105.2, 102.5, 103.0),
        _bar(2, 10, 103.0, 103.2, 99.5, 100.0),
        _bar(3, 15, 100.0, 106.2, 99.8, 105.6),
    ]:
        det2.push_closed(b)
    assert det2.check_trigger(Direction.BUY, sweep_context_valid=False) is None

    trig = det2.check_trigger(Direction.BUY, sweep_context_valid=True)
    assert trig is not None
    assert trig.direction == Direction.BUY
    assert trig.level == 105.0
    assert trig.run_extreme == 99.5
    # Duplicate firing for same run prevented
    assert det2.check_trigger(Direction.BUY, sweep_context_valid=True) is None


def test_zone_evaluator_and_aplus_setup_with_fadli_rbr() -> None:
    cfg = CallistoConfig()
    ze = CallistoZoneEvaluator(cfg=cfg)
    ev = CallistoAPlusSetupEvaluator(cfg=cfg)

    smc_fvg = CallistoZone(
        zone_id=1,
        timeframe="M15",
        kind=ZoneKind.FVG,
        direction=Direction.BUY,
        low=98.0,
        high=101.0,
        created_bar=1,
    )
    fadli_rbr = MergedControlZone(
        merge_id=1,
        control_type=ControlType.RBR,
        low=98.5,
        high=100.5,
        proximal=100.5,
        distal=98.5,
        width=2.0,
        timeframes=("M5", "M15"),
        tf_minutes=(5, 15),
        constituent_ids=(("M5", 10), ("M15", 2)),
        tf_count=2,
        proven_count=1,
        candidate_count=1,
        max_tf_minutes=15,
        strength_score=2.0,
        strength_tier="S2",
    )

    z_eval = ze.evaluate(
        Direction.BUY,
        98.8,
        100.2,
        htf_eq=105.0,
        asia_eq=105.0,
        smc_zones=[smc_fvg],
        fadli_zones=[fadli_rbr],
    )
    assert z_eval.in_discount_or_premium is True
    assert z_eval.has_fvg is True
    assert z_eval.has_rbr_dbd_fadli is True

    # Build A++ setup evaluation (passes C4 and C5)
    htf = HTFBiasSnapshot(
        bias=CallistoBias.BULLISH,
        bullish_count=3,
        bearish_count=0,
        neutral_count=0,
        per_tf={"H4": CallistoBias.BULLISH, "H1": CallistoBias.BULLISH, "M15": CallistoBias.BULLISH},
        range_low=95.0,
        range_high=115.0,
        equilibrium=105.0,
    )
    asia = AsianSweepSnapshot(
        session=SessionName.LONDON,
        asia_locked=True,
        asia_low=100.0,
        asia_high=112.0,
        asia_eq=106.0,
        swept_low=True,
        swept_high=False,
        reclaimed_low=True,
        reclaimed_high=False,
        sweep_low_extreme=98.2,
        sweep_high_extreme=0.0,
        sweep_low_age=2,
        sweep_high_age=999,
        new_reclaim_buy=True,
        new_reclaim_sell=False,
    )
    det = CausalCiSDDetector()
    for b in [
        _bar(10, 100, 101.0, 101.5, 100.5, 101.2),
        _bar(11, 105, 101.5, 101.6, 98.2, 99.0),
        _bar(12, 110, 99.0, 102.5, 98.8, 102.0),
    ]:
        det.push_closed(b)
    cisd = det.check_trigger(Direction.BUY, sweep_context_valid=True)
    assert cisd is not None

    trig_bar = _bar(12, 110, 99.0, 102.5, 98.8, 102.0)
    ltf_struct = CausalTFStructureState().current_snapshot()

    sig_c5 = ev.evaluate(
        mode=AblationMode.C5_APLUS_PLUS_RBR_DBD,
        direction=Direction.BUY,
        trigger_bar=trig_bar,
        htf=htf,
        asia=asia,
        zone_eval=z_eval,
        cisd=cisd,
        ltf_structure=ltf_struct,
        ltf_atr=1.5,
        retest_anchor=100.2,
    )
    assert sig_c5 is not None
    assert sig_c5.grade == "A++"
    assert sig_c5.hard_sl < sig_c5.retest_entry < sig_c5.tp1_price < sig_c5.tp2_price

    # Without Fadli RBR, C5 MUST reject while C4 accepts
    z_no_fadli = ze.evaluate(
        Direction.BUY,
        98.8,
        100.2,
        htf_eq=105.0,
        asia_eq=105.0,
        smc_zones=[smc_fvg],
        fadli_zones=(),
    )
    assert (
        ev.evaluate(
            mode=AblationMode.C5_APLUS_PLUS_RBR_DBD,
            direction=Direction.BUY,
            trigger_bar=trig_bar,
            htf=htf,
            asia=asia,
            zone_eval=z_no_fadli,
            cisd=cisd,
            ltf_structure=ltf_struct,
            ltf_atr=1.5,
            retest_anchor=100.2,
        )
        is None
    )
    assert (
        ev.evaluate(
            mode=AblationMode.C4_APLUS_FULL,
            direction=Direction.BUY,
            trigger_bar=trig_bar,
            htf=htf,
            asia=asia,
            zone_eval=z_no_fadli,
            cisd=cisd,
            ltf_structure=ltf_struct,
            ltf_atr=1.5,
            retest_anchor=100.2,
        )
        is not None
    )


def test_pending_order_cancels_on_prefill_tp_or_sl() -> None:
    """Ensure unfilled retest limits cancel if price hits SL or TP1 first (no adverse-selection fill)."""
    from src.engine2.kage_bunshin_callistofx import _try_fill_retest

    # Synthetic day: Asia [100,110], sweep low to 98, reclaim, push away before touching limit
    day0 = 20_000 * 1440
    candles: list[Candle] = []
    for m in range(420):
        px = 104.0 + (4.0 if (m % 20) < 10 else -4.0) * 0.5
        candles.append(_bar(m, day0 + m, px - 0.2, px + 0.6, px - 0.6, px + 0.2))
    # London sweep below 100 and reclaim
    candles.append(_bar(420, day0 + 420, 102.0, 102.5, 97.5, 99.0))
    candles.append(_bar(421, day0 + 421, 99.0, 102.0, 98.8, 101.5))
    candles.append(_bar(422, day0 + 422, 101.5, 103.0, 101.0, 102.5))
    candles.append(_bar(423, day0 + 423, 102.5, 103.5, 102.0, 103.0))
    candles.append(_bar(424, day0 + 424, 103.0, 104.0, 102.5, 103.5))
    # Surge directly to TP1 without pulling back, then crash through SL
    for k in range(10):
        m = 425 + k
        candles.append(_bar(m, day0 + m, 103.5 + k, 104.5 + k, 103.0 + k, 104.2 + k))
    for k in range(10):
        m = 435 + k
        candles.append(_bar(m, day0 + m, 113.0 - k * 2, 113.5 - k * 2, 110.0 - k * 2, 111.0 - k * 2))

    res = evaluate_callistofx_ablation(
        candles,
        modes=(AblationMode.C0_RAW_SWEEP,),
        trigger_tf="M5",
    )
    assert res["modes"]["C0_RAW_SWEEP"]["signals"] >= 1
    assert res["modes"]["C0_RAW_SWEEP"]["trades"] == 0
    assert callable(_try_fill_retest)


def test_ablation_runner_smoke_and_summarize() -> None:
    day0 = 20_000 * 1440
    candles: list[Candle] = []
    # Asia 00:00..06:59 UTC (420 bars) oscillating 2000..2008
    for m in range(420):
        px = 2004.0 + (4.0 if (m % 20) < 10 else -4.0) * 0.5
        candles.append(_bar(m, day0 + m, px - 0.3, px + 0.8, px - 0.8, px + 0.2))
    # London sweep below Asia Low then rally
    for k in range(180):
        m = 420 + k
        if k < 5:
            px = 1998.5 + k * 0.3
            candles.append(_bar(m, day0 + m, px + 0.4, px + 0.8, px - 1.2, px))
        elif k < 20:
            px = 2001.5 + (k - 5) * 0.2
            candles.append(_bar(m, day0 + m, px - 0.5, px + 0.8, px - 0.6, px + 0.4))
        elif k < 30:
            # Pullback retest toward 2000.5
            px = 2004.0 - (k - 20) * 0.35
            candles.append(_bar(m, day0 + m, px + 0.2, px + 0.4, px - 0.6, px - 0.1))
        else:
            px = 2000.5 + (k - 30) * 0.25
            candles.append(_bar(m, day0 + m, px - 0.2, px + 0.6, px - 0.3, px + 0.3))

    res = evaluate_callistofx_ablation(
        candles,
        modes=(AblationMode.C0_RAW_SWEEP, AblationMode.C5_APLUS_PLUS_RBR_DBD),
        trigger_tf="M5",
    )
    assert "modes" in res
    assert res["modes"]["C0_RAW_SWEEP"]["signals"] >= 1
    assert res["modes"]["C0_RAW_SWEEP"]["trades"] >= 0

    sm = summarize_r_metrics([1.5, -1.0, 2.0, -0.5])
    assert sm["trades"] == 4
    assert sm["wins"] == 2
    assert sm["losses"] == 2
    assert sm["total_r"] == 2.0
    assert sm["profit_factor"] == pytest.approx(3.5 / 1.5, rel=1e-3)
