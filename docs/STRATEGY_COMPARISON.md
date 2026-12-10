# Multi-Strategy Comparison — XAUUSD

**Status: research screening, corrected 2026-12-08, SUPERSEDED 2026-12-10. No
strategy is promoted. Live trading remains disabled. The tables below are kept
for audit history only - see the 2026-12-10 correction before quoting any
number from them.**

> **Superseded figures.** An earlier version of this document reported 0–3 trades
> per strategy. Those numbers came from a replay with two deadlock bugs
> (a per-experiment fill cap and a non-expiring loss pause) that frozen the
> simulation after a handful of fills. They are not measurements. The corrected
> run is below, and `docs/REPLAY_INTEGRITY_AUDIT.md` explains both bugs.

> **Correction 2026-12-10: this whole table is superseded. Do not use its
> numbers.** The 0–14 out-of-sample trade counts came from a replay whose 5%
> equity drawdown halt latched permanently on 2026-01-16, after which 96.9% of
> the dataset could not enter; for `trend-pullback-r2` that meant 671 trades
> before the halt and **0** after, i.e. the entire out-of-sample window was never
> tested. Two consequences, and the second is the important one:
>
> 1. **The verdicts were reached for the wrong reason.** "Insufficient sample
>    size" was a measurement defect, not a property of these strategies, and no
>    strategy could ever have reached the 200-trade minimum in that state.
> 2. **The expectancy column was small-sample noise, and optimistic.** ob-fvg's
>    +2.90 expectancy on 66 trades becomes **−0.63 on 506 holdout trades** when
>    the dataset is actually measurable. The earlier table was measuring a
>    favourable stretch, not an edge.
>
> The verdicts REJECTED all stand; the numbers behind them do not. The
> corrective re-run is `var/reports/lab_comparison_review.json`
> (`scripts/run_lab_comparison.py --strategies ... --simulate-review
> --no-calendar --ack-no-calendar`), which found **no strategy with positive
> expectancy**. See `docs/ENTRY_RULE_EVIDENCE.md`.

- **Data**: 99,999 closed M15 bars, XAUUSD, 2022-09-14 → 2026-12-04 (4.22 years)
- **Calendar**: real FRED, 2,056 events
- **Risk engine, cost model, event gates, warmup**: identical for every strategy;
  only the entry generator is substituted
- **Costs**: $0.40 spread + $10 commission per lot per round trip
- **Starting equity**: $10,000; PLAN §6 limits (0.25%/trade, 1% day loss, 5%
  drawdown halt, 3 fills per broker day, pause after 2 consecutive losses)
- **Reproduce**: `scripts/run_lab_comparison.py`, then `scripts/build_lab_comparison.py`

## 1. Corrected result *(superseded - see the 2026-12-10 correction above)*

| Strategy | Trades | OOS | Net | Expectancy | Exp @2× spread | PF | Max DD | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| ob-fvg | 66 | 14 | +191.51 | 2.90 | 1.70 | 1.36 | 178.27 | REJECTED |
| sweep-mss | 52 | 11 | +74.95 | 1.44 | 0.56 | 1.14 | 152.31 | REJECTED |
| breakout-retest | 61 | 13 | +24.53 | 0.40 | **−0.78** | 1.05 | 137.41 | REJECTED |
| range-reversion | 0 | 0 | 0.00 | — | — | — | 0.00 | REJECTED |
| ema-pullback-r1 | 54 | 11 | −23.13 | −0.43 | −1.24 | 0.96 | 155.04 | REJECTED |
| session-breakout | 7 | 2 | −41.29 | −5.90 | −6.30 | 0.35 | 63.53 | REJECTED |

Every one fails the predeclared sample-size gate: 0–14 out-of-sample trades
against a minimum of 200.

## 2. Multiple testing

| Quantity | Value |
|---|---:|
| Trials | 6 |
| Best observed expectancy | 2.90 (ob-fvg) |
| Expected best-of-N under noise | 5.69 |
| Haircut expectancy | **−2.79** |

The best-looking strategy is *below* what noise alone would produce across six
trials. Ranking strategies by this sample is not informative.

## 3. Where the opportunities actually go

| Blocker | ob-fvg | ema-pullback | breakout-retest | sweep-mss | session-breakout | range-reversion |
|---|---:|---:|---:|---:|---:|---:|
| warmup insufficient | 212 | 212 | 212 | 212 | 212 | 212 |
| spread cap | 9,046 | 144 | 5,333 | 477 | 67 | 0 |
| FOMC block | 7,082 | 7,140 | 7,105 | 7,084 | 7,210 | 7,210 |
| high-impact block | 6,016 | 6,058 | 6,030 | 6,013 | 6,110 | 6,110 |
| daily fill cap | 5 | 0 | 0 | 0 | 0 | 0 |
| drawdown halt | 16,001 | 40 | 9,718 | 185 | 0 | 0 |
| consecutive-loss pause | 10 | 0 | 8 | 2 | 0 | 0 |
| minimum lot exceeds budget | 0 | 5 | 0 | 12 | 0 | 0 |

The risk gates now demonstrably work: the 5% drawdown halt fires on ob-fvg
(16,001 bars) and breakout-retest (9,718 bars), and the spread cap removes
thousands of candidate bars on both.

`range-reversion` is the control and stays informative: **no** event blocks, **no**
cap blocks, and still zero trades — it never generates a candidate under any
condition, across the entire history.

## 4. What this comparison cannot support

1. **Sample size.** 0–14 out-of-sample trades against a required 200.
2. **No out-of-sample validation.** All 4.22 years were examined to build and
   rank these strategies. The holdout is contaminated.
3. **Selection inside the one-position rule.** An open position consumes the
   day's allowance, so recorded trades condition on position occupancy.
4. **Multiple testing.** Six strategies compared, and after the haircut the best
   is below the noise floor.
5. **Unequal opportunity.** `ob-fvg` and `breakout-retest` were blocked by the
   drawdown halt and spread cap far more than `session-breakout`; their trades
   did not have equal opportunity, so their expectancy figures are not
   like-for-like.

## 5. Conclusion

Six strategies were tested honestly over 4.22 years of real gold with a verified
risk engine, after two deadlock bugs that had previously frozen the simulation
were found and fixed. **None produced a tradeable sample.** `ob-fvg` and
`sweep-mss` are the two that at least generated signals the risk engine engaged
with, which makes them the honest candidates for a redesigned study under a
predeclared configuration — as candidates to test, not as evidence that either
works.

The system remains correctly stuck: it produces advisory decisions, publishes
every blocked reason, and places no orders. Promotion requires the fresh data,
predeclared gates and haircut-adjusted evaluation described in
`docs/VALIDATION_REPORT.md` § 4.