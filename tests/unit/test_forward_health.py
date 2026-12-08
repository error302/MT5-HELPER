"""Forward-test health reporting: observations, not exit codes."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from xauusd.forward_health import (
    Health,
    ForwardHealth,
    classify_health,
    load_health,
    save_health,
    health_summary,
)

UTC = timezone.utc
T0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)


def test_no_observations_is_not_healthy():
    """An empty tracker must not classify as healthy, and must not look like a
    successful run."""
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_market_closed(now=T0)
    assert h.classification != Health.HEALTHY
    assert h.classification == Health.MARKET_CLOSED


def test_successful_cycle_is_healthy():
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_connection_ok(now=T0)
    h.record_success(now=T0, action="WAIT")
    assert h.classification == Health.HEALTHY
    assert h.last_success_utc is not None


def test_authorization_failure_is_visible_and_not_healthy():
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_authorization_failure(now=T0)
    h.record_authorization_failure(now=T0)
    assert h.authorization_failures == 2
    assert h.classification == Health.AUTHORIZATION_FAILED
    assert h.consecutive_failures == 2


def test_stale_quote_beats_nothing_and_is_not_healthy():
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_stale_quote(now=T0)
    h.record_stale_quote(now=T0)
    assert h.stale_quotes == 2
    assert h.classification == Health.STALE_DATA


def test_repeated_failures_raise_an_alert():
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_stale_quote(now=T0)
    assert not h.alert
    h.record_stale_quote(now=T0)
    h.record_stale_quote(now=T0)
    assert h.alert, "consecutive failures must alert the operator"
    # The alarm is orthogonal to the cause: the cause is still reported.
    assert h.classification in (Health.STALE_DATA, Health.DEGRADED)
    assert h.stale_quotes == 3


def test_a_success_clears_the_failure_streak():
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_stale_quote(now=T0)
    h.record_stale_quote(now=T0)
    h.record_stale_quote(now=T0)
    assert h.alert
    h.record_connection_ok(now=T0)
    h.record_success(now=T0, action="WAIT")
    assert h.consecutive_failures == 0
    assert not h.alert
    assert h.classification == Health.HEALTHY


def test_market_closed_does_not_clear_the_streak():
    """A market-closed cycle leaves the operator with no fresh observation, so
    it must not paper over a failing harness."""
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_stale_quote(now=T0)
    h.record_market_closed(now=T0)
    assert h.consecutive_failures == 1


def test_candles_and_actions_are_counted():
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_success(now=T0, closed_candles=3, action="NO_TRADE")
    h.record_success(now=T0, closed_candles=1, action="BUY")
    h.record_success(now=T0, action="SELL")
    assert h.closed_candles == 4
    assert h.no_trade_decisions == 1
    assert h.buy_candidates == 1
    assert h.sell_candidates == 1


def test_health_roundtrips_through_disk(tmp_path):
    p = tmp_path / "health.json"
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_connection_ok(now=T0)
    h.record_success(now=T0, action="WAIT")
    save_health(h, p)
    loaded = load_health(p)
    assert loaded.completed_cycles == 1
    assert loaded.classification == Health.HEALTHY
    assert loaded.last_connection_utc == h.last_connection_utc
    assert loaded.max_consecutive_failures == h.max_consecutive_failures


def test_corrupt_health_file_does_not_crash(tmp_path):
    p = tmp_path / "health.json"
    p.write_text("{ not json", encoding="utf-8")
    h = load_health(p)
    assert isinstance(h, ForwardHealth)
    assert h.completed_cycles == 0


def test_summary_reports_the_critical_facts():
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_authorization_failure(now=T0)
    line = health_summary(h)
    assert "classification=AUTHORIZATION_FAILED" in line
    assert "auth_failures=1" in line
    assert "last_success=never" in line


def test_identity_mismatch_is_not_reported_as_healthy():
    h = ForwardHealth()
    h.record_scheduled(now=T0)
    h.record_connection_ok(now=T0)
    h.record_success(now=T0, action="WAIT")
    assert h.classification == Health.HEALTHY
    h.record_blocked(reason="ACCOUNT_IDENTITY_MISMATCH", now=T0)
    assert h.classification == Health.ACCOUNT_IDENTITY_MISMATCH


def test_exit_code_zero_never_produces_a_healthy_verdict():
    """The regression that motivated this module: exit code 0 with no recorded
    observation must not be readable as success."""
    h = ForwardHealth()
    h.scheduled_cycles = 48  # two days of scheduled cycles
    h.market_closed_cycles = 48
    h.stale_quotes = 48
    assert h.classification in (
        Health.MARKET_CLOSED,
        Health.STALE_DATA,
        Health.DEGRADED,
        Health.NO_SUCCESSFUL_CYCLES,
    ), "a run that recorded nothing usable must not report HEALTHY"