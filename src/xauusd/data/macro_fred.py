"""Macroeconomic intelligence via FRED/ALFRED (Priority 6 of the review).

Point-in-time by construction: values are fetched as they were published
(realtime vintage), never backfilled from the future. Every point states its
observation date, vintage, frequency and whether it is daily data that must
NOT be treated as intraday information.

Free official sources only (the owner's FRED key); no subscription.
HTTP is injectable so tests never hit the network, and the key is never logged.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Callable

from xauusd.data.providers import ProviderError

UTC = timezone.utc
BASE_URL = "https://api.stlouisfed.org/fred"

# Verified series ids (FRED). Frequencies differ and matter:
# DTWEXBGS is daily-ish broad dollar; DGS10/DFII10/DFF are daily business-day;
# CPIAUCSL is monthly.
MACRO_SERIES: dict[str, str] = {
    "usd_broad": "DTWEXBGS",
    "yield_10y": "DGS10",
    "real_yield_10y": "DFII10",
    "policy_rate": "DFF",
    "cpi": "CPIAUCSL",
}

_SERIES_META: dict[str, tuple[str, str]] = {
    "DTWEXBGS": ("US dollar broad index", "daily"),
    "DGS10": ("10-year nominal Treasury yield", "daily"),
    "DFII10": ("10-year real yield (TIPS)", "daily"),
    "DFF": ("Effective federal funds rate", "daily"),
    "CPIAUCSL": ("CPI, all urban consumers", "monthly"),
}


@dataclass(frozen=True)
class MacroPoint:
    series_id: str
    name: str
    value: float | None
    observed_at: date | None      # the economic observation date
    vintage: date | None         # date at which this value was available
    frequency: str = "daily"
    daily_not_intraday: bool = True


def default_http_get(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 - fixed https host
        return response.read().decode("utf-8")


def _request(
    api_key: str, path: str, params: dict[str, str], http_get: Callable[[str], str] | None
) -> dict:
    query = urllib.parse.urlencode({**params, "api_key": api_key, "file_type": "json"})
    url = f"{BASE_URL}/{path}?{query}"
    get = http_get or default_http_get
    try:
        return json.loads(get(url))
    except ProviderError:
        raise
    except Exception as exc:  # never include the URL (it carries the key)
        raise ProviderError(f"FRED {path} request failed: {type(exc).__name__}: {exc}") from exc


def _point(series_id: str, payload: dict) -> MacroPoint | None:
    rows = payload.get("observations") or []
    if not rows:
        return None
    row = rows[0]
    raw = row.get("value")
    value = None
    if raw not in (None, "", "."):
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = None
    name, freq = _SERIES_META.get(series_id, (series_id, "unknown"))
    if value is None:
        return None  # never invent a value for a missing observation
    observed = date.fromisoformat(str(row["date"])) if row.get("date") else None
    vintage_raw = row.get("realtime_start") or payload.get("realtime_start")
    vintage = date.fromisoformat(str(vintage_raw)) if vintage_raw else None
    return MacroPoint(
        series_id=series_id, name=name, value=value, observed_at=observed,
        vintage=vintage, frequency=freq,
    )


def fetch_latest(
    api_key: str,
    series_ids: list[str],
    *,
    http_get: Callable[[str], str] | None = None,
) -> dict[str, MacroPoint]:
    """Latest published value per series (as of now, point-in-time)."""
    out: dict[str, MacroPoint] = {}
    for sid in series_ids:
        payload = _request(api_key, "series/observations", {"series_id": sid, "sort_order": "desc", "limit": "1"}, http_get)
        point = _point(sid, payload)
        if point is not None:
            out[sid] = point
    return out


def point_in_time(
    api_key: str,
    series_id: str,
    *,
    on: date,
    http_get: Callable[[str], str] | None = None,
) -> MacroPoint | None:
    """The value as it was known on ``on`` (ALFRED vintage) - no lookahead."""
    payload = _request(
        api_key,
        "series/observations",
        {
            "series_id": series_id,
            "realtime_start": on.isoformat(),
            "realtime_end": on.isoformat(),
            "sort_order": "desc",
            "limit": "1",
        },
        http_get,
    )
    return _point(series_id, payload)


def freshness(point: MacroPoint, *, now: datetime, max_age_days: float) -> str:
    """'fresh' | 'stale: N days' | 'unavailable' - daily data is labelled as such."""
    if point.vintage is None:
        return "unavailable"
    age_days = (now.astimezone(UTC).date() - point.vintage).days
    if age_days <= max_age_days:
        return "fresh"
    return f"stale: {age_days} days old (daily data, not intraday)"