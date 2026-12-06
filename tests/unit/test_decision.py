"""Task 5 orchestration tests: data gates and the decide() pipeline
(PLAN.md section 4 interface, section 1 mandatory-input rule).

The pipeline never fabricates a signal: stale quotes, unhealthy required
sources and insufficient warmup all yield NO_TRADE.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from xauusd.config import load_config
from xauusd.decision import MAX_QUOTE_AGE, data_blockers, decide
from xauusd.domain import (
    AccountMode,
    AccountSnapshot,
    Bar,
    Decision,
    MarketSnapshot,
    Quote,
    SourceHealth,
    SourceStatus,
    SymbolSpec,
)
from xauusd.features import InsufficientDataError, build_features

UTC = timezone.utc


def test_old_tick_cannot_be_freshened_by_new_receipt():
    snap = make_snapshot(quote=make_quote(time=NOW - timedelta(hours=1)))
    assert any("DATA_STALE_QUOTE" in b for b in data_blockers(snap, now=NOW))


def test_required_calendar_stale_blocks():
    snap = make_snapshot(source_health=[SourceHealth(name="calendar", status=SourceStatus.STALE)])
    assert any("CALENDAR" in b.upper() for b in data_blockers(snap, now=NOW))


def test_absent_calendar_coverage_blocks():
    assert any("CALENDAR" in b.upper() for b in data_blockers(make_snapshot(source_health=[]), now=NOW))


def test_future_quote_blocks_clock_drift():
    snap = make_snapshot(quote=make_quote(time=NOW + timedelta(minutes=5)))
    assert data_blockers(snap, now=NOW)


def dt(y: int, m: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> datetime:
    return datetime(y, m, d, h, mi, s, tzinfo=UTC)


NOW = dt(2026, 11, 1, 12, 0, 0)


def make_quote(**over) -> Quote:
    base = dict(
        symbol="XAUUSD",
        bid=2000.10,
        ask=2000.30,
        time=NOW,
        received_at=NOW,
    )
    base.update(over)
    return Quote(**base)


def make_spec(**over) -> SymbolSpec:
    base = dict(
        symbol="XAUUSD",
        description="Gold vs US Dollar",
        currency_profit="USD",
        digits=2,
        point=Decimal("0.01"),
        tick_size=Decimal("0.01"),
        tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"),
        volume_min=Decimal("0.01"),
        volume_max=Decimal("100"),
        stops_level_points=0,
        freeze_level_points=0,
        trade_allowed=True,
        discovered_at=dt(2026, 11, 1, 9, 0),
    )
    base.update(over)
    return SymbolSpec(**base)


def make_account(**over) -> AccountSnapshot:
    base = dict(
        login=12345678,
        server="Demo-Server",
        company="MetaQuotes-Demo",
        currency="USD",
        mode=AccountMode.DEMO,
        balance=10000.0,
        equity=10000.0,
        margin=0.0,
        margin_free=10000.0,
        margin_level=None,
        leverage=100,
        open_positions=0,
        pending_orders=0,
        server_time_utc=NOW,
        snapshot_at=NOW,
    )
    base.update(over)
    return AccountSnapshot(**base)


def bar(tf: str, time: datetime, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(symbol="XAUUSD", timeframe=tf, time=time, open=o, high=h, low=l, close=c,
               tick_volume=100, closed=True)


def h1_uptrend(n: int = 60) -> list[Bar]:
    bars = []
    t0 = dt(2026, 10, 29, 0, 0)
    for i in range(n):
        c = 2000.0 + i * 0.1
        bars.append(bar("H1", t0 + timedelta(hours=i), c - 0.05, c + 0.1, c - 0.1, c))
    return bars


def m15_flat(n: int = 30) -> list[Bar]:
    bars = []
    t0 = dt(2026, 10, 31, 0, 0)
    for i in range(n):
        c = 2000.0
        bars.append(bar("M15", t0 + timedelta(minutes=15 * i), c, c + 0.1, c - 0.1, c))
    return bars


def make_snapshot(**over) -> MarketSnapshot:
    base = dict(
        symbol="XAUUSD",
        quote=make_quote(),
        bars={"M15": m15_flat(), "H1": h1_uptrend()},
        symbol_spec=make_spec(),
        account=make_account(),
        source_health=[SourceHealth(name="calendar", status=SourceStatus.OK, last_success_utc=NOW)],
        events=[],
        dataset_version="ds-test",
        snapshot_at=NOW,
    )
    base.update(over)
    return MarketSnapshot(**base)


# ------------------------------------------------------------------ data gates


def test_data_blockers_fresh_quote_ok():
    snap = make_snapshot()
    assert data_blockers(snap, now=NOW) == []


def test_data_blockers_stale_quote():
    snap = make_snapshot(quote=make_quote(received_at=NOW - timedelta(seconds=30)))
    blockers = data_blockers(snap, now=NOW)
    assert any("DATA_STALE_QUOTE" in b for b in blockers)


def test_data_blockers_source_error():
    snap = make_snapshot(
        source_health=[SourceHealth(name="calendar", status=SourceStatus.ERROR)],
    )
    blockers = data_blockers(snap, now=NOW)
    assert any("DATA_SOURCE_ERROR:calendar" in b for b in blockers)


def test_data_blockers_source_missing():
    snap = make_snapshot(
        source_health=[SourceHealth(name="macro", status=SourceStatus.MISSING)],
    )
    blockers = data_blockers(snap, now=NOW)
    assert any("DATA_SOURCE_MISSING:macro" in b for b in blockers)


def test_data_blockers_optional_stale_source_not_blocking():
    """A source merely STALE (not ERROR/MISSING) is labelled, not blocking."""
    snap = make_snapshot(
        source_health=[SourceHealth(name="headlines", status=SourceStatus.STALE),
                       SourceHealth(name="calendar", status=SourceStatus.OK, last_success_utc=NOW)],
    )
    assert data_blockers(snap, now=NOW) == []


# ------------------------------------------------------------------ decide pipeline


def test_decide_stale_quote_yields_no_trade():
    snap = make_snapshot(quote=make_quote(received_at=NOW - timedelta(seconds=30)))
    config = load_config()
    decision = decide(snap, config, now=NOW)
    assert decision.action.value == "NO_TRADE"
    assert any("DATA_STALE_QUOTE" in b for b in decision.blockers)
    assert decision.lots is None
    assert decision.cash_risk is None


def test_decide_insufficient_warmup_yields_no_trade():
    snap = make_snapshot(bars={"M15": m15_flat(n=5), "H1": h1_uptrend(n=60)})
    config = load_config()
    decision = decide(snap, config, now=NOW)
    assert decision.action.value == "NO_TRADE"
    assert any("DATA_WARMUP" in b for b in decision.blockers)
    assert decision.lots is None


def test_decide_runs_pipeline_to_a_valid_decision():
    """End-to-end: fresh data + warmup -> one valid immutable Decision."""
    snap = make_snapshot()
    config = load_config()
    decision = decide(snap, config, now=NOW)
    assert isinstance(decision, Decision)
    assert decision.action.value in ("BUY", "SELL", "WAIT", "NO_TRADE")
    assert decision.strategy_version == config.strategy_version
    assert decision.dataset_version == "ds-test"
    assert decision.created_at.tzinfo is not None
    # no actionable decision can carry zero risk
    if decision.action.value in ("BUY", "SELL"):
        assert decision.lots is not None and decision.lots > 0
        assert decision.cash_risk is not None and decision.cash_risk > 0
    else:
        assert decision.lots is None and decision.cash_risk is None


def test_build_features_rejects_cold_series():
    snap = make_snapshot(bars={"M15": m15_flat(n=5), "H1": h1_uptrend(n=60)})
    with pytest.raises(InsufficientDataError):
        build_features(snap)
