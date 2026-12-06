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

---

## 3. Research evidence collected after the corrected baseline (2026-12-13)

The baseline (``ema-pullback-r1``) is rejected, so the question became: does
ANY registered idea have support in 4.22 years of real data? Five studies were
run over all 99,999 cached M15 bars (2022-09-14 .. 2026-12-04) with the real
FRED calendar. All five are exploratory descriptive research; none is a
demonstrated edge and none is authorized to trade.

### 3.1 Replay engine verified against an independent implementation

``reference_replay.py`` is a deliberately naive full-history replay (no causal
windowing, no incremental aggregation, no hot-path shortcuts) sharing the same
decision pipeline and paper fill engine. It exists so that every optimization
is proven result-equivalent rather than assumed correct.
``reconcile_replay_results`` compares the two by content identity (signal time
+ side, since decision ids are per-run UUIDs) and reports every difference.

- **Equivalence test passes**: identical trades, equity and metrics
- **Tamper-detection test passes**: the reconciliation catches an injected
  trade-list difference

### 3.2 Market behavior (see ``docs/MARKET_BEHAVIOR_REPORT.md``)

| Hypothesis | Result | Verdict |
|---|---|---|
| Volatility clusters | autocorr 0.33 on 99,998 returns | **Confirmed** - a risk-scaling input, not a directional edge |
| Breakouts continue | 50.87% on 7,936 events | **Rejected** - indistinguishable from chance |
| Breakouts frequently fail | 46.11% give back half the move | **Confirmed** |
| Day-of-week edge | all \|t\| < 1.4 | **Absent** |
| Asia-session drift is real | 80.9% of the 4.22y drift on 26.2% of bars, t=+3.56 | **Confirmed statistically** |
| Asia-session drift is tradeable | not positive in every year (4/5), cost break-even inside the confidence interval, multiple testing, no out-of-sample validation | **Not demonstrated** |
| Sweep+MSS sniper entries work | 301 causal candidates, 27.3% target-before-stop rate, mean -0.51R after costs | **Rejected** |

The Asia drift is the study's most interesting result and the one most easily
over-claimed, so it was subjected to three falsification tests (per-year
persistence, same-day pairing, cost comparison). It is a **research lead
requiring a predeclared prospective forward test**, not an edge.

### 3.3 Sniper entries measured causally

301 sweep -> MSS combinations were detected across the full history. The MSS
close time is the signal time and every factor uses only information available
then, so classification happens before the entry it predicts. Outcomes were
measured as adverse/favorable excursion distributions with conservative
first-resolution (never best-case), and **no numerical confidence is ever
attached to an unvalidated estimate** (``probability`` stays ``None`` and the
confidence label stays "unvalidated research estimate").

### 3.4 Exit policies compared on identical entries

Fixed 2R/3R/5R/10R, ATR trailing, structural trailing and reversal-exit
policies were replayed from identical entries and stops, ranked by R-multiple
expectancy after costs, with costs charged to every exit. The comparison is
labeled exploratory; `promotion` is always `None`.

### 3.5 Engine verification that made the above possible

``analyse_ict()`` could not finish even 2,000 bars of real history, which
silently blocked every study in this section. Two causes were fixed
result-equivalently (see PROGRESS 2026-12-13): per-bar recomputation of the
median bar spacing (O(n^2 log n)) and per-zone rescanning of all subsequent
bars (O(n^2)). Zone status is a range reduction, so it is now computed from
suffix min/max arrays in one O(n) pass. The full 99,999-bar history analyses in
~17 seconds. **Equivalence is asserted, not assumed**: the original forward
scan is retained in the test suite as an oracle and compared on 25 randomized
series plus flat and spike edge cases.

## 4. What promotion would actually require

No strategy has been promoted, and nothing below has been done, because each
step consumes the evidence used to build the strategy:

1. The holdout period has been examined repeatedly through bug fixes and is
   therefore contaminated. Re-tuning against it is not permitted.
2. Fresh, unseen future data is required, collected after the research above.
3. Promotion gates must be predeclared before the fresh data is examined
   (PLAN section 9), then applied without adjustment.
4. The multiple-testing haircut must be applied: with N strategies tested, the
   best result is expected to look good by chance alone.
5. A wall-clock prospective forward test must accumulate sample size before any
   sizing decision.

Until then the system is correctly stuck: it produces advisory decisions,
publishes every blocked reason, and places no orders.

---

## 5. Superseded artifacts (read this before quoting any number)

Five artifacts in `var/reports/` were produced **before** commit `e2c57ce` fixed
the two drawdown root causes (config at 2%/trade, `RiskState` never passed to
`evaluate()`). They have been renamed with a `.SUPERSEDED` extension carrying an
explanatory header, and their numbers must not be quoted:

| Superseded artifact | Most misleading number it contained | Corrected value |
|---|---|---:|
| `validation_summary.json.SUPERSEDED` | 15 trades, net **+1086.11**, PF 2.16 | 3 trades, net **+17.37**, PF 1.75 |
| `validation_cost_stress.json.SUPERSEDED` | 37 holdout trades, stressed expectancy -22.92 | holdout 0 trades under corrected risk |
| `validation_analysis.md.SUPERSEDED` | net -1102.03, max drawdown **1919.99 (19.2%)** | net **+17.37**, max drawdown **23.05 (0.23%)** |
| `validation_report_full.json.SUPERSEDED` | 89 trades, DD 1919.99 | 3 trades, DD 23.05 |
| `validation_report_train.json.SUPERSEDED` | 89 trades, DD 1919.99 | 3 trades, DD 23.05 |

**The only current baseline** is `validation_report_corrected_risk.json`
(byte-identical to `validation_report_full_spread0.40-fred.json`).

The risk that motivated renaming rather than deleting: a reader who skips
section 2 would find a +1086 profit factor 2.16 sitting next to a corrected
+17.37 factor 1.75 with no way to tell which is authoritative. Both are
reproducible by re-running, so labeling is sufficient.
