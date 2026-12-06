"""FRED calendar adapter tests - recorded payload fixtures, never the network."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pytest

from xauusd.data.fred_calendar import DEFAULT_RELEASES, FredCalendarProvider, ReleaseSpec
from xauusd.data.providers import CalendarService, ProviderError, gate_report
from xauusd.domain import Importance

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
KEY = "test-key-0000"

# Recorded response shapes from the live FRED API (key removed).
FIXTURES = {
    "release/dates": {
        "realtime_start": "2026-11-22",
        "realtime_end": "2027-02-04",
        "order_by": "release_date",
        "sort_order": "asc",
        "count": 2,
        "offset": 0,
        "limit": 1000,
        "release_dates": [
            {"release_id": 10, "date": "2026-12-10"},
            {"release_id": 10, "date": "2027-01-13"},
        ],
    },
    "series/observations": {
        "realtime_start": "2026-12-10",
        "realtime_end": "2026-12-10",
        "observation_start": "1600-01-01",
        "observation_end": "9999-12-31",
        "units": "lin",
        "output_type": 1,
        "file_type": "json",
        "order_by": "observation_date",
        "sort_order": "desc",
        "count": 1,
        "offset": 0,
        "limit": 1,
        "observations": [
            {"realtime_start": "2026-12-10", "realtime_end": "2026-12-10",
             "date": "2026-11-01", "value": "332.1"}
        ],
    },
}


def fake_http(url: str) -> str:
    if "/release/dates" in url:
        return json.dumps(FIXTURES["release/dates"])
    if "/series/observations" in url:
        return json.dumps(FIXTURES["series/observations"])
    raise AssertionError(f"unexpected URL path in test: {url.split('?')[0]}")


def provider(**over) -> FredCalendarProvider:
    base = dict(
        releases={10: ReleaseSpec("US CPI", Importance.HIGH, "08:30", "CPIAUCSL")},
        http_get=fake_http,
        now_fn=lambda: NOW,
        lookback_days=14,
        lookahead_days=60,
    )
    base.update(over)
    return FredCalendarProvider(KEY, **base)


# ------------------------------------------------------------------ key handling


def test_missing_key_rejected():
    with pytest.raises(ProviderError):
        FredCalendarProvider("")


def test_key_never_appears_in_errors():
    def boom(url: str) -> str:
        raise OSError("connection reset")

    p = provider(http_get=boom)
    with pytest.raises(ProviderError) as excinfo:
        p.fetch(NOW)
    assert KEY not in str(excinfo.value)
    assert "api_key" not in str(excinfo.value)


# ------------------------------------------------------------------ parsing


def test_fetch_parses_release_dates():
    records = provider().fetch(NOW)
    assert [r.event_id for r in records] == ["fred-10-2026-12-10", "fred-10-2027-01-13"]
    assert all(r.title == "US CPI" for r in records)
    assert all(r.importance is Importance.HIGH for r in records)
    assert all(r.source == "fred-release-10" for r in records)


def test_dst_aware_release_times():
    # 08:30 America/New_York: EST in December, EDT in July.
    assert FredCalendarProvider.scheduled_utc(date(2026, 12, 10), "08:30") == datetime(
        2026, 12, 10, 13, 30, tzinfo=UTC
    )
    assert FredCalendarProvider.scheduled_utc(date(2026, 7, 15), "08:30") == datetime(
        2026, 7, 15, 12, 30, tzinfo=UTC
    )
    assert FredCalendarProvider.scheduled_utc(date(2026, 12, 9), "14:00") == datetime(
        2026, 12, 9, 19, 0, tzinfo=UTC
    )


def test_actual_only_after_release_with_vintage():
    records = provider().fetch(NOW)
    first = records[0]  # 2026-12-10 is in the future relative to NOW
    assert first.actual_value is None and first.actual_utc is None

    later = NOW.replace(month=12, day=11)
    records = provider(now_fn=lambda: later).fetch(later)
    released = next(r for r in records if r.event_id == "fred-10-2026-12-10")
    assert released.actual_value == pytest.approx(332.1)
    assert released.actual_utc == released.scheduled_utc


def test_actual_missing_dot_value_is_none():
    def http(url: str) -> str:
        if "/release/dates" in url:
            return json.dumps(FIXTURES["release/dates"])
        payload = dict(FIXTURES["series/observations"])
        payload["observations"] = [{"date": "2026-11-01", "value": "."}]
        return json.dumps(payload)

    later = datetime(2026, 12, 11, tzinfo=UTC)
    records = provider(http_get=http, now_fn=lambda: later).fetch(later)
    assert all(r.actual_value is None for r in records)


def test_release_without_series_has_no_actual():
    p = provider(releases={101: ReleaseSpec("FOMC Press Release", Importance.HIGH, "14:00", None)})
    later = datetime(2027, 1, 1, tzinfo=UTC)
    records = p.fetch(later)
    assert records and all(r.actual_value is None for r in records)


def test_http_failure_raises_provider_error():
    def boom(url: str) -> str:
        raise OSError("network down")

    with pytest.raises(ProviderError):
        provider(http_get=boom).fetch(NOW)


def test_malformed_json_raises_provider_error():
    with pytest.raises(ProviderError):
        provider(http_get=lambda url: "not json").fetch(NOW)


# ------------------------------------------------------------------ integration with the gate


def test_calendar_service_heartbeat_with_fred():
    service = CalendarService(provider(), max_heartbeat_minutes=5, now_fn=lambda: NOW)
    service.refresh(NOW)
    assert gate_report([service.status(NOW)]).blockers == []
    stale = NOW.replace(hour=13)  # > 5 minutes without a refresh
    report = gate_report([service.status(stale)])
    assert any("GATE_EVENT_COVERAGE" in b for b in report.blockers)


def test_release_dates_paginate_past_the_api_limit():
    """The FRED dates endpoint caps at 1000 rows per page: pages must be followed."""
    page1 = {"release_dates": [{"release_id": 101, "date": f"2026-{m:02d}-{d:02d}"}
                               for m in range(1, 13) for d in range(1, 29)]}  # 336 rows
    rows = [{"release_id": 101, "date": f"2027-01-{d:02d}"} for d in range(1, 29)]
    page2 = {"release_dates": rows}
    calls = {"n": 0}

    def http(url: str) -> str:
        calls["n"] += 1
        # first page is padded to exactly 1000 rows to simulate a full page
        if calls["n"] == 1:
            padded = {"release_dates": page1["release_dates"] * 3}  # 1008 -> trimmed below
            padded["release_dates"] = padded["release_dates"][:1000]
            return json.dumps(padded)
        return json.dumps(page2)

    p = provider(http_get=http)
    dates = p.release_dates(101, date(2026, 1, 1), date(2027, 2, 1))
    assert calls["n"] == 2, "a full page must be followed by the next offset"
    assert date(2027, 1, 5) in dates


def test_default_releases_cover_plan_events():
    titles = " ".join(spec.title for spec in DEFAULT_RELEASES.values()).lower()
    for needle in ("consumer price", "employment situation", "personal income", "producer price", "fomc"):
        assert needle in titles