# Validation report

Evidence is separated by kind. **Synthetic, historical, prospective demo and
live evidence are never mixed.** No strategy has been promoted; no trading edge
has been demonstrated.

> **Correction notice (2026-12-06):** the first published baseline result was
> produced with an unbounded H1 history inside the replay (a defect in a
> replay-windowing optimization). The signal funnel exposed it: it found
> **49 accepted holdout signals** while the replay reported **0 holdout
> trades**. The corrected replay is published below (89 trades, 37 of them in
> the holdout) and supersedes the first numbers and the spread experiment.
> **Holdout disclosure:** the holdout has been examined several times because
> of bug fixes (never for parameter tuning). It is contaminated for strategy
> selection; final confirmation requires fresh untouched data.

## 1. Historical replay - corrected result

Dataset: `var/data/broker_M15_XAUUSD.parquet` (99,999 M15 bars,
2022-09-14 .. 2026-12-04, sha256 in the manifest). Calendar: FRED/ALFRED
(2,056 events). Strategy: frozen `ema-pullback-r1`. Holdout: newest 20%
(from 2026-02-02).

| Metric | Full | Holdout | Promotion gate | Verdict |
|---|---:|---:|---|---|
| Trades | 89 | 37 | >= 200 | FAIL |
| Net | -1,102.03 | -980.99 | positive | FAIL |
| Profit factor | 0.88 | 0.75 | >= 1.15 | FAIL |
| Expectancy | -12.38 (-0.050 R) | -26.51 (-0.127 R) | positive, CI lower bound > 0 | FAIL |
| Max drawdown | 1,919.99 (19.2%) | 1,250.17 | <= 5% | FAIL |
| Best trade share of gross profit | 5% | - | <= 20% | pass |

Bootstrap 95% CIs for expectancy (full): iid [-56.36, +32.26]; block-5
[-45.68, +17.84]. The point estimate is negative and the untouched holdout is
negative on its own, but with 89 trades the interval still spans zero - the
honest statement is "no evidence of an edge; the point estimate is negative".

**Promotion decision: REJECTED** (now supported by out-of-sample trades).
No parameter was tuned against any of these periods.

| Evidence kind | Status |
|---|---|
| Unit/behavioral tests | 577 passing |
| Synthetic harness run | Completed - proves the replay plumbing only |
| Historical broker replay (real FRED calendar) | **Completed 2026-12-06 - strategy FAILED** |
| Spread-sensitivity replay (0.80) | Completed - PF flips 0.83 -> 2.16 with a different trade set: noise-dominated |
| Like-for-like cost stress (same 37 trades, +0.40 spread) | Completed: net -848.22, PF 0.76, expectancy -22.92 |
| Prospective demo | Not started (requires >= 8 weeks AND >= 100 filled demo trades) |
| Live | Not authorized and not attempted |

## 1a. Superseded record (kept for honesty)

The first published run reported 37 trades, net -573.42, PF 0.83, DD 13.1%
with 0 holdout trades. It was reproducible but produced by the defective
unbounded-H1 replay, so it is retained only as a record; section 1 is the
corrected result.

## 1b. Spread experiment (superseded - not usable as evidence)

The earlier 0.40 vs 0.80 spread comparison (37 vs 15 trades, PF 0.83 vs 2.16)
and the same-trades stress (-848.22) were computed on the defective pipeline.
They are withdrawn. The qualitative lesson still holds: a single cost
parameter re-selecting the trade set must never be read as an edge.

A corrected spread experiment is only meaningful after the corrected baseline,
and any further holdout use must be disclosed.

## 2. Replay engine correctness (verified by tests)

- BUY enters at ask/exits bid; SELL mirrored.
- Ambiguous bars resolve pessimistically (stop first).
- Gaps fill worse than the stop and exceed the planned loss.
- No fill precedes decision availability; expiry honoured.
- Chronological splits with horizon purging; no shuffling.

## 3. Honest limitations

- Only 37 trades: no regime table or reliable OOS conclusion is possible.
  The replay does not yet store the market regime per trade - required to
  produce the regime breakdown.
- The holdout produced zero trades, so out-of-sample performance is unknown.
- Tick history from the broker covers one day, so replay uses conservative
  candle assumptions (documented in `execution/paper.py`).
- Spread default 0.40 is optimistic versus the observed tick median 0.52;
  the stress run with 0.80 addresses this.

## 4. What proceeds from here

The system stays an advisory/research platform. The multi-strategy laboratory
(`strategies_lab.py`) tracks every attempted configuration and applies a
selection-bias haircut, so no alternative will be promoted merely for beating
this failed baseline on already-examined data. Final confirmation requires an
untouched period and prospective demo evidence.

## 2. Corrected-risk replay (2026-12-13, SUPERSEDES section 1 for risk interpretation)

Re-ran the identical frozen strategy and data after fixing the two drawdown
root causes found by investigation: (a) config/default.yaml had been left at
the small-account training profile (2% per trade instead of 0.25%), and
(b) `run_backtest` never created or passed a RiskState, so every
persistence-based halt (day loss, drawdown, consecutive losses, max fills)
was silently disabled during replay.

| Metric | Buggy run | Corrected run |
|---|---:|---:|
| Trades | 89 | 3 |
| Win rate | 43.8% | 66.7% |
| Net | -1102.03 | +17.37 |
| Profit factor | 0.88 | 1.75 |
| Expectancy | -12.38 | +5.79 |
| Max drawdown | 1919.99 (19.2%) | **23.05 (0.23%)** |
| Holdout trades | 37 | 0 |

''GATE_MAX_FILLS_PER_DAY'' now records 187 blocks (it never fired before),
confirming the halts are live. Interpretation: the 19.2% drawdown was a
risk-configuration artifact, not a property of the strategy. However, 3
trades is statistically meaningless: the corrected combination produces
almost no activity, which is neither evidence of an edge nor evidence
against one. The strategy remains REJECTED for promotion on sample size.

---

## 2. Corrected-risk replay (2026-12-13)

After fixing the two drawdown root causes (config left at 2% per trade instead
of 0.25%; RiskState never passed to evaluate() so all halts were disabled),
the identical frozen strategy and data produce:

| Metric | Buggy run | Corrected run |
|---|---:|---:|
| Trades | 89 | 3 |
| Net | -1102.03 | +17.37 |
| Profit factor | 0.88 | 1.75 |
| Max drawdown | 1919.99 (19.2%) | **23.05 (0.23%)** |

GATE_MAX_FILLS_PER_DAY recorded 187 blocks (it never fired before),
confirming the halts are now live. Interpretation: the 19.2% drawdown was a
risk-configuration artifact, not a property of the strategy. Three trades is
statistically meaningless: correct risk + this baseline produces almost no
activity, which is neither evidence of an edge nor evidence against one.
The strategy remains REJECTED for promotion on sample size.
