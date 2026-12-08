"""One verified calendar source for every live entry gate.

The 2026-12-08 divergence happened because the forward test and the demo runner
read different calendars for the same risk gate: the forward test used FRED
(whose release-101 feed returns a date every day) and the demo runner used
ForexFactory. Same instrument, same gate, opposite verdicts.

This module is the single entry point both runners call, so that class of
disagreement cannot recur: one source, one validation path, one health contract.

Provenance matters as much as the events. Every ``MarketEvent`` carries its
``source``, and a failure returns an ERROR ``SourceHealth`` with no events,
which ``decision.data_blockers`` turns into ``GATE_EVENT_COVERAGE`` and blocks
entries. A calendar outage blocks trading; it never silently means "no news".

The live gate needs "is there an event in the next hour". That is a
current-week question, so the source is the public weekly schedule, which
enforces the current week structurally (``calendar_feed.parse_calendar``
rejects a stale week, a naive timestamp, or an empty high-impact set).
FRED remains the source for multi-year research windows, cadence-checked by
``calendar_sanity``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from xauusd.calendar_feed import URL, fetch_calendar
from xauusd.domain import MarketEvent, SourceHealth

CALENDAR_SOURCE_VERSION = f"forexfactory-thisweek-v1 ({URL})"
DEFAULT_CACHE_DIR = Path("var/calendar")

__all__ = [
    "CALENDAR_SOURCE_VERSION",
    "DEFAULT_CACHE_DIR",
    "load_live_calendar",
    "load_research_calendar",
]


def load_live_calendar(
    *,
    now: datetime,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    fetch=None,
) -> tuple[SourceHealth, list[MarketEvent]]:
    """The one calendar every live entry gate reads.

    Delegates to ``calendar_feed.fetch_calendar``, which owns the validation,
    the shared fetch lease, the four-minute cache and the retry backoff. A
    failure returns ``(ERROR health, [])`` - never a fabricated empty week.
    """
    health, events = fetch_calendar(Path(cache_dir), now=now, fetch=fetch)
    if health.status.name == "OK":
        health = health.model_copy(
            update={"detail": f"{health.detail or ''} | source={CALENDAR_SOURCE_VERSION}"}
        )
    return health, events


def load_research_calendar(
    *,
    now: datetime,
    days: int = 365 * 4,
    fred_key_path: Path | str = "var/secrets/fred.env",
) -> list[MarketEvent]:
    """The multi-year calendar used only by research/replay, never by a live gate.

    Cadence-checked by ``calendar_sanity``: the live FRED release-101 feed
    returns a date every day, so this raises rather than returning a corrupted
    calendar. Research code decides how to handle that; a live gate never sees it.
    """
    from xauusd.data.fred_calendar import (
        FredCalendarProvider,
        calendar_records_to_market_events,
        load_fred_key,
    )

    key = load_fred_key(fred_key_path)
    provider = FredCalendarProvider(
        key, lookback_days=days, lookahead_days=2, fetch_actuals=False
    )
    return calendar_records_to_market_events(provider.fetch(now))