"""One calendar source for every live entry gate.

The 2026-12-08 divergence happened because the forward test and the demo runner
read different calendars for the same risk gate: the forward test used FRED
(whose release-101 feed returns a date every day) and the demo runner used
ForexFactory. Same instrument, same gate, opposite verdicts.

These tests pin the shared source and its provenance so the two paths cannot
disagree again.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from xauusd.data.calendar_source import (
    CALENDAR_SOURCE_VERSION,
    load_live_calendar,
)
from xauusd.calendar_feed import URL
from xauusd.domain import SourceStatus

import json

UTC = timezone.utc
NOW = datetime(2026, 12, 8, 18, 0, tzinfo=UTC)


def test_both_live_paths_get_the_same_events(tmp_path):
    """The forward test and the demo runner must observe one calendar."""
    health_a, events_a = load_live_calendar(now=NOW, cache_dir=tmp_path)
    health_b, events_b = load_live_calendar(now=NOW, cache_dir=tmp_path)
    assert [e.event_id for e in events_a] == [e.event_id for e in events_b]
    assert health_a.status is health_b.status



def _boom(url):
    raise OSError("no network in tests")


def _fetch_rows(rows):
    return lambda url: list(rows)

WEEK_ROWS = [
    # Dec 8 2026 is a Tuesday; the FF week starts Sunday Dec 6.
    {"title": "FOMC Statement", "country": "USD", "impact": "High",
     "date": "2026-12-09T14:00:00-05:00"},
    {"title": "FOMC Press Conference", "country": "USD", "impact": "High",
     "date": "2026-12-09T14:30:00-05:00"},
    {"title": "Core CPI m/m", "country": "USD", "impact": "High",
     "date": "2026-12-10T08:30:00-05:00"},
    {"title": "Unemployment Claims", "country": "USD", "impact": "Medium",
     "date": "2026-12-10T08:30:00-05:00"},
    {"title": "ECB Press Conference", "country": "EUR", "impact": "Medium",
     "date": "2026-12-11T08:30:00-05:00"},
]


def _boom(url):
    raise OSError("no network in tests")


def _fetch_rows(rows):
    return lambda url: list(rows)


def test_events_carry_provenance(tmp_path):
    """Every event must name its source so a future disagreement is diagnosable
    from the journal alone."""
    health, events = load_live_calendar(
        now=NOW, cache_dir=tmp_path, fetch=_fetch_rows(WEEK_ROWS)
    )
    assert health.status is SourceStatus.OK, health.detail
    assert events, "a healthy calendar must return events"
    # Only high-impact USD rows enter the gate.
    assert {e.title for e in events} == {"FOMC Statement", "FOMC Press Conference", "Core CPI m/m"}
    for event in events:
        assert event.source, f"event {event.event_id} has no provenance"
        assert event.source == URL, "the live gate uses one source"


def test_source_version_is_reported_in_health(tmp_path):
    """The health line names the source so a log line alone shows provenance."""
    health, _ = load_live_calendar(
        now=NOW, cache_dir=tmp_path, fetch=_fetch_rows(WEEK_ROWS)
    )
    assert CALENDAR_SOURCE_VERSION.split(" ")[0] in (health.detail or "")


def test_source_is_documented():
    """The source version is part of the contract, not an accident."""
    assert CALENDAR_SOURCE_VERSION.startswith("forexfactory-")
    assert "thisweek" in CALENDAR_SOURCE_VERSION


def _boom(url):
    raise OSError("no network in tests")


def test_stale_cache_is_not_accepted_as_coverage(tmp_path):
    """A stale cache must never be treated as fresh coverage: if it cannot be
    refreshed, the gate must refuse rather than trust week-old news."""
    payload = {
        "source": URL, "fetched_at": (NOW - timedelta(days=9)).isoformat(),
        "sha256": "x", "rows": [{"date": (NOW - timedelta(days=9)).isoformat(),
                                 "country": "USD", "impact": "High", "title": "Old event"}],
    }
    (tmp_path / "weekly.json").write_text(json.dumps(payload), encoding="utf-8")
    health, events = load_live_calendar(now=NOW, cache_dir=tmp_path, fetch=_boom)
    assert events == []
    assert health.status is SourceStatus.ERROR
    assert "coverage unavailable" in (health.detail or "").lower()


def test_failure_returns_error_health_which_blocks_entries(tmp_path):
    """An unavailable calendar must return ERROR health, which the decision
    pipeline turns into GATE_EVENT_COVERAGE."""
    from xauusd.decision import decide
    from xauusd.config import load_config
    from xauusd.risk import RiskState
    from xauusd.domain import SourceHealth

    health, events = load_live_calendar(
        now=NOW, cache_dir=tmp_path, fetch=_boom
    )
    assert events == []
    assert health.status is SourceStatus.ERROR
    # and the pipeline blocks on that health
    import runpy

    builders = runpy.run_path(str(Path(__file__).parents[1] / "unit" / "test_risk.py"))
    quote = builders["make_quote"](time=NOW, received_at=NOW)
    snapshot = builders["make_snapshot"](
        quote=quote, snapshot_at=NOW, source_health=[health], events=[]
    )
    d = decide(snapshot, load_config(), now=NOW,
               risk_state=RiskState(broker_day="2026-12-08"), conversion_rate=None)
    assert any("GATE_EVENT_COVERAGE" in b for b in d.blockers), d.blockers


def test_forward_and_demo_paths_are_the_same_function():
    """The unification is structural: both runners import this one function."""
    forward = (Path(__file__).resolve().parents[2] / "scripts" / "run_forward_test.py").read_text(
        encoding="utf-8"
    )
    demo = (Path(__file__).resolve().parents[2] / "scripts" / "run_demo.py").read_text(
        encoding="utf-8"
    )
    for name, text in (("run_forward_test", forward), ("run_demo", demo)):
        assert "load_live_calendar" in text, f"{name} still uses a private calendar path"
        assert "_calendar_events(now)" not in text, f"{name} still has its own FRED path"





