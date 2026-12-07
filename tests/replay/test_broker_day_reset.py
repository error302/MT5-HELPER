"""Broker-day reset in replay: the fill cap is per DAY, not per experiment.

Audit finding: five strategies each produced exactly three trades across 4.22
years. ``run_backtest`` created ``RiskState`` once with the first bar's date and
never called ``next_broker_day``, so ``fills_today`` accumulated for the whole
history and the 3-fills-per-day cap became a 3-fills-per-experiment cap. These
tests pin the behaviour so it cannot regress.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from xauusd.config import load_config
from xauusd.domain import (
    AccountMode,
    Bar,
    MarketSnapshot,
    Quote,
    SymbolSpec,
    SourceHealth,
    SourceStatus,
)
from xauusd.research import run_backtest
from xauusd.risk import RiskState

UTC = timezone.utc
DAY0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)  # a Monday
DAYS = 10
BARS_PER_DAY = 40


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


def multi_day_series(
    business_days: int = DAYS,
    bars_per_day: int = BARS_PER_DAY,
    warmup_days: int = 0,
) -> list[Bar]:
    """``business_days`` business days (Mon-Fri), ``warmup_days`` extra leading
    business days of data before them. Weekends are absent by construction.

    Start on 2026-01-05 (Monday) so the default series crosses a weekend; the
    month boundary is crossed when enough days are requested.
    """
    bars: list[Bar] = []
    price = 2000.0
    day = 0
    produced = 0
    while produced < business_days + warmup_days:
        current = DAY0 + timedelta(days=day)
        day += 1
        if current.weekday() >= 5:
            continue  # weekend: no bars at all
        for j in range(bars_per_day):
            price += 0.05
            bars.append(
                Bar(
                    symbol="XAUUSD",
                    timeframe="M15",
                    time=current + timedelta(minutes=15 * j),
                    open=price - 0.05,
                    high=price + 0.25,
                    low=price - 0.25,
                    close=price,
                    tick_volume=100,
                    closed=True,
                )
            )
        produced += 1
    return bars


def _always_buy(snapshot, features):
    """Substitute entry generation only; every gate after it is the real one."""
    from xauusd.domain import Candidate, Side
    from xauusd.strategy import candidate_identity

    close = snapshot.quote.bid
    now = snapshot.snapshot_at
    return Candidate(
        candidate_id=candidate_identity("synthetic-broker-day", snapshot.symbol, Side.BUY, now),
        symbol=snapshot.symbol,
        side=Side.BUY,
        entry=close,
        reference_bid=close,
        reference_ask=close + 0.02,
        stop=close - 1.0,
        target=close + 3.0,
        atr=0.5,
        expiry=now + timedelta(minutes=15),
        created_at=now,
        strategy_version="synthetic-broker-day",
        trigger_note="synthetic",
        signal_bar_time=now,
    )


def test_ten_days_allow_three_fills_each(monkeypatch):
    """Eligible opportunities on ten separate trading days must yield up to
    three fills per day, provided every other risk gate passes.

    The strategy generator is substituted so the real data gates, warmup, cost
    model, event gates and risk engine all still run - only the entry signal is
    forced.
    """
    import xauusd.decision as decision_module

    bars = multi_day_series(business_days=DAYS, warmup_days=5)
    monkeypatch.setattr(decision_module, "generate_candidate", _always_buy)

    result = run_backtest(
        m15=list(bars),
        config=load_config(),
        symbol_spec=spec(),
        spread=0.02,
        starting_balance=10000.0,
        max_bars=1,
        commission_per_lot=Decimal("0"),
        dataset_version="broker-day-reset",
        events=[],
    )

    trades = result.trades
    per_day: dict[str, int] = {}
    for t in trades:
        key = t.entry_time.strftime("%Y-%m-%d")
        per_day[key] = per_day.get(key, 0) + 1

    assert trades, "no trades were produced; the substitution did not reach the gates"
    assert len(per_day) >= DAYS, (
        f"expected fills on at least {DAYS} trading days, got {len(per_day)}: {sorted(per_day)}"
    )
    max_allowed = load_config().risk.max_fills_per_broker_day
    assert max(per_day.values()) <= max_allowed, f"fill cap exceeded: {per_day}"
    assert all(v == max_allowed for v in per_day.values()), (
        f"the per-day fill cap did not reset between days: {per_day}"
    )
    assert result.blocked_counts.get("GATE_MAX_FILLS_PER_DAY", 0) > 0, (
        "the daily cap must actually be exercised"
    )


def test_frozen_broker_day_stops_after_the_cap():
    """Guard: with the day never rolled, the replay stops at exactly 3 fills.

    This is the failure the audit caught, expressed as a test so the fix cannot
    be silently reverted.
    """
    import xauusd.decision as decision_module

    bars = multi_day_series(business_days=4, warmup_days=2)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(decision_module, "generate_candidate", _always_buy)
    # Freeze the day: simulate the bug by never rolling it.
    monkey.setattr(RiskState, "next_broker_day", lambda self, d: self, raising=True)
    try:
        result = run_backtest(
            m15=list(bars), config=load_config(), symbol_spec=spec(), spread=0.02,
            starting_balance=10000.0, max_bars=1, commission_per_lot=Decimal("0"),
            dataset_version="frozen-day", events=[],
        )
    finally:
        monkey.undo()

    assert len(result.trades) == 3, (
        f"with a frozen broker day the replay should stop at exactly 3 fills, "
        f"got {len(result.trades)}"
    )


def test_broker_day_key_follows_historical_time():
    from xauusd.research import broker_day_for

    bars = multi_day_series(business_days=3)
    assert broker_day_for(bars[0].time) == "2026-01-05"
    assert broker_day_for(bars[-1].time) == "2026-01-07"
    later = bars[0].time + timedelta(days=400)
    assert broker_day_for(later) != broker_day_for(bars[0].time)


def test_month_and_year_boundaries_roll():
    from xauusd.research import broker_day_for

    month_end = datetime(2026, 1, 30, 23, 0, tzinfo=UTC)
    assert broker_day_for(month_end) == "2026-01-30"
    assert broker_day_for(month_end + timedelta(hours=2)) == "2026-01-31"
    year_end = datetime(2026, 12, 31, 23, 0, tzinfo=UTC)
    assert broker_day_for(year_end) == "2026-12-31"
    assert broker_day_for(year_end + timedelta(hours=2)) == "2027-01-01"


def test_risk_state_reset_semantics():
    state = RiskState(broker_day="2026-01-05", fills_today=3, realized_loss=50.0)
    rolled = state.next_broker_day("2026-01-06")
    assert rolled.fills_today == 0
    assert rolled.realized_loss == 0.0
    assert rolled.broker_day == "2026-01-06"
    carried = RiskState(broker_day="2026-01-05", high_water_equity=12000.0)
    assert carried.next_broker_day("2026-01-06").high_water_equity == 12000.0


def test_reference_replay_rolls_days_too():
    """The independent reference replay must roll days identically, or the
    equivalence proof would hide the difference."""
    import inspect

    import xauusd.reference_replay as reference

    source = inspect.getsource(reference.reference_backtest)
    assert "next_broker_day" in source, (
        "the reference replay must also roll broker days, otherwise equivalence "
        "is proven against the same bug"
    )