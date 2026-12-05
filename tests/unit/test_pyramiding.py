"""Pyramiding engine tests (Phase 11).

The engine must be disabled by default, never average down, never martingale,
never grid, cap entries per mode, enforce combined risk and basket-loss limits,
count per-signal entries, respect exhaustion and confirmation, and compute
basket metrics for hedging and netting accounts.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from xauusd.pyramiding import (
    AccountType,
    BasketMetrics,
    Campaign,
    ExpansionContext,
    ExpansionDecision,
    PositionEntry,
    PyramidingConfig,
    PyramidingMode,
    evaluate_expansion,
)

UTC = timezone.utc


def dt(h: int = 10, mi: int = 0) -> datetime:
    return datetime(2026, 11, 1, h, mi, tzinfo=UTC)


def pos(
    ticket: int = 1,
    entry: float = 2000.0,
    stop: float = 1990.0,
    lots: float = 0.1,
    risk: float = 100.0,
    side: str = "BUY",
    signal_id: str = "sig-1",
) -> PositionEntry:
    return PositionEntry(
        ticket=ticket,
        side=side,  # type: ignore[arg-type]
        entry=entry,
        stop=stop,
        lots=lots,
        risk_amount=risk,
        opened_at=dt(10, ticket),
        signal_id=signal_id,
        strategy="ema-pullback-r1",
    )


def campaign(positions: list[PositionEntry] | None = None, **over) -> Campaign:
    base = dict(
        campaign_id="cmp-1",
        symbol="XAUUSD",
        side="BUY",  # type: ignore[arg-type]
        positions=positions or [pos()],
        contract_value_per_unit=100.0,
        initial_risk=100.0,
        realized_pnl=0.0,
        peak_basket_profit=0.0,
        account_type=AccountType.HEDGING,
    )
    base.update(over)
    return Campaign(**base)


def ctx(**over) -> ExpansionContext:
    base = dict(
        price=2015.0,
        equity=10000.0,
        free_margin=8000.0,
        margin_required=100.0,
        fresh_confirmation=True,
        regime_ok=True,
        spread_ok=True,
        event_ok=True,
        exhaustion=False,
        entries_for_signal=0,
    )
    base.update(over)
    return ExpansionContext(**base)


def trend_cfg(**over) -> PyramidingConfig:
    base = dict(enabled=True, mode=PyramidingMode.TREND_EXPANSION)
    base.update(over)
    return PyramidingConfig(**base)


# ------------------------------------------------------------------ config safety


def test_disabled_by_default():
    assert PyramidingConfig().enabled is False
    assert PyramidingConfig().mode is PyramidingMode.CAPITAL_PRESERVATION


def test_default_allocations_match_phase11():
    c = PyramidingConfig()
    assert c.risk_allocations == [0.005, 0.003, 0.002]
    assert c.max_combined_risk == 0.01
    assert c.max_entries == 3
    assert c.min_progress_r == 1.0


@pytest.mark.parametrize(
    "bad",
    [
        {"allow_martingale": True},
        {"allow_averaging_down": True},
        {"allow_grid": True},
    ],
)
def test_forbidden_behaviours_rejected(bad):
    with pytest.raises(ValidationError):
        PyramidingConfig(**bad)


def test_allocations_must_be_non_increasing():
    with pytest.raises(ValidationError):
        PyramidingConfig(risk_allocations=[0.002, 0.005])


def test_combined_risk_cannot_exceed_cap():
    with pytest.raises(ValidationError):
        PyramidingConfig(max_combined_risk=0.02, risk_allocations=[0.02])


# ------------------------------------------------------------------ gate: disabled / defensive


def test_no_expansion_when_disabled():
    d = evaluate_expansion(campaign(), ctx(), PyramidingConfig())
    assert not d.allowed
    assert "pyramiding disabled" in d.reasons[0].lower()


def test_no_expansion_in_defensive_mode():
    d = evaluate_expansion(campaign(), ctx(), trend_cfg(mode=PyramidingMode.DEFENSIVE))
    assert not d.allowed


def test_capital_preservation_allows_single_entry_only():
    cfg = trend_cfg(mode=PyramidingMode.CAPITAL_PRESERVATION)
    d = evaluate_expansion(campaign(), ctx(), cfg)
    assert not d.allowed


# ------------------------------------------------------------------ gate: profitability / progress


def test_no_expansion_when_basket_losing():
    # price below entry -> unrealized negative
    d = evaluate_expansion(campaign(), ctx(price=1995.0), trend_cfg())
    assert not d.allowed
    assert any("not profitable" in r.lower() for r in d.reasons)


def test_no_expansion_below_min_progress():
    # +0.5R profit (risk 100, so +50) is below the 1R minimum
    d = evaluate_expansion(campaign(), ctx(price=2005.0), trend_cfg())
    assert not d.allowed
    assert any("progress" in r.lower() for r in d.reasons)


def test_expansion_allowed_at_1r_progress():
    # 0.05 lots at 100 cvu: +10 price = +50 = 1R of initial risk 50;
    # stop risk 50 + next 30 stays within the 1% (100) combined cap.
    c = campaign([pos(lots=0.05, risk=50.0)], initial_risk=50.0)
    d = evaluate_expansion(c, ctx(price=2010.0), trend_cfg())
    assert d.allowed
    assert d.risk_fraction == pytest.approx(0.003)  # second entry allocation


# ------------------------------------------------------------------ gate: confirmation / regime / exhaustion


def test_no_expansion_without_fresh_confirmation():
    d = evaluate_expansion(
        campaign(), ctx(price=2015.0, fresh_confirmation=False), trend_cfg()
    )
    assert not d.allowed


def test_no_expansion_when_regime_unsupportive():
    d = evaluate_expansion(campaign(), ctx(price=2015.0, regime_ok=False), trend_cfg())
    assert not d.allowed


def test_no_expansion_when_exhausted():
    d = evaluate_expansion(campaign(), ctx(price=2015.0, exhaustion=True), trend_cfg())
    assert not d.allowed
    assert any("exhaust" in r.lower() for r in d.reasons)


def test_no_expansion_on_bad_spread_or_events():
    assert not evaluate_expansion(campaign(), ctx(price=2015.0, spread_ok=False), trend_cfg()).allowed
    assert not evaluate_expansion(campaign(), ctx(price=2015.0, event_ok=False), trend_cfg()).allowed


# ------------------------------------------------------------------ gate: counts / per-signal


def test_max_entries_per_signal():
    d = evaluate_expansion(
        campaign(), ctx(price=2015.0, entries_for_signal=1), trend_cfg()
    )
    assert not d.allowed


def test_mode_entry_caps():
    two = [pos(ticket=1), pos(ticket=2, entry=2010.0, stop=2000.0)]
    assert not evaluate_expansion(campaign(two), ctx(price=2025.0), trend_cfg(mode=PyramidingMode.STANDARD)).allowed
    three = two + [pos(ticket=3, entry=2020.0, stop=2010.0)]
    assert not evaluate_expansion(campaign(three), ctx(price=2035.0), trend_cfg()).allowed


# ------------------------------------------------------------------ gate: risk capacity


def test_no_expansion_when_combined_risk_exceeds_cap():
    # existing stop risk 100 = 1% of 10k equity -> any new risk exceeds the 1% cap
    big = [pos(risk=100.0, lots=0.2)]
    d = evaluate_expansion(
        campaign(big, initial_risk=100.0), ctx(price=2030.0), trend_cfg()
    )
    assert not d.allowed
    assert any("combined" in r.lower() or "risk" in r.lower() for r in d.reasons)


def test_no_expansion_when_margin_utilization_too_high():
    c = campaign([pos(lots=0.05, risk=50.0)], initial_risk=50.0)
    d = evaluate_expansion(
        c,
        ctx(price=2010.0, margin_required=9000.0, free_margin=9500.0),
        trend_cfg(),
    )
    assert not d.allowed
    assert any("margin" in r.lower() for r in d.reasons)


# ------------------------------------------------------------------ no averaging down / no opposite side


def test_no_averaging_down():
    # basket still +1R overall (first entry far lower), but price is below the
    # LAST entry -> adding here would average down.
    d = evaluate_expansion(
        campaign([pos(ticket=1, entry=1990.0, stop=1980.0), pos(ticket=2, entry=2010.0, stop=2000.0)]),
        ctx(price=2005.0),
        trend_cfg(),
    )
    assert not d.allowed
    assert any("averag" in r.lower() for r in d.reasons)


def test_no_opposite_direction_entry():
    d = evaluate_expansion(campaign(), ctx(price=2015.0, side="SELL"), trend_cfg())
    assert not d.allowed


# ------------------------------------------------------------------ basket metrics


def test_basket_metrics_weighted_entry_and_volume():
    c = campaign(
        [
            pos(ticket=1, entry=2000.0, lots=0.1, stop=1995.0),
            pos(ticket=2, entry=2010.0, lots=0.2, stop=2005.0),
        ]
    )
    m = c.metrics(price=2015.0, margin_used=500.0, equity=10000.0)
    assert isinstance(m, BasketMetrics)
    assert m.total_volume == pytest.approx(0.3)
    assert m.weighted_avg_entry == pytest.approx((2000 * 0.1 + 2010 * 0.2) / 0.3)
    # unrealized = (15*0.1 + 5*0.2) * 100
    assert m.unrealized_pnl == pytest.approx((15 * 0.1 + 5 * 0.2) * 100)
    assert m.margin_utilization == pytest.approx(0.05)


def test_basket_metrics_potential_loss_if_all_stops():
    c = campaign(
        [
            pos(ticket=1, entry=2000.0, lots=0.1, stop=1995.0),
            pos(ticket=2, entry=2010.0, lots=0.2, stop=2005.0),
        ]
    )
    m = c.metrics(price=2015.0, margin_used=0.0, equity=10000.0)
    # loss at stops = (-5*0.1 + -5*0.2) * 100 = -150
    assert m.potential_loss_all_stops == pytest.approx(-150.0)
    # remaining downside from 2015 to stops = (20*0.1 + 10*0.2) * 100
    assert m.remaining_downside == pytest.approx((20 * 0.1 + 10 * 0.2) * 100)


def test_basket_metrics_profitable_stops_give_positive_loss():
    c = campaign([pos(ticket=1, entry=2000.0, lots=0.1, stop=2015.0)])
    m = c.metrics(price=2016.0, margin_used=0.0, equity=10000.0)
    assert m.potential_loss_all_stops == pytest.approx(150.0)  # profit locked at stop


def test_campaign_peak_profit_tracking():
    c = campaign()
    m1 = c.metrics(price=2015.0, margin_used=0.0, equity=10000.0)
    assert c.with_peak(price=2015.0, margin_used=0.0, equity=10000.0).peak_basket_profit >= m1.unrealized_pnl
    # a lower price never reduces the recorded peak
    higher = c.with_peak(price=2020.0, margin_used=0.0, equity=10000.0)
    lower = higher.with_peak(price=2005.0, margin_used=0.0, equity=10000.0)
    assert lower.peak_basket_profit == higher.peak_basket_profit


# ------------------------------------------------------------------ netting vs hedging


def test_netting_account_requires_non_weakening_stop():
    c = campaign(account_type=AccountType.NETTING)
    ok = c.apply_entry(pos(ticket=2, entry=2010.0, stop=2005.0), new_basket_stop=1998.0)
    assert ok.positions[-1].ticket == 2
    with pytest.raises(ValueError):
        c.apply_entry(pos(ticket=3, entry=2020.0, stop=2012.0), new_basket_stop=1985.0)


def test_hedging_account_keeps_independent_positions():
    c = campaign(account_type=AccountType.HEDGING)
    new = c.apply_entry(pos(ticket=2, entry=2010.0, stop=2005.0))
    assert [p.ticket for p in new.positions] == [1, 2]
    assert new.positions[0].stop == 1990.0  # untouched


# ------------------------------------------------------------------ decision model


def test_decision_is_immutable():
    d = evaluate_expansion(campaign(), ctx(price=2015.0), trend_cfg())
    assert isinstance(d, ExpansionDecision)
    with pytest.raises(ValidationError):
        d.allowed = False  # frozen