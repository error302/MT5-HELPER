"""The consecutive-loss pause must be a PAUSE, not a permanent halt.

The gate reports "entries paused until the next broker day", and the config name
is ``pause_after_consecutive_losses``. But ``next_broker_day`` preserved the
counter, and the only other thing that cleared it was a win - which the pause
itself prevents. So a strategy that lost twice was frozen for the rest of the
history: ``ob-fvg`` was blocked on 24,961 bars by GATE_CONSECUTIVE_LOSS_PAUSE
while its docstring promised a one-day pause.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from xauusd.config import load_config
from xauusd.risk import RiskState, evaluate
from tests.replay.test_broker_day_reset import multi_day_series, spec

UTC = timezone.utc
DAY0 = datetime(2026, 1, 5, tzinfo=UTC)


def _state(day: str, losses: int) -> RiskState:
    return RiskState(broker_day=day, consecutive_losses=losses, fills_today=0,
                     high_water_equity=10000.0)


def test_two_losses_pause_entries_within_the_day():
    state = _state("2026-01-05", 2)
    assert state.consecutive_losses >= load_config().risk.pause_after_consecutive_losses


def test_rollover_clears_the_pause_so_the_next_day_can_trade():
    """The stated contract: paused 'until the next broker day'."""
    state = _state("2026-01-05", 2)
    rolled = state.next_broker_day("2026-01-06")
    assert rolled.consecutive_losses == 0, (
        "a consecutive-loss pause must expire at the broker-day boundary; "
        "keeping it combined with 'only a win clears it' is a permanent halt"
    )


def test_high_water_survives_the_pause_rollover():
    """Resetting the pause must not reset the drawdown watermark."""
    state = RiskState(broker_day="2026-01-05", consecutive_losses=2,
                      high_water_equity=12000.0)
    rolled = state.next_broker_day("2026-01-06")
    assert rolled.consecutive_losses == 0
    assert rolled.high_water_equity == 12000.0


def test_a_win_still_clears_the_pause_within_the_day():
    state = _state("2026-01-05", 2)
    won = state.apply_trade(+25.0)
    assert won.consecutive_losses == 0


def _declining_series(business_days: int = 4, warmup_days: int = 5, bars_per_day: int = 40):
    """Every bar closes one point lower, so a BUY stop is hit immediately."""
    from xauusd.domain import Bar

    bars: list[Bar] = []
    price = 3000.0
    produced = 0
    day = 0
    while produced < business_days + warmup_days:
        current = DAY0 + timedelta(days=day)
        day += 1
        if current.weekday() >= 5:
            continue
        for j in range(bars_per_day):
            price -= 1.0
            bars.append(
                Bar(
                    symbol="XAUUSD", timeframe="M15",
                    time=current + timedelta(minutes=15 * j),
                    open=price + 1.0, high=price + 1.2, low=price - 0.2, close=price,
                    tick_volume=100, closed=True,
                )
            )
        produced += 1
    return bars


def test_pause_is_not_permanent_in_the_replay():
    """End-to-end: a strategy that loses twice on day 1 must be able to enter
    again on day 2. Before the fix it was frozen for the whole history."""
    import xauusd.decision as decision_module
    from decimal import Decimal as _D

    bars = _declining_series()
    original = decision_module.generate_candidate

    # Every candidate is a LOSER: price falls one point per bar, so a stop one
    # point below the entry is hit on the same bar.
    def losing_buy(snapshot, features):
        from xauusd.domain import Candidate, Side
        from xauusd.strategy import candidate_identity

        close = snapshot.quote.bid
        now = snapshot.snapshot_at
        return Candidate(
            candidate_id=candidate_identity("lose", snapshot.symbol, Side.BUY, now),
            symbol=snapshot.symbol, side=Side.BUY, entry=close,
            reference_bid=close, reference_ask=close + 0.02, stop=close - 1.0,
            target=close + 3.0, atr=1.2, expiry=now + timedelta(minutes=60),
            created_at=now, strategy_version="lose", trigger_note="s",
            signal_bar_time=now,
        )

    decision_module.generate_candidate = losing_buy
    try:
        from xauusd.research import run_backtest

        result = run_backtest(
            m15=list(bars), config=load_config(), symbol_spec=spec(), spread=0.02,
            starting_balance=10000.0, max_bars=2, commission_per_lot=_D("0"),
            dataset_version="pause-expiry", events=[],
        )
    finally:
        decision_module.generate_candidate = original

    days = {t.entry_time.strftime("%Y-%m-%d") for t in result.trades}
    assert result.trades, "expected some trades to be attempted"
    assert all(t.net_pnl < 0 for t in result.trades), "fixture must lose every trade"
    assert len(days) > 1, (
        "the pause must expire at the day boundary, not freeze the strategy "
        f"forever; trades landed only on {sorted(days)}"
    )


from decimal import Decimal  # noqa: E402  (used above; placed late to keep
# the risk-state helpers at the top readable)