"""Directional forecast: "which way is the next hour most likely to go?"

This is the *prediction* layer the live cycle was missing. It is deliberately
honest about what it is:

- labels are the realized direction of the close ``horizon_bars`` later,
  excluding moves smaller than ``flat_atr`` ATR (a coin flip is not a signal);
- the model is L2 logistic regression, fitted on a chronological training slice
  only, evaluated once on a purged chronological holdout;
- a probability is published **only** when the holdout Brier score beats the
  base-rate predictor, so a model with no skill reports ``validated: false``
  and shows no number (the :class:`xauusd.domain.Forecast` contract requires
  exactly this);
- it never places a trade by itself and never overrides a risk gate. It is the
  "where do I think price is going" read that sits beside the rule-based setups.

Features use only information available at the decision bar (EMAs, Wilder ATR,
recent returns, range position, session clock).
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np

from xauusd.domain import Bar
from xauusd.features import ema, wilder_atr

UTC = timezone.utc
MODEL_VERSION = "direction-v1"
HORIZON_BARS = 4
FLAT_ATR = 0.10
MIN_HISTORY = 60
WARMUP = 60

FEATURE_NAMES = (
    "dist_ema20_atr",
    "dist_ema50_atr",
    "ema20_slope_atr",
    "ret1_atr",
    "ret4_atr",
    "atr_frac",
    "range_pos",
    "body_atr",
    "hour_sin",
    "hour_cos",
)


def _features_at(
    i: int,
    closes: np.ndarray,
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    e20: np.ndarray,
    e50: np.ndarray,
    atr: np.ndarray,
    hours: np.ndarray,
) -> dict[str, float] | None:
    a = float(atr[i])
    if not math.isfinite(a) or a <= 0:
        return None
    close = float(closes[i])
    window_high = float(np.max(highs[i - 20 : i + 1]))
    window_low = float(np.min(lows[i - 20 : i + 1]))
    span = window_high - window_low
    hour_angle = 2.0 * math.pi * float(hours[i]) / 24.0
    values = {
        "dist_ema20_atr": (close - float(e20[i])) / a,
        "dist_ema50_atr": (close - float(e50[i])) / a,
        "ema20_slope_atr": (float(e20[i]) - float(e20[i - 3])) / a,
        "ret1_atr": (close - float(closes[i - 1])) / a,
        "ret4_atr": (close - float(closes[i - 4])) / a,
        "atr_frac": a / close * 100.0 if close else 0.0,
        "range_pos": ((close - window_low) / span) if span > 0 else 0.5,
        "body_atr": (close - float(opens[i])) / a,
        "hour_sin": math.sin(hour_angle),
        "hour_cos": math.cos(hour_angle),
    }
    if not all(math.isfinite(v) for v in values.values()):
        return None
    return values


def build_series(
    bars: list[Bar], *, horizon_bars: int = HORIZON_BARS, flat_atr: float = FLAT_ATR
) -> tuple[list[dict[str, float]], list[int], list[datetime]]:
    """Causal feature rows plus the realized direction label.

    Label 1 = close rose by more than ``FLAT_ATR * ATR`` over the horizon,
    0 = it fell by more than that. Smaller moves are dropped: predicting noise
    inflates accuracy and teaches nothing.
    """
    closed = [b for b in bars if b.closed]
    if len(closed) <= WARMUP + HORIZON_BARS:
        return [], [], []
    closes = np.array([b.close for b in closed], dtype=float)
    opens = np.array([b.open for b in closed], dtype=float)
    highs = np.array([b.high for b in closed], dtype=float)
    lows = np.array([b.low for b in closed], dtype=float)
    hours = np.array([b.time.hour for b in closed], dtype=float)
    e20 = ema(closes, 20)
    e50 = ema(closes, 50)
    atr = wilder_atr(closed, 14)

    rows: list[dict[str, float]] = []
    labels: list[int] = []
    times: list[datetime] = []
    for i in range(WARMUP, len(closed) - horizon_bars):
        a = float(atr[i])
        features = _features_at(i, closes, opens, highs, lows, e20, e50, atr, hours)
        if features is None:
            continue
        move = float(closes[i + horizon_bars]) - float(closes[i])
        if move > flat_atr * a:
            label = 1
        elif move < -flat_atr * a:
            label = 0
        else:
            continue
        rows.append(features)
        labels.append(label)
        times.append(closed[i].time)
    return rows, labels, times


def _design(rows: list[dict[str, float]]) -> np.ndarray:
    return np.array([[r[name] for name in FEATURE_NAMES] for r in rows], dtype=float)


def _sigmoid(z: np.ndarray) -> np.ndarray:
    out = np.empty_like(z)
    positive = z >= 0
    out[positive] = 1.0 / (1.0 + np.exp(-z[positive]))
    ez = np.exp(z[~positive])
    out[~positive] = ez / (1.0 + ez)
    return out


def _fit_logistic(
    X: np.ndarray, y: np.ndarray, *, l2: float = 1.0, epochs: int = 400, lr: float = 0.3
) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    mean = X.mean(axis=0)
    scale = X.std(axis=0)
    scale[scale == 0] = 1.0
    Xs = (X - mean) / scale
    w = np.zeros(Xs.shape[1])
    b = 0.0
    n = Xs.shape[0]
    for _ in range(epochs):
        p = _sigmoid(Xs @ w + b)
        grad_w = Xs.T @ (p - y) / n + l2 * w / n
        grad_b = float(np.mean(p - y))
        w -= lr * grad_w
        b -= lr * grad_b
    return mean, scale, w, b


def _brier(y: np.ndarray, p: np.ndarray) -> float:
    return float(np.mean((p - y) ** 2))


def _log_loss(y: np.ndarray, p: np.ndarray) -> float:
    eps = 1e-15
    p = np.clip(p, eps, 1 - eps)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def fit_model(
    bars: list[Bar],
    *,
    dataset_version: str = "unversioned",
    test_fraction: float = 0.2,
    l2: float = 1.0,
    epochs: int = 400,
    horizon_bars: int = HORIZON_BARS,
    flat_atr: float = FLAT_ATR,
) -> dict[str, Any]:
    """Fit on the first (1 - test_fraction) of labels, judge on the rest.

    The holdout is chronological and purged by the label horizon, so no label
    window straddles the boundary.
    """
    rows, labels, times = build_series(bars, horizon_bars=horizon_bars, flat_atr=flat_atr)
    if len(rows) < MIN_HISTORY:
        raise ValueError(f"not enough labeled samples: {len(rows)} < {MIN_HISTORY}")
    X = _design(rows)
    y = np.array(labels, dtype=float)
    cut = int(len(X) * (1.0 - test_fraction))
    purge_time = times[cut] - timedelta(minutes=15 * horizon_bars)
    train_mask = np.array([t <= purge_time for t in times[:cut]], dtype=bool)
    X_train, y_train = X[:cut][train_mask], y[:cut][train_mask]
    X_test, y_test = X[cut:], y[cut:]
    if len(X_train) < MIN_HISTORY or len(X_test) < 200:
        raise ValueError(f"insufficient split: train={len(X_train)} test={len(X_test)}")

    mean, scale, coef, intercept = _fit_logistic(X_train, y_train, l2=l2, epochs=epochs)
    p_test = _sigmoid(((X_test - mean) / scale) @ coef + intercept)
    base_rate = float(y_train.mean())
    p_base = np.full_like(p_test, base_rate)
    brier_model = _brier(y_test, p_test)
    brier_base = _brier(y_test, p_base)
    accuracy = float(np.mean((p_test >= 0.5) == (y_test >= 0.5)))
    validated = bool(brier_model < brier_base and len(X_test) >= 500 and accuracy > 0.5)

    # Reliability: does a predicted 60% actually happen ~60% of the time?
    bands = []
    for lo in (0.0, 0.4, 0.5, 0.6, 0.8):
        hi = {0.0: 0.4, 0.4: 0.5, 0.5: 0.6, 0.6: 0.8, 0.8: 1.0001}[lo]
        idx = (p_test >= lo) & (p_test < hi)
        bands.append(
            {
                "range": f"[{lo:.1f},{min(hi, 1.0):.1f})",
                "count": int(idx.sum()),
                "mean_predicted": float(p_test[idx].mean()) if idx.any() else None,
                "observed": float(y_test[idx].mean()) if idx.any() else None,
            }
        )

    return {
        "model_version": MODEL_VERSION,
        "horizon_bars": horizon_bars,
        "flat_atr": flat_atr,
        "features": list(FEATURE_NAMES),
        "mean": [float(v) for v in mean],
        "scale": [float(v) for v in scale],
        "coefficients": [float(v) for v in coef],
        "intercept": float(intercept),
        "validated": validated,
        "trained_at": datetime.now(UTC).isoformat(),
        "dataset_version": dataset_version,
        "metrics": {
            "samples": int(len(X)),
            "train_samples": int(len(X_train)),
            "test_samples": int(len(X_test)),
            "base_rate": base_rate,
            "accuracy": accuracy,
            "brier_model": brier_model,
            "brier_base_rate": brier_base,
            "log_loss_model": _log_loss(y_test, p_test),
            "log_loss_base_rate": _log_loss(y_test, p_base),
            "reliability": bands,
            "validated": validated,
            "validated_rule": "holdout Brier < base-rate Brier, n>=500, accuracy>0.5",
        },
    }


def save_model(model: dict[str, Any], path: Path | str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(model, indent=2), encoding="utf-8")
    return p


def load_model(path: Path | str) -> dict[str, Any] | None:
    p = Path(path)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def predict(model: dict[str, Any] | None, bars: list[Bar]) -> dict[str, Any] | None:
    """Probability that price is higher one hour out at the latest closed bar."""
    if model is None:
        return None
    closed = [b for b in bars if b.closed]
    if len(closed) <= WARMUP + 4:
        return None
    closes = np.array([b.close for b in closed], dtype=float)
    opens = np.array([b.open for b in closed], dtype=float)
    highs = np.array([b.high for b in closed], dtype=float)
    lows = np.array([b.low for b in closed], dtype=float)
    hours = np.array([b.time.hour for b in closed], dtype=float)
    e20, e50 = ema(closes, 20), ema(closes, 50)
    atr = wilder_atr(closed, 14)
    i = len(closed) - 1
    features = _features_at(i, closes, opens, highs, lows, e20, e50, atr, hours)
    if features is None:
        return None
    mean = np.array(model["mean"], dtype=float)
    scale = np.array(model["scale"], dtype=float)
    coef = np.array(model["coefficients"], dtype=float)
    x = np.array([features[name] for name in model["features"]], dtype=float)
    p_up = float(_sigmoid(np.array([((x - mean) / scale) @ coef + float(model["intercept"])]))[0])
    validated = bool(model.get("validated"))
    if p_up >= 0.55:
        direction = "UP"
    elif p_up <= 0.45:
        direction = "DOWN"
    else:
        direction = "NEUTRAL"
    metrics = model.get("metrics", {})
    return {
        "created_at_utc": datetime.now(UTC).isoformat(),
        "quote_bid": closed[-1].close,
        "bar_time_utc": closed[-1].time.isoformat(),
        "model_version": model.get("model_version", MODEL_VERSION),
        "validated": validated,
        "direction": direction,
        "probability_up": round(p_up, 4) if validated else None,
        "raw_probability_up": round(p_up, 4),
        "horizon_bars": model.get("horizon_bars", HORIZON_BARS),
        "accuracy_holdout": metrics.get("accuracy"),
        "brier_holdout": metrics.get("brier_model"),
        "brier_base_rate": metrics.get("brier_base_rate"),
        "note": (
            "calibrated directional lean for the next hour"
            if validated
            else "model has no demonstrated skill on its holdout; lean only, no confidence shown"
        ),
    }
