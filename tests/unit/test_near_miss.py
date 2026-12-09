"""Near-miss diagnostics must show what the bot is waiting for.

The owner's complaint is legitimate: "I see potential trades and you don't."
The cause is not blindness. A rule-based strategy requires an exact sequence,
and the engine reports nothing until every condition holds simultaneously. A
human sees "price above the EMA in an uptrend"; the engine additionally
requires "the pullback actually touched the EMA within 0.1 ATR, AND the last
bar closed above it, AND the last bar is green."

These tests pin the quantitative near-miss report.
"""

from __future__ import annotations

import json
import runpy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from xauusd.domain import Bar
from xauusd.near_miss import build_market_watch, summarise_watch, watch_trend_pullback

UTC = timezone.utc
T0 = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)


def _builders():
    return runpy.run_path(str(Path(__file__).parents[1] / "unit" / "test_risk.py"))


def m15_bars(closes, *, drift=0.0):
    out = []
    for i, c in enumerate(closes):
        out.append(
            Bar(symbol="XAUUSD", timeframe="M15",
                time=T0 + timedelta(minutes=15 * i),
                open=c - drift, high=c + 1.0, low=c - 1.0, close=c,
                tick_volume=100, closed=True)
        )
    return out


def snapshot(closes, bid, ask, *, drift=0.0):
    b = _builders()
    at = T0 + timedelta(minutes=15 * len(closes))
    return b["make_snapshot"](
        quote=b["make_quote"](time=at, received_at=at, bid=bid, ask=ask),
        account=b["make_account"](snapshot_at=at),
        bars={"M15": m15_bars(closes, drift=drift)},
        snapshot_at=at,
    )


def features(closes, *, ema20, regime="bull", atr=8.0, h1_close=None, h1_slope=None, drift=0.0):
    """Build features with an explicit H1 bias.

    ``_h1_bias`` reads price versus the LAST EMA50 value plus the EMA50 slope,
    and ignores the ``regime`` label entirely, so the fixture must place the
    average correctly: last EMA50 below the close with a rising path for a bull
    bias, above with a falling path for a bear bias, and exactly level for no
    bias at all.
    """
    n = len(closes)
    if h1_close is None:
        h1_close = ema20 + (4.0 if regime == "bull" else -4.0)
    if h1_slope is None:
        h1_slope = 1.0 if regime == "bull" else -1.0
    direction = 1.0 if regime == "bull" else (-1.0 if regime == "bear" else 0.0)
    if h1_slope == 0.0:
        direction = 0.0
    last_ema50 = h1_close - direction * 2.0
    # Rising for bull, falling for bear, flat when no bias is wanted.
    ema50_path = [last_ema50 - direction * 0.15 * (n - 1 - i) for i in range(n)]
    h1_bars = m15_bars([h1_close] * n)
    return {
        "m15": {"bars": m15_bars(closes, drift=drift), "ema20": [ema20] * n,
                "last_ema20": ema20, "last_atr": atr},
        "h1": {"regime": regime, "bars": h1_bars, "ema50": ema50_path,
               "ema20": ema50_path},
        "prior_day": {"high": max(closes) + 100.0, "low": min(closes) - 100.0,
                      "date": "2026-12-08"},
        "h1_pivots": [],
    }


def params():
    from xauusd.strategies_lab import TrendPullbackParams

    return TrendPullbackParams()


def test_a_far_pullback_reports_the_distance_not_silence():
    """The 2026-12-09 case: price is ~0.5 ATR above the EMA and falling.

    The strategy requires a touch within 0.1 ATR. The report must quantify the
    gap instead of emitting nothing at all.
    """
    ema20 = 3771.67
    closes = [ema20 + 8.0] * 40 + [ema20 + 4.28]
    watch = watch_trend_pullback(
        snapshot(closes, bid=3775.05, ask=3775.64), features(closes, ema20=ema20), params()
    )
    assert watch.would_fire is False
    touch = next(g for g in watch.gates if g.name == "ema_touch")
    assert touch.ok is False
    assert touch.distance is not None
    assert touch.distance > params().touch_atr, (
        f"distance {touch.distance} should exceed the touch tolerance"
    )
    assert watch.blocking_gates, "the report must name what is blocking"


def test_a_complete_reclaim_fires():
    ema20 = 100.0
    closes = [112.0] * 37 + [100.5, 100.2, 100.6]
    watch = watch_trend_pullback(
        snapshot(closes, bid=100.6, ask=100.7, drift=0.2),
        features(closes, ema20=ema20, atr=8.0, drift=0.2),
        params(),
    )
    assert watch.would_fire is True
    assert watch.side == "BUY"


def test_a_bear_case_is_symmetric():
    ema20 = 100.0
    closes = [88.0] * 37 + [99.5, 99.8, 99.4]
    watch = watch_trend_pullback(
        snapshot(closes, bid=99.4, ask=99.5, drift=-0.2),
        features(closes, ema20=ema20, atr=8.0, regime="bear", drift=-0.2),
        params(),
    )
    assert watch.would_fire is True
    assert watch.side == "SELL"


def test_no_bias_means_no_setup_and_no_crash():
    ema20 = 100.0
    closes = [100.0] * 40
    watch = watch_trend_pullback(
        snapshot(closes, bid=100.0, ask=100.1),
        features(closes, ema20=ema20, regime="neutral", h1_slope=0.0),
        params(),
    )
    assert watch.would_fire is False
    assert watch.side is None


def test_summary_is_json_ready_and_carries_no_probability():
    ema20 = 3771.67
    closes = [ema20 + 8.0] * 40 + [ema20 + 4.28]
    snap = snapshot(closes, bid=3775.05, ask=3775.64)
    watch = build_market_watch(snap, features(closes, ema20=ema20, atr=8.86), None)
    out = summarise_watch(watch)
    assert out["probability"] is None
    assert out["strategies"][0]["gates"]
    assert out["regime"] == "bull"
    assert out["spread"] == pytest.approx(0.59)
    json.dumps(out)  # must be serialisable


def test_proximity_increases_as_conditions_are_met():
    ema20 = 100.0
    far = [110.0] * 40
    near = [110.0] * 37 + [100.5, 100.2, 100.6]
    a = watch_trend_pullback(
        snapshot(far, bid=110.0, ask=110.1), features(far, ema20=ema20), params()
    )
    b = watch_trend_pullback(
        snapshot(near, bid=100.6, ask=100.7, drift=0.2),
        features(near, ema20=ema20, drift=0.2),
        params(),
    )
    assert 0.0 <= a.proximity < b.proximity <= 1.0







