"""FRED / ALFRED economic-calendar adapter (point-in-time).

Uses the free St. Louis Fed API:
- ``/fred/release/dates`` for scheduled release dates (past and upcoming),
- ``/fred/series/observations`` with ``realtime_start/end`` for the value as
  *published* on the release date (ALFRED vintage semantics - no future data).

FRED gives dates, not exact release times, so each release carries a
documented default time (BLS/BEA 08:30 ET, FOMC 14:00 ET) converted to UTC with
``America/New_York`` DST rules. Uncertain timing therefore keeps a conservative
window rather than guessing.

HTTP is injectable: tests use recorded payload fixtures and never hit the
network. The API key is read from a local secrets file by the caller and is
never logged.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from xauusd.data.providers import CalendarRecord, ProviderError, normalize_calendar_row
from xauusd.domain import Importance, MarketEvent, utc_now

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
BASE_URL = "https://api.stlouisfed.org/fred"


@dataclass(frozen=True)
class ReleaseSpec:
    title: str
    importance: Importance
    et_time: str            # "HH:MM" in America/New_York
    series_id: str | None = None  # for point-in-time actual values (ALFRED vintage)


# Verified against /fred/releases on 2026-12-06.
DEFAULT_RELEASES: dict[int, ReleaseSpec] = {
    10: ReleaseSpec("US Consumer Price Index", Importance.HIGH, "08:30", "CPIAUCSL"),
    46: ReleaseSpec("US Producer Price Index", Importance.HIGH, "08:30", "PPIACO"),
    50: ReleaseSpec("US Employment Situation", Importance.HIGH, "08:30", "PAYEMS"),
    53: ReleaseSpec("US Gross Domestic Product", Importance.MEDIUM, "08:30", "GDP"),
    54: ReleaseSpec("US Personal Income and Outlays (PCE)", Importance.HIGH, "08:30", "PCEPI"),
    101: ReleaseSpec("FOMC Press Release", Importance.HIGH, "14:00", None),
    180: ReleaseSpec("US Unemployment Insurance Weekly Claims", Importance.MEDIUM, "08:30", "ICSA"),
}


def default_http_get(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 - fixed https host
        return response.read().decode("utf-8")


class FredCalendarProvider:
    """CalendarProvider over the FRED release schedule with ALFRED actuals."""

    def __init__(
        self,
        api_key: str,
        *,
        releases: dict[int, ReleaseSpec] | None = None,
        http_get: Callable[[str], str] | None = None,
        now_fn: Callable[[], datetime] = utc_now,
        lookback_days: int = 14,
        lookahead_days: int = 60,
        fetch_actuals: bool = True,
    ) -> None:
        if not api_key or len(api_key) < 8:
            raise ProviderError("FRED API key missing or malformed")
        self._api_key = api_key
        self._releases = dict(releases or DEFAULT_RELEASES)
        self._http_get = http_get or default_http_get
        self._now_fn = now_fn
        self._lookback = lookback_days
        self._lookahead = lookahead_days
        self._fetch_actuals = fetch_actuals

    # ------------------------------------------------------------ HTTP

    def _get_json(self, path: str, params: dict[str, str]) -> dict:
        query = urllib.parse.urlencode({**params, "api_key": self._api_key, "file_type": "json"})
        url = f"{BASE_URL}/{path}?{query}"
        try:
            raw = self._http_get(url)
            return json.loads(raw)
        except ProviderError:
            raise
        except Exception as exc:  # network, HTTP status, malformed JSON
            # Never include the URL (it carries the key) in the error.
            raise ProviderError(f"FRED request failed for {path}: {type(exc).__name__}: {exc}") from exc

    # ------------------------------------------------------------ fetch

    def release_dates(self, release_id: int, start: date, end: date) -> list[date]:
        dates: set[date] = set()
        offset = 0
        for _ in range(20):  # hard page guard
            data = self._get_json(
                "release/dates",
                {
                    "release_id": str(release_id),
                    "realtime_start": start.isoformat(),
                    "realtime_end": end.isoformat(),
                    "include_release_dates_with_no_data": "true",
                    "limit": "1000",
                    "offset": str(offset),
                    "sort_order": "asc",
                },
            )
            page = data.get("release_dates", [])
            dates.update(date.fromisoformat(str(r["date"])) for r in page)
            if len(page) < 1000:
                break
            offset += 1000
        return sorted(dates)

    def vintage_value(self, series_id: str, on: date) -> float | None:
        data = self._get_json(
            "series/observations",
            {
                "series_id": series_id,
                "realtime_start": on.isoformat(),
                "realtime_end": on.isoformat(),
                "sort_order": "desc",
                "limit": "1",
            },
        )
        for row in data.get("observations", []):
            raw = row.get("value")
            if raw in (None, "", "."):
                return None
            try:
                return float(raw)
            except (TypeError, ValueError):
                return None
        return None

    @staticmethod
    def scheduled_utc(day: date, et_time: str) -> datetime:
        hour, minute = (int(x) for x in et_time.split(":"))
        local = datetime.combine(day, time(hour, minute), tzinfo=NY)
        return local.astimezone(UTC)

    def fetch(self, now: datetime | None = None) -> list[CalendarRecord]:
        """Return calendar records in [now - lookback, now + lookahead].

        Every release is cadence-checked before being returned: a feed that
        fires implausibly often is broken, and returning its events would let a
        corrupted calendar silently gate real trading decisions.
        """
        from xauusd.data.calendar_sanity import check_release_cadence

        now = now or self._now_fn()
        start = (now - timedelta(days=self._lookback)).date()
        end = (now + timedelta(days=self._lookahead)).date()
        out: list[CalendarRecord] = []
        for release_id, spec in self._releases.items():
            dates = self.release_dates(release_id, start, end)
            check_release_cadence(
                [
                    CalendarRecord(
                        event_id=f"fred-{release_id}-{day.isoformat()}",
                        title=spec.title, currency="USD", importance=spec.importance,
                        scheduled_utc=self.scheduled_utc(day, spec.et_time),
                        source=f"fred-release-{release_id}", ingested_at=now,
                    )
                    for day in dates
                ],
                release_id=release_id,
            )
            for day in dates:
                scheduled = self.scheduled_utc(day, spec.et_time)
                actual_utc = None
                actual_value = None
                if self._fetch_actuals and spec.series_id and scheduled <= now:
                    value = self.vintage_value(spec.series_id, day)
                    if value is not None:
                        # The vintage value was published on the release date;
                        # the exact minute is unknown, so expose it no earlier
                        # than the documented scheduled time.
                        actual_utc = scheduled
                        actual_value = value
                out.append(
                    normalize_calendar_row(
                        {
                            "event_id": f"fred-{release_id}-{day.isoformat()}",
                            "title": spec.title,
                            "currency": "USD",
                            "importance": spec.importance.value,
                            "scheduled_utc": scheduled.isoformat(),
                            "actual_utc": actual_utc.isoformat() if actual_utc else None,
                            "actual_value": actual_value,
                        },
                        source=f"fred-release-{release_id}",
                        ingested_at=now,
                    )
                )
        return sorted(out, key=lambda r: r.scheduled_utc)


def calendar_records_to_market_events(records: list[CalendarRecord]) -> list[MarketEvent]:
    """Convert provider records into validated domain events (point-in-time)."""
    return [
        MarketEvent(
            event_id=r.event_id,
            title=r.title,
            currency=r.currency,
            importance=r.importance,
            scheduled_utc=r.scheduled_utc,
            actual_utc=r.actual_utc,
            actual_value=r.actual_value,
            consensus=r.consensus,
            source=r.source,
        )
        for r in records
    ]


def load_fred_key(path) -> str:
    """Read FRED_API_KEY from a local secrets file (never logged)."""
    from pathlib import Path

    from dotenv import dotenv_values

    env = dotenv_values(Path(path))
    key = str(env.get("FRED_API_KEY") or "")
    if not key:
        raise ProviderError(f"FRED_API_KEY missing from {path}")
    return key