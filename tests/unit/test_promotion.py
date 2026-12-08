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