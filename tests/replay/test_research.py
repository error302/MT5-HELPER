"""Task 6 research tests: chronological replay, splits, purging and metrics
(PLAN.md Task 6).

The harness must be reproducible (identical inputs -> identical trades), split
the newest fraction as untouched holdout, purge label overlap between train and
test, and report costs-inclusive metrics honestly.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from xauusd.config import load_config
from xauusd.domain import Bar, Side, SymbolSpec
from xauusd.research import (
    FEATURE_WINDOW_BARS,
    BacktestResult,
    Trade,
    aggregate_bars,
    compute_metrics,
    expanding_window_folds,
    purge_overlap,
    run_backtest as _run_backtest,
    session_breakdown,
    snapshot_at_index,
    split_chronological,
    write_report,
)
from xauusd.synthetic import synthetic_bull_with_signal

UTC = timezone.utc


def run_backtest(**kwargs):
    """This module uses explicitly synthetic, empty event calendars."""
    return _run_backtest(synthetic_calendar=True, **kwargs)


def test_real_history_without_calendar_cannot_trade():
    result = _run_backtest(m15=synthetic_bull_with_signal(), config=load_config(),
                           symbol_spec=make_spec(), dataset_version="broker-history")
    assert result.metrics["trades"] == 0
    assert result.blocked_counts.get("GATE_EVENT_COVERAGE", 0) > 0


def test_synthetic_calendar_cannot_be_used_with_real_dataset():
    with pytest.raises(ValueError, match="synthetic"):
        _run_backtest(m15=synthetic_bull_with_signal(), config=load_config(),
                      symbol_spec=make_spec(), dataset_version="broker-history", synthetic_calendar=True)


def dt(y: int, m: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=UTC)


def m15(t: datetime, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(symbol="XAUUSD", timeframe="M15", time=t, open=o, high=h, low=l, close=c,
               tick_volume=100, closed=True)


T0 = dt(2026, 1, 5, 0, 0)  # a Monday


def make_spec() -> SymbolSpec:
    return SymbolSpec(
        symbol="XAUUSD", description="Gold", currency_profit="USD", digits=2,
        point=Decimal("0.01"), tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
        stops_level_points=0, freeze_level_points=0, trade_allowed=True,
        discovered_at=T0,
    )


# ------------------------------------------------------------------ splits


def test_split_chronological_ratio():
    bars = [m15(T0 + timedelta(minutes=15 * i), 2000, 2001, 1999, 2000) for i in range(100)]
    train, holdout = split_chronological(bars, holdout_fraction=0.2)
    assert len(holdout) == 20
    assert len(train) == 80
    assert train[-1].time < holdout[0].time  # untouched newest slice


def test_split_rejects_bad_fraction():
    bars = [m15(T0, 2000, 2001, 1999, 2000)]
    with pytest.raises(ValueError):
        split_chronological(bars, holdout_fraction=0.0)


def test_purge_overlap_removes_horizon_bars():
    bars = [m15(T0 + timedelta(minutes=15 * i), 2000, 2001, 1999, 2000) for i in range(40)]
    train, test = bars[:30], bars[30:]
    purged = purge_overlap(train, test, horizon_bars=16)
    # last 16 train bars whose labels would overlap test are dropped
    assert len(purged) == 30 - 16
    assert purged[-1].time < test[0].time - timedelta(minutes=15 * 16)


def test_expanding_window_folds_are_time_ordered():
    bars = [m15(T0 + timedelta(minutes=15 * i), 2000, 2001, 1999, 2000) for i in range(100)]
    folds = expanding_window_folds(bars, n_folds=3, horizon_bars=16)
    assert len(folds) == 3
    prev_train_size = 0
    for train, test in folds:
        assert len(train) > prev_train_size  # expanding
        prev_train_size = len(train)
        assert train[-1].time < test[0].time  # purged, strictly earlier


# ------------------------------------------------------------------ aggregation


def test_aggregate_bars_h1_ohlc():
    bars = [
        m15(dt(2026, 1, 5, 0, 0), 2000, 2002, 1999, 2001),
        m15(dt(2026, 1, 5, 0, 15), 2001, 2004, 2000, 2003),
        m15(dt(2026, 1, 5, 0, 30), 2003, 2005, 1998, 2000),
        m15(dt(2026, 1, 5, 0, 45), 2000, 2003, 1999, 2002),
    ]
    h1 = aggregate_bars(bars, "H1", 60)
    assert len(h1) == 1
    b = h1[0]
    assert b.time == dt(2026, 1, 5, 0, 0)
    assert b.open == 2000 and b.close == 2002
    assert b.high == 2005 and b.low == 1998
    assert b.tick_volume == 400


def test_prefix_aggregator_matches_naive_prefix_exactly():
    """Incremental aggregation must equal aggregate_bars(window) for every index."""
    from xauusd.research import _PrefixAggregator

    bars = synthetic_bull_with_signal(n_pre=120, n_post=3)
    window = 60
    for tf, minutes in (("H1", 60), ("H4", 240)):
        agg = _PrefixAggregator(bars, tf, minutes)
        for i in range(0, len(bars), 7):
            lo = max(0, i + 1 - window)
            got = agg.at(i, lo_index=lo)
            want = aggregate_bars(bars[lo : i + 1], tf, minutes)
            assert [(b.time, b.open, b.high, b.low, b.close, b.tick_volume) for b in got] == [
                (b.time, b.open, b.high, b.low, b.close, b.tick_volume) for b in want
            ], f"{tf} mismatch at index {i}"
            # the causal window is enforced: nothing older than the window leaks in
            assert all(b.time >= want[0].time for b in got) if want else True


def test_snapshot_construct_matches_full_validation():
    """The hot-path model_construct must equal a fully validated snapshot."""
    from xauusd.domain import AccountMode, MarketSnapshot
    from xauusd.research import _account

    bars = synthetic_bull_with_signal(n_pre=300, n_post=3)
    acct = _account(1, 10000.0, 10000.0, AccountMode.DEMO, bars[299].time)
    fast = snapshot_at_index(
        m15=bars, index=299, spread=0.02, account=acct, symbol_spec=make_spec(),
        dataset_version="t", synthetic_calendar=True,
    )
    validated = MarketSnapshot.model_validate(fast.model_dump())
    assert validated == fast


def test_bounded_window_matches_full_history_features():
    """The causal window must not change features once warmup has converged.

    Guards the quadratic-replay fix: a windowed snapshot at a late index must
    agree with the full-history snapshot on the values the strategy reads
    (M15 EMA20/ATR, H1 regime), since EMA/ATR seed influence decays to zero.
    """
    from xauusd.domain import AccountMode, AccountSnapshot
    from xauusd.features import build_features

    def _acct() -> AccountSnapshot:
        return AccountSnapshot(
            login=1, server="replay", company="replay", currency="USD",
            mode=AccountMode.DEMO, balance=10000.0, equity=10000.0, margin=0.0,
            margin_free=10000.0, margin_level=None, leverage=100, open_positions=0,
            pending_orders=0, server_time_utc=None, snapshot_at=T0,
        )

    bars = synthetic_bull_with_signal(n_pre=FEATURE_WINDOW_BARS + 200, n_post=5)
    index = len(bars) - 2
    spec = make_spec()
    acct = _acct()
    full = snapshot_at_index(
        m15=bars, index=index, spread=0.02, account=acct,
        symbol_spec=spec, dataset_version="t", window=len(bars),
    )
    bounded = snapshot_at_index(
        m15=bars, index=index, spread=0.02, account=acct,
        symbol_spec=spec, dataset_version="t", window=FEATURE_WINDOW_BARS,
    )
    assert len(bounded.bars["M15"]) == FEATURE_WINDOW_BARS
    assert bounded.bars["M15"][-1].time == full.bars["M15"][-1].time
    f_full = build_features(full)
    f_win = build_features(bounded)
    assert f_win["m15"]["last_ema20"] == pytest.approx(f_full["m15"]["last_ema20"], rel=1e-9)
    assert f_win["m15"]["last_atr"] == pytest.approx(f_full["m15"]["last_atr"], rel=1e-9)
    assert f_win["h1"]["regime"] == f_full["h1"]["regime"]
    # and the window never contains future bars
    assert all(b.time <= full.bars["M15"][-1].time for b in bounded.bars["M15"])


# ------------------------------------------------------------------ metrics


def _trade(net: float, r: float, session: str = "london") -> Trade:
    return Trade(
        decision_id="d", side="BUY", signal_time=T0, entry_time=T0, entry=2000.0,
        exit_time=T0, exit=2001.0, exit_reason="target", lots="0.01", cash_risk=10.0,
        net_pnl=net, r_multiple=r, session=session,
    )


def test_compute_metrics_win_rate_and_profit_factor():
    trades = [_trade(20, 2.0), _trade(-10, -1.0), _trade(30, 3.0)]
    m = compute_metrics(trades, starting_equity=1000.0, ending_equity=1040.0)
    assert m["trades"] == 3
    assert m["win_rate"] == pytest.approx(2 / 3)
    assert m["net"] == pytest.approx(40.0)
    assert m["profit_factor"] == pytest.approx(50.0 / 10.0)
    assert m["expectancy"] == pytest.approx(40.0 / 3)


def test_compute_metrics_max_drawdown():
    trades = [_trade(-30, -3.0), _trade(10, 1.0), _trade(10, 1.0)]
    m = compute_metrics(trades, starting_equity=1000.0, ending_equity=990.0)
    assert m["max_drawdown"] == pytest.approx(30.0)


def test_compute_metrics_empty():
    m = compute_metrics([], starting_equity=1000.0, ending_equity=1000.0)
    assert m["trades"] == 0
    assert m["profit_factor"] is None
    assert m["expectancy"] is None


def test_session_breakdown():
    trades = [_trade(10, 1.0, "london"), _trade(-5, -0.5, "london"), _trade(7, 0.7, "newyork")]
    sb = session_breakdown(trades)
    assert sb["london"]["trades"] == 2
    assert sb["london"]["wins"] == 1
    assert sb["newyork"]["net"] == pytest.approx(7.0)


# ------------------------------------------------------------------ backtest


def test_run_backtest_produces_a_trade():
    bars = synthetic_bull_with_signal()
    config = load_config()
    result = run_backtest(
        m15=bars, config=config, symbol_spec=make_spec(),
        spread=0.02, starting_balance=10000.0,
    )
    assert isinstance(result, BacktestResult)
    assert len(result.trades) >= 1
    t = result.trades[0]
    assert t.side == "BUY"
    assert t.exit_reason == "target"
    assert t.net_pnl > 0
    assert t.cash_risk > 0


def test_run_backtest_is_reproducible():
    bars = synthetic_bull_with_signal()
    config = load_config()
    a = run_backtest(m15=bars, config=config, symbol_spec=make_spec(), spread=0.02)
    b = run_backtest(m15=bars, config=config, symbol_spec=make_spec(), spread=0.02)
    assert [t.net_pnl for t in a.trades] == [t.net_pnl for t in b.trades]
    assert a.metrics == b.metrics
    assert a.ending_equity == b.ending_equity


def test_run_backtest_charges_costs():
    bars = synthetic_bull_with_signal()
    config = load_config()
    no_cost = run_backtest(
        m15=bars, config=config, symbol_spec=make_spec(), spread=0.02,
        commission_per_lot=Decimal("0"), swap_per_lot_per_bar=Decimal("0"),
    )
    with_cost = run_backtest(
        m15=bars, config=config, symbol_spec=make_spec(), spread=0.02,
        commission_per_lot=Decimal("1.0"), swap_per_lot_per_bar=Decimal("0.5"),
    )
    if no_cost.trades and with_cost.trades:
        assert with_cost.trades[0].net_pnl < no_cost.trades[0].net_pnl


def test_run_backtest_over_cap_spread_blocks_entries():
    """A spread beyond 0.10 * M15 ATR makes every entry a NO_TRADE."""
    bars = synthetic_bull_with_signal()
    config = load_config()
    result = run_backtest(m15=bars, config=config, symbol_spec=make_spec(), spread=2.0)
    assert result.metrics["trades"] == 0
    assert result.blocked_counts.get("GATE_SPREAD_CAP", 0) > 0


def test_high_impact_event_blocks_the_signal_bar():
    """A USD high-impact release at the signal close turns the trade into NO_TRADE."""
    from xauusd.domain import Importance, MarketEvent

    bars = synthetic_bull_with_signal()
    config = load_config()
    baseline = run_backtest(
        m15=bars, config=config, symbol_spec=make_spec(), spread=0.02, events=[]
    )
    assert baseline.metrics["trades"] >= 1

    signal_close = bars[260].time + timedelta(minutes=15)  # signal bar closes here
    event = MarketEvent(
        event_id="cpi-test", title="US Consumer Price Index", importance=Importance.HIGH,
        scheduled_utc=signal_close, source="test",
    )
    # real-calendar replay path (the synthetic wrapper would be mutually exclusive)
    blocked = _run_backtest(
        m15=bars, config=config, symbol_spec=make_spec(), spread=0.02, events=[event]
    )
    assert any(k.startswith("EVENT_BLOCK") for k in blocked.blocked_counts)
    window_end = signal_close + timedelta(minutes=30)
    assert all(t.signal_time > window_end for t in blocked.trades), (
        "no trade may be decided inside the news window"
    )
    assert len(blocked.trades) < len(baseline.trades) + 1  # the window trade is gone


def test_write_report_json(tmp_path):
    bars = synthetic_bull_with_signal()
    config = load_config()
    result = run_backtest(m15=bars, config=config, symbol_spec=make_spec(), spread=0.02)
    path = write_report(result, tmp_path / "report.json", label="synthetic-test")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["label"] == "synthetic-test"
    assert "metrics" in payload
    assert "trades" in payload
    assert payload["metrics"]["trades"] == len(result.trades)
