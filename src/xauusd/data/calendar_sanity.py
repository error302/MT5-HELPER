"""Calendar feed sanity checks.

A broken feed is dangerous in a specific way: every event it emits can look
individually plausible while the feed as a whole is nonsense. That is exactly
what happened on 2026-12-08: FRED returned a "FOMC Press Release" on every
single day for six weeks, so the forward test blocked entries every weekday
18:30-19:30 UTC and nothing downstream could distinguish it from reality.

The discriminator is the observed RATE, not the gap between any two rows.

That distinction is not theoretical. A minimum-gap rule was tried first and it
produced a false positive: the live CPI feed carries 50 releases over four
years - a perfectly normal 12.5/year - but two of those rows happen to sit
four days apart, and the gap rule rejected the whole feed. Meanwhile the broken
feed is characterised by rate: 38 events in 37 days is 375/year for a release
that publishes 8 times a year.

So: measure events per year over a window long enough to make that meaningful,
and compare it against a deliberately loose bound. Getting a per-release bound
precisely right is impossible (BEA publishes GDP as advance, second and third
estimates), so every bound here is ~4x the real cadence: it catches "one per
day" while tolerating a schedule revision.
"""

from __future__ import annotations

from datetime import datetime

from xauusd.data.providers import CalendarRecord, ProviderError

# Maximum plausible releases per 365 days, per FRED release id. Roughly 4x the
# real cadence - loose enough for a schedule change or unscheduled meeting,
# tight enough that a daily feed (375/year) is rejected everywhere.
MAX_EVENTS_PER_YEAR: dict[int, float] = {
    10: 12 * 4,     # CPI - monthly + revisions
    46: 12 * 4,     # PPI - monthly + revisions
    50: 12 * 4,     # Employment situation - monthly + revisions
    53: 12 * 4,     # GDP - quarterly with 3 estimates per quarter
    54: 12 * 4,     # PCE - monthly + revisions
    101: 8 * 4,     # FOMC statement - 8 meetings/year + unscheduled
    180: 52 * 3,    # Weekly claims - weekly (a holiday week can double up)
}
DEFAULT_MAX_EVENTS_PER_YEAR = 52 * 4
# A shorter window than this cannot support a rate estimate without wild
# extrapolation, so it is not judged rather than guessed at.
MIN_SPAN_DAYS_FOR_CHECK = 30.0


def _release_id(record: CalendarRecord) -> int | None:
    """Extract the release id from ``source`` ('fred-release-<id>')."""
    source = str(getattr(record, "source", "") or "")
    if not source.startswith("fred-release-"):
        return None
    tail = source[len("fred-release-"):]
    try:
        return int(tail)
    except ValueError:
        return None


def check_release_cadence(
    records: list[CalendarRecord],
    *,
    release_id: int | None = None,
    now: datetime | None = None,
) -> None:
    """Raise ``ProviderError`` when a release fires implausibly often.

    Unknown release ids fall back to the default bound rather than a made-up
    per-release one: an unlisted release is not evidence of a broken feed.
    """
    rid = release_id if release_id is not None else None
    if rid is None:
        for record in records:
            rid = _release_id(record)
            if rid is not None:
                break

    limit = MAX_EVENTS_PER_YEAR.get(rid, DEFAULT_MAX_EVENTS_PER_YEAR)
    dated = sorted((r for r in records if r.scheduled_utc is not None),
                   key=lambda r: r.scheduled_utc)
    if len(dated) < 2:
        return

    span_days = (dated[-1].scheduled_utc - dated[0].scheduled_utc).total_seconds() / 86400.0
    if span_days < MIN_SPAN_DAYS_FOR_CHECK:
        # Too short a window to estimate a rate; not proof of a broken feed.
        return

    events_per_year = len(dated) * 365.0 / span_days
    if events_per_year > limit:
        raise ProviderError(
            f"calendar release {rid or 'unknown'} fired {len(dated)} times in "
            f"{span_days:.0f} days ({events_per_year:.0f}/year, limit "
            f"{limit:.0f}/year); the feed is broken, not the calendar"
        )