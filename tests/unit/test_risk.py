"""Task 5 tests: risk engine gates and decision output (PLAN.md section 6).

Behavioral coverage: minimum lot exceeds budget, volume rounds down,
rejected stop distance, event block, NO TRADE always carries zero
executable volume, all gates pass -> BUY/SELL, no candidate -> WAIT,
advisory mode still produces sized advice.

Fixture economics (realistic XAUUSD): tick_size 0.01, tick_value 1.0
($1 per 0.01 move per 100oz lot => contract value $100 per $1 move).
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from xauusd.config import Config, RiskLimits, load_config
from xauusd.domain import (
    AccountMode,
    AccountSnapshot,
    Candidate,
    Decision,
    MarketSnapshot,
    Quote,
    Side,
    SymbolSpec,
    MarketEvent,
    Importance,
)
from xauusd.risk import (
    RiskState,
    compute_budgets,
    evaluate,
    event_blockers,
    max_lot_from_risk,
    simulated_order_calc_margin,
    simulated_order_calc_profit,
    spread_ok,
    stop_distance_ok,
)

UTC = timezone.utc


def test_high_impact_snapshot_event_blocks_entry():
    now = dt(2026, 11, 1, 10)
    event = MarketEvent(event_id="cpi", title="CPI", importance=Importance.HIGH, scheduled_utc=now)
    decision = evaluate(make_snapshot(events=[event]), make_candidate(), load_config(), now=now)
    assert decision.action.value == "NO_TRADE"
    assert any("EVENT_BLOCK_HIGH_IMPACT" in b for b in decision.blockers)


def test_entry_risk_fits_remaining_daily_allowance():
    from xauusd.risk import RiskState
    state = RiskState(broker_day="2026-11-01", realized_loss=360, high_water_equity=10000)
    decision = evaluate(make_snapshot(), make_candidate(), load_config(), now=dt(2026, 11, 1, 10), risk_state=state)
    assert decision.cash_risk is None or decision.cash_risk <= 40


def test_advisory_configuration_keeps_advisory_decision_mode():
    decision = evaluate(make_snapshot(), make_candidate(), load_config(), now=dt(2026, 11, 1, 10))
    assert decision.mode is AccountMode.ADVISORY


def test_rollover_window_spans_midnight():
    assert event_blockers(dt(2026, 11, 1, 23, 50), daily_rollover_h_m=(0, 0))


def test_weekly_close_blocks_late_friday():
    assert event_blockers(dt(2026, 11, 6, 21, 30), weekly_close_h_m=(22, 0))


def dt(y: int, m: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> datetime:
    return datetime(y, m, d, h, mi, s, tzinfo=UTC)


# ------------------------------------------------------------------ builders


def make_quote(**over) -> Quote:
    base = dict(
        symbol="XAUUSD",
        bid=2000.10,
        ask=2000.30,
        time=dt(2026, 11, 1, 10, 0),
        received_at=dt(2026, 11, 1, 10, 0),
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
        server_time_utc=dt(2026, 11, 1, 10, 0),
        snapshot_at=dt(2026, 11, 1, 10, 0),
    )
    base.update(over)
    return AccountSnapshot(**base)


def make_candidate(**over) -> Candidate:
    base = dict(
        symbol="XAUUSD",
        side=Side.BUY,
        entry=2000.30,        # ask (BUY enters ask)
        reference_bid=2000.10,
        reference_ask=2000.30,
        stop=1998.30,         # distance 2.0 = 1.0 ATR
        target=2004.30,
        atr=2.0,
        expiry=dt(2026, 11, 1, 10, 30),
        created_at=dt(2026, 11, 1, 10, 0),
        strategy_version="ema-pullback-r1",
        trigger_note="test",
        signal_bar_time=dt(2026, 11, 1, 10, 0),
    )
    base.update(over)
    return Candidate(**base)


def make_snapshot(**over) -> MarketSnapshot:
    base = dict(
        symbol="XAUUSD",
        quote=make_quote(),
        bars={},
        symbol_spec=make_spec(),
        account=make_account(),
        source_health=[],
        events=[],
        dataset_version="ds-test",
        snapshot_at=dt(2026, 11, 1, 10, 0),
    )
    base.update(over)
    return MarketSnapshot(**base)


# ------------------------------------------------------------------ stop distance


def test_stop_distance_ok_bounds():
    assert stop_distance_ok(2000.0, 1999.0, 1.0) is True   # 1.0 ATR
    assert stop_distance_ok(2000.0, 1999.2, 1.0) is True   # 0.8 ATR boundary
    assert stop_distance_ok(2000.0, 1999.3, 1.0) is False  # 0.7 ATR below
    assert stop_distance_ok(2000.0, 1997.0, 1.0) is True   # 3.0 ATR boundary
    assert stop_distance_ok(2000.0, 1996.8, 1.0) is False  # 3.2 ATR above
    assert stop_distance_ok(2000.0, 1999.0, 0.0) is False   # zero ATR


def test_stop_distance_ok_sell():
    assert stop_distance_ok(2001.0, 2002.0, 1.0) is True  # mirrored


# ------------------------------------------------------------------ spread cap


def test_high_water_tracks_equity_not_cumulative_pnl():
    """A winning trade must not inflate the watermark above real equity.

    Regression: applying +25 twice from a 10,000 account left the watermark at
    10,050 while equity was 9,990, so a 6% drawdown halt fired on a 0.1% loss.
    """
    state = RiskState(broker_day="2026-12-07", high_water_equity=10_000.0)
    state = state.apply_trade(+10.0, equity_after=10_010.0)
    state = state.apply_trade(-20.0, equity_after=9_990.0)
    assert state.high_water_equity == 10_010.0
    assert state.high_water_equity - 9_990.0 < 0.06 * 10_000.0


def test_spread_ok():
    assert spread_ok(2000.10, 2000.30, 2.0) is True   # 0.20 <= 0.20 boundary
    assert spread_ok(2000.10, 2000.20, 2.0) is True   # 0.10 <= 0.20
    assert spread_ok(2000.10, 2000.30, 1.0) is False   # 0.20 > 0.10
    assert spread_ok(2000.10, 2000.30, 0.0) is False   # zero ATR


# ------------------------------------------------------------------ order_calc simulation


def test_simulated_order_calc_profit():
    # $1.0 move, tick 0.01 -> 100 ticks * $1.0 * 1 lot = $100
    p = simulated_order_calc_profit(
        entry=2000.0, stop=1999.0, volume=Decimal("1"),
        tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
    )
    assert p == Decimal("100")
    # $2.0 move, 0.5 lots -> 200 ticks * $1.0 * 0.5 = $100
    p2 = simulated_order_calc_profit(
        entry=2000.0, stop=1998.0, volume=Decimal("0.5"),
        tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
    )
    assert p2 == Decimal("100")


def test_simulated_order_calc_margin():
    # notional 2000 * 100oz * 1 lot = 200000; /100 leverage = 2000
    m = simulated_order_calc_margin(
        entry=2000.0, volume=Decimal("1"),
        tick_size=Decimal("0.01"), tick_value=Decimal("1.0"), leverage=100,
    )
    assert m == Decimal("2000")


# ------------------------------------------------------------------ lot sizing


def test_max_lot_from_risk_rounds_down():
    # budget=25, $1 move costs $100/lot -> 0.25 lots
    lots = max_lot_from_risk(
        budget=25.0, entry=2000.0, stop=1999.0,
        tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
    )
    assert lots == Decimal("0.25")


def test_max_lot_fees_cannot_exceed_budget():
    # per_lot = 100 + 0.5 + 0.5 = 101 -> 25/101 = 0.2475 -> rounds DOWN to 0.24
    lots = max_lot_from_risk(
        budget=25.0, entry=2000.0, stop=1999.0,
        tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
        commission_per_lot=Decimal("0.5"), slippage_per_lot=Decimal("0.5"),
    )
    assert lots == Decimal("0.24")
    cost = (
        simulated_order_calc_profit(
            entry=2000.0, stop=1999.0, volume=lots,
            tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        )
        + Decimal("0.5") * lots + Decimal("0.5") * lots
    )
    assert float(cost) <= 25.0


def test_max_lot_rejects_when_min_lot_exceeds_budget():
    # budget=2.0, $1 move costs $100/lot -> 0.02 lots < volume_min 0.5 -> reject
    lots = max_lot_from_risk(
        budget=2.0, entry=2000.0, stop=1999.0,
        tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.5"), volume_max=Decimal("100"),
    )
    assert lots == Decimal("0")


def test_max_lot_clamps_to_volume_max():
    lots = max_lot_from_risk(
        budget=1_000_000.0, entry=2000.0, stop=1999.0,
        tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
    )
    assert lots == Decimal("100")


def test_max_lot_zero_budget():
    lots = max_lot_from_risk(
        budget=0.0, entry=2000.0, stop=1999.0,
        tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
    )
    assert lots == Decimal("0")


# ------------------------------------------------------------------ budgets


def test_compute_budgets():
    account = make_account(equity=10000.0)
    limits = RiskLimits()
    budgets = compute_budgets(account, limits)
    assert budgets.per_trade == 25.0
    assert budgets.aggregate_open == 50.0
    assert budgets.broker_day_loss == 100.0
    assert budgets.drawdown_limit == 500.0


def test_compute_budgets_small_account_profile():
    account = make_account(equity=10000.0)
    budgets = compute_budgets(account, load_config().risk)
    # Corrected PLAN section 6 defaults (2026-12-13): 0.25% per trade,
    # 0.50% aggregate, 1% day loss, 5% drawdown.
    assert budgets.per_trade == 25.0
    assert budgets.aggregate_open == 50.0
    assert budgets.broker_day_loss == 100.0
    assert budgets.drawdown_limit == 500.0


# ------------------------------------------------------------------ event blockers


def test_event_blockers_high_impact_within_window():
    now = dt(2026, 11, 1, 10, 0)
    ev = dt(2026, 11, 1, 9, 45)  # window [9:15, 10:15]
    blockers = event_blockers(now, high_impact_events=[{"time": ev, "title": "CPI"}])
    assert any("EVENT_BLOCK_HIGH_IMPACT" in b for b in blockers)


def test_event_blockers_none_outside_window():
    now = dt(2026, 11, 1, 10, 0)
    ev = dt(2026, 11, 1, 8, 0)  # window [7:30, 8:30]
    blockers = event_blockers(now, high_impact_events=[{"time": ev, "title": "CPI"}])
    assert blockers == []


def test_event_blockers_fomc_conference_window():
    now = dt(2026, 11, 1, 10, 0)
    decision = dt(2026, 11, 1, 9, 45)
    conf = dt(2026, 11, 1, 9, 50)
    blockers = event_blockers(now, fomc_events=[{"time": decision, "conference_time": conf, "title": "FOMC"}])
    assert any("EVENT_BLOCK_FOMC" in b for b in blockers)


# ------------------------------------------------------------------ evaluate full pipeline


def test_evaluate_returns_buy_when_all_gates_pass():
    snap = make_snapshot()
    cand = make_candidate()
    config = load_config()
    decision = evaluate(snap, cand, config)
    assert decision.action.value == "BUY"
    # budget = min(0.25% * 10000 = 25, 0.5% * 10000 = 50, 1% * 10000 = 100) = 25
    # cost per lot = 200 ticks * $1.0 = $200 -> lots = 25/200 = 0.12 (rounded down)
    assert decision.lots == Decimal("0.12")
    assert decision.cash_risk is not None and decision.cash_risk <= 25.0
    assert decision.blockers == []
    assert decision.candidate is cand
    assert decision.symbol == "XAUUSD"
    assert decision.mode is AccountMode.ADVISORY


def test_evaluate_mirrored_sell_when_all_gates_pass():
    snap = make_snapshot()
    # SELL: enter bid, stop above, target below
    cand = make_candidate(
        side=Side.SELL, entry=2000.10, stop=2002.10, target=1996.10, atr=2.0,
    )
    config = load_config()
    decision = evaluate(snap, cand, config)
    assert decision.action.value == "SELL"
    assert decision.lots is not None and decision.lots > 0


def test_evaluate_no_trade_when_stop_distance_too_large():
    snap = make_snapshot()
    cand = make_candidate(stop=1993.0, atr=2.0)  # distance 7.3 > 3.0*2.0=6.0
    config = load_config()
    decision = evaluate(snap, cand, config)
    assert decision.action.value == "NO_TRADE"
    assert any("GATE_STOP_DISTANCE" in b for b in decision.blockers)
    assert decision.lots is None
    assert decision.cash_risk is None


def test_evaluate_no_trade_when_stop_distance_too_small():
    snap = make_snapshot()
    cand = make_candidate(stop=1999.5, atr=2.0)  # distance 0.8 < 0.8*2.0=1.6
    config = load_config()
    decision = evaluate(snap, cand, config)
    assert decision.action.value == "NO_TRADE"
    assert any("GATE_STOP_DISTANCE" in b for b in decision.blockers)


def test_evaluate_no_trade_when_spread_cap_exceeded():
    snap = make_snapshot(quote=make_quote(bid=2000.10, ask=2000.50))  # spread 0.40 > 0.20
    cand = make_candidate()
    config = load_config()
    decision = evaluate(snap, cand, config)
    assert decision.action.value == "NO_TRADE"
    assert any("GATE_SPREAD_CAP" in b for b in decision.blockers)


def test_evaluate_no_trade_when_min_lot_exceeds_budget():
    snap = make_snapshot(account=make_account(equity=5.0))  # budget 0.10 < min-lot cost
    cand = make_candidate()
    config = load_config()
    decision = evaluate(snap, cand, config)
    assert decision.action.value == "NO_TRADE"
    assert decision.lots is None
    assert decision.cash_risk is None


def test_evaluate_wait_when_no_candidate():
    snap = make_snapshot()
    config = load_config()
    decision = evaluate(snap, None, config)
    assert decision.action.value == "WAIT"
    assert decision.lots is None
    assert decision.cash_risk is None


def test_evaluate_no_trade_when_symbol_not_tradeable():
    snap = make_snapshot(symbol_spec=make_spec(trade_allowed=False))
    cand = make_candidate()
    config = load_config()
    decision = evaluate(snap, cand, config)
    assert decision.action.value == "NO_TRADE"
    assert any("SYMBOL_NOT_TRADEABLE" in b for b in decision.blockers)


def test_advisory_mode_produces_sized_advice():
    """Advisory mode still explains a BUY with sized lots (only the
    OrderIntent layer refuses to execute advisory advice)."""
    snap = make_snapshot(account=make_account(mode=AccountMode.ADVISORY))
    cand = make_candidate()
    config = load_config()
    decision = evaluate(snap, cand, config)
    assert decision.action.value == "BUY"
    assert decision.mode is AccountMode.ADVISORY
    assert decision.lots is not None and decision.lots > 0


def test_no_trade_always_zero_executable_volume():
    snap = make_snapshot()
    cand = make_candidate()
    config = load_config()
    bad = [
        evaluate(make_snapshot(quote=make_quote(bid=2000.10, ask=2000.50)), cand, config),
        evaluate(make_snapshot(symbol_spec=make_spec(trade_allowed=False)), cand, config),
        evaluate(make_snapshot(account=make_account(equity=5.0)), cand, config),
        evaluate(snap, make_candidate(stop=1993.0), config),
        evaluate(snap, None, config),
    ]
    for d in bad:
        if d.action.value in ("NO_TRADE", "WAIT"):
            assert d.lots is None
            assert d.cash_risk is None
            assert d.risk_pct_equity is None


def test_load_config_has_risk_limits():
    config = load_config()
    assert config.risk.planned_risk_per_trade == 0.0025
    assert config.risk.aggregate_open_risk == 0.005
    assert config.risk.broker_day_loss_halt == 0.01
    assert config.risk.equity_drawdown_halt == 0.05
    assert config.risk.free_margin_reserve == 0.50


def test_decision_is_frozen():
    snap = make_snapshot()
    cand = make_candidate()
    config = load_config()
    decision = evaluate(snap, cand, config)
    with pytest.raises(ValidationError):
        decision.action = "SELL"  # frozen model rejects assignment


def test_all_decision_results_validate():
    """Every produced Decision passes the domain contract (immutability,
    volume/action consistency, UTC timestamps)."""
    snap = make_snapshot()
    cand = make_candidate()
    config = load_config()
    for d in (
        evaluate(snap, cand, config),
        evaluate(snap, None, config),
        evaluate(make_snapshot(quote=make_quote(bid=2000.10, ask=2000.50)), cand, config),
    ):
        assert isinstance(d, Decision)
        assert d.created_at.tzinfo is not None


# ------------------------------------------------------------------ broker stops/freeze levels


def test_stops_level_blocks_too_tight_stop():
    # broker requires 500 points (5.00) minimum; structural stop is 2.00 away
    snap = make_snapshot(symbol_spec=make_spec(stops_level_points=500))
    decision = evaluate(snap, make_candidate(), load_config())
    assert decision.action.value == "NO_TRADE"
    assert "GATE_STOPS_LEVEL" in decision.blockers


def test_stops_level_inert_when_zero():
    snap = make_snapshot(symbol_spec=make_spec(stops_level_points=0, freeze_level_points=0))
    decision = evaluate(snap, make_candidate(), load_config())
    assert decision.action.value == "BUY"


# ------------------------------------------------------------------ non-USD conversion


def test_currency_conversion_required_when_currencies_differ():
    snap = make_snapshot(
        symbol_spec=make_spec(currency_profit="USD"),
        account=make_account(currency="EUR"),
    )
    decision = evaluate(snap, make_candidate(), load_config())
    assert decision.action.value == "NO_TRADE"
    assert "GATE_CURRENCY_CONVERSION" in decision.blockers
    assert decision.lots is None and decision.cash_risk is None


def test_currency_conversion_applied_to_lot_sizing():
    # 25 EUR budget (0.25% of 10000), $200/lot risk at 0.9 USD->EUR = 180 EUR/lot
    # -> 25/180 = 0.1388 -> rounds DOWN to 0.13 lots; cash risk = 0.13 * 200 * 0.9 = 23.4
    snap = make_snapshot(
        symbol_spec=make_spec(currency_profit="USD"),
        account=make_account(currency="EUR"),
    )
    decision = evaluate(snap, make_candidate(), load_config(), conversion_rate=Decimal("0.9"))
    assert decision.action.value == "BUY"
    assert decision.lots == Decimal("0.13")
    assert decision.cash_risk is not None and decision.cash_risk <= 25.0


# ------------------------------------------------------------------ manual / external exposure


def test_pending_order_blocks_entry():
    snap = make_snapshot(account=make_account(pending_orders=1))
    decision = evaluate(snap, make_candidate(), load_config())
    assert decision.action.value == "NO_TRADE"
    assert "GATE_PENDING_ORDER" in decision.blockers
    assert decision.lots is None


def test_open_position_blocks_entry():
    snap = make_snapshot(account=make_account(open_positions=1))
    decision = evaluate(snap, make_candidate(), load_config())
    assert decision.action.value == "NO_TRADE"
    assert "GATE_OPEN_POSITION_EXISTS" in decision.blockers
    assert decision.lots is None


# ------------------------------------------------------------------ loss / drawdown halts


def test_floating_loss_halt_from_account():
    # balance - equity = 400 floating loss > 1% (96) broker-day loss budget
    snap = make_snapshot(account=make_account(balance=10000.0, equity=9600.0))
    decision = evaluate(snap, make_candidate(), load_config())
    assert decision.action.value == "NO_TRADE"
    assert "GATE_DAY_LOSS_HALT" in decision.blockers


def test_floating_loss_halt_survives_restart(tmp_path):
    from xauusd.risk import RiskState, load_risk_state, save_risk_state

    path = tmp_path / "risk_state.json"
    save_risk_state(RiskState(broker_day="2026-11-01", realized_loss=400.0), path)
    # simulate a process restart: reload from disk
    loaded = load_risk_state(path)
    assert loaded is not None and loaded.realized_loss == 400.0

    snap = make_snapshot()  # equity 10000 -> day-loss budget 400
    config = load_config()
    halted = evaluate(snap, make_candidate(), config, risk_state=loaded)
    assert halted.action.value == "NO_TRADE"
    assert "GATE_DAY_LOSS_HALT" in halted.blockers
    # identical account without the persisted loss is still actionable
    fresh = evaluate(snap, make_candidate(), config)
    assert fresh.action.value == "BUY"


def test_drawdown_halt_requires_review():
    from xauusd.risk import RiskState

    state = RiskState(broker_day="2026-11-01", high_water_equity=10000.0)
    # equity 11% below high-water -> beyond the 10% drawdown halt
    snap = make_snapshot(account=make_account(balance=8900.0, equity=8900.0))
    decision = evaluate(snap, make_candidate(), load_config(), risk_state=state)
    assert decision.action.value == "NO_TRADE"
    assert "GATE_DRAWDOWN_HALT" in decision.blockers


def test_max_fills_per_broker_day_blocks():
    from xauusd.risk import RiskState

    state = RiskState(broker_day="2026-11-01", fills_today=3)
    decision = evaluate(make_snapshot(), make_candidate(), load_config(), risk_state=state)
    assert decision.action.value == "NO_TRADE"
    assert "GATE_MAX_FILLS_PER_DAY" in decision.blockers


def test_consecutive_loss_pause():
    from xauusd.risk import RiskState

    state = RiskState(broker_day="2026-11-01", consecutive_losses=2)
    decision = evaluate(make_snapshot(), make_candidate(), load_config(), risk_state=state)
    assert decision.action.value == "NO_TRADE"
    assert "GATE_CONSECUTIVE_LOSS_PAUSE" in decision.blockers


def test_risk_state_roundtrip_is_validated(tmp_path):
    from xauusd.risk import RiskState, load_risk_state, save_risk_state

    path = tmp_path / "state.json"
    assert load_risk_state(path) is None  # first run
    save_risk_state(RiskState(broker_day="2026-11-01", realized_loss=12.5, fills_today=1), path)
    again = load_risk_state(path)
    assert again == RiskState(broker_day="2026-11-01", realized_loss=12.5, fills_today=1)
