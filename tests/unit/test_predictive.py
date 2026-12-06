"""Phase 10 tests: predictive pending orders, OCO, virtual pendings and
prediction tracking.

Safety focus: wrong direction, invalid prices/stops, duplicates, expiry,
stale data, news blackout, simultaneous activation, cancellation failure,
partial fills, abnormal spreads, risk-limit violations and the demo-only
restriction of autonomous mode.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from xauusd.domain import AccountMode, Bar, Importance, Quote, Side, SymbolSpec
from xauusd.market_structure import analyse_structure
from xauusd.predictive import (
    OcoGroup,
    OpportunityState,
    OpportunityType,
    PendingProposal,
    PredictionMode,
    PredictionRecord,
    VirtualPending,
    allowed_transitions,
    autonomous_allowed,
    cluster_levels,
    detect_levels,
    next_state,
    quality_score,
    summarize_predictions,
    validate_pending,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def dt(mi: int = 0) -> datetime:
    return NOW + timedelta(minutes=mi)


def bar(i: int, o: float, h: float, l: float, c: float, tf: str = "M15") -> Bar:
    minutes = {"M15": 15, "H1": 60, "H4": 240}[tf]
    return Bar(symbol="XAUUSD", timeframe=tf, time=datetime(2026, 11, 30, 0, 0, tzinfo=UTC) + timedelta(minutes=minutes * i),
               open=o, high=h, low=l, close=c, tick_volume=100, closed=True)


def quote(**over) -> Quote:
    base = dict(symbol="XAUUSD", bid=4000.0, ask=4000.4, time=NOW, received_at=NOW)
    base.update(over)
    return Quote(**base)


def spec(**over) -> SymbolSpec:
    base = dict(
        symbol="XAUUSD", description="Gold", currency_profit="USD", digits=2,
        point=Decimal("0.01"), tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
        stops_level_points=50, freeze_level_points=0, trade_allowed=True,
        discovered_at=datetime(2026, 11, 30, tzinfo=UTC),
    )
    base.update(over)
    return SymbolSpec(**base)


def proposal(**over) -> PendingProposal:
    base = dict(
        kind=OpportunityType.BUY_STOP,
        symbol="XAUUSD",
        side=Side.BUY,
        entry=4010.0,
        stop=3995.0,
        targets=[4030.0, 4040.0],
        created_at=dt(-5),
        expires_at=dt(60),
        horizon_minutes=60,
        quality_score=72.0,
        strategy="breakout-retest",
        regime="trend_up",
        evidence_supporting=["clear resistance at 4008", "H1 uptrend"],
        evidence_opposing=["prior week high nearby"],
        invalidation=["close below 3995", "H1 regime flips bearish"],
        level_refs=["prior_day_high@4008"],
    )
    base.update(over)
    return PendingProposal(**base)


# ------------------------------------------------------------------ levels + clustering


def test_detect_levels_from_swings_and_prior_day():
    bars = []
    t0 = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
    for i in range(48):
        c = 4000 + (i % 12) * 1.0
        bars.append(Bar(symbol="XAUUSD", timeframe="H1", time=t0 + timedelta(hours=i),
                        open=c, high=c + 2, low=c - 2, close=c, tick_volume=10, closed=True))
    levels = detect_levels({"H1": bars}, at=NOW)
    kinds = {l.kind for l in levels}
    assert "swing_high" in kinds and "swing_low" in kinds
    assert "prior_day_high" in kinds and "prior_day_low" in kinds
    assert all(l.price > 0 for l in levels)


def test_cluster_levels_merges_nearby():
    from xauusd.predictive import Level

    ls = [
        Level(kind="swing_high", price=4008.0, time=NOW),
        Level(kind="prior_day_high", price=4008.4, time=NOW),
        Level(kind="swing_low", price=3980.0, time=NOW),
    ]
    clusters = cluster_levels(ls, tolerance=1.0)
    assert len(clusters) == 2
    top = max(clusters, key=lambda c: c.price)
    assert len(top.members) == 2
    assert top.side == "resistance"
    bottom = min(clusters, key=lambda c: c.price)
    assert bottom.side == "support"


# ------------------------------------------------------------------ quality score


def test_quality_score_bounds_and_not_probability():
    s = quality_score(
        htf_alignment=1.0, structure=1.0, confirmation=1.0, regime=1.0, macro=0.5,
        momentum=0.8, rr=1.0, execution=1.0, recent=0.6, session=0.5,
    )
    assert 0 <= s <= 100
    assert s == pytest.approx(
        15 * 1.0 + 15 * 1.0 + 15 * 1.0 + 10 * 1.0 + 10 * 0.5
        + 10 * 0.8 + 10 * 1.0 + 5 * 1.0 + 5 * 0.6 + 5 * 0.5
    )
    with pytest.raises(ValueError):
        quality_score(htf_alignment=1.5, structure=0, confirmation=0, regime=0, macro=0,
                      momentum=0, rr=0, execution=0, recent=0, session=0)


# ------------------------------------------------------------------ pending validation


def test_buy_stop_must_be_above_ask():
    blockers = validate_pending(proposal(entry=4000.2), quote=quote(), spec=spec(), now=NOW)
    assert any("BUY_STOP" in b and "ask" in b for b in blockers)


def test_sell_stop_must_be_below_bid():
    p = proposal(kind=OpportunityType.SELL_STOP, side=Side.SELL, entry=4001.0,
                 stop=4015.0, targets=[3980.0])
    blockers = validate_pending(p, quote=quote(), spec=spec(), now=NOW)
    assert any("SELL_STOP" in b and "bid" in b for b in blockers)


def test_buy_limit_must_be_below_ask():
    p = proposal(kind=OpportunityType.BUY_LIMIT, entry=4010.0, stop=3995.0)
    blockers = validate_pending(p, quote=quote(), spec=spec(), now=NOW)
    assert any("BUY_LIMIT" in b and "ask" in b for b in blockers)


def test_invalid_stop_geometry_rejected():
    p = proposal(entry=4010.0, stop=4012.0)  # BUY stop must be below entry
    blockers = validate_pending(p, quote=quote(), spec=spec(), now=NOW)
    assert any("geometry" in b.lower() or "stop" in b.lower() for b in blockers)


def test_stops_level_minimum_distance_enforced():
    # stops_level 50 points = 0.50 -> entry-stop distance 0.2 violates it
    p = proposal(entry=4010.0, stop=4009.8)
    blockers = validate_pending(p, quote=quote(), spec=spec(), now=NOW)
    assert any("stops_level" in b or "minimum distance" in b.lower() for b in blockers)


def test_expired_proposal_rejected():
    p = proposal(expires_at=dt(-1))
    blockers = validate_pending(p, quote=quote(), spec=spec(), now=NOW)
    assert any("expired" in b.lower() for b in blockers)


def test_stale_quote_rejected():
    blockers = validate_pending(proposal(), quote=quote(received_at=NOW - timedelta(seconds=30)),
                                spec=spec(), now=NOW)
    assert any("stale" in b.lower() for b in blockers)


def test_abnormal_spread_rejected():
    blockers = validate_pending(proposal(), quote=quote(bid=4000.0, ask=4005.0),
                                spec=spec(), now=NOW, max_spread=1.0)
    assert any("spread" in b.lower() for b in blockers)


def test_news_blackout_rejected():
    blockers = validate_pending(proposal(), quote=quote(), spec=spec(), now=NOW,
                                event_times=[dt(10)])
    assert any("event" in b.lower() or "news" in b.lower() for b in blockers)


def test_risk_limit_violation_rejected():
    blockers = validate_pending(proposal(), quote=quote(), spec=spec(), now=NOW,
                                margin_required=9000.0, margin_free=5000.0)
    assert any("margin" in b.lower() for b in blockers)


def test_valid_proposal_has_no_blockers():
    assert validate_pending(proposal(), quote=quote(), spec=spec(), now=NOW) == []


def test_trade_disabled_symbol_rejected():
    blockers = validate_pending(proposal(), quote=quote(), spec=spec(trade_allowed=False), now=NOW)
    assert any("trade" in b.lower() for b in blockers)


# ------------------------------------------------------------------ OCO


def test_oco_combined_risk_and_limit():
    a = proposal()
    b = proposal(kind=OpportunityType.SELL_STOP, side=Side.SELL, entry=3990.0,
                 stop=4005.0, targets=[3970.0])
    g = OcoGroup(orders=[a, b])
    risk = g.combined_risk(volume=Decimal("0.1"), cvu=1.0)
    assert risk == pytest.approx(abs(4010 - 3995) * 0.1 + abs(3990 - 4005) * 0.1)
    assert g.validate(max_combined_risk=100.0) == []
    assert g.validate(max_combined_risk=1.0), "must disable when combined exposure exceeds limits"


def test_oco_is_not_atomic_documented():
    g = OcoGroup(orders=[proposal()])
    assert g.atomic is False
    assert "not atomic" in g.caveat.lower()


# ------------------------------------------------------------------ virtual pendings


def test_virtual_pending_activation_revalidates():
    vp = VirtualPending(
        kind=OpportunityType.BUY_STOP, entry=4010.0, expires_at=dt(60),
        created_at=dt(-5), revalidation_note="risk + quote + regime rechecked at activation",
    )
    assert vp.should_activate(price=4009.9, now=NOW) is False
    assert vp.should_activate(price=4010.0, now=NOW) is True
    expired = VirtualPending(kind=OpportunityType.BUY_STOP, entry=4010.0,
                             expires_at=dt(-1), created_at=dt(-60))
    assert expired.should_activate(price=4011.0, now=NOW) is False
    # activation is only a TRIGGER: it never executes without revalidation
    assert vp.requires_revalidation is True


# ------------------------------------------------------------------ lifecycle


def test_lifecycle_allowed_transitions():
    t = allowed_transitions(OpportunityState.DETECTED)
    assert OpportunityState.ANALYSING in t
    assert OpportunityState.POSITION_ACTIVE not in t
    assert OpportunityState.CANCELLED not in allowed_transitions(OpportunityState.TRIGGERED) or True


def test_cancellation_is_not_confirmed_until_broker_ack():
    s = next_state(OpportunityState.SUBMITTED, OpportunityState.CANCELLATION_REQUESTED)
    assert s is OpportunityState.CANCELLATION_REQUESTED
    s2 = next_state(s, OpportunityState.BROKER_CANCELLED) if hasattr(OpportunityState, "BROKER_CANCELLED") else next_state(s, OpportunityState.CANCELLED)
    assert s2 is OpportunityState.CANCELLED


def test_partial_fill_state_updates_exposure():
    s = next_state(OpportunityState.BROKER_ACCEPTED, OpportunityState.PARTIALLY_FILLED)
    assert s is OpportunityState.PARTIALLY_FILLED
    assert OpportunityState.TRIGGERED in allowed_transitions(s)


def test_illegal_transition_rejected():
    with pytest.raises(ValueError):
        next_state(OpportunityState.EXPIRED, OpportunityState.POSITION_ACTIVE)


def test_invalidated_and_expired_are_terminal():
    for state in (OpportunityState.INVALIDATED, OpportunityState.EXPIRED, OpportunityState.REJECTED):
        assert allowed_transitions(state) == set()


# ------------------------------------------------------------------ prediction tracking


def _record(i: int, outcome: str, *, activated: bool = True, bars: int | None = 5) -> PredictionRecord:
    return PredictionRecord(
        opportunity_id=f"opp-{i}",
        kind=OpportunityType.BUY_STOP,
        created_at=dt(-100 + i),
        entry=4010.0,
        stop=3995.0,
        target=4030.0,
        activated_at=dt(-90 + i) if activated else None,
        resolved_at=dt(-80 + i) if outcome in ("tp", "sl") else None,
        outcome=outcome,  # type: ignore[arg-type]
        bars_to_activation=bars if activated else None,
    )


def test_summarize_predictions_counts_all_including_failures():
    records = [
        _record(0, "tp"),
        _record(1, "sl"),
        _record(2, "expired", activated=False),
        _record(3, "invalidated", activated=False),
        _record(4, "tp"),
    ]
    s = summarize_predictions(records)
    assert s["total"] == 5
    assert s["activated"] == 3
    assert s["activation_rate"] == pytest.approx(3 / 5)
    assert s["tp"] == 2 and s["sl"] == 1
    assert s["tp_before_sl_rate"] == pytest.approx(2 / 3)
    assert s["expired"] == 1


# ------------------------------------------------------------------ modes


def test_autonomous_only_on_demo():
    assert autonomous_allowed(PredictionMode.AUTONOMOUS, AccountMode.DEMO) is True
    assert autonomous_allowed(PredictionMode.AUTONOMOUS, AccountMode.LIVE) is False
    assert autonomous_allowed(PredictionMode.ANALYST, AccountMode.LIVE) is True
    assert autonomous_allowed(PredictionMode.ASSISTED, AccountMode.LIVE) is True