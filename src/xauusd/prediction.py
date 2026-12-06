"""Calibrated prediction (PLAN.md Task 7, section 7).

Deterministic research models - no network, no wall clock, no shuffling:

- outcome labeling: target before stop within the horizon; timeout is a
  separate outcome; both levels in one bar resolve pessimistically (stop).
- baselines: constant base-rate predictor, then L2 logistic regression
  (numpy). Preprocessing is fitted on training rows only.
- evaluation: expanding-window, time-ordered splits with label-horizon
  purging; Brier score, log loss, reliability bands, sample counts.
- probabilities are suppressed when samples are insufficient or the regime is
  unsupported; a rule score is never a probability.
- expected monetary value includes target, stop AND timeout after costs.
- thresholds are selected on validation data only, then frozen.
- unvalidated models cannot present numerical confidence (``to_forecast``).
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Literal

import numpy as np
from pydantic import Field, ValidationInfo, field_validator, model_validator

from xauusd.domain import Bar, Forecast, Side, StrictModel, ensure_utc

UTC = timezone.utc
M15_MINUTES = 15
HORIZON_BARS = 16

Label = Literal["target", "stop", "timeout"]


# ------------------------------------------------------------------ labeling


def label_outcome(
    bars: list[Bar],
    *,
    entry_index: int,
    side: Side,
    entry: float,
    stop: float,
    target: float,
    max_bars: int = HORIZON_BARS,
) -> tuple[str, int]:
    """Resolve a trade outcome walking closed bars from ``entry_index``.

    Pessimistic when both levels occur inside one bar: stop wins.
    Returns (label, resolving bar index); timeout resolves at entry+max_bars.
    """
    if side is Side.BUY and not (stop < entry < target):
        raise ValueError("invalid BUY geometry: require stop < entry < target")
    if side is Side.SELL and not (target < entry < stop):
        raise ValueError("invalid SELL geometry: require target < entry < stop")
    end = min(entry_index + max_bars, len(bars))
    for j in range(entry_index, end):
        b = bars[j]
        if side is Side.BUY:
            stop_hit, target_hit = b.low <= stop, b.high >= target
        else:
            stop_hit, target_hit = b.high >= stop, b.low <= target
        if stop_hit:  # pessimistic: stop takes precedence in the same bar
            return "stop", j
        if target_hit:
            return "target", j
    return "timeout", min(entry_index + max_bars, len(bars) - 1)


# ------------------------------------------------------------------ samples


class LabeledSample(StrictModel):
    features: dict[str, float]
    label: Label
    decided_at: datetime
    resolved_at: datetime
    candidate_id: str = Field(min_length=1)

    @field_validator("decided_at", "resolved_at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "timestamp")

    @field_validator("features")
    @classmethod
    def _finite(cls, v: dict[str, float]) -> dict[str, float]:
        for k, x in v.items():
            if not math.isfinite(x):
                raise ValueError(f"feature {k!r} is not finite")
        return v

    @model_validator(mode="after")
    def _resolved_after_decided(self) -> "LabeledSample":
        if self.resolved_at < self.decided_at:
            raise ValueError("resolved_at cannot precede decided_at (future knowledge)")
        return self


class FeatureSchema(StrictModel):
    version: str = Field(min_length=1)
    names: tuple[str, ...] = Field(min_length=1)

    @field_validator("names")
    @classmethod
    def _unique(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(v)) != len(v):
            raise ValueError("feature names must be unique")
        return v


# ------------------------------------------------------------------ splits


def purged_split(
    samples: list[LabeledSample], *, test_fraction: float = 0.2
) -> tuple[list[LabeledSample], list[LabeledSample]]:
    """Time-ordered split (never shuffled) with label-horizon purging.

    Training samples whose outcome window overlaps the test period are dropped,
    so no label can leak from the test period into training.
    """
    if not 0 < test_fraction < 1:
        raise ValueError("test_fraction must be in (0, 1)")
    ordered = sorted(samples, key=lambda s: s.decided_at)
    cut = int(len(ordered) * (1.0 - test_fraction))
    train_all, test = ordered[:cut], ordered[cut:]
    if not test:
        return train_all, []
    test_start = test[0].decided_at
    train = [s for s in train_all if s.resolved_at <= test_start]
    return train, test


def expanding_folds(
    samples: list[LabeledSample], *, n_folds: int = 3, test_fraction: float = 0.2
) -> list[tuple[list[LabeledSample], list[LabeledSample]]]:
    """Expanding-window folds: each fold trains on all earlier data."""
    ordered = sorted(samples, key=lambda s: s.decided_at)
    folds: list[tuple[list[LabeledSample], list[LabeledSample]]] = []
    total = len(ordered)
    test_size = max(1, int(total * test_fraction))
    for k in range(n_folds, 0, -1):
        test_end = total - (k - 1) * test_size
        test_start = max(0, test_end - test_size)
        if test_start <= 0:
            continue
        test = ordered[test_start:test_end]
        train_all = ordered[:test_start]
        cutoff = test[0].decided_at
        train = [s for s in train_all if s.resolved_at <= cutoff]
        folds.append((train, test))
    return folds


# ------------------------------------------------------------------ models


def _binary_label(sample: LabeledSample) -> int:
    """Target-before-stop is the positive class; stop and timeout are negative."""
    return 1 if sample.label == "target" else 0


def _sigmoid(z: float) -> float:
    """Numerically stable logistic function (no overflow for extreme z)."""
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


class BaseRateModel:
    """Constant predictor: P(target first) = training frequency."""

    name = "base-rate"

    def __init__(self, *, min_samples: int = 20) -> None:
        self._min = min_samples
        self._p: float | None = None
        self.n_samples = 0

    def fit(self, samples: list[LabeledSample]) -> "BaseRateModel":
        self.n_samples = len(samples)
        if samples:
            self._p = sum(_binary_label(s) for s in samples) / len(samples)
        return self

    def predict_proba(self, features: dict[str, float]) -> float | None:
        if self.n_samples < self._min or self._p is None:
            return None
        return self._p


class LogisticModel:
    """L2 logistic regression (numpy), standardized on training rows only."""

    name = "logistic"

    def __init__(
        self,
        *,
        feature_names: tuple[str, ...],
        min_samples: int = 50,
        l2: float = 1.0,
        learning_rate: float = 0.5,
        epochs: int = 2000,
    ) -> None:
        if not feature_names:
            raise ValueError("feature_names required")
        self.feature_names = tuple(feature_names)
        self._min = min_samples
        self._l2 = l2
        self._lr = learning_rate
        self._epochs = epochs
        self.feature_mean: tuple[float, ...] | None = None
        self.feature_scale: tuple[float, ...] | None = None
        self.coefficients: tuple[float, ...] | None = None
        self.intercept: float | None = None
        self.n_samples = 0

    def _matrix(self, samples: list[LabeledSample]) -> np.ndarray:
        try:
            return np.array(
                [[s.features[name] for name in self.feature_names] for s in samples], dtype=float
            )
        except KeyError as exc:
            raise ValueError(f"sample is missing feature {exc.args[0]!r}") from exc

    def fit(self, samples: list[LabeledSample]) -> "LogisticModel":
        self.n_samples = len(samples)
        if not samples:
            return self
        X = self._matrix(samples)
        y = np.array([_binary_label(s) for s in samples], dtype=float)
        mean = X.mean(axis=0)
        scale = X.std(axis=0)
        scale[scale == 0] = 1.0
        self.feature_mean = tuple(mean)
        self.feature_scale = tuple(scale)
        Xs = (X - mean) / scale
        w = np.zeros(Xs.shape[1])
        b = 0.0
        n = Xs.shape[0]
        for _ in range(self._epochs):
            z = Xs @ w + b
            p = 1.0 / (1.0 + np.exp(-z))
            grad_w = Xs.T @ (p - y) / n + self._l2 * w / n
            grad_b = float(np.mean(p - y))
            w -= self._lr * grad_w
            b -= self._lr * grad_b
        self.coefficients = tuple(float(x) for x in w)
        self.intercept = float(b)
        return self

    def predict_proba(self, features: dict[str, float]) -> float | None:
        if self.n_samples < self._min or self.coefficients is None or self.feature_mean is None:
            return None
        missing = [n for n in self.feature_names if n not in features]
        if missing:
            raise ValueError(f"missing features: {missing}")
        x = np.array([features[n] for n in self.feature_names], dtype=float)
        z = float(np.dot((x - np.array(self.feature_mean)) / np.array(self.feature_scale), np.array(self.coefficients)) + self.intercept)
        return _sigmoid(z)


# ------------------------------------------------------------------ evaluation


def evaluate_probabilities(y: list[int], p: list[float]) -> dict:
    """Brier score, log loss, base rate and sample count."""
    if len(y) != len(p) or not y:
        raise ValueError("y and p must be non-empty and the same length")
    if any(not (0.0 <= x <= 1.0) for x in p):
        raise ValueError("probabilities must be in [0, 1]")
    if any(v not in (0, 1) for v in y):
        raise ValueError("labels must be binary")
    n = len(y)
    brier = sum((pi - yi) ** 2 for pi, yi in zip(p, y)) / n
    eps = 1e-15
    log_loss = -sum(
        yi * math.log(max(pi, eps)) + (1 - yi) * math.log(max(1 - pi, eps)) for pi, yi in zip(p, y)
    ) / n
    return {"n": n, "brier": brier, "log_loss": log_loss, "base_rate": sum(y) / n}


def reliability_bands(y: list[int], p: list[float], *, bins: int = 5) -> list[dict]:
    """Calibration table: predicted vs observed frequency per probability band."""
    if len(y) != len(p):
        raise ValueError("y and p must be the same length")
    edges = [k / bins for k in range(bins + 1)]
    out: list[dict] = []
    for lo, hi in zip(edges, edges[1:]):
        idx = [
            i
            for i, x in enumerate(p)
            if lo <= x < hi or (hi == 1.0 and x == 1.0)
        ]
        if not idx:
            out.append({"range": f"[{lo:.1f},{hi:.1f})", "count": 0, "mean_predicted": None, "observed": None})
            continue
        out.append(
            {
                "range": f"[{lo:.1f},{hi:.1f})",
                "count": len(idx),
                "mean_predicted": sum(p[i] for i in idx) / len(idx),
                "observed": sum(y[i] for i in idx) / len(idx),
            }
        )
    return out


def expected_value(
    *,
    p_target: float,
    p_stop: float,
    p_timeout: float,
    avg_win: float,
    avg_loss: float,
    avg_timeout: float,
) -> float:
    """Expected monetary value across ALL three outcomes after costs."""
    if abs(p_target + p_stop + p_timeout - 1.0) > 1e-6:
        raise ValueError("outcome probabilities must sum to 1")
    return p_target * avg_win + p_stop * avg_loss + p_timeout * avg_timeout


def calibrate_threshold(
    rows: list[tuple[float, float]], *, min_signals: int = 5
) -> float | None:
    """Choose the probability threshold maximizing total net PnL on VALIDATION
    data (rows are (probability, net_pnl)). Freeze the result before holdout."""
    if not rows:
        return None
    candidates = sorted({p for p, _ in rows})
    best: tuple[float, float] | None = None  # (total, threshold)
    for threshold in candidates:
        selected = [pnl for p, pnl in rows if p >= threshold]
        if len(selected) < min_signals:
            continue
        total = sum(selected)
        if best is None or total > best[0]:
            best = (total, threshold)
    return best[1] if best else None


# ------------------------------------------------------------------ forecast gating


def to_forecast(
    *,
    probability: float | None,
    horizon_bars: int,
    outcome: str,
    model_version: str,
    dataset_version: str,
    validated: bool,
    created_at: datetime,
    calibration_note: str = "",
    limitations: list[str] | None = None,
) -> Forecast:
    """Build a Forecast that cannot show confidence unless validated.

    The domain contract enforces the same rule; this helper makes the
    compliant path the easy one.
    """
    lims = list(limitations or [])
    if probability is None:
        lims.append("probability suppressed: insufficient samples or unsupported regime")
    return Forecast(
        horizon_bars=horizon_bars,
        outcome=outcome,
        probability_target_first=probability if validated else None,
        model_version=model_version,
        dataset_version=dataset_version,
        validated=validated,
        calibration_note=calibration_note,
        limitations=lims,
        created_at=created_at,
    )