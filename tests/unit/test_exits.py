"""Exit / profit-protection engine tests (Phase 13).

Covers: peak/MFE/MAE tracking, cost-adjusted break-even, monotonic trailing
(never loosening), all trailing models, peak-profit giveback thresholds,
objective reversal classification, partial profit validation against volume
step/minimum, basket integration, emergency priorities, and restart
serialization.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from xauusd.exits import (
    ExitAction,
    ExitConfig,
    ExitDecision,
    PositionExitState,
    ReversalClass,
    ReversalEvidence,
    TrailingModel,
    best_protective_stop,
    classify_reversal,
    cost_adjusted_breakeven,
    evaluate_exit,
    plan_partial,
    profit_giveback,
    trailing_candidates,
)

UTC = timezone.utc
CVU = 100.0  # XAUUSD contract value per price unit for one lot


def dt(h: int = 10, mi: int = 0) -> datetime:
    return datetime(2026, 11, 1, h, mi, tzinfo=UTC)


def state(**over) -> PositionExitState:
    base = dict(
        ticket=101,
        side="BUY",
        entry=2000.0,
        initial_stop=1990.0,
        stop=1990.0,
        target=2030.0,
        lots=0.1,
        initial_risk=100.0,
        opened_at=dt(10),
    )
    base.update(over)
    return PositionExitState(**base)


def cfg(**over) -> ExitConfig:
    base = dict(
        breakeven_at_r=1.0,
        trailing_model=TrailingModel.ATR,
        atr_multiple=2.0,
        max_giveback_fraction=0.20,
        giveback_min_profit_r=1.0,
        partial_targets=[(2.0, 0.25), (3.0, 0.25)],
        volume_step=0.01,
        volume_min=0.01,
    )
    base.update(over)
    return ExitConfig(**base)


# ------------------------------------------------------------------ state tracking


def test_state_tracks_peak_mfe_mae():
    s = state()
    s = s.update(price=2010.0, cvu=CVU)
    s = s.update(price=2020.0, cvu=CVU)
    s = s.update(price=2005.0, cvu=CVU)
    # peak at 2020 -> +20*0.1*100 = 200
    assert s.peak_net_profit == pytest.approx(200.0)
    assert s.mfe == pytest.approx(20.0)
    assert s.mae == pytest.approx(0.0)
    s = s.update(price=1998.0, cvu=CVU)
    assert s.mae == pytest.approx(-2.0)
    assert s.peak_net_profit == pytest.approx(200.0)  # never decreases


def test_state_r_multiple():
    s = state().update(price=2010.0, cvu=CVU)  # +10 -> +100 = 1R
    assert s.r_multiple(price=2010.0, cvu=CVU) == pytest.approx(1.0)


def test_state_serializes_across_restart():
    s = state().update(price=2015.0, cvu=CVU)
    restored = PositionExitState.model_validate_json(s.model_dump_json())
    assert restored == s


# ------------------------------------------------------------------ break-even


def test_breakeven_is_cost_adjusted_not_raw_entry():
    s = state()
    be = cost_adjusted_breakeven(s, cost_price_units=0.5)  # spread+commission+swap
    assert be == pytest.approx(2000.5)  # above raw entry for a BUY
    sell = state(side="SELL", entry=2000.0, initial_stop=2010.0, stop=2010.0)
    be_sell = cost_adjusted_breakeven(sell, cost_price_units=0.5)
    assert be_sell == pytest.approx(1999.5)


# ------------------------------------------------------------------ trailing models


def test_trailing_candidates_all_models():
    s = state().update(price=2020.0, cvu=CVU)
    cands = trailing_candidates(
        s, atr=5.0, swing_level=2012.0, structure_level=2010.0,
        config=cfg(), fixed_distance=8.0,
    )
    assert cands[TrailingModel.ATR] == pytest.approx(2010.0)  # 2020 - 2*5
    assert cands[TrailingModel.FIXED] == pytest.approx(2012.0)
    assert cands[TrailingModel.SWING] == pytest.approx(2012.0)
    assert cands[TrailingModel.STRUCTURE] == pytest.approx(2010.0)
    assert cands[TrailingModel.CHANDELIER] == pytest.approx(2005.0)  # 2020 - 3*5


def test_best_stop_only_tightens_buy():
    s = state(stop=2005.0).update(price=2020.0, cvu=CVU)
    assert best_protective_stop(s, {TrailingModel.ATR: 2010.0}) == pytest.approx(2010.0)
    # a looser candidate is ignored
    assert best_protective_stop(s, {TrailingModel.ATR: 1995.0}) == pytest.approx(2005.0)


def test_best_stop_only_tightens_sell():
    s = state(side="SELL", entry=2000.0, initial_stop=2010.0, stop=2005.0)
    assert best_protective_stop(s, {TrailingModel.ATR: 2000.0}) == pytest.approx(2000.0)
    assert best_protective_stop(s, {TrailingModel.ATR: 2008.0}) == pytest.approx(2005.0)


# ------------------------------------------------------------------ giveback


def test_profit_giveback():
    s = state().update(price=2020.0, cvu=CVU).update(price=2012.0, cvu=CVU)
    giveback, pct = profit_giveback(s, price=2012.0, cvu=CVU)
    assert giveback == pytest.approx(80.0)   # 200 peak - 120 current
    assert pct == pytest.approx(0.4)


def test_profit_giveback_none_below_minimum_profit():
    s = state().update(price=2005.0, cvu=CVU)  # 0.5R < 1R minimum
    _, pct = profit_giveback(s, price=2004.0, cvu=CVU, min_profit_r=1.0)
    assert pct is None


# ------------------------------------------------------------------ reversal classification


def evidence(**over) -> ReversalEvidence:
    base = dict(against_position=True)
    base.update(over)
    return ReversalEvidence(**base)


def test_reversal_healthy_pullback():
    assert classify_reversal(evidence()) is ReversalClass.HEALTHY_PULLBACK


def test_reversal_consolidation():
    assert classify_reversal(evidence(failed_breakout=True)) is ReversalClass.CONSOLIDATION


def test_reversal_weakening():
    e = evidence(momentum_deterioration=True, rsi_divergence=True)
    assert classify_reversal(e) is ReversalClass.WEAKENING_TREND


def test_reversal_potential():
    e = evidence(momentum_deterioration=True, opposing_displacement=True, sweep_against=True)
    assert classify_reversal(e) is ReversalClass.POTENTIAL_REVERSAL


def test_reversal_confirmed_invalidation():
    e = evidence(opposing_bos=True, choch=True)
    assert classify_reversal(e) is ReversalClass.CONFIRMED_INVALIDATION


def test_reversal_abnormal_dominates():
    e = evidence(volatility_spike=True, opposing_bos=True, choch=True)
    assert classify_reversal(e) is ReversalClass.ABNORMAL_CONDITIONS


# ------------------------------------------------------------------ partial profit


def test_plan_partial_respects_step_and_min():
    s = state(lots=0.31)
    lots = plan_partial(s, fraction=0.25, volume_step=0.01, volume_min=0.01)
    assert lots == Decimal("0.07")  # 0.0775 -> floor to step


def test_plan_partial_none_when_remainder_below_min():
    s = state(lots=0.02)
    assert plan_partial(s, fraction=0.25, volume_step=0.01, volume_min=0.01) is None


def test_plan_partial_none_when_below_min_volume():
    s = state(lots=0.01)
    assert plan_partial(s, fraction=0.5, volume_step=0.01, volume_min=0.01) is None


# ------------------------------------------------------------------ evaluate_exit


def test_hold_early_trade():
    s = state().update(price=2003.0, cvu=CVU)
    d = evaluate_exit(s, price=2003.0, cvu=CVU, config=cfg(), atr=5.0)
    assert isinstance(d, ExitDecision)
    assert d.action in (ExitAction.HOLD, ExitAction.MONITOR)


def test_breakeven_move_at_1r():
    s = state().update(price=2010.0, cvu=CVU)
    d = evaluate_exit(s, price=2010.0, cvu=CVU, config=cfg(), atr=5.0, cost_price_units=0.5)
    assert d.action is ExitAction.MOVE_STOP_LOSS
    assert d.new_stop is not None and d.new_stop >= 2000.5


def test_partial_profit_at_target_r():
    s = state(lots=0.4).update(price=2020.0, cvu=CVU)  # 2R
    d = evaluate_exit(s, price=2020.0, cvu=CVU, config=cfg(), atr=5.0)
    assert d.action is ExitAction.TAKE_PARTIAL_PROFIT
    assert d.close_lots == Decimal("0.1")


def test_giveback_breach_closes():
    s = state().update(price=2020.0, cvu=CVU).update(price=2012.0, cvu=CVU)
    d = evaluate_exit(s, price=2012.0, cvu=CVU, config=cfg(max_giveback_fraction=0.20), atr=5.0)
    assert d.action is ExitAction.CLOSE_POSITION
    assert any("giveback" in r.lower() for r in d.reasons)


def test_confirmed_invalidation_closes():
    s = state().update(price=2012.0, cvu=CVU)
    d = evaluate_exit(
        s, price=2012.0, cvu=CVU, config=cfg(), atr=5.0,
        reversal=evidence(opposing_bos=True, choch=True),
    )
    assert d.action is ExitAction.CLOSE_POSITION
    assert any("invalidat" in r.lower() for r in d.reasons)


def test_potential_reversal_protects_profit():
    s = state().update(price=2015.0, cvu=CVU)
    d = evaluate_exit(
        s, price=2015.0, cvu=CVU, config=cfg(), atr=5.0,
        reversal=evidence(momentum_deterioration=True, opposing_displacement=True, sweep_against=True),
    )
    assert d.action in (ExitAction.PROTECT_PROFIT, ExitAction.MOVE_STOP_LOSS)
    if d.new_stop is not None:
        assert d.new_stop >= s.stop


def test_abnormal_market_emergency_when_open():
    s = state().update(price=2010.0, cvu=CVU)
    d = evaluate_exit(
        s, price=2010.0, cvu=CVU, config=cfg(), atr=5.0,
        reversal=evidence(volatility_spike=True),
    )
    assert d.action in (ExitAction.EMERGENCY_EXIT, ExitAction.CLOSE_POSITION)


def test_stop_never_loosened_by_exit_engine():
    s = state(stop=2008.0).update(price=2016.0, cvu=CVU)
    d = evaluate_exit(s, price=2016.0, cvu=CVU, config=cfg(), atr=5.0)
    if d.new_stop is not None:
        assert d.new_stop >= 2008.0


def test_hard_stop_breached_is_emergency():
    s = state(stop=2000.0)
    d = evaluate_exit(s, price=1999.0, cvu=CVU, config=cfg(), atr=5.0)
    assert d.action is ExitAction.EMERGENCY_EXIT


def test_basket_defensive_suspends_entries():
    s = state().update(price=2012.0, cvu=CVU)
    d = evaluate_exit(
        s, price=2012.0, cvu=CVU, config=cfg(), atr=5.0,
        reversal=evidence(opposing_bos=True, choch=True),
        has_pending_entries=True,
    )
    assert ExitAction.CANCEL_ENTRIES in d.followup_actions


def test_decision_is_immutable():
    s = state()
    d = evaluate_exit(s, price=2003.0, cvu=CVU, config=cfg(), atr=5.0)
    with pytest.raises(ValidationError):
        d.action = ExitAction.CLOSE_POSITION