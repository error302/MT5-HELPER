"""Priority 3 integration tests: the unified trading lifecycle.

Uses the real decision pipeline (decide -> features -> strategy -> risk), the
real exits engine and a fake broker port. No real orders. Covers: advisory
journaling, approved submission, NO TRADE never submitting, journal failure
blocking entries, suspended entries while positions keep being managed,
monotonic stop movement, giveback closure, unconfirmed broker acks, and
restart persistence.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from xauusd.config import load_config
from xauusd.domain import (
    AccountMode, AccountSnapshot, Bar, MarketSnapshot, OrderEvent, OrderStatus,
    Quote, SymbolSpec,
)
from xauusd.execution.mt5 import BrokerAck
from xauusd.journal import Journal
from xauusd.runtime import PositionView, RuntimeConfig, TradingRuntime

UTC = timezone.utc
NOW = datetime(2026, 10, 31, 12, 0, 5, tzinfo=UTC)  # Saturday 12:00 UTC (no event windows)


def dt(h: int = 12, mi: int = 0) -> datetime:
    return datetime(2026, 10, 31, h, mi, tzinfo=UTC)


# ------------------------------------------------------------------ snapshot fixtures (BUY setup)


def h1_uptrend(extra: bool = False) -> list[Bar]:
    bars = []
    t0 = datetime(2026, 10, 29, 0, 0, tzinfo=UTC)
    for i in range(60):
        if i < 24:
            c = 1998.0 + i * 0.01
        elif i < 48:
            c = 1999.0 + (i - 24) * 0.01
        else:
            c = 2000.0 + (i - 48) * (1.0 / 12)
        bars.append(Bar(symbol="XAUUSD", timeframe="H1", time=t0 + timedelta(hours=i),
                        open=c - 0.03, high=c + 0.05, low=c - 0.07, close=c, tick_volume=100, closed=True))
    if extra:
        bars.append(Bar(symbol="XAUUSD", timeframe="H1", time=t0 + timedelta(hours=60),
                        open=2000.87, high=2001.0, low=2000.8, close=2000.9, tick_volume=100, closed=True))
    return bars


def m15_with_buy_signal() -> list[Bar]:
    bars = []
    t0 = datetime(2026, 10, 31, 5, 30, tzinfo=UTC)
    for i in range(25):
        bars.append(Bar(symbol="XAUUSD", timeframe="M15", time=t0 + timedelta(minutes=15 * i),
                        open=2000.0, high=2000.5, low=1999.5, close=2000.0, tick_volume=100, closed=True))
    bars.append(Bar(symbol="XAUUSD", timeframe="M15", time=t0 + timedelta(minutes=15 * 25),
                    open=2000.0, high=2001.5, low=1999.99, close=2001.2, tick_volume=100, closed=True))
    return bars


def quote(bid: float = 2001.10, ask: float = 2001.30) -> Quote:
    return Quote(symbol="XAUUSD", bid=bid, ask=ask, time=dt(), received_at=dt())


def spec(**over) -> SymbolSpec:
    base = dict(
        symbol="XAUUSD", description="Gold", currency_profit="USD", digits=2,
        point=Decimal("0.01"), tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
        stops_level_points=0, freeze_level_points=0, trade_allowed=True,
        discovered_at=datetime(2026, 10, 30, tzinfo=UTC),
    )
    base.update(over)
    return SymbolSpec(**base)


def account(**over) -> AccountSnapshot:
    base = dict(
        login=1, server="demo", currency="USD", mode=AccountMode.DEMO,
        balance=10000.0, equity=10000.0, margin=0.0, margin_free=10000.0,
        leverage=100, open_positions=0, pending_orders=0, server_time_utc=dt(),
        snapshot_at=dt(),
    )
    base.update(over)
    return AccountSnapshot(**base)


def snapshot(*, bid: float = 2001.20, ask: float = 2001.25, at: datetime = NOW, **over) -> MarketSnapshot:
    from xauusd.domain import SourceHealth, SourceStatus

    base = dict(
        symbol="XAUUSD",
        quote=quote(bid, ask).model_copy(update={"time": at - timedelta(seconds=1), "received_at": at - timedelta(seconds=1)}),
        bars={"M15": m15_with_buy_signal(), "H1": h1_uptrend()},
        symbol_spec=spec(),
        account=account(snapshot_at=at),
        source_health=[SourceHealth(name="calendar", status=SourceStatus.OK,
                                    last_success_utc=at - timedelta(minutes=1))],
        events=[],
        dataset_version="runtime-test",
        snapshot_at=at,
    )
    base.update(over)
    return MarketSnapshot(**base)


def position(**over) -> PositionView:
    base = dict(
        ticket=501, symbol="XAUUSD", side="BUY", entry=2000.0, stop=1990.0, target=2030.0,
        lots=Decimal("0.1"), magic=0, opened_at=datetime(2026, 10, 31, 10, 0, tzinfo=UTC), profit=0.0,
    )
    base.update(over)
    return PositionView(**base)


# ------------------------------------------------------------------ fake broker port


class FakeBroker:
    def __init__(self) -> None:
        self.submitted = []
        self.modified: list[tuple] = []
        self.closed: list[tuple] = []
        self.fail_modify = False

    def submit(self, intent, account):
        self.submitted.append(intent)
        return OrderEvent(
            intent_id=intent.intent_id, ticket=1001, retcode=10009, retcode_name="DONE",
            status=OrderStatus.FILLED, requested_volume=intent.volume,
            filled_volume=intent.volume,
            avg_fill_price=Decimal(str(intent.reference_price or 4000)),
            event_time=intent.created_at,
        )

    def modify_stop(self, ticket, new_stop, *, take_profit=None):
        if self.fail_modify:
            return BrokerAck(ok=False, retcode=-3, retcode_name="NO_RESPONSE", ticket=ticket)
        self.modified.append((ticket, new_stop, take_profit))
        return BrokerAck(ok=True, retcode=10009, retcode_name="DONE", ticket=ticket)

    def close_position(self, ticket, volume=None):
        self.closed.append((ticket, volume))
        return BrokerAck(ok=True, retcode=10009, retcode_name="DONE", ticket=ticket)


@pytest.fixture()
def journal(tmp_path) -> Journal:
    j = Journal(tmp_path / "journal.sqlite")
    yield j
    j.close()


def runtime(journal: Journal, broker: FakeBroker | None = None, positions: list | None = None,
            **rc_over) -> TradingRuntime:
    rc = RuntimeConfig(**rc_over) if rc_over else RuntimeConfig()
    return TradingRuntime(
        config=load_config(),
        journal=journal,
        broker=broker,
        positions_source=(lambda: list(positions or [])) if broker is not None else None,
        runtime_config=rc,
        now_fn=lambda: NOW,
    )


# ------------------------------------------------------------------ entries


def test_advisory_runtime_journals_but_never_submits(journal: Journal):
    broker = FakeBroker()
    rt = runtime(journal, broker)  # submit_orders defaults to False
    step = rt.on_snapshot(snapshot())
    assert step.submitted is False
    assert broker.submitted == []
    assert journal.count(kind="decision") == 1


def test_submit_orders_sends_approved_intent(journal: Journal):
    broker = FakeBroker()
    rt = runtime(journal, broker, submit_orders=True)
    step = rt.on_snapshot(snapshot())
    assert step.action == "BUY"
    assert step.submitted is True
    assert len(broker.submitted) == 1
    intent = broker.submitted[0]
    assert intent.stop_loss > 0
    assert intent.take_profit > intent.reference_price
    assert journal.count(kind="order_event") == 1


def test_no_trade_never_submits(journal: Journal):
    broker = FakeBroker()
    rt = runtime(journal, broker, submit_orders=True)
    # empty bars -> insufficient warmup -> NO_TRADE
    step = rt.on_snapshot(snapshot(bars={}))
    assert step.action == "NO_TRADE"
    assert broker.submitted == []


def test_journal_failure_blocks_entries(journal: Journal):
    broker = FakeBroker()
    rt = runtime(journal, broker, submit_orders=True)
    journal.close()
    step = rt.on_snapshot(snapshot())
    assert broker.submitted == [], "an unrecordable decision must never be executed"
    assert "JOURNAL_UNHEALTHY" in step.blockers


# ------------------------------------------------------------------ position management


def test_suspended_entries_still_manage_positions(journal: Journal):
    broker = FakeBroker()
    pos = position()
    rt = runtime(journal, broker, positions=[pos], submit_orders=True)
    rt.suspend_entries("operator kill switch")
    # price at +1.2R -> break-even/trailing must still act on the OPEN position
    step = rt.on_snapshot(snapshot(bid=2012.0, ask=2012.2))
    assert broker.submitted == [], "no new entries while suspended"
    assert broker.modified, "existing positions must keep being managed"
    assert step.exit_action is not None


def test_stop_moves_are_monotonic(journal: Journal):
    broker = FakeBroker()
    rt = runtime(journal, broker, positions=[position()])
    rt.on_snapshot(snapshot(bid=2012.0, ask=2012.2))
    first = broker.modified[-1][1]
    assert first >= 1990.0
    # a pullback must never lower the stop again
    rt.on_snapshot(snapshot(bid=2005.0, ask=2005.2, at=NOW + timedelta(minutes=15)))
    assert all(m[1] >= first for m in broker.modified)


def test_giveback_closes_the_position(journal: Journal):
    broker = FakeBroker()
    rt = runtime(journal, broker, positions=[position()])
    rt.on_snapshot(snapshot(bid=2020.0, ask=2020.2))                      # peak ~+2R
    rt.on_snapshot(snapshot(bid=2012.0, ask=2012.2, at=NOW + timedelta(minutes=15)))  # 40% giveback
    assert broker.closed, "giveback beyond the threshold must close"
    assert broker.closed[-1][0] == 501


def test_unconfirmed_modification_is_reported_not_retried(journal: Journal):
    broker = FakeBroker()
    broker.fail_modify = True
    rt = runtime(journal, broker, positions=[position()])
    step = rt.on_snapshot(snapshot(bid=2012.0, ask=2012.2))
    assert step.exit_action == "MOVE_STOP_LOSS"
    events = journal.query(kind="stop_change")
    assert len(events) == 1 and events[0]["payload"]["ok"] is False
    # state keeps the OLD protective stop; nothing claims the new one is active
    assert rt._tracking[501].stop == 1990.0


def test_restart_preserves_exit_tracking(journal: Journal, tmp_path):
    state = tmp_path / "runtime_state.json"
    broker = FakeBroker()
    rc = RuntimeConfig()
    rt1 = TradingRuntime(
        config=load_config(), journal=journal, broker=broker,
        positions_source=lambda: [position()], runtime_config=rc,
        state_path=state, now_fn=lambda: NOW,
    )
    rt1.on_snapshot(snapshot(bid=2020.0, ask=2020.2))  # sets the peak

    broker2 = FakeBroker()
    rt2 = TradingRuntime(
        config=load_config(), journal=journal, broker=broker2,
        positions_source=lambda: [position()], runtime_config=rc,
        state_path=state, now_fn=lambda: NOW,
    )
    # after restart, the pullback must still be recognised as a giveback
    rt2.on_snapshot(snapshot(bid=2012.0, ask=2012.2, at=NOW + timedelta(minutes=15)))
    assert broker2.closed, "peak profit must survive the restart"