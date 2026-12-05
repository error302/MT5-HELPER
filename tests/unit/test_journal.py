"""Journal tests: persistent, append-only audit trail (directive sections 23-24).

The journal must record every decision and order event, survive restarts,
redact secrets, support queries (by kind, symbol, time range, decision), and
export CSV. It must never mutate prior records.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from xauusd.journal import Journal, JournalError

UTC = timezone.utc


def dt(h: int = 0, mi: int = 0, s: int = 0) -> datetime:
    return datetime(2026, 11, 1, h, mi, s, tzinfo=UTC)


@pytest.fixture()
def journal(tmp_path) -> Journal:
    j = Journal(tmp_path / "journal.sqlite")
    yield j
    j.close()


# ------------------------------------------------------------------ append / persist


def test_append_and_read_back(journal: Journal):
    eid = journal.append(
        kind="decision",
        payload={
            "action": "BUY",
            "symbol": "XAUUSD",
            "lots": "0.12",
            "cash_risk": 24.0,
            "blockers": [],
        },
        symbol="XAUUSD",
        decision_id="dec-1",
        created_at=dt(10, 0),
    )
    assert eid > 0
    rows = journal.query(kind="decision")
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "decision"
    assert row["symbol"] == "XAUUSD"
    assert row["decision_id"] == "dec-1"
    assert row["payload"]["action"] == "BUY"
    assert row["created_at"] == dt(10, 0)
    assert row["recorded_at"].tzinfo is not None


def test_persists_across_restart(tmp_path):
    path = tmp_path / "journal.sqlite"
    j1 = Journal(path)
    j1.append(kind="order_intent", payload={"volume": "0.1"}, symbol="XAUUSD", created_at=dt(9))
    j1.close()

    j2 = Journal(path)
    rows = j2.query(kind="order_intent")
    assert len(rows) == 1
    assert rows[0]["payload"]["volume"] == "0.1"
    j2.close()


def test_records_are_immutable(journal: Journal):
    journal.append(kind="decision", payload={"action": "WAIT"}, created_at=dt(10))
    with pytest.raises(JournalError):
        journal.update(1, payload={"action": "BUY"})
    with pytest.raises(JournalError):
        journal.delete(1)


def test_monotonic_ids(journal: Journal):
    a = journal.append(kind="decision", payload={"n": 1}, created_at=dt(10))
    b = journal.append(kind="decision", payload={"n": 2}, created_at=dt(10, 1))
    assert b > a


# ------------------------------------------------------------------ queries


def test_query_by_symbol_and_time_range(journal: Journal):
    journal.append(kind="decision", payload={}, symbol="XAUUSD", created_at=dt(8))
    journal.append(kind="decision", payload={}, symbol="XAUUSD", created_at=dt(10))
    journal.append(kind="decision", payload={}, symbol="EURUSD", created_at=dt(10, 30))
    journal.append(kind="order_event", payload={}, symbol="XAUUSD", created_at=dt(11))

    xau = journal.query(symbol="XAUUSD")
    assert len(xau) == 3
    window = journal.query(symbol="XAUUSD", start=dt(9), end=dt(10, 59))
    assert len(window) == 1
    assert window[0]["created_at"] == dt(10)
    events = journal.query(kind="order_event")
    assert len(events) == 1


def test_query_by_decision_id(journal: Journal):
    journal.append(kind="decision", payload={}, decision_id="dec-9", created_at=dt(10))
    journal.append(kind="order_intent", payload={}, decision_id="dec-9", created_at=dt(10))
    journal.append(kind="order_intent", payload={}, decision_id="dec-other", created_at=dt(10))
    rows = journal.query(decision_id="dec-9")
    assert len(rows) == 2
    assert {r["kind"] for r in rows} == {"decision", "order_intent"}


def test_query_kinds_filter(journal: Journal):
    journal.append(kind="risk_block", payload={"code": "GATE_SPREAD_CAP"}, created_at=dt(10))
    journal.append(kind="decision", payload={}, created_at=dt(10))
    assert len(journal.query(kinds=["risk_block", "decision"])) == 2
    assert len(journal.query(kinds=["risk_block"])) == 1


def test_query_limit_and_order(journal: Journal):
    for i in range(5):
        journal.append(kind="decision", payload={"i": i}, created_at=dt(10, i))
    rows = journal.query(kind="decision", limit=2)
    assert len(rows) == 2
    assert rows[0]["payload"]["i"] == 0  # chronological
    latest = journal.query(kind="decision", limit=2, newest_first=True)
    assert latest[0]["payload"]["i"] == 4


# ------------------------------------------------------------------ validation / redaction


def test_rejects_unknown_kind(journal: Journal):
    with pytest.raises(JournalError):
        journal.append(kind="not_a_kind", payload={}, created_at=dt(10))


def test_rejects_naive_timestamp(journal: Journal):
    with pytest.raises(JournalError):
        journal.append(kind="decision", payload={}, created_at=datetime(2026, 11, 1, 10, 0))


def test_rejects_non_json_payload(journal: Journal):
    with pytest.raises(JournalError):
        journal.append(kind="decision", payload={"bad": object()}, created_at=dt(10))


def test_redacts_secret_fields(journal: Journal):
    journal.append(
        kind="owner_action",
        payload={
            "action": "login",
            "password": "hunter2",
            "investor_password": "@secret",
            "api_token": "tok_123",
            "nested": {"server_password": "x", "note": "visible"},
            "note": "visible",
        },
        created_at=dt(10),
    )
    row = journal.query(kind="owner_action")[0]
    p = row["payload"]
    assert p["password"] == "***"
    assert p["investor_password"] == "***"
    assert p["api_token"] == "***"
    assert p["nested"]["server_password"] == "***"
    assert p["nested"]["note"] == "visible"
    assert p["note"] == "visible"


# ------------------------------------------------------------------ export


def test_export_csv(journal: Journal, tmp_path):
    journal.append(kind="decision", payload={"action": "BUY"}, symbol="XAUUSD", created_at=dt(10))
    journal.append(kind="risk_block", payload={"code": "GATE_SPREAD_CAP"}, symbol="XAUUSD", created_at=dt(10, 5))
    out = tmp_path / "export.csv"
    journal.export_csv(out)
    with out.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    assert rows[0]["kind"] == "decision"
    assert "GATE_SPREAD_CAP" in rows[1]["payload"]


def test_count_and_latest(journal: Journal):
    assert journal.count() == 0
    journal.append(kind="decision", payload={"a": 1}, created_at=dt(10))
    journal.append(kind="decision", payload={"a": 2}, created_at=dt(10, 1))
    assert journal.count() == 2
    assert journal.count(kind="decision") == 2
    assert journal.latest(kind="decision")["payload"]["a"] == 2
    assert journal.latest(kind="order_event") is None


def test_append_decision_helper(journal: Journal):
    from xauusd.domain import AccountMode, Action, Candidate, Decision, Side

    candidate = Candidate(
        symbol="XAUUSD", side=Side.BUY, entry=2000.30, reference_bid=2000.10,
        reference_ask=2000.30, stop=1998.30, target=2004.30, atr=2.0,
        expiry=dt(10, 15), created_at=dt(10), strategy_version="ema-pullback-r1",
    )
    decision = Decision(
        created_at=dt(10), symbol="XAUUSD", action=Action.BUY, mode=AccountMode.DEMO,
        candidate=candidate, lots=Decimal("0.12"), cash_risk=24.0, risk_pct_equity=0.24,
        reasons=["H1 bull regime"], blockers=[], strategy_version="ema-pullback-r1",
        dataset_version="ds-1", config_version="0.1.0",
        quote_bid=2000.10, quote_ask=2000.30, quote_time=dt(10),
    )
    eid = journal.append_decision(decision)
    row = journal.query(kind="decision")[0]
    assert row["id"] == eid
    assert row["decision_id"] == decision.decision_id
    assert row["payload"]["action"] == "BUY"
    assert row["payload"]["lots"] == "0.12"
    assert row["payload"]["candidate"]["side"] == "BUY"