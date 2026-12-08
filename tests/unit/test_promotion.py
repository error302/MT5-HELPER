"""Activation must be gated on promotion evidence, not on a config filename."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from xauusd.config import load_config
from xauusd.promotion import (
    StrategyNotPromotedError,
    activation_record,
    read_evidence,
    require_promotion,
    write_activation_record,
)


def _comparison(tmp_path, outcomes):
    p = tmp_path / "lab_comparison.json"
    p.write_text(json.dumps({"dataset_version": "lab", "outcomes": outcomes}), encoding="utf-8")
    return p


def _rejected(strategy="trend-pullback-r2", **over):
    base = dict(
        strategy=strategy, version="v2", trades=69, holdout_trades=4,
        net=-411.65, expectancy=-5.97, avg_r=-0.2, max_drawdown=120.0,
        gross_profit=100.0, gross_loss=130.0, best_trade_share=0.3,
        verdict="REJECTED", reasons=["expectancy not positive"],
    )
    base.update(over)
    return base


def test_rejected_strategy_cannot_be_activated(tmp_path):
    comparison = _comparison(tmp_path, [_rejected()])
    config = load_config("config/active.yaml")
    evidence = require_promotion.__self__ if False else None  # noqa: F841
    with pytest.raises(StrategyNotPromotedError) as exc:
        require_promotion(config, comparison=comparison)
    assert "not promoted" in str(exc.value)
    assert "trend-pullback-r2" in str(exc.value)


def test_unmeasured_strategy_fails_closed(tmp_path):
    comparison = _comparison(tmp_path, [])
    config = load_config("config/active.yaml")
    with pytest.raises(StrategyNotPromotedError, match="no measured promotion evidence"):
        require_promotion(config, comparison=comparison)


def test_missing_artifact_fails_closed(tmp_path):
    config = load_config("config/active.yaml")
    with pytest.raises(StrategyNotPromotedError):
        require_promotion(config, comparison=tmp_path / "absent.json")


def test_eligible_strategy_is_promoted(tmp_path):
    comparison = _comparison(
        tmp_path,
        [_rejected(verdict="ELIGIBLE", expectancy=12.0, gross_profit=900.0, gross_loss=400.0,
                   net=500.0, holdout_trades=250)],
    )
    config = load_config("config/active.yaml")
    evidence = require_promotion(config, comparison=comparison)
    assert evidence.promoted
    assert evidence.holdout_trades == 250
    assert evidence.profit_factor == pytest.approx(2.25)


def test_read_evidence_returns_none_for_unknown_strategy(tmp_path):
    comparison = _comparison(tmp_path, [_rejected()])
    assert read_evidence("never-tested", comparison=comparison) is None


def test_activation_record_writes_choice_and_evidence(tmp_path):
    comparison = _comparison(tmp_path, [_rejected()])
    config = load_config("config/active.yaml")
    evidence = read_evidence("trend-pullback-r2", comparison=comparison)
    record_path = write_activation_record(
        config, evidence, execution=True, path=tmp_path / "active.json"
    )
    payload = json.loads(record_path.read_text(encoding="utf-8"))
    assert payload["strategy_version"] == "trend-pullback-r2"
    assert payload["allowed"] is False, "a rejected strategy must never record allowed=True"
    assert payload["evidence"]["verdict"] == "REJECTED"
    assert "REJECTED" in payload["reason"]


def test_corrupt_artifact_fails_closed(tmp_path):
    bad = tmp_path / "lab_comparison.json"
    bad.write_text("{ not json", encoding="utf-8")
    config = load_config("config/active.yaml")
    with pytest.raises(StrategyNotPromotedError):
        require_promotion(config, comparison=bad)


def test_record_distinguishes_observation_from_execution(tmp_path):
    config = SimpleNamespace(strategy_version="x", mode="advisory")
    advisory = activation_record(config, None, execution=False)
    executing = activation_record(config, None, execution=True)
    assert advisory["execution_requested"] is False
    assert executing["execution_requested"] is True
    assert executing["allowed"] is False

# ------------------------------------------------------------------ eligibility states


def _eligible_kwargs(**over):
    base = dict(
        strategy_registered=True,
        execution_logic_tested=True,
        sizing_valid=True,
        mandatory_stops_enforced=True,
        demo_identity_verified=True,
        risk_controls_present=True,
        audit_logging_present=True,
        owner_activated=True,
    )
    base.update(over)
    return base


def test_rejected_strategy_can_still_run_a_controlled_demo_experiment():
    """The deadlock fix: profitability is not an entry requirement for DEMO_RESEARCH."""
    from xauusd.promotion import EligibilityState, classify_eligibility

    state, reasons = classify_eligibility(None, **_eligible_kwargs())
    assert state is EligibilityState.EXPERIMENTAL_DEMO_ELIGIBLE
    assert state.may_execute_demo
    assert state.evidence_stream == "EXPLORATORY_DEMO"
    assert reasons == []


def test_unverified_identity_blocks_experimental_execution():
    from xauusd.promotion import EligibilityState, classify_eligibility

    state, reasons = classify_eligibility(
        None, **_eligible_kwargs(demo_identity_verified=False)
    )
    assert state is EligibilityState.SHADOW_ELIGIBLE
    assert not state.may_execute_demo
    assert any("identity" in r for r in reasons)


def test_suspended_overrides_everything():
    from xauusd.promotion import EligibilityState, classify_eligibility

    state, _ = classify_eligibility(None, suspended=True, **_eligible_kwargs())
    assert state is EligibilityState.SUSPENDED


def test_require_experimental_demo_fails_closed_without_owner_activation(tmp_path):
    from xauusd.promotion import StrategyNotPromotedError, require_experimental_demo

    config = load_config("config/active.yaml")
    with pytest.raises(StrategyNotPromotedError, match="owner"):
        require_experimental_demo(
            config, None, **_eligible_kwargs(owner_activated=False)
        )


def test_promoted_evidence_without_live_approval_is_prospective_not_live(tmp_path):
    from xauusd.promotion import EligibilityState, classify_eligibility, PromotionEvidence

    evidence = PromotionEvidence(
        strategy="x", verdict="ELIGIBLE", expectancy=5.0, profit_factor=1.5,
        holdout_trades=250, trades=400, dataset_version="ds", artifact="a",
        evaluated_at="2026-01-01T00:00:00+00:00",
    )
    state, reasons = classify_eligibility(evidence, **_eligible_kwargs())
    assert state is EligibilityState.PROSPECTIVE_VALIDATION_ELIGIBLE
    assert state.evidence_stream == "FORMAL_PROSPECTIVE"
    assert reasons == []
