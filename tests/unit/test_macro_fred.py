"""Priority 6 tests: macro intelligence via FRED/ALFRED.

Daily macro observations must never masquerade as intraday data: every point
carries its observation date, vintage, frequency label and a staleness
assessment. Missing or unavailable data is labelled, never invented.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pytest

from xauusd.data.macro_fred import (
    MACRO_SERIES,
    MacroPoint,
    fetch_latest,
    freshness,
    point_in_time,
)

UTC = timezone.utc
KEY = "test-key"

OBS_PAYLOAD = {
    "realtime_start": "2026-12-06",
    "realtime_end": "2026-12-06",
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
        {"realtime_start": "2026-12-06", "realtime_end": "2026-12-06",
         "date": "2026-12-04", "value": "4.12"}
    ],
}


def fake_http(url: str) -> str:
    assert "api.stlouisfed.org" in url
    return json.dumps(OBS_PAYLOAD)


def test_known_series_inventory():
    assert MACRO_SERIES["usd_broad"] == "DTWEXBGS"
    assert MACRO_SERIES["yield_10y"] == "DGS10"
    assert MACRO_SERIES["real_yield_10y"] == "DFII10"
    assert MACRO_SERIES["policy_rate"] == "DFF"


def test_fetch_latest_parses_point():
    points = fetch_latest(KEY, ["DGS10"], http_get=fake_http)
    p = points["DGS10"]
    assert isinstance(p, MacroPoint)
    assert p.value == pytest.approx(4.12)
    assert p.observed_at == date(2026, 12, 4)
    assert p.vintage == date(2026, 12, 6), "records when the value became available"
    assert p.frequency == "daily"
    assert p.daily_not_intraday is True


def test_point_in_time_uses_vintage_parameters():
    seen: list[str] = []

    def http(url: str) -> str:
        seen.append(url)
        return json.dumps(OBS_PAYLOAD)

    p = point_in_time(KEY, "DGS10", on=date(2026, 11, 15), http_get=http)
    assert p is not None and p.value == pytest.approx(4.12)
    assert "realtime_start=2026-11-15" in seen[0]
    assert "realtime_end=2026-11-15" in seen[0]


def test_missing_value_is_none_not_invented():
    payload = dict(OBS_PAYLOAD)
    payload["observations"] = [{"date": "2026-12-04", "value": "."}]
    p = point_in_time(KEY, "DGS10", on=date(2026, 12, 6), http_get=lambda url: json.dumps(payload))
    assert p is None


def test_empty_observations_returns_none():
    payload = dict(OBS_PAYLOAD)
    payload["observations"] = []
    assert point_in_time(KEY, "DGS10", on=date(2026, 12, 6), http_get=lambda url: json.dumps(payload)) is None


def test_http_failure_raises_provider_error():
    from xauusd.data.providers import ProviderError

    def boom(url: str) -> str:
        raise OSError("network down")

    with pytest.raises(ProviderError):
        fetch_latest(KEY, ["DGS10"], http_get=boom)


def test_key_never_appears_in_error():
    from xauusd.data.providers import ProviderError

    def boom(url: str) -> str:
        raise OSError("network down")

    with pytest.raises(ProviderError) as excinfo:
        fetch_latest(KEY, ["DGS10"], http_get=boom)
    assert KEY not in str(excinfo.value)


def test_freshness_labels_staleness():
    p = MacroPoint(
        series_id="DGS10", name="10y", value=4.12, observed_at=date(2026, 12, 1),
        vintage=date(2026, 12, 2), frequency="daily",
    )
    as_of = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    assert freshness(p, now=as_of, max_age_days=5) == "fresh"
    stale = freshness(p, now=as_of, max_age_days=2)
    assert stale.startswith("stale")


def test_freshness_unknown_when_no_vintage():
    p = MacroPoint(series_id="DGS10", name="10y", value=None, observed_at=None,
                   vintage=None, frequency="daily")
    assert freshness(p, now=datetime(2026, 12, 6, tzinfo=UTC), max_age_days=5) == "unavailable"