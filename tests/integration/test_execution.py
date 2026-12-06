"""Task 9 tests: execution, protective stops, reconciliation (PLAN.md Task 9).

No real orders: every broker call goes through a recording FakeMt5. Covered:
wrong account, unprotected entry, preflight rejection, confirmed fill,
timeout = unknown state (never resubmit), late fill adopted by reconciliation,
partial fills, restart discovers prior intents, single-writer enforcement,
kill switch cancels bot pendings while preserving protective exits.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from xauusd.domain import (
    AccountMode,
    AccountSnapshot,
    EntryType,
    OrderIntent,
    OrderStatus,
    Side,
)
from xauusd.execution.mt5 import (
    ExecutionError,
    Mt5Executor,
    UnprotectedEntryRejected,
    UnresolvedStateError,
    WrongAccountError,
)
from xauusd.execution.store import ExecutionStore

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
LOGIN = 5058203698


def dt(mi: int = 0) -> datetime:
    return NOW + timedelta(minutes=mi)


# ------------------------------------------------------------------ fake broker


class FakeResult:
    def __init__(self, retcode: int, *, deal: int = 0, order: int = 0, volume: float = 0.0,
                 price: float = 0.0, comment: str = "") -> None:
        self.retcode = retcode
        self.deal = deal
        self.order = order
        self.volume = volume
        self.price = price
        self.comment = comment


class FakeMt5:
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_REMOVE = 3
    TRADE_ACTION_SLTP = 6
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TYPE_BUY_STOP = 4
    ORDER_TIME_GTC = 0
    ORDER_FILLING_IOC = 2
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_PLACED = 10008
    TRADE_RETCODE_DONE_PARTIAL = 10010
    TRADE_RETCODE_INVALID_STOPS = 10016
    TRADE_RETCODE_NO_MONEY = 10019

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.login = LOGIN
        self.tick = SimpleNamespace(bid=4000.0, ask=4000.4, time=int(NOW.timestamp()), time_msc=int(NOW.timestamp() * 1000))
        self.check_result = FakeResult(0)
        self.send_results: list[FakeResult | None] = [FakeResult(10009, deal=501, order=601, volume=0.1, price=4000.4)]
        self.positions: list[SimpleNamespace] = []
        self.orders: list[SimpleNamespace] = []
        self.deals: list[SimpleNamespace] = []
        self.margin = 100.0

    def account_info(self):
        self.calls.append(("account_info",))
        return SimpleNamespace(login=self.login, trade_mode=0, currency="USD", equity=10000.0,
                               margin_free=5000.0, leverage=100)

    def symbol_info_tick(self, symbol: str):
        self.calls.append(("symbol_info_tick", symbol))
        return self.tick

    def order_check(self, request):
        self.calls.append(("order_check", dict(request)))
        return self.check_result

    def order_send(self, request):
        self.calls.append(("order_send", dict(request)))
        return self.send_results.pop(0) if self.send_results else None

    def order_calc_margin(self, *args):
        self.calls.append(("order_calc_margin", args))
        return self.margin

    def positions_get(self, **kwargs):
        self.calls.append(("positions_get", kwargs))
        return self.positions

    def orders_get(self, **kwargs):
        self.calls.append(("orders_get", kwargs))
        return self.orders

    def history_deals_get(self, *args):
        self.calls.append(("history_deals_get", args))
        return self.deals


def account(**over) -> AccountSnapshot:
    base = dict(
        login=LOGIN, server="MetaQuotes-Demo", currency="USD", mode=AccountMode.DEMO,
        balance=10000.0, equity=10000.0, margin=0.0, margin_free=5000.0, leverage=100,
        open_positions=0, pending_orders=0, snapshot_at=NOW,
    )
    base.update(over)
    return AccountSnapshot(**base)


def intent(**over) -> OrderIntent:
    base = dict(
        decision_id="dec-1", symbol="XAUUSD", side=Side.BUY, order_type=EntryType.MARKET,
        volume=Decimal("0.1"), stop_loss=Decimal("3990.0"), take_profit=Decimal("4020.0"),
        created_at=NOW, expires_at=dt(15), mode=AccountMode.DEMO,
        strategy_version="ema-pullback-r1", magic=777001,
    )
    base.update(over)
    return OrderIntent(**base)


@pytest.fixture()
def broker() -> FakeMt5:
    return FakeMt5()


@pytest.fixture()
def store(tmp_path) -> ExecutionStore:
    s = ExecutionStore(tmp_path / "exec.sqlite")
    yield s
    s.close()


@pytest.fixture()
def executor(broker: FakeMt5, store: ExecutionStore) -> Mt5Executor:
    return Mt5Executor(
        mt5=broker, store=store, expected_login=LOGIN, magic=777001, now_fn=lambda: NOW,
    )


# ------------------------------------------------------------------ identity / protection


def test_wrong_account_rejected_before_any_order(broker: FakeMt5, store: ExecutionStore):
    ex = Mt5Executor(mt5=broker, store=store, expected_login=999, magic=777001, now_fn=lambda: NOW)
    with pytest.raises(WrongAccountError):
        ex.submit(intent(), account())
    assert not any(c[0] in ("order_check", "order_send") for c in broker.calls)


def test_unprotected_entry_rejected(broker: FakeMt5, store: ExecutionStore, executor: Mt5Executor):
    # a zero stop cannot be constructed by the domain, but the executor must
    # also refuse an intent whose stop equals the entry price (no protection).
    bad = intent(stop_loss=Decimal("4000.4"))  # == ask
    with pytest.raises(UnprotectedEntryRejected):
        executor.submit(bad, account())
    assert not any(c[0] == "order_send" for c in broker.calls)


def test_market_closed_tick_rejected(broker: FakeMt5, executor: Mt5Executor):
    broker.tick = SimpleNamespace(bid=4000.0, ask=4000.4, time=0, time_msc=0)
    with pytest.raises(ExecutionError):
        executor.submit(intent(), account())


# ------------------------------------------------------------------ preflight / submit


def test_preflight_failure_rejects_without_send(broker: FakeMt5, executor: Mt5Executor):
    broker.check_result = FakeResult(10019, comment="no money")
    event = executor.submit(intent(), account())
    assert event.status is OrderStatus.REJECTED
    assert event.retcode == 10019
    assert not any(c[0] == "order_send" for c in broker.calls)
    assert event.filled_volume == Decimal("0")


def test_submit_sends_protective_stops_and_records_fill(broker: FakeMt5, executor: Mt5Executor):
    event = executor.submit(intent(), account())
    send = next(c for c in broker.calls if c[0] == "order_send")[1]
    assert send["sl"] == pytest.approx(3990.0), "broker-side stop required on entry"
    assert send["tp"] == pytest.approx(4020.0)
    assert send["magic"] == 777001
    assert event.status is OrderStatus.FILLED
    assert event.ticket == 601
    assert event.filled_volume == Decimal("0.1")
    assert event.avg_fill_price == Decimal("4000.4")


def test_buy_uses_ask_sell_uses_bid(broker: FakeMt5, executor: Mt5Executor):
    broker.send_results = [FakeResult(10009, deal=1, order=2, volume=0.1, price=4000.0)]
    executor.submit(intent(side=Side.SELL, stop_loss=Decimal("4010.0"), take_profit=Decimal("3980.0")), account())
    send = next(c for c in broker.calls if c[0] == "order_send")[1]
    assert send["price"] == pytest.approx(4000.0)  # bid for SELL


def test_partial_fill_recorded(broker: FakeMt5, executor: Mt5Executor):
    broker.send_results = [FakeResult(10010, deal=7, order=8, volume=0.04, price=4000.4)]
    event = executor.submit(intent(), account())
    assert event.status is OrderStatus.PARTIAL
    assert event.filled_volume == Decimal("0.04")


def test_rejected_send_is_terminal(broker: FakeMt5, executor: Mt5Executor):
    broker.send_results = [FakeResult(10016, comment="invalid stops")]
    event = executor.submit(intent(), account())
    assert event.status is OrderStatus.REJECTED
    assert event.retcode == 10016


# ------------------------------------------------------------------ timeout / unknown state


def test_timeout_is_unknown_not_permission_to_resubmit(broker: FakeMt5, executor: Mt5Executor):
    broker.send_results = [None]
    i = intent()
    event = executor.submit(i, account())
    assert event.status is OrderStatus.TIMEOUT
    assert event.filled_volume == Decimal("0")
    # a resubmit of the same intent is refused until reconciled
    with pytest.raises(UnresolvedStateError):
        executor.submit(i, account())
    sends = [c for c in broker.calls if c[0] == "order_send"]
    assert len(sends) == 1


def test_late_fill_is_adopted_by_reconciliation_once(broker: FakeMt5, executor: Mt5Executor, store):
    i = intent()
    broker.send_results = [None]
    executor.submit(i, account())
    # the broker actually executed it later
    broker.deals = [
        SimpleNamespace(ticket=900, order=901, position_id=902, magic=777001, symbol="XAUUSD",
                        type=0, volume=0.1, price=4000.4, time=int(NOW.timestamp()) + 30,
                        entry=0, profit=0.0)
    ]
    events = executor.reconcile(account())
    adopted = [e for e in events if e.status is OrderStatus.FILLED]
    assert len(adopted) == 1
    assert adopted[0].ticket == 902  # position
    # idempotent: a second reconcile adopts nothing new
    assert executor.reconcile(account()) == []
    # no duplicate broker order was ever sent
    assert len([c for c in broker.calls if c[0] == "order_send"]) == 1


def test_restart_discovers_prior_intents(broker: FakeMt5, store: ExecutionStore, tmp_path):
    ex1 = Mt5Executor(mt5=broker, store=store, expected_login=LOGIN, magic=777001, now_fn=lambda: NOW)
    broker.send_results = [None]
    ex1.submit(intent(), account())

    store2 = ExecutionStore(tmp_path / "exec.sqlite")
    ex2 = Mt5Executor(mt5=broker, store=store2, expected_login=LOGIN, magic=777001, now_fn=lambda: NOW)
    unresolved = store2.unresolved()
    assert len(unresolved) == 1
    assert unresolved[0]["state"] == "TIMEOUT"
    store2.close()


def test_single_writer_enforced(store: ExecutionStore):
    store.claim_writer("proc-a")
    with pytest.raises(ExecutionError):
        store.claim_writer("proc-b")
    store.release_writer("proc-a")
    store.claim_writer("proc-b")  # allowed after release


# ------------------------------------------------------------------ kill switch


def test_kill_switch_cancels_bot_pendings_and_preserves_protective_stops(broker: FakeMt5, executor: Mt5Executor):
    broker.orders = [
        SimpleNamespace(ticket=11, magic=777001, symbol="XAUUSD"),
        SimpleNamespace(ticket=12, magic=777001, symbol="XAUUSD"),
        SimpleNamespace(ticket=13, magic=999999, symbol="XAUUSD"),  # someone else's
    ]
    broker.positions = [
        SimpleNamespace(ticket=21, magic=777001, symbol="XAUUSD", sl=3990.0, tp=4020.0),
    ]
    broker.send_results = [FakeResult(10009)] * 4
    report = executor.kill_switch(account(), close_positions=False)

    removed = [c[1]["order"] for c in broker.calls if c[0] == "order_send" and c[1]["action"] == FakeMt5.TRADE_ACTION_REMOVE]
    assert sorted(removed) == [11, 12], "only bot pendings are cancelled"
    sltp = [c[1] for c in broker.calls if c[0] == "order_send" and c[1]["action"] == FakeMt5.TRADE_ACTION_SLTP]
    assert sltp == [], "open positions keep their protective stops when entries are cancelled"
    assert report["entries_suspended"] is True
    assert report["cancelled"] == [11, 12]


def test_kill_switch_close_requires_explicit_confirmation(broker: FakeMt5, executor: Mt5Executor):
    broker.positions = [
        SimpleNamespace(ticket=21, magic=777001, symbol="XAUUSD", sl=3990.0, tp=4020.0,
                        type=0, volume=0.1, price_open=4000.0),
    ]
    with pytest.raises(ExecutionError):
        executor.kill_switch(account(), close_positions=True)
    broker.send_results = [FakeResult(10009, deal=31, order=32, volume=0.1, price=4000.0)]
    report = executor.kill_switch(account(), close_positions=True, confirm="CLOSE-BOT-POSITIONS")
    assert report["closed"] == [21]


# ------------------------------------------------------------------ modify / close


def test_modify_stop_preserves_take_profit(broker: FakeMt5, executor: Mt5Executor):
    broker.positions = [
        SimpleNamespace(ticket=21, magic=777001, symbol="XAUUSD", sl=3990.0, tp=4020.0, type=0, volume=0.1),
    ]
    broker.send_results = [FakeResult(10009)]
    ack = executor.modify_stop(21, 3995.0)
    assert ack.ok
    req = next(c[1] for c in broker.calls if c[0] == "order_send")
    assert req["action"] == FakeMt5.TRADE_ACTION_SLTP
    assert req["sl"] == pytest.approx(3995.0)
    assert req["tp"] == pytest.approx(4020.0), "existing take profit is preserved"


def test_modify_stop_never_loosens(broker: FakeMt5, executor: Mt5Executor):
    broker.positions = [
        SimpleNamespace(ticket=21, magic=777001, symbol="XAUUSD", sl=3990.0, tp=4020.0, type=0, volume=0.1),
    ]
    ack = executor.modify_stop(21, 3985.0)  # lower stop on a BUY = more risk
    assert not ack.ok
    assert ack.retcode_name == "WOULD_LOOSEN_STOP"
    assert not any(c[0] == "order_send" for c in broker.calls)


def test_close_position_sends_opposite_side_at_bid(broker: FakeMt5, executor: Mt5Executor):
    broker.positions = [
        SimpleNamespace(ticket=21, magic=777001, symbol="XAUUSD", sl=3990.0, tp=4020.0, type=0, volume=0.1),
    ]
    broker.send_results = [FakeResult(10009, deal=31, order=32, volume=0.1, price=4000.0)]
    ack = executor.close_position(21)
    req = next(c[1] for c in broker.calls if c[0] == "order_send")
    assert req["type"] == FakeMt5.ORDER_TYPE_SELL  # close a BUY by selling
    assert req["price"] == pytest.approx(4000.0)     # bid
    assert req["position"] == 21
    assert ack.ok


def test_close_position_rejects_volume_above_position(broker: FakeMt5, executor: Mt5Executor):
    broker.positions = [
        SimpleNamespace(ticket=21, magic=777001, symbol="XAUUSD", sl=3990.0, tp=4020.0, type=0, volume=0.1),
    ]
    ack = executor.close_position(21, Decimal("0.5"))
    assert not ack.ok
    assert ack.retcode_name == "INVALID_VOLUME"