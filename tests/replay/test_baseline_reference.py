"""Priority 2: independent reference replay for cross-verification.

A straightforward, obviously-correct implementation (no windowing, no
incremental aggregation, no hot-path tricks) that the optimized replay can be
compared against. Every difference must be attributable to an explicit rule,
not to silent optimization drift.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from xauusd.config import load_config
from xauusd.domain import (
    AccountMode,
    AccountSnapshot,
    Action,
    Bar,
    MarketSnapshot,
    Quote,
    SymbolSpec,
    SourceHealth,
    SourceStatus,
)
from xauusd.reference_replay import (
    reference_backtest,
    reference_snapshot_at,
    reconcile_replay_results,
)
from xauusd.risk import RiskState
from xauusd.synthetic import synthetic_bull_with_signal
from xauusd.data.fred_calendar import calendar_records_to_market_events

UTC = timezone.utc
T0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)


from xauusd.reference_replay import reference_backtest
from xauusd.research import run_backtest


def dt(y: int, m: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=UTC)


def spec() -> SymbolSpec:
    return SymbolSpec(
        symbol="XAUUSD",
        description="Gold",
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
        discovered_at=datetime(2025, 11, 1, tzinfo=UTC),
    )


def account(equity: float = 10000.0, balance: float = 10000.0, at: datetime | None = None) -> AccountSnapshot:
    return AccountSnapshot(
        login=1,
        server="reference",
        company="reference",
        currency="USD",
        mode=AccountMode.DEMO,
        balance=balance,
        equity=equity,
        margin=0.0,
        margin_free=max(equity, 0.0),
        margin_level=None,
        leverage=100,
        open_positions=0,
        pending_orders=0,
        server_time_utc=at or datetime(2026, 1, 5, tzinfo=UTC),
        snapshot_at=at or datetime(2026, 1, 5, tzinfo=UTC),
    )


def reference_snapshot(m15, index, *, spread=0.02, equity=10000.0):
    """Build a full-history reference snapshot at ``index``."""
    bar = m15[index]
    close = bar.time + timedelta(minutes=15)
    return MarketSnapshot(
        symbol=bar.symbol,
        quote=Quote(symbol=bar.symbol, bid=bar.close, ask=bar.close + spread, time=close, received_at=close),
        bars={
            "M15": list(m15[: index + 1]),
            "H1": aggregate(m15[: index + 1], "H1", 60),
            "H4": aggregate(m15[: index + 1], "H4", 240),
        },
        symbol_spec=spec(),
        account=account(equity, equity, close),
        source_health=[SourceHealth(name="calendar", status=SourceStatus.OK, last_success_utc=close)],
        events=[],
        dataset_version="reference-test",
        snapshot_at=close,
    )


def aggregate(m15, timeframe: str, minutes: int) -> list[Bar]:
    from xauusd.research import aggregate_bars

    return aggregate_bars(list(m15), timeframe, minutes)


SERIES = synthetic_bull_with_signal(n_pre=300, n_post=40)


# ------------------------------------------------------------------ equivalence


def test_reference_snapshot_uses_only_closed_history():
    snap = reference_snapshot(SERIES, 330)
    latest = max(b.time for b in snap.bars["M15"])
    assert latest == SERIES[330].time
    assert all(b.time <= SERIES[330].time for b in snap.bars["M15"])


def _forcing_generator():
    """Force an eligible BUY entry; every gate after generation stays real."""
    from xauusd.domain import Candidate, Side
    from xauusd.strategy import candidate_identity

    def _gen(snapshot, features):
        close = snapshot.quote.bid
        now = snapshot.snapshot_at
        return Candidate(
            candidate_id=candidate_identity("eq", snapshot.symbol, Side.BUY, now),
            symbol=snapshot.symbol, side=Side.BUY, entry=close,
            reference_bid=close, reference_ask=close + 0.02, stop=close - 1.0,
            target=close + 3.0, atr=0.5, expiry=now + timedelta(minutes=15),
            created_at=now, strategy_version="equivalence-fixture",
            trigger_note="synthetic", signal_bar_time=now,
        )

    return _gen


def test_equivalence_actually_produces_trades():
    """The equivalence test below had NO power while its fixture produced zero
    trades: two implementations agree trivially on an empty trade list.

    A fill-cap or broker-day divergence is only observable when trades occur on
    several days, so the equivalence fixture must produce them.
    """
    import xauusd.decision as decision_module
    from tests.replay.test_broker_day_reset import multi_day_series, spec as _spec

    bars = multi_day_series(business_days=4, warmup_days=5)
    original = decision_module.generate_candidate
    decision_module.generate_candidate = _forcing_generator()
    try:
        result = run_backtest(
            m15=list(bars), config=load_config(), symbol_spec=_spec(), spread=0.02,
            starting_balance=10000.0, max_bars=1, commission_per_lot=Decimal("0"),
            dataset_version="equivalence-power", events=[],
        )
    finally:
        decision_module.generate_candidate = original

    days = {t.entry_time.strftime("%Y-%m-%d") for t in result.trades}
    assert len(result.trades) > 3, (
        f"the equivalence fixture must produce more than 3 trades to have any "
        f"power against a fill-cap bug; got {len(result.trades)}"
    )
    assert len(days) > 1, (
        f"the equivalence fixture must span more than one trading day; got {sorted(days)}"
    )


def test_equivalence_holds_across_multiple_broker_days():
    """Optimized and reference replays must agree when trades span several days -
    the exact scenario where the frozen-broker-day bug lived."""
    import xauusd.decision as decision_module
    from tests.replay.test_broker_day_reset import multi_day_series, spec as _spec

    bars = multi_day_series(business_days=4, warmup_days=5)
    original = decision_module.generate_candidate
    decision_module.generate_candidate = _forcing_generator()
    try:
        optimized = run_backtest(
            m15=list(bars), config=load_config(), symbol_spec=_spec(), spread=0.02,
            starting_balance=10000.0, max_bars=1, commission_per_lot=Decimal("0"),
            dataset_version="equivalence-multiday", events=[],
        )
        reference = reference_backtest(
            m15=list(bars), config=load_config(), symbol_spec=_spec(), spread=0.02,
            starting_balance=10000.0, max_bars=1, commission_per_lot=Decimal("0"),
            dataset_version="equivalence-multiday", events=[],
        )
    finally:
        decision_module.generate_candidate = original

    assert optimized.trades, "fixture must produce trades for this test to mean anything"
    report = reconcile_replay_results(optimized, reference)
    assert report["identical"] is True, f"optimized vs reference diverged: {report}"


def test_reference_backtest_matches_optimized_on_short_series():
    """The optimized (windowed, incremental) replay must agree with the
    naive full-history reference on a short series where the full series fits
    the window."""
    from xauusd.research import run_backtest

    events = [
        __import__("xauusd.domain", fromlist=["MarketEvent"]).MarketEvent(
            event_id="cpi", title="US CPI", importance="high",
            scheduled_utc=datetime(2026, 1, 6, 13, 30, tzinfo=UTC), source="test",
        )
    ]
    optimized = run_backtest(
        m15=list(SERIES),
        config=load_config(),
        symbol_spec=spec(),
        spread=0.02,
        starting_balance=10000.0,
        max_bars=16,
        commission_per_lot=Decimal("0"),
        dataset_version="equivalence",
        events=events,
    )
    reference = reference_backtest(
        m15=list(SERIES),
        config=load_config(),
        symbol_spec=spec(),
        spread=0.02,
        starting_balance=10000.0,
        max_bars=16,
        commission_per_lot=Decimal("0"),
        dataset_version="equivalence",
        events=events,
    )
    reconciliation = reconcile_replay_results(optimized, reference)
    assert reconciliation["identical"] is True, (
        f"optimized vs reference diverged: {reconciliation}"
    )


def test_reference_backtest_is_deterministic():
    a = reference_backtest(m15=list(SERIES), config=load_config(), symbol_spec=spec(), spread=0.02)
    b = reference_backtest(m15=list(SERIES), config=load_config(), symbol_spec=spec(), spread=0.02)
    assert [t.net_pnl for t in a.trades] == [t.net_pnl for t in b.trades]
    assert a.metrics == b.metrics


def test_reconcile_reports_real_differences():
    from xauusd.domain import Importance, MarketEvent
    from xauusd.research import run_backtest

    events = [
        MarketEvent(
            event_id="cpi", title="US CPI", importance=Importance.HIGH,
            scheduled_utc=datetime(2026, 1, 6, 13, 30, tzinfo=UTC), source="test",
        )
    ]
    optimized = run_backtest(
        m15=list(SERIES), config=load_config(), symbol_spec=spec(), spread=0.02,
        dataset_version="recon", events=events,
    )
    assert optimized.trades, "fixture must produce at least one trade for tamper detection"
    tampered = type(optimized)(
        trades=optimized.trades[:-1],
        equity_curve=optimized.equity_curve,
        starting_equity=optimized.starting_equity,
        ending_equity=optimized.ending_equity,
        metrics={"trades": len(optimized.trades) - 1},
        blocked_counts=optimized.blocked_counts,
    )
    report = reconcile_replay_results(tampered, optimized)
    assert report["identical"] is False
    assert report["differences"]


def test_reference_backtest_zero_trades_on_warmup_only_series():
    """Only 300 warmup bars with no signal -> zero trades (honest emptiness)."""
    result = reference_backtest(m15=SERIES[:300], config=load_config(), symbol_spec=spec(), spread=0.02)
    assert result.metrics["trades"] == 0
    assert result.ending_equity == 10000.0