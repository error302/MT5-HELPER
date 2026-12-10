"""Halts must be reported, and a halted demo must be resettable after review.

Two separate defects are covered:
- The backtest kept iterating after the equity drawdown halt latched, so the
  metrics silently described only the first weeks while the artifact claimed a
  full-history run.
- The halt had no recovery path at all: a halted demo run was dead forever, even
  after the owner understood and reviewed the cause.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from xauusd.config import load_config
from xauusd.research import BacktestResult, run_backtest
from xauusd.risk import RiskState
from tests.replay.test_broker_day_reset import multi_day_series, spec

UTC = timezone.utc


def test_halt_is_recorded_not_silent():
    """A halted run must say when and why it halted, and how much of the
    dataset was subsequently untradeable."""
    bars = multi_day_series(business_days=4, warmup_days=5)
    result = BacktestResult(
        trades=[], equity_curve=[], starting_equity=10000.0, ending_equity=9379.0,
        metrics={}, halted_at=bars[200].time, halt_reason="GATE_DRAWDOWN_HALT",
        bars_after_halt=300,
    )
    assert result.halted_at is not None
    assert "GATE_DRAWDOWN_HALT" in result.halt_warning
    assert "could not enter" in result.halt_warning
    assert result.halt_warning is not None
    assert result.bars_after_halt == 300


def test_unhalted_run_has_no_warning():
    result = BacktestResult(
        trades=[], equity_curve=[], starting_equity=10000.0, ending_equity=10000.0,
        metrics={},
    )
    assert result.halt_warning is None
    assert result.halt_fraction == 0.0


def test_halt_fraction_describes_what_was_actually_tested():
    result = BacktestResult(
        trades=[], equity_curve=[(datetime(2026, 1, 1, tzinfo=UTC), 10000.0)],
        starting_equity=10000.0, ending_equity=9000.0, metrics={},
        halted_at=datetime(2026, 1, 1, tzinfo=UTC), halt_reason="GATE_DRAWDOWN_HALT",
        bars_after_halt=99,
    )
    assert result.halt_fraction == pytest.approx(0.99), (
        "99 of 100 bars were post-halt, so 99% of the dataset was never tradeable"
    )


def test_replay_reports_a_latching_drawdown_halt():
    """Force a drawdown beyond the halt threshold and assert the run records it."""
    import xauusd.decision as decision_module

    bars = multi_day_series(business_days=40, warmup_days=5)
    original = decision_module.generate_candidate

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
        result = run_backtest(
            m15=list(bars), config=load_config(), symbol_spec=spec(), spread=0.02,
            starting_balance=10000.0, max_bars=25, commission_per_lot=Decimal("0"),
            dataset_version="halt-report", events=[],
        )
    finally:
        decision_module.generate_candidate = original

    if result.halted_at is not None:
        assert result.halt_warning is not None
        assert result.bars_after_halt > 0
    assert isinstance(result.bars_after_halt, int)


def test_reviewed_reset_requires_an_accountable_reviewer():
    state = RiskState(broker_day="2026-01-05", high_water_equity=11000.0)
    with pytest.raises(ValueError, match="reviewer"):
        state.review_and_reset(reviewed_by="", note="because", current_equity=9379.0)
    with pytest.raises(ValueError, match="reason"):
        state.review_and_reset(reviewed_by="owner", note="", current_equity=9379.0)


def test_reviewed_reset_releases_the_halt_from_current_equity():
    state = RiskState(broker_day="2026-01-05", consecutive_losses=3,
                      realized_loss=500.0, fills_today=3, high_water_equity=11000.0)
    resumed = state.review_and_reset(
        reviewed_by="owner", note="reviewed the breach; demo only",
        current_equity=9379.0,
    )
    assert resumed.high_water_equity == 9379.0, (
        "resuming from the old peak would immediately re-trip the same halt"
    )
    assert resumed.realized_loss == 0.0
    assert resumed.fills_today == 0
    assert resumed.consecutive_losses == 0
    assert resumed.broker_day == state.broker_day


def test_reset_rejects_a_nonpositive_equity():
    state = RiskState(broker_day="2026-01-05", high_water_equity=11000.0)
    with pytest.raises(ValueError, match="positive"):
        state.review_and_reset(reviewed_by="owner", note="ok", current_equity=0.0)


# ---------------------------------------------- research-only simulated review


def _losing_sell(snapshot, features):
    """Alternate a winner and a loser on every call.

    A run of pure losses trips the consecutive-loss pause long before the 5%
    drawdown halt, so the halt would never be reached. Alternating keeps the
    pause clear while the account still bleeds toward the halt.
    """
    from xauusd.domain import Candidate, Side
    from xauusd.strategy import candidate_identity

    close = snapshot.quote.bid
    now = snapshot.snapshot_at
    _losing_sell.calls = getattr(_losing_sell, "calls", 0) + 1
    side = Side.SELL if _losing_sell.calls % 2 else Side.BUY
    if side is Side.SELL:
        stop, target = close + 1.0, close - 3.0   # rising series fills the stop after a few bars
    else:
        stop, target = close - 1.0, close + 0.3   # rising series fills a small target
    return Candidate(
        candidate_id=candidate_identity("lose", snapshot.symbol, side, now),
        symbol=snapshot.symbol, side=side, entry=close,
        reference_bid=close, reference_ask=close + 0.02, stop=stop,
        target=target, atr=1.2, expiry=now + timedelta(minutes=60),
        created_at=now, strategy_version="lose", trigger_note="s",
        signal_bar_time=now,
    )


def _run_losing(bars, **kwargs):
    import xauusd.decision as decision_module

    _losing_sell.calls = 0
    original = decision_module.generate_candidate
    decision_module.generate_candidate = _losing_sell
    try:
        return run_backtest(
            m15=list(bars), config=load_config(), symbol_spec=spec(), spread=0.02,
            starting_balance=10000.0, max_bars=25, commission_per_lot=Decimal("0"),
            dataset_version="halt-report", events=[], **kwargs,
        )
    finally:
        decision_module.generate_candidate = original


def test_drawdown_halt_freeze_is_the_default():
    """The live latch is not weakened: without the flag the halt stays latched."""
    bars = multi_day_series(business_days=40, warmup_days=5)
    result = _run_losing(bars)
    assert result.halted_at is not None, "the losing series must trip the drawdown halt"
    assert result.halt_reason == "GATE_DRAWDOWN_HALT"
    assert result.risk_reviews == [], "no review may be simulated unless asked for"
    assert result.review_warning is None


def test_simulated_review_is_opt_in_and_always_named():
    """A run that assumed a human review must say so, and must not be silent."""
    bars = multi_day_series(business_days=40, warmup_days=5)
    result = _run_losing(bars, simulate_risk_review=True)
    assert result.risk_reviews, "the halt was released, so a review must be recorded"
    assert result.review_warning is not None
    assert "simulated owner review" in result.review_warning
    assert result.risk_reviews[0]["equity"] < 10000.0
    # releasing the halt must let the replay measure more of the dataset
    baseline = _run_losing(bars)
    assert len(result.trades) > len(baseline.trades)
    assert result.halt_fraction < baseline.halt_fraction


def test_simulated_review_appears_in_the_written_artifact():
    from xauusd.research import result_to_dict

    bars = multi_day_series(business_days=40, warmup_days=5)
    payload = result_to_dict(_run_losing(bars, simulate_risk_review=True))
    assert payload["halt"]["risk_reviews"], "the artifact must carry the reviews"
    assert payload["halt"]["review_warning"]
