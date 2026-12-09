"""Broker lifecycle failures are reproduced with a recording demo broker."""
from datetime import timedelta
from pathlib import Path
import runpy
from types import SimpleNamespace as N

import pytest

from xauusd.config import load_config
from xauusd.domain import AccountMode
from xauusd.risk import evaluate
from xauusd.demo import DemoExecutor, Journal
from xauusd.demo import session_blocker

builders = runpy.run_path(str(Path(__file__).parents[1] / "unit/test_risk.py"))
NOW = builders["dt"](2026, 11, 2, 10)


class Broker:
    def __init__(self):
        self.mode = 0
        self.positions = []
        self.pending_orders = []
        self.history = []
        self.sent = []
        self.check_retcode = 0
        self.send_behavior = "fill"
        self.allowed = True
        self.margin_mode = 3  # hedging (no margin_mode attr in older fakes)
    def account_info(self):
        return N(login=12345678, server="MetaQuotes-Demo", trade_mode=self.mode, trade_allowed=True, trade_expert=True, margin_mode=self.margin_mode)
    def terminal_info(self):
        return N(connected=True, trade_allowed=self.allowed, tradeapi_disabled=False)
    def positions_get(self): return tuple(self.positions)
    def orders_get(self): return tuple(self.pending_orders)
    def history_deals_get(self, *a): return tuple(self.history) if self.history is not None else None
    def symbol_info(self, symbol): return N(filling_mode=1)
    def order_calc_profit(self, action, symbol, volume, opened, closed):
        return (closed-opened)*100*volume*(1 if action == 0 else -1)
    def order_calc_margin(self, *a): return 1.0
    def order_check(self, request): return N(retcode=self.check_retcode)
    def order_send(self, request):
        self.sent.append(request)
        if self.send_behavior == "unknown": return None
        if request.get("action") == 8:  # remove pending order
            self.pending_orders = [o for o in self.pending_orders if o.ticket != request["order"]]
            return N(retcode=10009, order=request["order"], deal=0, volume=0, price=0)
        if request.get("action") == 6:  # modify SL/TP
            for p in self.positions:
                if p.ticket == request["position"]:
                    p.sl = request["sl"]; p.tp = request["tp"]
            return N(retcode=10009, order=0, deal=0, volume=0, price=0)
        if request.get("action") == 5:  # pending order rests, does not fill
            ticket = 88 + len(self.pending_orders)
            self.pending_orders.append(N(ticket=ticket, magic=request["magic"], symbol=request["symbol"],
                                          type=request["type"], volume_initial=request["volume"], volume_current=request["volume"],
                                          price_open=request["price"], sl=request["sl"], tp=request["tp"],
                                          expiration=request.get("expiration", 0), time=int(NOW.timestamp())))
            return N(retcode=10009, order=ticket, deal=0, volume=request["volume"], price=request["price"])
        if "position" in request:
            held = next((p for p in self.positions if p.ticket == request["position"]), None)
            if held is not None and float(request.get("volume", held.volume)) < float(held.volume) - 1e-9:
                held.volume = round(float(held.volume) - float(request["volume"]), 8)
                self.history.append(N(ticket=124, position_id=held.ticket, magic=request["magic"], symbol="XAUUSD", entry=1, volume=request["volume"], profit=1.0, commission=0, swap=0, fee=0, time=int(NOW.timestamp())))
                return N(retcode=10009, order=0, deal=124, volume=request["volume"], price=request["price"])
            self.positions = []
            self.history.append(N(ticket=123, position_id=77, magic=request["magic"], symbol="XAUUSD", entry=1, volume=request["volume"], profit=-0.2, commission=0, swap=0, fee=0, time=int(NOW.timestamp())))
            return N(retcode=10009, order=77, deal=123, volume=request["volume"], price=request["price"])
        price = request["price"] + (10 if self.send_behavior in {"slip","late_slip"} else 0)
        self.positions.append(N(ticket=77, identifier=77, symbol="XAUUSD", magic=request["magic"], sl=request["sl"], tp=request["tp"], price_open=price, volume=request["volume"], type=request["type"], time=int(NOW.timestamp())))
        self.history.append(N(ticket=122, position_id=77, magic=request["magic"], symbol="XAUUSD", entry=0, volume=request["volume"], profit=0, commission=0, swap=0, fee=0, time=int(NOW.timestamp())))
        if self.send_behavior in {"late","late_slip"}: return None
        return N(retcode=10010 if self.send_behavior == "partial" else 10009, order=77, deal=122, volume=request["volume"], price=price)


@pytest.fixture
def setup(tmp_path):
    config = load_config().model_copy(update={"mode":AccountMode.DEMO})
    account = builders["make_account"](server="MetaQuotes-Demo", snapshot_at=NOW)
    quote = builders["make_quote"](time=NOW, received_at=NOW)
    snapshot = builders["make_snapshot"](account=account, quote=quote, snapshot_at=NOW)
    candidate = builders["make_candidate"](created_at=NOW, expiry=NOW+timedelta(minutes=15), signal_bar_time=NOW-timedelta(minutes=15))
    broker = Broker()
    journal = Journal(tmp_path, expected_login=12345678)
    def decide(snap, cfg, **kw): return evaluate(snap, candidate, cfg, now=NOW, risk_state=kw.get("risk_state"))
    executor = DemoExecutor(broker, journal, expected_login=12345678, config=config,
                            snapshot_fn=lambda: snapshot, decide_fn=decide, now_fn=lambda:NOW)
    return executor, broker, journal, snapshot, candidate


def test_live_account_is_refused_before_order_check_or_send(setup):
    executor, broker, *_ = setup
    broker.mode = 2
    assert executor.cycle(execute=True)["status"] == "BLOCKED"
    assert not broker.sent


def test_observation_never_sends_orders(setup):
    executor, broker, *_ = setup
    executor.cycle(execute=False)
    assert not broker.sent


def test_disabled_algo_trading_blocks(setup):
    executor, broker, *_ = setup
    broker.allowed = False
    assert executor.cycle(execute=True)["status"] == "BLOCKED"
    assert not broker.sent


def test_protected_minimum_volume_entry_has_durable_identity(setup):
    executor, broker, journal, *_ = setup
    result = executor.cycle(execute=True)
    assert result["status"] == "FILLED"
    assert broker.sent[0]["volume"] == 0.01
    assert broker.sent[0]["sl"] < broker.sent[0]["price"] < broker.sent[0]["tp"]
    assert broker.sent[0]["magic"] > 0
    assert journal.intents()[0]["status"] == "FILLED"


def test_repeated_signal_does_not_send_twice(setup):
    executor, broker, *_ = setup
    executor.cycle(execute=True)
    executor.cycle(execute=True)
    assert len(broker.sent) == 1


def test_timeout_halts_without_resubmission_even_after_restart(setup):
    executor, broker, journal, *_ = setup
    broker.send_behavior = "unknown"
    assert executor.cycle(execute=True)["status"] == "UNKNOWN"
    journal.close()
    executor.journal = Journal(journal.directory, expected_login=12345678)
    assert executor.cycle(execute=True)["status"] == "BLOCKED"
    assert len(broker.sent) == 1


def test_timeout_followed_by_late_fill_is_reconciled_once(setup):
    executor, broker, journal, *_ = setup
    broker.send_behavior = "late"
    assert executor.cycle(execute=True)["status"] == "UNKNOWN"
    executor.cycle(execute=True)
    assert journal.intents()[0]["status"] == "FILLED"
    assert len(broker.sent) == 1


def test_late_fill_over_budget_is_reduced_during_reconciliation(setup):
    executor, broker, *_ = setup
    broker.send_behavior = "late_slip"
    assert executor.cycle(execute=True)["status"] == "UNKNOWN"
    assert executor.cycle(execute=True)["status"] == "CLOSED_RISK"
    assert len(broker.sent) == 2
    assert broker.sent[-1]["position"] == 77


def test_partial_fill_never_resubmits_remainder(setup):
    executor, broker, *_ = setup
    broker.send_behavior = "partial"
    assert executor.cycle(execute=True)["status"] == "PARTIAL"
    executor.cycle(execute=True)
    assert len(broker.sent) == 1


def test_failed_order_check_prevents_send(setup):
    executor, broker, *_ = setup
    broker.check_retcode = 10019
    assert executor.cycle(execute=True)["status"] == "REJECTED"
    assert not broker.sent


def test_unknown_history_blocks_new_entries(setup):
    executor, broker, *_ = setup
    broker.history = None
    assert executor.cycle(execute=True)["status"] == "BLOCKED"
    assert not broker.sent


def test_journal_failure_prevents_send(setup, monkeypatch):
    executor, broker, journal, *_ = setup
    def fail(*a, **kw): raise OSError("disk full")
    monkeypatch.setattr(journal, "claim", fail)
    with pytest.raises(OSError): executor.cycle(execute=True)
    assert not broker.sent


def test_fill_over_budget_causes_one_targeted_risk_reducing_close(setup):
    executor, broker, *_ = setup
    # The default cash ceiling is now 25 USD, and this fixture's stop is only a
    # 2 USD loss, so the slipped fill (12 USD) no longer exceeds the budget and
    # the scenario stopped exercising the path it exists to test. A 5 USD
    # ceiling admits the entry (2 USD) but rejects the slipped fill (12 USD).
    executor.config = executor.config.model_copy(
        update={"risk": executor.config.risk.model_copy(update={"cash_ceiling_usd": 5.0})}
    )
    broker.send_behavior = "slip"
    assert executor.cycle(execute=True)["status"] == "CLOSED_RISK"
    assert len(broker.sent) == 2
    assert broker.sent[1]["position"] == 77


def test_pause_entries_does_not_remove_broker_stops(setup):
    executor, broker, journal, *_ = setup
    executor.cycle(execute=True)
    (journal.directory / "PAUSE").touch()
    executor.cycle(execute=True)
    assert broker.positions[0].sl > 0
    assert len(broker.sent) == 1


def test_second_executor_cannot_take_journal_lease(setup):
    _, _, journal, *_ = setup
    with pytest.raises(RuntimeError, match="another executor"):
        Journal(journal.directory, expected_login=12345678)


def test_pause_created_during_preflight_prevents_send(setup):
    executor, broker, journal, *_ = setup
    def check(request):
        (journal.directory/"PAUSE").touch()
        return N(retcode=0)
    broker.order_check = check
    assert executor.cycle(execute=True)["status"] == "BLOCKED"
    assert not broker.sent


def test_stale_quote_after_order_check_prevents_send(setup):
    executor, broker, *_ = setup
    def check(request):
        executor.now_fn = lambda: NOW+timedelta(seconds=10)
        return N(retcode=0)
    broker.order_check = check
    assert executor.cycle(execute=True)["status"] == "BLOCKED"
    assert not broker.sent


def test_demo_session_blocks_weekend_and_rollover():
    assert session_blocker(builders["dt"](2026,11,6,21,30))
    assert session_blocker(builders["dt"](2026,11,2,22,0))
    assert session_blocker(builders["dt"](2026,11,7,12))
    assert session_blocker(NOW) is None


# ------------------------------------------------------------------ DEMO_RESEARCH pending lifecycle


@pytest.fixture(autouse=True)
def _allow_promoted_strategies(monkeypatch):
    """Isolate the promotion gate from these MECHANICS tests.

    These tests exercise pending-order placement, pyramiding and runner
    management - not whether a strategy is promoted. The gate itself is tested
    in tests/replay/test_promotion_gate.py. Leaving it active here would make
    every mechanics test fail for the right reason in the wrong place.
    """
    monkeypatch.setattr(DemoExecutor, "_promotion_gate", lambda self, candidate: None)


def _research_config(executor, **over):
    from xauusd.domain import EntryType as _ET  # noqa: F401

    base = dict(
        operating_mode="DEMO_RESEARCH",
        demo_research_owner_activated=True,
        allow_pending_orders=True,
        allow_virtual_pending_orders=False,
        allow_pyramiding=False,
        allow_sniper_runners=False,
        experimental_strategies=["ema-pullback-r1"],
    )
    base.update(over)
    return executor.config.model_copy(update=base)


def _pending_candidate(entry_type="LIMIT", **over):
    from xauusd.domain import EntryType

    base = dict(
        entry_type=EntryType.LIMIT if entry_type == "LIMIT" else EntryType.STOP,
        entry=1999.0, stop=1997.0, target=2005.0, atr=2.0,
        created_at=NOW, expiry=NOW + timedelta(hours=1),
        signal_bar_time=NOW, strategy_version="ema-pullback-r1",
    )
    base.update(over)
    return builders["make_candidate"](**base)


def test_buy_limit_places_resting_then_fills(setup):
    executor, broker, journal, snapshot, _candidate = setup
    executor.config = _research_config(executor)
    pending = _pending_candidate()
    executor.decide_fn = lambda snap, cfg, **kw: evaluate(snap, pending, cfg, now=NOW, risk_state=kw.get("risk_state"))
    result = executor.cycle(execute=True)
    assert result["status"] == "PENDING_ACTIVE", result
    assert broker.sent[0]["action"] == 5
    assert broker.sent[0]["type"] == 2  # BUY_LIMIT
    assert broker.sent[0]["price"] == 1999.0
    assert broker.sent[0]["sl"] == 1997.0 and broker.sent[0]["tp"] == 2005.0
    # MT5 reads expiration in broker server time: the executor must shift the
    # UTC expiry by the configured broker offset (verified live, retcode 10022
    # "Invalid expiration" otherwise).
    expected_expiry = int((NOW + timedelta(hours=1)).timestamp()) + int(
        executor.config.broker_timestamp_offset_minutes * 60
    )
    assert broker.sent[0]["expiration"] == expected_expiry
    assert journal.intents()[0]["status"] == "PENDING_ACTIVE"
    assert not broker.positions

    # Next cycle: the resting order is working exposure; no duplicate send.
    assert executor.cycle(execute=True)["status"] == "WAIT"
    assert len(broker.sent) == 1

    # Broker fills it: order becomes a protected position and reconciles FILLED.
    order = broker.pending_orders.pop(0)
    broker.positions.append(N(ticket=77, identifier=77, symbol="XAUUSD", magic=order.magic,
                              sl=order.sl, tp=order.tp, price_open=order.price_open,
                              volume=0.01, type=0, time=int(NOW.timestamp())))
    executor.cycle(execute=True)
    assert journal.intents()[0]["status"] == "FILLED"
    assert len(broker.sent) == 1


def test_pending_buy_stop_uses_stop_order_type(setup):
    executor, broker, journal, snapshot, _candidate = setup
    executor.config = _research_config(executor)
    stop_candidate = _pending_candidate(
        "STOP", entry=2001.0, stop=1999.0, target=2007.0,
    )
    executor.decide_fn = lambda snap, cfg, **kw: evaluate(snap, stop_candidate, cfg, now=NOW, risk_state=kw.get("risk_state"))
    result = executor.cycle(execute=True)
    assert result["status"] == "PENDING_ACTIVE", result
    assert broker.sent[0]["type"] == 4  # BUY_STOP


def test_pending_can_be_cancelled_by_operator(setup):
    executor, broker, journal, snapshot, _candidate = setup
    executor.config = _research_config(executor)
    pending = _pending_candidate()
    executor.decide_fn = lambda snap, cfg, **kw: evaluate(snap, pending, cfg, now=NOW, risk_state=kw.get("risk_state"))
    assert executor.cycle(execute=True)["status"] == "PENDING_ACTIVE"
    cancelled = executor.cancel_pending(pending.candidate_id)
    assert cancelled["status"] == "CANCELLED", cancelled
    assert broker.sent[-1]["action"] == 8
    assert broker.pending_orders == []
    assert journal.intents()[0]["status"] == "CANCELLED"


def test_virtual_pending_triggers_for_confirmation(setup):
    executor, broker, journal, snapshot, _candidate = setup
    executor.config = _research_config(
        executor, allow_pending_orders=False, allow_virtual_pending_orders=True
    )
    pending = _pending_candidate()
    executor.decide_fn = lambda snap, cfg, **kw: evaluate(snap, pending, cfg, now=NOW, risk_state=kw.get("risk_state"))
    result = executor.cycle(execute=True)
    assert result["status"] == "VIRTUAL_PENDING", result
    assert broker.sent == [], "virtual orders must never reach the broker"

    triggered_quote = builders["make_quote"](time=NOW, received_at=NOW, bid=1998.9, ask=1999.1)
    triggered_account = builders["make_account"](server="MetaQuotes-Demo", snapshot_at=NOW)
    executor.snapshot_fn = lambda: builders["make_snapshot"](quote=triggered_quote, account=triggered_account, snapshot_at=NOW)
    result = executor.cycle(execute=True)
    assert result["status"] == "VIRTUAL_TRIGGERED", result
    assert broker.sent == [], "a virtual trigger waits for confirmation; it does not auto-send"


def test_pending_disabled_blocks_pending_candidates(setup):
    executor, broker, journal, snapshot, _candidate = setup
    executor.config = _research_config(
        executor, allow_pending_orders=False, allow_virtual_pending_orders=False
    )
    pending = _pending_candidate()
    executor.decide_fn = lambda snap, cfg, **kw: evaluate(snap, pending, cfg, now=NOW, risk_state=kw.get("risk_state"))
    result = executor.cycle(execute=True)
    assert result["status"] == "BLOCKED" and result["blocker"] == "PENDING_DISABLED"
    assert broker.sent == []


def test_sniper_runner_is_not_closed_by_age_and_stop_can_trail(setup):
    executor, broker, journal, snapshot, _candidate = setup
    executor.config = _research_config(executor, allow_sniper_runners=True)
    assert executor.cycle(execute=True)["status"] == "FILLED"

    later = NOW + timedelta(hours=5)
    later_quote = builders["make_quote"](time=later, received_at=later, bid=2004.0, ask=2004.2)
    later_snapshot = builders["make_snapshot"](
        quote=later_quote, snapshot_at=later,
        account=builders["make_account"](server="MetaQuotes-Demo", snapshot_at=later),
    )
    executor.snapshot_fn = lambda: later_snapshot
    executor.now_fn = lambda: later
    result = executor.cycle(execute=True)
    assert result["status"] == "MODIFIED", result
    assert broker.positions, "a healthy sniper runner must not be age-closed"
    assert broker.positions[0].sl > 1998.3, "protective stop should have trailed up"


def test_pyramiding_adds_only_a_profitable_fresh_continuation(setup):
    executor, broker, journal, snapshot, _candidate = setup
    executor.config = _research_config(executor, allow_pyramiding=True)
    assert executor.cycle(execute=True)["status"] == "FILLED"
    assert len(broker.positions) == 1

    later_quote = builders["make_quote"](time=NOW, received_at=NOW, bid=2003.0, ask=2003.2)
    later_account = builders["make_account"](server="MetaQuotes-Demo", snapshot_at=NOW)
    later_snapshot = builders["make_snapshot"](quote=later_quote, account=later_account, snapshot_at=NOW)
    executor.snapshot_fn = lambda: later_snapshot
    second = builders["make_candidate"](
        entry=2003.2, reference_bid=2003.0, reference_ask=2003.2,
        stop=2001.2, target=2009.2, atr=2.0,
        created_at=NOW, expiry=NOW + timedelta(hours=1),
        signal_bar_time=NOW + timedelta(minutes=15),
        strategy_version="ema-pullback-r1",
    )
    executor.decide_fn = lambda snap, cfg, **kw: evaluate(snap, second, cfg, now=NOW, risk_state=kw.get("risk_state"))
    result = executor.cycle(execute=True)
    assert result["status"] == "FILLED", result
    assert len(broker.positions) == 2
    assert len(journal.intents()) == 2


def test_pyramiding_denied_when_basket_is_not_profitable(setup):
    executor, broker, journal, snapshot, _candidate = setup
    executor.config = _research_config(executor, allow_pyramiding=True)
    assert executor.cycle(execute=True)["status"] == "FILLED"
    second = builders["make_candidate"](
        entry=2000.3, stop=1998.3, target=2004.3, atr=2.0,
        created_at=NOW, expiry=NOW + timedelta(hours=1),
        signal_bar_time=NOW + timedelta(minutes=15),
        strategy_version="ema-pullback-r1",
    )
    executor.decide_fn = lambda snap, cfg, **kw: evaluate(snap, second, cfg, now=NOW, risk_state=kw.get("risk_state"))
    result = executor.cycle(execute=True)
    assert result["status"] == "BLOCKED" and result["blocker"] == "PYRAMIDING_DENIED", result
    assert len(broker.positions) == 1
