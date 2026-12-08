"""Task 8 tests: local advisory API and dashboard safety (PLAN.md Task 8).

Covered: mode is prominent, stale quotes are visible, NO TRADE / WAIT can
never execute, expired decisions cannot submit, advisory mode only advises,
state changes require auth + CSRF + matching origin, and binding is
local-only unless explicitly opted out.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from xauusd.domain import (
    AccountMode,
    Action,
    Candidate,
    Decision,
    MarketSnapshot,
    Side,
)
from xauusd.service import DashboardAuth, NonLocalBindError, create_app

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
TOKEN = "t" * 32
CSRF = "c" * 32
ORIGIN = "http://127.0.0.1:8765"


def dt(mi: int = 0) -> datetime:
    return NOW + timedelta(minutes=mi)


def candidate(**over) -> Candidate:
    base = dict(
        symbol="XAUUSD", side=Side.BUY, entry=4000.4, reference_bid=4000.0,
        reference_ask=4000.4, stop=3990.0, target=4020.0, atr=5.0,
        expiry=dt(15), created_at=NOW, strategy_version="ema-pullback-r1",
        signal_bar_time=dt(-15),
    )
    base.update(over)
    return Candidate(**base)


def decision(action: Action = Action.BUY, **over) -> Decision:
    base = dict(
        created_at=NOW, symbol="XAUUSD", action=action, mode=AccountMode.DEMO,
        candidate=candidate() if action in (Action.BUY, Action.SELL) else None,
        lots=Decimal("0.1") if action in (Action.BUY, Action.SELL) else None,
        cash_risk=100.0 if action in (Action.BUY, Action.SELL) else None,
        risk_pct_equity=1.0 if action in (Action.BUY, Action.SELL) else None,
        reasons=["test"], blockers=["GATE_SPREAD_CAP"] if action is Action.NO_TRADE else [],
        strategy_version="ema-pullback-r1", dataset_version="ds-1", config_version="0.1.0",
        quote_bid=4000.0, quote_ask=4000.4, quote_time=NOW,
    )
    base.update(over)
    return Decision(**base)


class FakeGateway:
    def __init__(self, latest: Decision | None) -> None:
        self._latest = latest
        self.submitted: list[Decision] = []
        self.killed = 0

    def latest(self) -> Decision | None:
        return self._latest

    def submit(self, d: Decision) -> dict:
        self.submitted.append(d)
        return {"submitted": True, "intent_id": "intent-1"}

    def kill_switch(self) -> dict:
        self.killed += 1
        return {"entries_suspended": True}


def auth() -> DashboardAuth:
    return DashboardAuth(token=TOKEN, csrf=CSRF, allowed_origin=ORIGIN)


def client(gateway: FakeGateway) -> TestClient:
    return TestClient(create_app(gateway=gateway, auth=auth(), now_fn=lambda: NOW))


def headers(**over) -> dict:
    base = {"X-Auth-Token": TOKEN, "X-CSRF-Token": CSRF, "Origin": ORIGIN}
    base.update(over)
    return base


# ------------------------------------------------------------------ binding


def test_default_bind_is_loopback():
    app = create_app(gateway=FakeGateway(None), auth=auth())
    assert app.state.bind_host == "127.0.0.1"


def test_non_loopback_bind_requires_explicit_opt_in():
    with pytest.raises(NonLocalBindError):
        create_app(gateway=FakeGateway(None), auth=auth(), bind_host="0.0.0.0")
    app = create_app(gateway=FakeGateway(None), auth=auth(), bind_host="0.0.0.0", allow_remote=True)
    assert app.state.bind_host == "0.0.0.0"


# ------------------------------------------------------------------ status


def test_status_shows_mode_prominently():
    c = client(FakeGateway(decision()))
    body = c.get("/api/status").json()
    assert body["mode"] == "demo"
    assert body["mode_prominent"] is True


def test_status_shows_stale_quote():
    d = decision(quote_time=NOW - timedelta(seconds=30))
    body = client(FakeGateway(d)).get("/api/status").json()
    assert body["quote_age_seconds"] >= 30
    assert body["data_health"] == "stale"


def test_status_shows_no_decision():
    body = client(FakeGateway(None)).get("/api/status").json()
    assert body["decision"] is None
    assert body["data_health"] in ("unknown", "missing")


# ------------------------------------------------------------------ submit rules


def test_no_trade_cannot_execute():
    gw = FakeGateway(decision(Action.NO_TRADE))
    c = client(gw)
    r = c.post("/api/decision/submit", json={"decision_id": gw.latest().decision_id}, headers=headers())
    assert r.status_code == 409
    assert gw.submitted == []


def test_wait_cannot_execute():
    gw = FakeGateway(decision(Action.WAIT))
    r = client(gw).post("/api/decision/submit", json={"decision_id": gw.latest().decision_id}, headers=headers())
    assert r.status_code == 409
    assert gw.submitted == []


def test_expired_decision_cannot_submit():
    d = decision(candidate=candidate(created_at=dt(-30), expiry=dt(-5)))
    gw = FakeGateway(d)
    r = client(gw).post("/api/decision/submit", json={"decision_id": d.decision_id}, headers=headers())
    assert r.status_code == 409
    assert "expired" in r.json()["detail"].lower()
    assert gw.submitted == []


def test_stale_quote_blocks_submit():
    d = decision(quote_time=NOW - timedelta(seconds=30))
    gw = FakeGateway(d)
    r = client(gw).post("/api/decision/submit", json={"decision_id": d.decision_id}, headers=headers())
    assert r.status_code == 409
    assert gw.submitted == []


def test_unknown_decision_id_rejected():
    gw = FakeGateway(decision())
    r = client(gw).post("/api/decision/submit", json={"decision_id": "nope"}, headers=headers())
    assert r.status_code == 404
    assert gw.submitted == []


def test_valid_buy_submits_once():
    d = decision()
    gw = FakeGateway(d)
    r = client(gw).post("/api/decision/submit", json={"decision_id": d.decision_id}, headers=headers())
    assert r.status_code == 200
    assert r.json()["submitted"] is True
    assert gw.submitted == [d]


def test_advisory_mode_only_advises():
    d = decision(mode=AccountMode.ADVISORY)
    gw = FakeGateway(d)
    r = client(gw).post("/api/decision/submit", json={"decision_id": d.decision_id}, headers=headers())
    assert r.status_code == 200
    assert r.json()["advice_only"] is True
    assert gw.submitted == []


# ------------------------------------------------------------------ auth / CSRF / origin


@pytest.mark.parametrize(
    "bad_headers",
    [
        {"X-Auth-Token": "wrong"},
        {"X-CSRF-Token": "wrong"},
        {"Origin": "http://evil.example"},
    ],
)
def test_state_changes_require_auth_csrf_and_origin(bad_headers: dict):
    d = decision()
    gw = FakeGateway(d)
    r = client(gw).post("/api/decision/submit", json={"decision_id": d.decision_id}, headers=headers(**bad_headers))
    assert r.status_code == 403
    assert gw.submitted == []


def test_missing_headers_rejected():
    d = decision()
    gw = FakeGateway(d)
    r = client(gw).post("/api/decision/submit", json={"decision_id": d.decision_id})
    assert r.status_code == 403
    assert gw.submitted == []


def test_kill_switch_requires_auth_and_csrf():
    gw = FakeGateway(decision())
    c = client(gw)
    assert c.post("/api/kill-switch", headers={"Origin": ORIGIN}).status_code == 403
    assert gw.killed == 0
    ok = c.post("/api/kill-switch", headers=headers())
    assert ok.status_code == 200
    assert gw.killed == 1


def test_read_endpoints_are_local_and_public():
    c = client(FakeGateway(decision()))
    assert c.get("/api/status").status_code == 200
    assert c.get("/api/decision").status_code == 200
    assert c.get("/health").status_code == 200


# ------------------------------------------------------------------ dashboard page


def test_index_page_renders_card_without_secrets():
    gw = FakeGateway(decision())
    c = client(gw)
    r = c.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    page = r.text
    assert "BUY" in page
    assert "MODE DEMO" in page
    assert TOKEN not in page, "auth token must never reach the page"
    assert CSRF not in page


def test_index_page_shows_no_trade_blockers():
    gw = FakeGateway(decision(Action.NO_TRADE))
    page = client(gw).get("/").text
    assert "NO_TRADE" in page
    assert "GATE_SPREAD_CAP" in page, "blockers must never be hidden"


def test_index_page_handles_no_decision():
    page = client(FakeGateway(None)).get("/").text
    assert "NO_DATA" in page
    assert "none" in page

# ------------------------------------------------------------------ DEMO_RESEARCH dashboard


def test_status_card_exposes_scenarios_and_setup_state():
    body = client(FakeGateway(decision())).get("/api/status").json()
    card = body["decision"]
    assert body["mode_prominent"] is True
    assert card["live_locked"] is True
    assert card["setup_state"] == "APPROVED"
    scenarios = card["scenarios"]
    assert scenarios["buy_stop"] > scenarios["ask"] if "ask" in scenarios else scenarios["buy_stop"] > 4000.4
    assert scenarios["sell_stop"] < 4000.0
    assert scenarios["buy_limit"] < 4000.0
    assert scenarios["sell_limit"] > 4000.4
    assert "no calibrated probability" in scenarios["kind"]


def test_no_setup_state_is_explicit_not_wait():
    body = client(FakeGateway(decision(Action.WAIT, candidate=None, lots=None, cash_risk=None, risk_pct_equity=None, blockers=[]))).get("/api/status").json()
    assert body["decision"]["setup_state"] == "NO_SETUP"


def test_control_endpoint_without_gateway_support_is_501():
    c = client(FakeGateway(decision()))
    resp = c.post("/api/control/pause", headers=headers())
    assert resp.status_code == 501


def test_control_endpoint_delegates_to_gateway():
    gateway = FakeGateway(decision())
    calls = []
    gateway.pause_entries = lambda: calls.append("pause") or {"paused": True}
    c = client(gateway)
    resp = c.post("/api/control/pause", headers=headers())
    assert resp.status_code == 200
    assert resp.json()["paused"] is True
    assert calls == ["pause"]


def test_control_endpoint_requires_auth():
    gateway = FakeGateway(decision())
    gateway.pause_entries = lambda: {"paused": True}
    c = client(gateway)
    assert c.post("/api/control/pause", headers={"Origin": ORIGIN}).status_code == 403


def test_cancel_pending_requires_key_and_delegates():
    gateway = FakeGateway(decision())
    seen = {}
    gateway.cancel_pending = lambda key: seen.update(key=key) or {"cancelled": key}
    c = client(gateway)
    assert c.post("/api/control/cancel-pending", headers=headers(), json={}).status_code == 422
    resp = c.post("/api/control/cancel-pending", headers=headers(), json={"key": "cand-1"})
    assert resp.status_code == 200 and resp.json()["cancelled"] == "cand-1"
    assert seen["key"] == "cand-1"
