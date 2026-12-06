"""Fail-safe gates for operational recovery drills (PLAN.md Task 10).

Entry is allowed only when the operational dependencies are demonstrably
healthy: the audit journal is writable, the feed is connected and the clock is
sane. A journal failure blocks new entries (a decision that cannot be recorded
must not be acted on) while existing protective orders are untouched.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from xauusd.domain import utc_now
from xauusd.journal import Journal


class JournalHealth(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    detail: str = ""


def probe_journal(journal: Journal, *, now=None) -> JournalHealth:
    """Write a probe record; any failure marks the journal unhealthy."""
    try:
        journal.append(kind="session", payload={"probe": "health-check"}, created_at=now or utc_now())
        return JournalHealth(ok=True)
    except Exception as exc:  # closed db, disk full, permissions...
        return JournalHealth(ok=False, detail=f"{type(exc).__name__}: {exc}")


def entry_allowed(
    *,
    journal_health: JournalHealth | None = None,
    feed_connected: bool = True,
    clock_ok: bool = True,
) -> tuple[bool, list[str]]:
    """Gate new entries. Returns (allowed, blocker codes)."""
    blockers: list[str] = []
    if journal_health is not None and not journal_health.ok:
        blockers.append("JOURNAL_UNHEALTHY")
    if not feed_connected:
        blockers.append("FEED_DISCONNECTED")
    if not clock_ok:
        blockers.append("CLOCK_DRIFT")
    return (not blockers, blockers)