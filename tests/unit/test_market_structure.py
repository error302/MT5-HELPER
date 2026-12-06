"""Market structure intelligence tests (Phase 12).

Objective, non-repainting structure detection: confirmed swings only after the
right-side bars close, HH/HL/LH/LL labelling, BOS vs CHoCH vs MSS, equal
highs/lows clustering, liquidity sweeps and failed breakouts, strong/weak
levels, and custom-timeframe resampling (H2, H3, H6, H8, H12).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from xauusd.domain import Bar
from xauusd.market_structure import (
    StructureKind,
    analyse_structure,
    confirmed_swings,
    equal_levels,
    label_swings,
    resample,
    structure_by_timeframe,
)

UTC = timezone.utc
T0 = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)  # Monday


def bar(i: int, o: float, h: float, l: float, c: float, tf: str = "M15") -> Bar:
    minutes = {"M15": 15, "H1": 60, "H2": 120, "H3": 180, "H4": 240, "H6": 360, "H8": 480, "H12": 720}[tf]
    return Bar(symbol="XAUUSD", timeframe=tf, time=T0 + timedelta(minutes=minutes * i),
               open=o, high=h, low=l, close=c, tick_volume=100, closed=True)


def series(points: list[tuple[float, float, float, float]]) -> list[Bar]:
    return [bar(i, *p) for i, p in enumerate(points)]


# A zig-zag: up to 10, down to 8, up to 12, down to 9, up to 11
ZIGZAG = [
    (9.0, 9.5, 8.8, 9.5),
    (9.5, 10.0, 9.0, 10.0),   # swing high 10 (i=1)
    (9.8, 9.9, 9.2, 9.3),
    (9.3, 9.4, 8.0, 8.2),     # swing low 8 (i=3)
    (8.2, 9.0, 8.1, 9.0),
    (9.0, 11.0, 8.9, 11.0),
    (11.0, 12.0, 10.8, 12.0), # swing high 12 (i=6)
    (11.9, 11.9, 11.0, 11.2),
    (11.2, 11.3, 9.0, 9.2),   # swing low 9 (i=8)
    (9.2, 10.0, 9.1, 10.0),
    (10.0, 11.0, 9.9, 11.0),  # swing high 11 (i=10)
    (10.8, 10.9, 10.0, 10.2),
    (10.2, 10.3, 9.4, 9.6),
]


# ------------------------------------------------------------------ non-repainting swings


def test_swings_confirmed_only_after_right_bars_close():
    bars = series(ZIGZAG)
    swings = confirmed_swings(bars, left=1, right=2)
    highs = [s for s in swings if s.kind == "high"]
    first = next(s for s in highs if s.index == 1)
    # confirmation requires the 2 right-side bars (indices 2 and 3)
    assert first.confirmed_at == (bars[3].time + timedelta(minutes=15))
    # no swing may be confirmed by bars that do not exist yet
    assert all(s.index + 2 < len(bars) for s in swings)


def test_swings_detect_extremes():
    swings = confirmed_swings(series(ZIGZAG), left=1, right=2)
    highs = {s.index: s.price for s in swings if s.kind == "high"}
    lows = {s.index: s.price for s in swings if s.kind == "low"}
    assert highs.get(1) == pytest.approx(10.0)
    assert highs.get(6) == pytest.approx(12.0)
    assert lows.get(3) == pytest.approx(8.0)


# ------------------------------------------------------------------ labels


def test_label_swings_hh_hl():
    bars = series(ZIGZAG)
    swings = confirmed_swings(bars, left=1, right=2)
    labelled = label_swings(swings)
    by_index = {s.index: s for s in labelled}
    assert by_index[6].label == "HH"   # 12 > previous high 10
    assert by_index[8].label == "HL"   # 9  > previous low 8
    assert by_index[10].label == "LH"  # 11 < previous high 12


# ------------------------------------------------------------------ structure events


def test_bos_after_existing_uptrend():
    # rally that closes above the confirmed swing high while already bullish
    bars = series(ZIGZAG)
    result = analyse_structure(bars, left=1, right=2)
    kinds = [e.kind for e in result.events]
    assert StructureKind.BOS in kinds


def test_choch_on_character_change():
    # after an uptrend (HH/HL), a close below the last confirmed swing low
    points = [
        (9.0, 9.5, 8.5, 9.5),
        (9.5, 10.0, 9.0, 10.0),
        (9.8, 9.9, 9.2, 9.4),
        (9.4, 9.5, 8.8, 8.9),
        (8.9, 10.5, 8.9, 10.4),     # close 10.4 > swing high 10.0 -> bullish BOS
        (10.4, 11.5, 10.3, 11.4),   # swing high 11.5
        (11.4, 11.5, 10.8, 10.9),
        (10.9, 11.0, 10.0, 10.1),   # swing low 10.0 (confirmed at close of i9)
        (10.1, 10.6, 10.05, 10.5),
        (10.5, 10.7, 10.1, 10.2),
        (10.2, 10.3, 9.4, 9.5),     # close 9.5 < swing low 10.0 -> bearish CHoCH
        (9.5, 9.6, 9.0, 9.1),
    ]
    bearish = [e for e in analyse_structure(series(points), left=1, right=2).events if e.direction == "bearish"]
    assert bearish and bearish[0].kind in (StructureKind.CHOCH, StructureKind.MSS)


def test_mss_requires_displacement():
    # same CHoCH but a huge opposing candle -> MSS
    points = [
        (9.0, 9.5, 8.5, 9.5),
        (9.5, 10.0, 9.0, 10.0),
        (9.8, 9.9, 9.2, 9.4),
        (9.4, 9.5, 8.8, 8.9),
        (8.9, 10.5, 8.9, 10.4),
        (10.4, 11.5, 10.3, 11.4),
        (11.4, 11.5, 10.8, 10.9),
        (10.9, 11.0, 10.0, 10.1),
        (10.1, 10.6, 10.05, 10.5),
        (10.5, 10.7, 10.1, 10.2),
        (10.2, 10.3, 8.0, 8.1),     # displacement: 2.3 range > 2 ATR
        (8.1, 8.2, 7.5, 7.6),
    ]
    bearish = [e for e in analyse_structure(series(points), left=1, right=2).events if e.direction == "bearish"]
    assert bearish[0].kind is StructureKind.MSS


def test_events_are_non_repainting():
    bars = series(ZIGZAG)
    events = analyse_structure(bars, left=1, right=2).events
    for e in events:
        assert e.confirmed_at >= e.broken_at
    # truncating the series must not change events that already occurred
    cut = len(bars) - 1
    truncated = [
        e for e in analyse_structure(bars[:cut], left=1, right=2).events if e.broken_at <= bars[cut - 1].time
    ]
    assert [e.kind for e in truncated] == [e.kind for e in events if e.broken_at <= bars[cut - 1].time]


# ------------------------------------------------------------------ equal levels / sweeps


def test_equal_highs_cluster():
    swings = confirmed_swings(series([
        (9.0, 9.8, 9.0, 9.5),
        (9.5, 10.00, 8.5, 9.2),   # swing high 10.00
        (9.2, 9.3, 8.6, 8.7),
        (8.7, 10.02, 8.7, 9.8),   # swing high 10.02 (equal within tolerance)
        (9.8, 9.9, 8.8, 9.0),
    ]), left=1, right=1)
    groups = equal_levels(swings, tolerance=0.05)
    assert len(groups) == 1
    assert groups[0].kind == "high"
    assert len(groups[0].members) == 2


def test_liquidity_sweep_detected():
    # swing high at 10.0 then a bar wicks to 10.3 but closes back below
    bars = series([
        (9.0, 9.8, 9.0, 9.5),
        (9.5, 10.0, 8.5, 9.2),   # swing high 10.0
        (9.2, 9.3, 8.4, 8.6),
        (8.6, 10.3, 8.6, 9.0),   # sweep of the 10.0 high, closed back under
        (9.0, 10.1, 8.9, 8.95),
    ])
    result = analyse_structure(bars, left=1, right=1)
    sweeps = result.sweeps
    assert sweeps and sweeps[0].level == pytest.approx(10.0)
    assert sweeps[0].side == "buy_side"
    assert sweeps[0].reclaimed is True


def test_failed_breakout_flagged():
    bars = series([
        (9.0, 9.8, 9.0, 9.5),
        (9.5, 10.0, 8.5, 9.2),
        (9.2, 9.3, 8.4, 8.6),
        (8.6, 10.3, 8.6, 9.0),   # sweep
        (9.0, 10.1, 8.9, 8.95),  # second sweep of the same level, still no close above
    ])
    result = analyse_structure(bars, left=1, right=1)
    assert any(s.failed_breakout for s in result.sweeps)


def test_strong_and_weak_levels():
    bars = series(ZIGZAG)
    result = analyse_structure(bars, left=1, right=2)
    swings = result.swings
    assert any(s.strength == "weak" for s in swings)   # broken level
    assert any(s.strength == "strong" for s in swings) # unbroken level


# ------------------------------------------------------------------ custom timeframes


@pytest.mark.parametrize("tf,minutes", [("H2", 120), ("H3", 180), ("H6", 360), ("H8", 480), ("H12", 720)])
def test_resample_custom_timeframes(tf: str, minutes: int):
    bars = [bar(i, 10, 11, 9, 10) for i in range(48)]  # 12 hours of M15
    out = resample(bars, tf)
    assert len(out) == -(-720 // minutes)  # ceiling: a partial final bucket still exists
    assert all(b.timeframe == tf for b in out)
    assert all(b.time == T0 + timedelta(minutes=minutes * k) for k, b in enumerate(out))
    assert sum(b.tick_volume for b in out) == sum(b.tick_volume for b in bars)


def test_resample_unknown_timeframe_rejected():
    with pytest.raises(ValueError):
        resample([bar(0, 10, 11, 9, 10)], "H5")


def test_structure_by_timeframe():
    bars = [bar(i, 10 + i * 0.01, 11 + i * 0.01, 9 + i * 0.01, 10.5 + i * 0.01) for i in range(48)]
    out = structure_by_timeframe(bars, ["M15", "H1", "H4"])
    assert set(out) == {"M15", "H1", "H4"}
    assert out["H1"].bars[-1].timeframe == "H1"