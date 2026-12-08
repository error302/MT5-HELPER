"""Pending-order entry simulation: limit fills, stop fills, expiry and costs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from xauusd.domain import EntryType, Side
from xauusd.pending_entries import compare_entry_styles, simulate_pending, summarize_pending
from tests.replay.test_broker_day_reset import multi_day_series

UTC = timezone.utc
T0 = datetime(2026, 1, 5, tzinfo=UTC)


def test_buy_limit_only_fills_if_price_comes_back():
    bars = multi_day_series(business_days=2, warmup_days=1)
    # A limit far below the market should never fill in a rising series.
    far = simulate_pending(
        side=Side.BUY, entry_type=EntryType.LIMIT, entry_level=1990.0,
        stop=1989.0, target=2100.0, decision_time=bars[50].time,
        expiry=bars[50].time + timedelta(hours=1), bars=bars, spread=0.02,
    )
    assert far.filled is False
    assert far.bars_to_fill == -1


def test_limit_at_market_fills_immediately():
    bars = multi_day_series(business_days=2, warmup_days=1)
    when = bars[50].time
    level = bars[50].close
    filled = simulate_pending(
        side=Side.BUY, entry_type=EntryType.LIMIT, entry_level=level,
        stop=level - 1.0, target=level + 3.0, decision_time=when,
        expiry=when + timedelta(hours=1), bars=bars, spread=0.02,
    )
    assert filled.filled is True


def test_stop_entry_waits_for_a_breakout():
    bars = multi_day_series(business_days=2, warmup_days=1)
    when = bars[50].time
    # A stop far above the current price in a gently rising series may or may not
    # fill, but it must never fill before the level is reached.
    far = simulate_pending(
        side=Side.BUY, entry_type=EntryType.STOP, entry_level=99999.0,
        stop=99990.0, target=100000.0, decision_time=when,
        expiry=when + timedelta(hours=1), bars=bars, spread=0.02,
    )
    assert far.filled is False


def test_expiry_cancels_an_unfilled_order():
    bars = multi_day_series(business_days=3, warmup_days=1)
    when = bars[50].time
    outcome = simulate_pending(
        side=Side.BUY, entry_type=EntryType.LIMIT, entry_level=1990.0,
        stop=1989.0, target=2100.0, decision_time=when,
        expiry=when + timedelta(minutes=30), bars=bars, spread=0.02,
    )
    assert outcome.filled is False


def test_buy_stop_fills_at_trigger_level_not_bar_open():
    """A stop order rests at its level; a bar that opens below it and trades up
    through it must fill at the level, never at the cheaper opening print."""
    from xauusd.domain import Bar

    bars = [
        Bar(symbol="XAUUSD", timeframe="M15", time=T0, open=1990.0, high=1991.0,
            low=1989.0, close=1990.5, tick_volume=100, closed=True),
        Bar(symbol="XAUUSD", timeframe="M15", time=T0 + timedelta(minutes=15),
            open=1999.0, high=2001.0, low=1998.5, close=2000.5,
            tick_volume=100, closed=True),
        Bar(symbol="XAUUSD", timeframe="M15", time=T0 + timedelta(minutes=30),
            open=2000.5, high=2002.0, low=2000.0, close=2001.0,
            tick_volume=100, closed=True),
    ]
    outcome = simulate_pending(
        side=Side.BUY, entry_type=EntryType.STOP, entry_level=2000.0,
        stop=1990.0, target=2010.0, decision_time=T0,
        expiry=T0 + timedelta(hours=1), bars=bars, spread=0.0,
    )
    assert outcome.filled is True
    assert outcome.entry_price == pytest.approx(2000.0)


def test_sell_stop_fills_at_trigger_level_not_bar_open():
    from xauusd.domain import Bar

    bars = [
        Bar(symbol="XAUUSD", timeframe="M15", time=T0, open=2010.0, high=2011.0,
            low=2009.0, close=2009.5, tick_volume=100, closed=True),
        Bar(symbol="XAUUSD", timeframe="M15", time=T0 + timedelta(minutes=15),
            open=2001.0, high=2001.5, low=1999.0, close=1999.5,
            tick_volume=100, closed=True),
    ]
    outcome = simulate_pending(
        side=Side.SELL, entry_type=EntryType.STOP, entry_level=2000.0,
        stop=2010.0, target=1990.0, decision_time=T0,
        expiry=T0 + timedelta(hours=1), bars=bars, spread=0.0,
    )
    assert outcome.filled is True
    assert outcome.entry_price == pytest.approx(2000.0)


def test_summary_reports_fill_rate_and_expectancy():
    bars = multi_day_series(business_days=3, warmup_days=1)
    when = bars[60].time
    level = bars[60].close
    outcomes = [
        simulate_pending(
            side=Side.BUY, entry_type=EntryType.LIMIT, entry_level=level,
            stop=level - 1.0, target=level + 3.0, decision_time=when,
            expiry=when + timedelta(hours=2), bars=bars, spread=0.02,
        ),
        simulate_pending(
            side=Side.BUY, entry_type=EntryType.LIMIT, entry_level=1990.0,
            stop=1989.0, target=2100.0, decision_time=when,
            expiry=when + timedelta(hours=2), bars=bars, spread=0.02,
        ),
    ]
    stats = summarize_pending(outcomes)
    assert stats["candidates"] == 2
    assert stats["fill_rate"] == 0.5, "one fills, one expires"
    assert stats["expectancy"] is not None


def test_comparison_holds_everything_else_fixed():
    bars = multi_day_series(business_days=3, warmup_days=1)
    when = bars[60].time
    level = bars[60].close
    cands = [
        {
            "side": "BUY", "entry": level, "stop": level - 1.0, "target": level + 3.0,
            "time": when, "expiry": when + timedelta(hours=2),
            "limit_level": level, "stop_level": level,
        }
    ]
    comparison = compare_entry_styles(candidates=cands, bars=bars, spread=0.02)
    assert set(comparison) == {"market", "limit", "stop"}
    for stats in comparison.values():
        assert stats["candidates"] == 1
