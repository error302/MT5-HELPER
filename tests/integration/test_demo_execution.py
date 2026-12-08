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
        self.history = []
        self.sent = []
        self.check_retcode = 0
        self.send_behavior = "fill"
        self.allowed = True
    def account_info(self):
        return N(login=12345678, server="MetaQuotes-Demo", trade_mode=self.mode, trade_allowed=True, trade_expert=True)
    def terminal_info(self):
        return N(connected=True, trade_allowed=self.allowed, tradeapi_disabled=False)
    def positions_get(self): return tuple(self.positions)
    def orders_get(self): return ()
    def history_deals_get(self, *a): return tuple(self.history) if self.history is not None else None
    def symbol_info(self, symbol): return N(filling_mode=1)
    def order_calc_profit(self, action, symbol, volume, opened, closed):
        return (closed-opened)*100*volume*(1 if action == 0 else -1)
    def order_calc_margin(self, *a): return 1.0
    def order_check(self, request): return N(retcode=self.check_retcode)
    def order_send(self, request):
        self.sent.append(request)
        if self.send_behavior == "unknown": return None
        if "position" in request:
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
