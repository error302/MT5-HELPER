"""Task 7 tests: calibrated prediction (PLAN.md section 7).

Covers: target-before-stop labeling with pessimistic same-bar resolution,
timeout as a separate outcome, constant base-rate baseline, numpy logistic
regression, train-only preprocessing, purged time-ordered splits (no
shuffling), probability suppression on insufficient samples, calibration/
Brier/log-loss reporting, threshold selection on validation data only,
expected value including the timeout outcome, and the rule that unvalidated
models cannot show confidence percentages.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from xauusd.domain import Bar, Forecast, Side
from xauusd.prediction import (
    BaseRateModel,
    FeatureSchema,
    LabeledSample,
    LogisticModel,
    calibrate_threshold,
    evaluate_probabilities,
    expected_value,
    label_outcome,
    purged_split,
    reliability_bands,
    to_forecast,
)

UTC = timezone.utc
T0 = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)


def bar(i: int, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(symbol="XAUUSD", timeframe="M15", time=T0 + timedelta(minutes=15 * i),
               open=o, high=h, low=l, close=c, tick_volume=100, closed=True)


def sample(i: int, feats: dict[str, float], label: str, hold: int = 4) -> LabeledSample:
    return LabeledSample(
        features=feats,
        label=label,  # type: ignore[arg-type]
        decided_at=T0 + timedelta(minutes=15 * i),
        resolved_at=T0 + timedelta(minutes=15 * (i + hold)),
        candidate_id=f"c{i}",
    )


# ------------------------------------------------------------------ labeling


def test_label_target_before_stop():
    bars = [bar(0, 100, 101, 99, 100), bar(1, 100, 103, 99.8, 102), bar(2, 102, 104, 101, 103)]
    label, idx = label_outcome(bars, entry_index=1, side=Side.BUY, entry=100.0, stop=99.0, target=102.0)
    assert label == "target" and idx == 1


def test_label_stop_before_target():
    bars = [bar(0, 100, 101, 99, 100), bar(1, 100, 100.5, 98.5, 99), bar(2, 99, 103, 98, 102)]
    label, idx = label_outcome(bars, entry_index=1, side=Side.BUY, entry=100.0, stop=99.0, target=102.0)
    assert label == "stop" and idx == 1


def test_label_same_bar_is_pessimistic_stop():
    bars = [bar(0, 100, 101, 99, 100), bar(1, 100, 103, 98, 101)]
    label, _ = label_outcome(bars, entry_index=1, side=Side.BUY, entry=100.0, stop=99.0, target=102.0)
    assert label == "stop"


def test_label_timeout_is_separate_outcome():
    bars = [bar(i, 100, 100.5, 99.5, 100) for i in range(30)]
    label, idx = label_outcome(
        bars, entry_index=1, side=Side.BUY, entry=100.0, stop=99.0, target=102.0, max_bars=16
    )
    assert label == "timeout" and idx == 17


def test_label_sell_mirrored():
    bars = [bar(0, 100, 101, 99, 100), bar(1, 100, 100.2, 97.5, 98)]
    label, _ = label_outcome(bars, entry_index=1, side=Side.SELL, entry=100.0, stop=101.0, target=98.0)
    assert label == "target"


def test_label_rejects_bad_geometry():
    bars = [bar(0, 100, 101, 99, 100)]
    with pytest.raises(ValueError):
        label_outcome(bars, entry_index=0, side=Side.BUY, entry=100.0, stop=101.0, target=102.0)


# ------------------------------------------------------------------ feature schema


def test_feature_schema_is_versioned():
    schema = FeatureSchema(version="features-r1", names=("atr_r", "ema_slope"))
    assert schema.version == "features-r1"
    with pytest.raises(ValidationError):
        FeatureSchema(version="", names=())


def test_feature_schema_rejects_duplicates():
    with pytest.raises(ValidationError):
        FeatureSchema(version="v", names=("a", "a"))


# ------------------------------------------------------------------ base rate baseline


def test_base_rate_is_empirical_frequency():
    samples = [sample(i, {"x": 1.0}, "target" if i % 4 == 0 else "stop") for i in range(40)]
    model = BaseRateModel().fit(samples)
    # 10/40 targets
    assert model.predict_proba({"x": 1.0}) == pytest.approx(0.25)
    assert model.n_samples == 40


def test_base_rate_suppressed_without_samples():
    model = BaseRateModel(min_samples=10)
    assert model.predict_proba({}) is None
    model.fit([sample(i, {"x": 1.0}, "target") for i in range(5)])
    assert model.predict_proba({"x": 1.0}) is None  # below min samples


# ------------------------------------------------------------------ logistic regression


def _separable(n: int = 200) -> list[LabeledSample]:
    out = []
    for i in range(n):
        x = (i % 50) / 50.0
        label = "target" if x > 0.5 else "stop"
        out.append(sample(i, {"x": x, "y": x * 0.1}, label))
    return out


def test_logistic_learns_separable_signal():
    model = LogisticModel(feature_names=("x", "y"), min_samples=50).fit(_separable())
    assert model.predict_proba({"x": 0.95, "y": 0.095}) > 0.8
    assert model.predict_proba({"x": 0.05, "y": 0.005}) < 0.2


def test_logistic_is_deterministic():
    a = LogisticModel(feature_names=("x", "y")).fit(_separable())
    b = LogisticModel(feature_names=("x", "y")).fit(_separable())
    assert a.coefficients == b.coefficients


def test_logistic_preprocessing_fitted_on_train_only():
    """Standardization must not change when test rows are appended later."""
    train = _separable()
    model = LogisticModel(feature_names=("x", "y")).fit(train)
    mean_before, std_before = model.feature_mean, model.feature_scale
    model.predict_proba({"x": 1e6, "y": -1e6})  # extreme inference input
    assert model.feature_mean == mean_before and model.feature_scale == std_before


def test_logistic_rejects_missing_feature():
    model = LogisticModel(feature_names=("x", "y")).fit(_separable())
    with pytest.raises(ValueError):
        model.predict_proba({"x": 0.9})


def test_logistic_suppressed_without_enough_samples():
    model = LogisticModel(feature_names=("x", "y"), min_samples=100).fit(_separable(n=20))
    assert model.predict_proba({"x": 0.9, "y": 0.09}) is None


# ------------------------------------------------------------------ purged split


def test_purged_split_no_overlap_and_time_ordered():
    samples = [sample(i * 4, {"x": float(i)}, "target" if i % 2 else "stop", hold=4) for i in range(100)]
    train, test = purged_split(samples, test_fraction=0.2)
    assert len(test) == 20
    assert all(t.decided_at >= test[0].decided_at for t in test)
    assert all(s.decided_at < test[0].decided_at for s in train)
    # purged: no train sample may resolve after the test period starts
    assert all(s.resolved_at <= test[0].decided_at for s in train)


def test_purged_split_keeps_time_order():
    samples = [sample(i * 4, {"x": float(i)}, "target") for i in range(50)]
    train, test = purged_split(samples, test_fraction=0.2)
    assert [s.decided_at for s in train] == sorted(s.decided_at for s in train)
    assert [s.decided_at for s in test] == sorted(s.decided_at for s in test)


# ------------------------------------------------------------------ evaluation


def test_evaluate_probabilities_reports_required_metrics():
    y = [0, 0, 1, 1, 0, 1]
    p = [0.1, 0.2, 0.8, 0.9, 0.4, 0.7]
    metrics = evaluate_probabilities(y, p)
    for key in ("brier", "log_loss", "n", "base_rate"):
        assert key in metrics
    assert metrics["n"] == 6
    assert metrics["brier"] == pytest.approx(
        sum((pi - yi) ** 2 for pi, yi in zip(p, y)) / 6
    )
    assert 0 < metrics["log_loss"] < 2


def test_evaluate_rejects_bad_input():
    with pytest.raises(ValueError):
        evaluate_probabilities([0, 1], [0.5])  # length mismatch
    with pytest.raises(ValueError):
        evaluate_probabilities([0, 1], [0.5, 1.5])  # out of range


def test_reliability_bands():
    y = [0] * 10 + [1] * 10
    p = [0.1] * 10 + [0.9] * 10
    bands = reliability_bands(y, p, bins=5)
    assert sum(b["count"] for b in bands) == 20
    occupied = [b for b in bands if b["count"]]
    assert occupied[0]["observed"] == pytest.approx(0.0)
    assert occupied[-1]["observed"] == pytest.approx(1.0)


# ------------------------------------------------------------------ expected value


def test_expected_value_includes_timeout():
    ev = expected_value(
        p_target=0.4, p_stop=0.5, p_timeout=0.1,
        avg_win=2.0, avg_loss=-1.0, avg_timeout=-0.05,
    )
    assert ev == pytest.approx(0.4 * 2.0 + 0.5 * -1.0 + 0.1 * -0.05)


def test_expected_value_rejects_probabilities_not_summing_to_one():
    with pytest.raises(ValueError):
        expected_value(p_target=0.5, p_stop=0.5, p_timeout=0.5,
                       avg_win=1.0, avg_loss=-1.0, avg_timeout=0.0)


# ------------------------------------------------------------------ threshold selection


def test_threshold_selected_on_validation_data():
    rows = [(0.55, 1.0), (0.60, 2.0), (0.62, -5.0), (0.90, 3.0)]
    threshold = calibrate_threshold(rows, min_signals=2)
    # best subset: >=0.60 -> 2.0 - 5.0 + 3.0 = 0; >=0.55 -> ... -? let's compute:
    # 0.55: 1+2-5+3 = 1 ; 0.60: 0 ; 0.90: 3 -> 0.90 wins with 1 signal, but min_signals=2
    # so 0.55 (4 signals, total 1) or 0.60 (3 signals, total 0) -> 0.55
    assert threshold == pytest.approx(0.55)


def test_threshold_none_when_not_enough_signals():
    rows = [(0.9, 5.0)]
    assert calibrate_threshold(rows, min_signals=2) is None


# ------------------------------------------------------------------ forecast gating


def test_unvalidated_model_cannot_show_confidence():
    f = to_forecast(
        probability=0.61,
        horizon_bars=16,
        outcome="target reached before stop within 16 M15 bars",
        model_version="logistic-r1",
        dataset_version="ds-1",
        validated=False,
        created_at=T0,
    )
    assert isinstance(f, Forecast)
    assert f.probability_target_first is None
    assert f.validated is False


def test_validated_model_can_show_confidence():
    f = to_forecast(
        probability=0.61,
        horizon_bars=16,
        outcome="target reached before stop within 16 M15 bars",
        model_version="logistic-r1",
        dataset_version="ds-1",
        validated=True,
        created_at=T0,
        calibration_note="calibrated on validation fold",
    )
    assert f.probability_target_first == pytest.approx(0.61)


def test_no_probability_when_model_suppressed():
    f = to_forecast(
        probability=None,
        horizon_bars=16,
        outcome="target reached before stop within 16 M15 bars",
        model_version="logistic-r1",
        dataset_version="ds-1",
        validated=True,
        created_at=T0,
    )
    assert f.probability_target_first is None
    assert any("suppressed" in lim.lower() for lim in f.limitations)