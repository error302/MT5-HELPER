"""Phase 12 ICT research modules: fair value gaps, order blocks, breakers,
dealing range / premium-discount / OTE, kill zones, inducement and
sweep+MSS combos.

All patterns are hypotheses - the tests assert objective, non-repainting
definitions, not any edge.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

from xauusd.domain import Bar
from xauusd.ict import (
    analyse_ict,
    dealing_range,
    fair_value_gaps,
    kill_zone,
    order_blocks,
    sweep_mss_combos,
)
from xauusd.market_structure import analyse_structure

UTC = timezone.utc
T0 = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)


def bar(i: int, o: float, h: float, l: float, c: float, tf: str = "M15") -> Bar:
    minutes = 15 if tf == "M15" else 60
    return Bar(symbol="XAUUSD", timeframe=tf, time=T0 + timedelta(minutes=minutes * i),
               open=o, high=h, low=l, close=c, tick_volume=100, closed=True)


def series(points: list[tuple[float, float, float, float]]) -> list[Bar]:
    return [bar(i, *p) for i, p in enumerate(points)]


# ------------------------------------------------------------------ fair value gaps


BULL_FVG = [
    (10.0, 11.0, 9.5, 10.5),
    (10.5, 11.2, 10.2, 11.0),
    (11.05, 11.5, 11.05, 11.3),  # low 11.05 > high[i-2] 11.0 -> bullish FVG [11.0, 11.05]
]
BEAR_FVG = [
    (12.0, 12.5, 11.0, 12.0),
    (12.0, 12.2, 11.2, 11.5),
    (11.5, 11.6, 10.4, 10.6),   # high 11.6 < low[i-2] 11.0? no: 11.6 > 11.0 -> not bearish
]


def test_bullish_fvg_detected():
    zones = fair_value_gaps(series(BULL_FVG))
    assert len(zones) == 1
    z = zones[0]
    assert z.kind == "fvg" and z.side == "bullish"
    assert z.bottom == pytest.approx(11.0) and z.top == pytest.approx(11.05)
    assert z.status == "active"


def test_bearish_fvg_detected():
    bars = series([
        (12.0, 12.5, 11.8, 12.0),
        (12.0, 12.2, 11.2, 11.5),
        (11.5, 11.65, 10.4, 10.6),  # high 11.65 < low[i-2] 11.8 -> bearish FVG [11.65, 11.8]
    ])
    zones = fair_value_gaps(bars)
    assert len(zones) == 1
    assert zones[0].side == "bearish"
    assert zones[0].bottom == pytest.approx(11.65)
    assert zones[0].top == pytest.approx(11.8)


def test_fvg_confirmed_only_after_third_bar_closes():
    zones = fair_value_gaps(series(BULL_FVG))
    assert zones[0].confirmed_at == T0 + timedelta(minutes=15 * 3)  # close of bar i=2
    assert zones[0].origin_index == 0


def test_fvg_mitigated_when_price_returns_into_zone():
    bars = series(BULL_FVG + [(11.3, 11.4, 11.02, 11.1)])  # low dips into [11.0, 11.05]
    z = fair_value_gaps(bars)[0]
    assert z.status == "mitigated"


def test_fvg_invalidated_and_inverted_by_a_close_through():
    bars = series(BULL_FVG + [(11.3, 11.35, 10.8, 10.85)])  # close below 11.0
    z = fair_value_gaps(bars)[0]
    assert z.status == "inverse"


def test_fvg_non_repainting():
    bars = series(BULL_FVG)
    full = fair_value_gaps(bars)
    cut = fair_value_gaps(bars[:2])
    assert cut == [], "an FVG cannot exist before its third bar closes"
    assert [(z.kind, z.side, z.confirmed_at) for z in full[: len(cut)]] == [(z.kind, z.side, z.confirmed_at) for z in cut]


# ------------------------------------------------------------------ order blocks / breakers


OB_BARS = [
    (9.0, 9.5, 8.5, 9.5),
    (9.5, 10.0, 9.0, 10.0),   # swing high 10
    (9.9, 9.95, 9.2, 9.4),
    (9.4, 9.5, 8.8, 8.9),
    (8.9, 9.3, 8.7, 9.2),
    (9.2, 9.4, 8.9, 9.0),     # last bearish candle before the break
    (9.0, 10.6, 8.95, 10.5),  # close 10.5 > 10 -> bullish BOS
    (10.5, 10.8, 10.2, 10.6),
]


def test_bullish_order_block_is_last_opposing_candle_before_break():
    bars = series(OB_BARS)
    structure = analyse_structure(bars, left=1, right=2)
    obs = order_blocks(bars, structure)
    assert len(obs) == 1
    ob = obs[0]
    assert ob.side == "bullish"
    assert ob.bottom == pytest.approx(8.9) and ob.top == pytest.approx(9.4)
    assert ob.origin_index == 5
    assert ob.confirmed_at == bars[6].time + timedelta(minutes=15)


def test_order_block_non_repainting():
    bars = series(OB_BARS)
    full = order_blocks(bars, analyse_structure(bars, left=1, right=2))
    cut = bars[:6]  # before the break bar closes
    assert order_blocks(cut, analyse_structure(cut, left=1, right=2)) == []
    assert full  # exists once the break closed


def test_order_block_mitigated_then_breaker():
    bars = series(OB_BARS + [(10.6, 10.7, 9.2, 9.3)])  # back into the OB
    obs = order_blocks(bars, analyse_structure(bars, left=1, right=2))
    assert obs[0].status == "mitigated"

    bars2 = series(OB_BARS + [(10.6, 10.7, 8.8, 8.85)])  # closes below the OB
    obs2 = order_blocks(bars2, analyse_structure(bars2, left=1, right=2))
    assert obs2[0].status == "breaker"
    assert obs2[0].side == "bearish", "a failed bullish OB flips into a bearish breaker"


# ------------------------------------------------------------------ dealing range


def test_dealing_range_premium_discount_ote():
    bars = series([
        (8.0, 8.2, 7.9, 8.1),
        (8.1, 8.3, 7.8, 8.0),   # swing low 7.8
        (8.0, 9.5, 8.0, 9.4),
        (9.4, 12.0, 9.3, 11.9), # swing high 12.0
        (11.9, 11.9, 11.0, 11.2),
        (11.2, 11.3, 10.4, 10.5),
        (10.5, 10.6, 9.7, 9.8),
    ])
    structure = analyse_structure(bars, left=1, right=2)
    dr = dealing_range(bars, structure)
    assert dr is not None
    assert dr.high == pytest.approx(12.0)
    assert dr.low == pytest.approx(7.8)
    assert dr.equilibrium == pytest.approx((12.0 + 7.8) / 2)
    assert dr.premium_from == pytest.approx(dr.equilibrium)
    assert dr.discount_to == pytest.approx(dr.equilibrium)
    # bullish OTE = 62%-79% retracement of the high
    rng = 12.0 - 7.8
    assert dr.ote_buy_low == pytest.approx(12.0 - 0.79 * rng)
    assert dr.ote_buy_high == pytest.approx(12.0 - 0.62 * rng)
    assert dr.zone_of(price=11.5) == "premium"
    assert dr.zone_of(price=8.0) == "discount"
    assert dr.zone_of(price=dr.equilibrium) == "equilibrium"


def test_dealing_range_none_without_swings():
    assert dealing_range(series([(10, 10.5, 9.5, 10)]), analyse_structure(series([(10, 10.5, 9.5, 10)]))) is None


# ------------------------------------------------------------------ kill zones


def test_kill_zones_dst_aware():
    summer_london = datetime(2026, 7, 1, 6, 30, tzinfo=UTC)   # 02:30 EDT
    winter_london = datetime(2027, 1, 15, 7, 30, tzinfo=UTC)  # 02:30 EST
    assert kill_zone(summer_london) == "london"
    assert kill_zone(winter_london) == "london"
    assert kill_zone(datetime(2026, 7, 1, 13, 0, tzinfo=UTC)) == "newyork"   # 09:00 EDT
    assert kill_zone(datetime(2027, 1, 15, 14, 0, tzinfo=UTC)) == "newyork"  # 09:00 EST
    assert kill_zone(datetime(2026, 7, 1, 1, 0, tzinfo=UTC)) == "asia"       # 21:00 EDT prev day
    assert kill_zone(datetime(2026, 7, 1, 10, 0, tzinfo=UTC)) is None       # 06:00 EDT: dead zone


# ------------------------------------------------------------------ sweep + MSS combos


COMBO_BARS = [
    (9.0, 9.5, 8.5, 9.5),
    (9.5, 10.0, 9.0, 10.0),     # swing high 10
    (9.9, 9.95, 9.2, 9.4),
    (9.4, 9.5, 8.8, 8.9),
    (8.9, 10.5, 8.9, 10.4),     # close > 10 -> bullish BOS
    (10.4, 11.2, 10.3, 11.1),   # swing high 11.2
    (11.0, 11.1, 10.6, 10.7),
    (10.7, 10.8, 10.0, 10.1),   # swing low 10.0
    (10.1, 10.3, 10.05, 10.2),
    (10.2, 10.7, 10.15, 10.6),
    (10.6, 11.3, 10.5, 10.55),  # sweeps 11.2 high, closes back below
    (10.55, 10.6, 8.6, 8.7),    # close < 10.0 -> bearish MSS (displacement)
    (9.3, 9.4, 8.9, 9.0),
]


def test_sweep_then_mss_combo():
    bars = series(COMBO_BARS)
    structure = analyse_structure(bars, left=1, right=2)
    combos = sweep_mss_combos(structure, within_bars=10)
    assert combos, "a sweep of the high followed by a bearish MSS must be paired"
    combo = combos[0]
    assert combo.sweep.side == "buy_side"
    assert combo.event.kind.value == "MSS"
    assert combo.event.direction == "bearish"


def test_no_combo_without_mss():
    bars = series([(10, 10.5, 9.5, 10), (10, 10.6, 9.6, 10.2), (10.2, 10.7, 9.7, 10.3)])
    structure = analyse_structure(bars, left=1, right=1)
    assert sweep_mss_combos(structure) == []


# ------------------------------------------------------------------ full analysis


def test_analyse_ict_aggregates_everything():
    bars = series(COMBO_BARS)
    result = analyse_ict(bars)
    assert result.bars == bars
    assert isinstance(result.zones, list)
    assert isinstance(result.combos, list)
    assert result.structure.events, "reuses the market_structure engine"
    # no future information: every confirmed artifact is known by its confirmation time
    for z in result.zones:
        assert z.confirmed_at >= z.created_at

# ------------------------------------------------------------------ performance equivalence


def _price_bars(prices: list[float]) -> list[Bar]:
    """Flat price list -> bars with symmetric wicks (exercises zone status)."""
    return series([(p, p + 0.4, p - 0.4, p) for p in prices])


def _original_fvg_status(bars, zone):
    """Literal original forward scan, kept as the equivalence oracle."""
    status = "active"
    for b in bars[zone.origin_index + 3 :]:
        if zone.side == "bullish":
            if b.close < zone.bottom:
                return "inverse"
            if b.low <= zone.top:
                status = "mitigated"
        else:
            if b.close > zone.top:
                return "inverse"
            if b.high >= zone.bottom:
                status = "mitigated"
    return status


def test_fvg_status_matches_original_forward_scan_on_random_series():
    """The O(n) suffix-min optimization must be byte-identical to the naive
    O(n^2) scan it replaced. Verified on randomized series, not just fixtures."""
    from random import Random

    rng = Random(20261213)
    for _ in range(25):
        n = rng.randint(40, 160)
        # Jumpy prices create gaps that sometimes mitigate and sometimes invert.
        bars = _price_bars([rng.uniform(1500.0, 2100.0) for _ in range(n)])
        zones = fair_value_gaps(bars)
        assert zones, "random series should produce gaps"
        for z in zones:
            expected = _original_fvg_status(bars, z)
            assert z.status == expected, (
                f"status drift for {z.kind}/{z.side} zone at index {z.origin_index}: "
                f"optimized={z.status} original={expected}"
            )


def test_fvg_status_matches_original_on_flat_and_spiky_series():
    """Edge cases: a series that never mitigates, and one that reverses instantly."""
    flat = _price_bars([2000.0] * 60)
    spikes = _price_bars([2000.0 + (50.0 if i % 2 else -50.0) for i in range(120)])
    for bars in (flat, spikes):
        zones = fair_value_gaps(bars)
        for z in zones:
            assert z.status == _original_fvg_status(bars, z)


def test_close_time_index_matches_linear_scan():
    from xauusd.ict import _bar_index_at_close, _close_time_index, _step

    bars = series(COMBO_BARS)
    step = _step(bars)
    index = _close_time_index(bars, step)
    for i, b in enumerate(bars):
        closed_at = b.time + step
        assert index.get(closed_at) == i, f"index mismatch at bar {i}"
        assert _bar_index_at_close(bars, closed_at) == i


def test_ict_analysis_finishes_on_long_series():
    """Regression guard: the engine must stay linear-ish on real history.

    Before the suffix-min and step-caching fixes, analyse_ict() could not
    finish 100k bars at all (O(n^2 log n) step recomputation)."""
    bars = _price_bars([1500.0 + (i % 97) * 0.9 for i in range(4000)])
    started = time.perf_counter()
    result = analyse_ict(bars)
    elapsed = time.perf_counter() - started
    assert result.zones
    assert elapsed < 20.0, f"analyse_ict regressed: {elapsed:.1f}s for 4000 bars"
