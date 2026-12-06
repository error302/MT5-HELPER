# XAUUSD Market Behavior Research Report

**Status: exploratory descriptive research. Nothing in this document is a demonstrated
edge, and nothing here is authorized for live trading.**

- **Data**: 99,999 closed M15 bars, XAUUSD, 2022-09-14 → 2026-12-04 (4.22 years)
- **Source**: cached broker history (`var/data/broker_M15_XAUUSD.parquet`), real FRED economic calendar (2,056 events) used only by the replay gate
- **Costs**: these are raw price statistics. Spread, commission and slippage are **not** deducted — every directional claim below must still survive a cost test
- **Artifacts**: `var/reports/behavior_report.json`, `var/reports/sniper_research.json`
- **Reproduce**: `.venv\Scripts\python scripts\run_behavior_study.py`

The purpose of this study is to find out which popular hypotheses about gold are
actually true before any of them is allowed to influence a decision.

---

## 1. Volatility clustering — the one robust finding

| Statistic | Value |
|---|---:|
| Lag-1 autocorrelation of \|M15 return\| | **0.330** |
| Mean \|return\| | 0.766 bp |
| Variance | 1.01e-06 |
| Sample | 99,998 returns |

Absolute-return autocorrelation of 0.33 is strong and long-established in
financial data: when gold moves, it keeps moving. This is a statement about
**volatility, not direction**.

What it is legitimately useful for: position sizing, stop distance and
expectancy forecasting (high-vol regimes need wider stops and smaller size).
What it is **not** useful for: predicting the sign of the next bar. It cannot be
traded on its own and no strategy in this project claims an edge from it.

## 2. Breakout continuation — the hypothesis is dead

Measured on 7,936 upward breakouts (close above the prior 48-bar high),
forward return over 16 bars (4 hours):

| Statistic | Value |
|---|---:|
| Continuation rate | **50.87%** |
| Mean forward return | +0.029% |
| False-breakout rate (gives back > half the move) | **46.11%** |

A 50.87% continuation rate on 7,936 events is indistinguishable from a coin
flip. The naive "buy the breakout" premise does not survive on gold at M15
resolution over 4.22 years, and nearly half of all breakouts give back more
than half of their forward move.

**Consequence:** any strategy whose thesis is "price broke a level, therefore
buy" has no support in this data. The lab strategies built on that premise are
tested anyway (`breakout-retest`, `session-breakout`), but they start from a
hypothesis this study already failed to confirm.

## 3. Asia-session drift — a real effect that is still not an edge

The most interesting result in the study, and the one most easily
over-claimed. Raw M15 return by session:

| Session | n | Mean | sd | se | t |
|---|---:|---:|---:|---:|---:|
| **asia** | 26,203 | **+0.272 bp** | 12.34 | 0.076 | **+3.56** |
| newyork | 34,901 | +0.021 bp | 14.94 | 0.080 | +0.26 |
| london | 26,156 | +0.016 bp | 10.67 | 0.066 | +0.24 |
| late | 12,738 | +0.040 bp | 9.75 | 0.086 | +0.47 |

Day-of-week effects are absent (all |t| < 1.4; Tuesday +0.112 bp and Friday
+0.113 bp are the largest and neither is significant).

### 3.1 The drift is real and structurally odd

- Asia covers **26.2%** of bars but carries **80.9%** of the total 4.22-year drift
- Paired by day: asia +0.268 bp vs rest-of-day +0.023 bp, paired difference
  **+0.245 bp, t = +2.93** — the effect is *when* the market drifts, not merely
  that gold rose
- Year-by-year: 2022 −0.03 bp, 2023 +0.24 bp, 2024 +0.23 bp, 2025 +0.35 bp, 2026 +0.36 bp

### 3.2 Why it is still not an edge

**(a) It is unstable across regimes.** 2022 was slightly negative; the effect
only appears once the 2022 bear market ends. The stability study flags this
explicitly ("drift not positive in every year (4/5)"). A timing effect that
depends on the prevailing regime is not a repeatable rule.

**(b) The cost test is marginal, not favourable.** Capturing the Asia drift
means entering at the Asia open and exiting at the Asia close:

| Item | Value |
|---|---|
| Asia session gross drift (28 bars × 0.272 bp) | ~7.6 bp |
| Round-trip spread (2 × 0.52, median audited spread) | ~5.0 bp at $2,100 |
| Net per session | ~+2.6 bp |
| Break-even drift per bar | ~0.18 bp |

The point estimate (0.272 bp) sits above break-even, but its standard error is
0.076 bp, so the plausible range (±2se: 0.12–0.43 bp) spans both sides of
break-even. **The data does not show the Asia timing captures cost-adjusted
profit with confidence.**

**(c) Multiple testing.** This is 1 of 11 session/day hypotheses examined. The
largest of 11 noisy estimates is biased upward — `selection_bias_haircut`
applies exactly here.

**(d) No out-of-sample validation.** All 4.22 years were examined to find this.

**Verdict: research lead, not an edge.** The honest next step is a predeclared
prospective forward test with the rule, the entry/exit times and the sample
size fixed in advance — not a backtest tuned until the numbers look good.

## 4. Retracement depth

| Statistic | Value |
|---|---:|
| Median swing pullback depth | 0.72% |
| 90th percentile | 3.14% |
| Swings measured | 2,046 |

Useful as a sanity bound on stop placement: half of pullbacks stay inside
0.72%. Stops tighter than that are inside normal noise for gold.

## 5. Sniper-entry research (sweep + MSS)

301 sweep→MSS combinations were detected causally across the full history (the
MSS close time is the signal time; every factor uses only information available
then). Outcomes over a 16-bar horizon:

| Metric | Value |
|---|---:|
| Candidates | 301 |
| Resolved (target or stop hit) | 51 |
| Target before stop | 12 |
| Stop before target | 32 |
| **Target-before-stop rate** | **27.3%** |
| **Mean R after costs** | **−0.51** |

A 27% target-before-stop rate against a 2R target is far below the ~67% needed
to break even at 2R, and the mean is negative after realistic costs. The
liquidity-sweep/MSS sniper setup, tested honestly on 4.22 years, **loses money**.

Note the structural honesty constraint this enforces: 301 candidates, only 51
resolved within the horizon. Any hit-rate quoted on the other 250 would be
measuring nothing.

---

## Summary of what this study changed

| Hypothesis | Verdict |
|---|---|
| Volatility clusters in gold | **Confirmed** (0.33) — a risk-scaling input, not directional |
| Breakouts continue | **Rejected** (50.9% on 7,936 events) |
| Breakouts frequently fail | **Confirmed** (46.1% give back half the move) |
| Day-of-week edge | **Absent** (all \|t\| < 1.4) |
| Asia-session drift is real | **Confirmed statistically** (t=+3.56, 80.9% of drift) |
| Asia-session drift is tradeable | **Not demonstrated** — unstable across regimes, cost test marginal, multiple testing, no OOS validation |
| Sweep+MSS sniper entries work | **Rejected** (27.3% target rate, −0.51R mean) |

Two of the project's strategy families are now grounded in evidence rather than
hope, and one (Asia timing) is a properly-scoped prospective test candidate.
Nothing here is authorized to trade.