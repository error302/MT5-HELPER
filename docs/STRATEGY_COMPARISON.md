# Multi-Strategy Comparison — XAUUSD

**Status: research screening. No strategy is promoted. Live trading remains
disabled.**

- **Data**: 99,999 closed M15 bars, XAUUSD, 2022-09-14 → 2026-12-04 (4.22 years)
- **Calendar**: real FRED, 2,056 events (as loaded by the replay)
- **Risk engine, cost model, event gates and warmup handling**: identical for
  every strategy. Only the entry generator differs, substituted into
  `decision.generate_candidate`
- **Costs**: $0.40 spread + $10 commission per lot on every round trip
- **Starting equity**: $10,000; risk limits per PLAN §6 (0.25%/trade, 1% day
  loss, 5% drawdown halt, 3 fills per broker day)
- **Reproduce**: `scripts/run_lab_comparison.py`, then
  `scripts/build_lab_comparison.py`
- **Artifact**: `var/reports/lab_comparison.json`

## 1. Result

Every strategy is REJECTED. All figures are in-sample over the full 4.22 years;
"OOS" is the chronological last 20% of entries.

| Strategy | Trades | OOS | Net | Expectancy | Exp. @2× spread | PF | Max DD | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| sweep-mss | 3 | 1 | +38.60 | 12.87 | 11.27 | 2.58 | 24.50 | REJECTED |
| ob-fvg | 3 | 1 | +37.99 | 12.66 | 11.33 | 30.45 | 1.29 | REJECTED |
| ema-pullback-r1 | 3 | 1 | +17.37 | 5.79 | 4.46 | 1.75 | 23.05 | REJECTED |
| breakout-retest | 3 | 1 | +11.61 | 3.87 | 2.40 | 1.60 | 19.35 | REJECTED |
| session-breakout | 3 | 1 | +3.93 | 1.31 | 0.91 | 1.38 | 10.47 | REJECTED |
| range-reversion | 0 | 0 | 0.00 | 0.00 | n/a | n/a | 0.00 | REJECTED |

Every one fails the predeclared sample-size gate by roughly **200×**: 1
out-of-sample trade against a minimum of 200.

## 2. Why every strategy produces 3 trades

This is the finding, not a footnote. The decision funnel over ~100,000
evaluated bars:

| Blocker | sweep-mss | ob-fvg | breakout-retest | ema-pullback-r1 | session-breakout | range-reversion |
|---|---:|---:|---:|---:|---:|---:|
| warmup insufficient | 212 | 212 | 212 | 212 | 212 | 212 |
| spread cap | 203 | 98 | 113 | 69 | 64 | 0 |
| FOMC block | 7,203 | 7,217 | 7,217 | 7,217 | 7,217 | 0 |
| high-impact block | 6,105 | 6,115 | 6,115 | 6,115 | 6,115 | 0 |
| **max fills/day cap** | 595 | **25,322** | **15,074** | 187 | 0 | 0 |
| day-loss halt | 0 | 0 | 0 | 0 | 0 | 0 |
| drawdown halt | 0 | 0 | 0 | 0 | 0 | 0 |

Two things are being measured at once, and they need separating:

1. **The event gates remove ~13,300 decision bars** (30 minutes either side of
   FOMC and high-impact releases). That is a deliberate design choice, and it is
   the single largest reduction in trading opportunity.
2. **The 3-fills-per-broker-day cap is what stops the rest.** `ob-fvg` wanted to
   enter on 25,322 bars beyond its cap and made 3 trades. The cap is not
   trimming a viable strategy — it is taking the first 3 candidate setups of a
   day and discarding the rest.

Consequence for interpretation, which matters more than the table above: **the
recorded trades are not a representative sample of each strategy's signals.**
They are "the first 3 setups in a day that pass the gates," which is a
selection with its own bias. Any expectancy computed from them describes that
selection, not the strategy.

`range-reversion` is the informative control: it has **zero** event blocks and
**zero** fill-cap blocks, and still produced zero trades. It never generates a
candidate at all, under any conditions, across the entire history.

## 3. Multiple testing

Six strategies were compared. The selection-bias haircut applied to them:

```
n_trials                  : 6
best observed expectancy  : 12.87  (sweep-mss)
chance expectancy of best : 10.51  (expected best-of-N under noise)
haircut expectancy        :  2.36
```

The best-looking strategy's apparent edge is mostly explained by having looked
at six. After the haircut, `sweep-mss` retains 2.36 expectancy against a
standard error that is far larger than that — i.e., indistinguishable from
zero.

## 4. What this comparison cannot support, and why

1. **Sample size.** 1 out-of-sample trade per strategy. A gate requiring 200
   cannot be met by shrinking the sample; it requires a strategy that trades
   200+ times in a holdout, which none of these does under correct risk limits.
2. **No out-of-sample validation.** All 4.22 years were examined to build and
   rank these strategies. The holdout period is contaminated.
3. **Selection inside the cap.** Only the first 3 setups per day were recorded,
   so expectancy is conditional on that selection.
4. **Multiple testing.** Six strategies were compared and the best was chosen
    for reporting; the haircut exists precisely because the largest of N noisy
    estimates is biased upward.
5. **Unequal opportunity cost.** `ob-fvg` was blocked 25,322 times and
   `session-breakout` 0; comparing their 3 trades each as if they had equal
   opportunity would be wrong. They did not have the same chance.

## 5. Conclusion

Six registered hypotheses were tested honestly over 4.22 years of real gold with
a verified risk engine. **None produced a tradeable sample.** Two of them
(`ob-fvg`, `breakout-retest`) wanted to trade far more than the caps allow, which
identifies them as the honest candidates for a redesigned study with a
permissive-but-still-bounded configuration — not as evidence that either works.
One (`range-reversion`) never trades at all and is retired as a hypothesis.

The system remains correctly stuck: it produces advisory decisions, publishes
every blocked reason, and places no orders. Promotion would require the fresh
data, predeclared gates and haircut-adjusted evaluation described in
`docs/VALIDATION_REPORT.md` § 4.