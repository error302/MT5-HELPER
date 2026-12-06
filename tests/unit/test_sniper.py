"""Phase 14 tests: sniper entry classification and extended runner management.

All characteristics are hypotheses. Tests assert objective, non-retrospective
classification (factors known at entry only), monotonic stop protection across
stages, runner-specific giveback policies, healthy-pullback vs invalidation
distinctions, core-runner partial plans that respect broker volume rules, and
strategy-specific holding expiry instead of a universal candle count.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from xauusd.domain import Side
from xauusd.exits import ExitAction, PositionExitState, ReversalEvidence
from xauusd.sniper import (
    RunnerConfig,
    RunnerGivebackPolicy,
    RunnerPartialMode,
    RunnerStage,
    SniperClass,
    SniperFactors,
    ThesisClass,
    classify_sniper,
    classify_thesis,
    permitted_giveback,
    plan_runner_partials,
    runner_exit_policy,
    runner_protective_stop,
    runner_stage,
    should_expire_position,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def state(**over) -> PositionExitState:
    base = dict(
        ticket=1, side="BUY", entry=2000.0, initial_stop=1990.0, stop=1990.0,
        target=2100.0, lots=Decimal("0.4"), initial_risk=100.0, opened_at=NOW,
    )
    base.update(over)
    return PositionExitState(**base)


def sniper_factors(**over) -> SniperFactors:
    base = dict(
        htf_alignment=True, liquidity_sweep=True, mss=True, displacement=True,
        favorable_zone=True, zone_confluence=True, near_invalidation=True,
        few_obstacles=True, vol_adjusted_stop_ok=True, substantial_upside=True,
        acceptable_costs=True,
    )
    base.update(over)
    return SniperFactors(**base)


# ------------------------------------------------------------------ sniper classification


def test_sniper_when_all_objective_factors_present():
    c = classify_sniper(sniper_factors())
    assert c.klass is SniperClass.SNIPER
    assert 0 <= c.score <= 100
    assert c.reasons


def test_not_sniper_without_mss():
    c = classify_sniper(sniper_factors(mss=False))
    assert c.klass is not SniperClass.SNIPER


def test_not_sniper_without_htf_alignment():
    c = classify_sniper(sniper_factors(htf_alignment=False))
    assert c.klass is not SniperClass.SNIPER


def test_not_sniper_with_manufactured_tight_stop():
    """A stop inside ordinary noise must never yield a sniper class."""
    c = classify_sniper(sniper_factors(vol_adjusted_stop_ok=False))
    assert c.klass is SniperClass.NOT_SNIPER
    assert any("stop" in r.lower() for r in c.reasons)


def test_watch_when_partial_evidence():
    c = classify_sniper(sniper_factors(
        zone_confluence=False, favorable_zone=False, substantial_upside=False, few_obstacles=False,
    ))
    assert c.klass is SniperClass.WATCH


def test_score_is_not_a_probability():
    c = classify_sniper(sniper_factors())
    # 0-100 heuristic - explicitly not calibrated
    assert c.calibrated is False


def test_sniper_factors_are_frozen():
    f = sniper_factors()
    with pytest.raises(ValidationError):
        f.mss = False


# ------------------------------------------------------------------ runner stages


@pytest.mark.parametrize(
    "r,stage",
    [
        (0.5, RunnerStage.INITIAL),
        (1.0, RunnerStage.BREAKEVEN),
        (2.0, RunnerStage.STRUCTURAL_PROTECTION),
        (4.99, RunnerStage.STRUCTURAL_PROTECTION),
        (5.0, RunnerStage.INTERMEDIATE_TRAIL),
        (10.0, RunnerStage.HTF_TRAIL),
        (15.0, RunnerStage.EXTENDED),
        (40.0, RunnerStage.EXTENDED),
    ],
)
def test_runner_stage_boundaries(r: float, stage: RunnerStage):
    assert runner_stage(r) is stage


# ------------------------------------------------------------------ monotonic protection


def config(**over) -> RunnerConfig:
    base = dict(atr_multiple=1.5, giveback_fraction=0.30, initial_stop_kept_until_r=1.0)
    base.update(over)
    return RunnerConfig(**base)


def test_initial_stage_keeps_original_stop():
    s = state()
    assert runner_protective_stop(s, price=2005.0, atr=5.0, structural_level=1998.0,
                                  htf_level=1995.0, config=config()) is None


def test_breakeven_stage_never_below_entry_costs():
    s = state().update(price=2010.0, cvu=100.0)  # +1R
    stop = runner_protective_stop(s, price=2010.0, atr=5.0, structural_level=1995.0,
                                  htf_level=1990.0, config=config(cost_price_units=0.5))
    assert stop is not None and stop >= 2000.5


def test_structural_stage_uses_structure_but_never_loosens():
    s = state(stop=2005.0).update(price=2030.0, cvu=100.0)  # 3R
    stop = runner_protective_stop(s, price=2030.0, atr=5.0, structural_level=1998.0,
                                  htf_level=1992.0, config=config())
    assert stop is None or stop >= 2005.0, "a weaker structural level is ignored"


def test_htf_stage_uses_htf_level_monotonically():
    s = state(stop=2020.0).update(price=2120.0, cvu=100.0)  # 12R -> HTF stage
    stop = runner_protective_stop(s, price=2120.0, atr=5.0, structural_level=2030.0,
                                  htf_level=2040.0, config=config())
    assert stop is not None and stop >= 2040.0


def test_sell_side_runner_stop_only_moves_down():
    s = state(side="SELL", entry=2000.0, initial_stop=2010.0, stop=2005.0).update(price=1970.0, cvu=100.0)
    stop = runner_protective_stop(s, price=1970.0, atr=5.0, structural_level=2000.0,
                                  htf_level=1990.0, config=config())
    if stop is not None:
        assert stop <= 2005.0


# ------------------------------------------------------------------ giveback policies


def test_permitted_giveback_fixed():
    permitted, reason = permitted_giveback(
        policy=RunnerGivebackPolicy.FIXED, peak_profit=300.0, current_profit=220.0,
        fraction=0.30, atr=5.0, atr_multiple=1.5, regime_ok=True,
        structural_level=None, price=None, side=Side.BUY,
    )
    assert permitted == pytest.approx(90.0)
    assert "giveback" in reason.lower()


def test_permitted_giveback_atr_allows_more_in_volatility():
    fixed, _ = permitted_giveback(
        policy=RunnerGivebackPolicy.FIXED, peak_profit=300.0, current_profit=200.0,
        fraction=0.30, atr=10.0, atr_multiple=1.5, regime_ok=True,
        structural_level=None, price=None, side=Side.BUY,
    )
    atr_based, _ = permitted_giveback(
        policy=RunnerGivebackPolicy.ATR, peak_profit=300.0, current_profit=200.0,
        fraction=0.30, atr=10.0, atr_multiple=1.5, regime_ok=True,
        structural_level=None, price=None, side=Side.BUY,
    )
    assert atr_based >= fixed


def test_regime_policy_tightens_when_regime_breaks():
    ok, _ = permitted_giveback(
        policy=RunnerGivebackPolicy.REGIME, peak_profit=300.0, current_profit=250.0,
        fraction=0.30, atr=5.0, atr_multiple=1.5, regime_ok=True,
        structural_level=None, price=None, side=Side.BUY,
    )
    broken, _ = permitted_giveback(
        policy=RunnerGivebackPolicy.REGIME, peak_profit=300.0, current_profit=250.0,
        fraction=0.30, atr=5.0, atr_multiple=1.5, regime_ok=False,
        structural_level=None, price=None, side=Side.BUY,
    )
    assert broken < ok


def test_structural_policy_is_price_based():
    permitted, reason = permitted_giveback(
        policy=RunnerGivebackPolicy.STRUCTURAL, peak_profit=300.0, current_profit=260.0,
        fraction=0.30, atr=5.0, atr_multiple=1.5, regime_ok=True,
        structural_level=2002.0, price=2001.0, side=Side.BUY,
    )
    assert permitted == 0.0
    assert "structure" in reason.lower()


# ------------------------------------------------------------------ thesis classification


def test_thesis_strong_continuation():
    ev = ReversalEvidence(against_position=False)
    assert classify_thesis(ev, htf_intact=True, exhaustion=False) is ThesisClass.STRONG_CONTINUATION


def test_thesis_healthy_pullback_keeps_position():
    ev = ReversalEvidence()  # against position, nothing else
    t = classify_thesis(ev, htf_intact=True, exhaustion=False)
    assert t is ThesisClass.HEALTHY_PULLBACK
    assert runner_exit_policy(t) is ExitAction.HOLD


def test_thesis_short_term_bearish_does_not_kill_bull_runner():
    """A lower-timeframe bearish signal with intact HTF structure is not invalidation."""
    ev = ReversalEvidence(momentum_deterioration=True)
    t = classify_thesis(ev, htf_intact=True, exhaustion=False)
    assert t is ThesisClass.MOMENTUM_WEAKENING
    assert runner_exit_policy(t) is ExitAction.SUSPEND_PYRAMIDING


def test_thesis_structural_invalidation_closes():
    ev = ReversalEvidence(opposing_bos=True, choch=True)
    t = classify_thesis(ev, htf_intact=True, exhaustion=False)
    assert t is ThesisClass.STRUCTURAL_INVALIDATION
    assert runner_exit_policy(t) is ExitAction.CLOSE_POSITION


def test_thesis_htf_broken_with_opposing_bos_invalidates():
    ev = ReversalEvidence(opposing_bos=True)
    t = classify_thesis(ev, htf_intact=False, exhaustion=False)
    assert t is ThesisClass.STRUCTURAL_INVALIDATION


def test_thesis_exhaustion_protects():
    ev = ReversalEvidence(momentum_deterioration=True, failed_breakout=True)
    t = classify_thesis(ev, htf_intact=True, exhaustion=True)
    assert t is ThesisClass.TREND_EXHAUSTION
    assert runner_exit_policy(t) is ExitAction.PROTECT_PROFIT


def test_thesis_emergency_dominates():
    ev = ReversalEvidence(volatility_spike=True, opposing_bos=True, choch=True)
    assert classify_thesis(ev, htf_intact=False, exhaustion=True) is ThesisClass.EMERGENCY_RISK_EXIT
    assert runner_exit_policy(ThesisClass.EMERGENCY_RISK_EXIT) is ExitAction.EMERGENCY_EXIT


# ------------------------------------------------------------------ core runner partials


def test_partial_modes_retain_a_core_runner():
    assert plan_runner_partials(RunnerPartialMode.FULL_TRAIL, r=5.0, lots=Decimal("0.4"),
                                volume_step=Decimal("0.01"), volume_min=Decimal("0.01")) == []
    p25 = plan_runner_partials(RunnerPartialMode.CLOSE_25, r=3.0, lots=Decimal("0.4"),
                               volume_step=Decimal("0.01"), volume_min=Decimal("0.01"))
    assert p25 and p25[0] == (pytest.approx(3.0), Decimal("0.10"))
    p50 = plan_runner_partials(RunnerPartialMode.CLOSE_50, r=3.0, lots=Decimal("0.4"),
                               volume_step=Decimal("0.01"), volume_min=Decimal("0.01"))
    assert p50 and p50[0][1] == Decimal("0.20")


def test_partial_respects_broker_minimum():
    plan = plan_runner_partials(RunnerPartialMode.CLOSE_25, r=3.0, lots=Decimal("0.02"),
                                volume_step=Decimal("0.01"), volume_min=Decimal("0.01"))
    assert plan == [], "closing 25% of 0.02 would leave less than the broker minimum"


def test_no_partial_before_target():
    assert plan_runner_partials(RunnerPartialMode.CLOSE_25, r=1.0, lots=Decimal("0.4"),
                                volume_step=Decimal("0.01"), volume_min=Decimal("0.01")) == []


# ------------------------------------------------------------------ holding period


def test_holding_expiry_is_thesis_based_not_candle_count():
    # 200 bars held but thesis intact and recent progress -> keep
    assert should_expire_position(
        bars_held=200, bars_since_last_progress=3, thesis_intact=True,
        max_bars_without_progress=32,
    ) is False
    # thesis intact but stale (no new favorable progress for too long) -> expire
    assert should_expire_position(
        bars_held=200, bars_since_last_progress=40, thesis_intact=True,
        max_bars_without_progress=32,
    ) is True
    # thesis broken -> expire immediately
    assert should_expire_position(
        bars_held=10, bars_since_last_progress=1, thesis_intact=False,
        max_bars_without_progress=32,
    ) is True