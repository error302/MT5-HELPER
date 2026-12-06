# Validation report

Evidence is separated by kind. **Synthetic, historical, prospective demo and
live evidence are never mixed.** No strategy has been promoted; no trading edge
has been demonstrated.

> **Correction notice (2026-12-06, supersedes section 1):** the first published
> baseline result was produced with an unbounded H1 history inside the replay
> (a defect in a replay-windowing optimization). The signal funnel exposed it:
> it found **49 accepted holdout signals** while the replay reported **0
> holdout trades**. The corrected replay is re-running with window-clipped
> aggregation proven equivalent by test. The numbers in section 1 remain as
> published (an honest record) but are superseded once the corrected run lands.
> **Holdout disclosure:** the holdout has now been examined several times
> because of bug fixes (never for parameter tuning). It is contaminated for
> strategy selection; final confirmation requires fresh untouched data.

| Evidence kind | Status |
|---|---|
| Unit/behavioral tests | 577 passing |
| Synthetic harness run | Completed - proves the replay plumbing only |
| Historical broker replay (real FRED calendar) | **Completed 2026-12-06 - strategy FAILED** |
| Spread-sensitivity replay (0.80) | Completed - PF flips 0.83 -> 2.16 with a different trade set: noise-dominated |
| Like-for-like cost stress (same 37 trades, +0.40 spread) | Completed: net -848.22, PF 0.76, expectancy -22.92 |
| Prospective demo | Not started (requires >= 8 weeks AND >= 100 filled demo trades) |
| Live | Not authorized and not attempted |

## 1. Historical replay - the decisive result

Dataset: `var/data/broker_M15_XAUUSD.parquet` (99,999 M15 bars,
2022-09-14 .. 2026-12-04, sha256 in the manifest), fetched from the demo
broker terminal. Calendar: FRED/ALFRED release schedule (2,056 events).
Strategy: frozen `ema-pullback-r1` (parameters never tuned against this data).
Holdout: newest 20% by time (from 2026-02-02).

| Metric | Result | Promotion gate | Verdict |
|---|---|---|---|
| Trades | 37 | >= 200 | FAIL |
| Net | -573.42 USD | positive | FAIL |
| Profit factor | 0.83 | >= 1.15 | FAIL |
| Expectancy | -15.50 USD (-0.067 R) | positive, CI lower bound > 0 | FAIL |
| Max drawdown | 1,314.92 (13.1% of 10k) | <= 5% | FAIL |
| Best trade share of gross profit | 14% | <= 20% | pass |
| Holdout | 0 trades | assessable | INCONCLUSIVE |

Bootstrap 95% CIs for expectancy: iid [-77.60, +50.91]; block-5 [-64.74,
+39.05]. Both span zero - with 37 trades the result is statistically
inconclusive, but the point estimate is negative and every screening gate
fails.

Exit reasons: stop 16, time 16, target 5. Rejections: 6,413 bars event-blocked
(CPI/NFP), 7,567 FOMC, 36 spread cap, 212 warmup.

**Promotion decision: REJECTED.** `ema-pullback-r1` remains research-only.
Per the plan, the holdout was touched once for this decision and must not be
re-tuned against; any change requires fresh future data.

## 1b. Spread-sensitivity experiment (honest reading)

Replaying the same frozen strategy with the assumed spread doubled (0.80):

| Spread | Trades | Net | Profit factor | Expectancy | Max DD | Holdout |
|---|---:|---:|---:|---:|---:|---:|
| 0.40 | 37 | -573.42 | 0.83 | -15.50 | 1,314.92 | 0 trades |
| 0.80 | 15 | +1,086.11 | 2.16 | +72.41 | 402.15 | 0 trades |

This is **not** a like-for-like cost stress: entry, stop and target are
derived from the spread-adjusted quote, so the wider spread selects a
*different* trade set (15 vs 37). A single cost parameter flipping the profit
factor from 0.83 to 2.16 at these sample sizes shows the result is dominated
by noise - it is evidence of instability, not of an edge in either
direction. Both runs produced zero holdout trades.

Process note: the stress run originally overwrote the baseline report because
output names were fixed. The runner now names reports by configuration
(spread + calendar). The baseline was regenerated and reproduced the original
result exactly (37 trades, net -573.42, PF 0.83, max DD 1,314.92), which is
the reproducibility evidence the review asks for.

The fair like-for-like stress (`scripts/stress_saved_trades.py`, same 37
trades with +0.40 spread per round trip) confirms the direction: net -848.22,
profit factor 0.76, expectancy -22.92. Higher costs make it worse; nothing
here suggests an edge.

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
