"""Task 10 recovery drills: crash, clock drift, outages, disk failure,
duplicate process, stale data (PLAN.md Task 10).

Each drill exercises a real failure mode of a real component - no fakes that
only assert themselves. Journal failure must block entries; duplicate writers
must be refused; persisted state must survive a restart.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from xauusd.data.mt5_feed import Mt5Feed
from xauusd.data.providers import ProviderService, StaticProvider, gate_report
from xauusd.decision import data_blockers, decide
from xauusd.domain import (
    AccountMode,
    AccountSnapshot,
    MarketSnapshot,
    Quote,
    SourceHealth,
    SourceStatus,
    SymbolSpec,
)
from xauusd.execution.mt5 import ExecutionError
from xauusd.execution.store import ExecutionStore
from xauusd.journal import Journal
from xauusd.safety import entry_allowed, probe_journal

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def dt(mi: int = 0) -> datetime:
    return NOW + timedelta(minutes=mi)


def quote(**over) -> Quote:
    base = dict(symbol="XAUUSD", bid=4000.0, ask=4000.4, time=NOW, received_at=NOW)
    base.update(over)
    return Quote(**base)


def spec(**over) -> SymbolSpec:
    base = dict(
        symbol="XAUUSD", description="Gold", currency_profit="USD", digits=2,
        point=Decimal("0.01"), tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
        stops_level_points=0, freeze_level_points=0, trade_allowed=True,
        discovered_at=NOW,
    )
    base.update(over)
    return SymbolSpec(**base)


def account(**over) -> AccountSnapshot:
    base = dict(
        login=1, server="demo", currency="USD", mode=AccountMode.DEMO,
        balance=10000.0, equity=10000.0, margin=0.0, margin_free=10000.0,
        leverage=100, open_positions=0, pending_orders=0, snapshot_at=NOW,
    )
    base.update(over)
    return AccountSnapshot(**base)


def snapshot(**over) -> MarketSnapshot:
    base = dict(
        symbol="XAUUSD", quote=quote(), bars={}, symbol_spec=spec(),
        account=account(), source_health=[], events=[], dataset_version="drill",
        snapshot_at=NOW,
    )
    base.update(over)
    return MarketSnapshot(**base)


# ------------------------------------------------------------------ journal failure


def test_journal_failure_blocks_entries(tmp_path):
    j = Journal(tmp_path / "journal.sqlite")
    assert probe_journal(j, now=NOW).ok is True        # healthy writer
    assert entry_allowed(journal_health=probe_journal(j, now=NOW))[0] is True

    j.close()  # simulate the DB dying mid-session (disk/db failure)
    health = probe_journal(j, now=NOW)
    assert health.ok is False
    allowed, blockers = entry_allowed(journal_health=health)
    assert allowed is False
    assert "JOURNAL_UNHEALTHY" in blockers


def test_disk_write_failure_is_reported_not_swallowed(tmp_path):
    # a directory path where a file is expected -> sqlite cannot open it
    bogus = tmp_path / "not_a_file"
    bogus.mkdir()
    with pytest.raises(Exception):
        Journal(bogus)


# ------------------------------------------------------------------ duplicate process


def test_duplicate_execution_writer_is_refused(tmp_path):
    path = tmp_path / "exec.sqlite"
    a = ExecutionStore(path)
    a.claim_writer("process-a")
    b = ExecutionStore(path)
    with pytest.raises(ExecutionError, match="another execution writer"):
        b.claim_writer("process-b")
    a.release_writer("process-a")
    b.claim_writer("process-b")  # now allowed
    a.close()
    b.close()


def test_execution_state_survives_restart(tmp_path):
    path = tmp_path / "exec.sqlite"
    s1 = ExecutionStore(path)
    s1.record_intent(intent_id="i-1", symbol="XAUUSD", side="BUY", volume="0.1",
                     state="TIMEOUT", payload={"k": "v"}, created_at=NOW)
    s1.close()
    s2 = ExecutionStore(path)
    rows = s2.unresolved()
    assert len(rows) == 1 and rows[0]["state"] == "TIMEOUT"
    s2.close()


# ------------------------------------------------------------------ clock / stale data


def test_clock_drift_blocks_entries():
    future = quote(time=dt(10), received_at=dt(10))  # quote timestamp in the future
    blockers = data_blockers(snapshot(quote=future), now=NOW)
    assert any("DATA_CLOCK_DRIFT" in b for b in blockers)
    d = decide(snapshot(quote=future), __import__("xauusd.config", fromlist=["load_config"]).load_config(), now=NOW)
    assert d.action.value == "NO_TRADE"


def test_stale_quote_blocks_entries():
    stale = quote(received_at=NOW - timedelta(seconds=60), time=NOW - timedelta(seconds=60))
    blockers = data_blockers(snapshot(quote=stale), now=NOW)
    assert any("DATA_STALE_QUOTE" in b for b in blockers)


# ------------------------------------------------------------------ feed / provider outage


def test_calendar_outage_blocks_entries():
    service = ProviderService(name="calendar", kind="required",
                              provider=StaticProvider([]), max_heartbeat_minutes=5)
    # never refreshed -> missing/error
    report = gate_report([service.status(NOW)])
    assert report.blockers


def test_source_error_blocks_entries():
    snap = snapshot(source_health=[SourceHealth(name="feeds", status=SourceStatus.ERROR)])
    blockers = data_blockers(snap, now=NOW)
    assert any("DATA_SOURCE_ERROR" in b for b in blockers)


# --------------------------------------------------------------------------- spread spike


def test_spread_spike_blocks_entries():
    from xauusd.risk import spread_ok

    assert spread_ok(4000.0, 4000.4, atr=10.0) is True    # 0.4 <= 1.0
    assert spread_ok(4000.0, 4012.0, atr=10.0) is False   # 12 > 1.0 spike


# ------------------------------------------------------------------ terminal loss


def test_terminal_loss_is_fail_safe():
    from xauusd.data.mt5_feed import TerminalDisconnectedError

    class DeadMt5:
        def __init__(self) -> None:
            self.TIMEFRAME_M15 = 15
            self.shutdown_calls = 0

        def initialize(self, *a, **k):
            return False

        def last_error(self):
            return (-10005, "IPC timeout")

        def shutdown(self):
            self.shutdown_calls += 1

        def symbol_info_tick(self, s):
            return None

    feed = Mt5Feed(mt5_module=DeadMt5())
    with pytest.raises(TerminalDisconnectedError):
        feed.connect()