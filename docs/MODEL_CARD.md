# Model card - prediction engine (`src/xauusd/prediction.py`)

Status: **research only.** No model is enabled for guidance; the system
currently runs rules-only. Promotion requires the gates below.

## Purpose

Estimate the probability that a candidate reaches its target before its stop
within a 16-bar M15 horizon. Timeout is modelled as a separate outcome. An
optional secondary task (four-hour return quantiles with measured coverage) is
not implemented yet.

## Models

| Model | Role | Notes |
|---|---|---|
| `BaseRateModel` | constant baseline | P(target first) = training frequency; probabilities suppressed below `min_samples` |
| `LogisticModel` | first learned model | L2 logistic regression in numpy, standardized on training rows only, deterministic initialization |
| Gradient boosting | only if it beats the baselines | **not implemented** - will stay out unless held-out evidence justifies it |

## Data and labels

- Labels come from closed-bar replay: target first = 1; stop first or timeout = 0.
- Both levels inside one bar resolve pessimistically to stop.
- Splits are strictly time-ordered (never shuffled) with label-horizon
  purging: no training sample may resolve after the test period begins.
- Expanding-window folds train on all earlier data.
- Features may only use information available at decision time; the sample
  contract rejects a `resolved_at` earlier than `decided_at`.

## Metrics reported

Brier score, log loss, reliability bands, sample counts, base rate. Later:
interval coverage, actionable-signal coverage, net expectancy, drawdown and
turnover after costs.

## Rules

- A rule score is **not** a probability.
- Probabilities are suppressed with insufficient samples or unsupported regimes.
- Expected monetary value includes target, stop **and** timeout outcomes after costs.
- Thresholds are selected on validation data, frozen, then applied to the
  untouched holdout exactly once.
- An unvalidated model cannot present numerical confidence: `to_forecast(...,
  validated=False)` always yields `probability_target_first=None`, and the
  `Forecast` domain contract rejects the alternative.

## Known limitations

- Trained only on whatever replay data is available; synthetic data makes the
  numbers meaningless.
- Broker tick volume is local, not global traded volume.
- Macro features depend on point-in-time providers (FRED/ALFRED only so far).
- No live self-modification or online retraining; models are versioned offline.

## Promotion gates (PLAN.md sections 7 and 9)

1. Held-out Brier score better than the constant base-rate predictor.
2. No systematic overconfidence across reliability bands.
3. Positive net expectancy after costs at the selected threshold.
4. Frozen model, dataset and config versions recorded with the results.

Until all gates pass on real data: rules-only guidance, no probability shown.
