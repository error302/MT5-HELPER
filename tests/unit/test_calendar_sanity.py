"""Calendar feed sanity checks: a calendar that fires every day is a broken feed.

The 2026-12-08 incident was caused by FRED returning a "FOMC Press Release"
on every single day for six weeks, which blocked forward-test entries every
weekday 18:30-19:30 UTC. Nothing downstream could tell, because each event
looked individually valid.

These tests pin the density check that would have caught it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from xauusd.data.fred_calendar import FredCalendarProvider
from xauusd.data.providers import CalendarRecord, ProviderError
from xauusd.domain import Importance

UTC = timezone.utc
T0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def _record(event_id: str, title: str, when: datetime, *, source: str,
            importance=Importance.HIGH) -> CalendarRecord:
    return CalendarRecord(
        event_id=event_id, title=title, currency="USD", importance=importance,
        scheduled_utc=when, source=source, ingested_at=T0,
    )


def daily_records(title: str, days: int = 38, start: datetime = T0) -> list[CalendarRecord]:
    """The exact shape that caused the incident: one event per day."""
    return [
        _record(f"fred-101-{i}", title, start + timedelta(days=i), source="fred-release-101")
        for i in range(days)
    ]


def test_daily_fomc_release_is_rejected_as_a_broken_feed():
    """A 1-day gap repeated 38 times is impossible for an 8x/year release."""
    from xauusd.data.calendar_sanity import check_release_cadence

    with pytest.raises(ProviderError, match="feed is broken"):
        check_release_cadence(daily_records("FOMC Press Release"), release_id=101)


def test_gdp_multiple_estimates_in_a_month_are_accepted():
    """BEA publishes advance/second/third estimates, so two GDP rows inside a
    month is legitimate and must not be rejected."""
    from xauusd.data.calendar_sanity import check_release_cadence

    records = [
        _record("fred-53-advance", "US Gross Domestic Product",
                datetime(2026, 10, 29, 12, 30, tzinfo=UTC), source="fred-release-53"),
        _record("fred-53-second", "US Gross Domestic Product",
                datetime(2026, 11, 25, 14, 30, tzinfo=UTC), source="fred-release-53"),
    ]
    assert check_release_cadence(records, release_id=53) is None


def test_real_fomc_cadence_is_accepted():
    """Actual FOMC dates (roughly every 6 weeks) must pass."""
    from xauusd.data.calendar_sanity import check_release_cadence

    dates = [datetime(2026, 10, 28, 18, 0, tzinfo=UTC) + timedelta(weeks=6, hours=3) * i
             for i in range(3)]
    records = [
        _record(f"fred-101-{i}", "FOMC Press Release", d, source="fred-release-101")
        for i, d in enumerate(dates)
    ]
    assert check_release_cadence(records, release_id=101) is None


def test_monthly_release_is_accepted():
    from xauusd.data.calendar_sanity import check_release_cadence

    records = [
        _record(f"fred-50-{i}", "US Employment Situation",
                datetime(2026, m, 2, 13, 30, tzinfo=UTC), source="fred-release-50")
        for i, m in enumerate((9, 10, 11, 12), start=1)
    ]
    assert check_release_cadence(records, release_id=50) is None


def test_weekly_release_is_accepted():
    from xauusd.data.calendar_sanity import check_release_cadence

    records = [
        _record(f"fred-180-{i}", "US Unemployment Insurance Weekly Claims",
                datetime(2026, 12, 3, 13, 30, tzinfo=UTC) + timedelta(weeks=i),
                source="fred-release-180")
        for i in range(6)
    ]
    assert check_release_cadence(records, release_id=180) is None


def test_too_short_a_window_proves_nothing():
    """Two events close together inside a few days is not evidence of a broken
    feed; the check requires enough spacing to judge."""
    from xauusd.data.calendar_sanity import check_release_cadence

    records = [
        _record("101-a", "FOMC Press Release", datetime(2026, 12, 1, tzinfo=UTC), source="fred-release-101"),
        _record("101-b", "FOMC Press Release", datetime(2026, 12, 2, tzinfo=UTC), source="fred-release-101"),
    ]
    assert check_release_cadence(records, release_id=101) is None


def test_sparse_feed_is_not_rejected_for_one_short_gap():
    """Regression guard: a healthy monthly feed must not be rejected because two
    of its rows happen to sit four days apart.

    The live CPI feed carries 50 releases over four years (12.5/year, normal)
    with one pair 4 days apart. A minimum-gap rule rejected that entire feed;
    this test pins the rate-based rule that accepts it.
    """
    from xauusd.data.calendar_sanity import check_release_cadence

    records = [
        _record("10-a", "US Consumer Price Index",
                datetime(2026, 1, 14, 13, 30, tzinfo=UTC), source="fred-release-10"),
        _record("10-b", "US Consumer Price Index",
                datetime(2026, 1, 18, 13, 30, tzinfo=UTC), source="fred-release-10"),
        _record("10-c", "US Consumer Price Index",
                datetime(2026, 2, 12, 13, 30, tzinfo=UTC), source="fred-release-10"),
        _record("10-d", "US Consumer Price Index",
                datetime(2026, 3, 12, 13, 30, tzinfo=UTC), source="fred-release-10"),
    ]
    assert check_release_cadence(records, release_id=10) is None


def test_unknown_release_uses_the_default_gap_not_a_guess():
    """An unlisted release id must not be blocked by a made-up bound, but the
    default minimum gap still applies once there is enough evidence."""
    from xauusd.data.calendar_sanity import check_release_cadence

    spaced = [
        _record("999-a", "Whatever", datetime(2026, 12, 1, tzinfo=UTC), source="fred-release-999"),
        _record("999-b", "Whatever", datetime(2026, 12, 8, tzinfo=UTC), source="fred-release-999"),
        _record("999-c", "Whatever", datetime(2026, 12, 15, tzinfo=UTC), source="fred-release-999"),
        _record("999-d", "Whatever", datetime(2026, 12, 22, tzinfo=UTC), source="fred-release-999"),
        _record("999-e", "Whatever", datetime(2026, 12, 29, tzinfo=UTC), source="fred-release-999"),
    ]
    assert check_release_cadence(spaced, release_id=999) is None


class _DailyFred(FredCalendarProvider):
    """A FRED stub that returns a FOMC date every day - the incident shape."""

    def release_dates(self, release_id, start, end):
        if release_id == 101:
            day = start
            out = []
            while day <= end:
                out.append(day)
                day += timedelta(days=1)
            return out
        return []


def test_provider_rejects_a_daily_feed_before_returning_events():
    """End to end: the provider must refuse a daily-FOMC payload rather than
    hand the events to the gate."""
    provider = _DailyFred("k" * 32, http_get=lambda url: "")
    with pytest.raises(ProviderError, match="feed is broken"):
        provider.fetch(now=T0)


def test_provider_accepts_a_well_spaced_feed():
    """A normal feed must still fetch without being blocked by the check."""
    class _NormalFred(FredCalendarProvider):
        def release_dates(self, release_id, start, end):
            if release_id == 101:
                day = datetime(2026, 10, 28).date()
                return [day + timedelta(weeks=6 * i) for i in range(3)
                        if start <= day + timedelta(weeks=6 * i) <= end]
            return []

    provider = _NormalFred("k" * 32, http_get=lambda url: "")
    records = provider.fetch(now=T0)
    assert records, "a well-spaced feed must return its events"
    assert all("FOMC" in r.title for r in records)
