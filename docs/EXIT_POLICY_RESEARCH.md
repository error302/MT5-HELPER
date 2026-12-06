# Exit Policy Research — XAUUSD

**Status: exploratory research over causal candidates. Not a demonstrated edge.
Nothing here is authorized to trade.**

- **Entries**: 301 sweep→MSS combinations detected causally across 99,999 real M15 bars (2022-09-14 → 2026-12-04). 151 long, 150 short — balanced, so directional beta is not the explanation for the result
- **Stops**: the structural invalidation found at each signal bar (median $7.17, range $0.09–$91.35; median 2.12× ATR)
- **ATR**: measured per entry, not a constant
- **Costs**: $0.40 spread + $10 commission per lot on every round trip, charged to the R multiple used for ranking
- **Reproduce**: `.venv\Scripts\python scripts\run_exit_research.py`

## 1. The question

One entry can be managed many ways. The only question that matters is whether
letting winners run produces a better **net** expectancy than a fixed target —
and, crucially, better than *doing nothing*.

## 2. Result

All figures are R-multiples after costs, per policy, over the same 301 entries.

| Rank | Policy | Net R | R/trade | Win% | Best | Worst |
|---:|---|---:|---:|---:|---:|---:|
| 1 | ATR 1.5× trail | +107.13 | **+0.356** | 61.5% | +8.66 | −6.56 |
| 2 | Reversal exit | +92.69 | +0.308 | 59.8% | +9.09 | −6.56 |
| 3 | Structural trail | +92.34 | +0.307 | 59.5% | +9.09 | −6.56 |
| — | *hold to horizon (control)* | *+83.48* | *+0.277* | *48.8%* | *+65.57* | ***−28.35*** |
| 4 | ATR 0.75× trail | +81.30 | +0.270 | 56.1% | +9.30 | −6.56 |
| 5 | Fixed 10R | −182.99 | −0.608 | 13.0% | +9.95 | −6.56 |
| 6 | Fixed 5R | −184.41 | −0.613 | 13.6% | +4.98 | −6.56 |
| 7 | Fixed 3R | −197.14 | −0.655 | 14.6% | +2.98 | −6.56 |
| 8 | Fixed 2R | −199.47 | −0.663 | 16.9% | +1.98 | −6.56 |

Exit reasons: fixed-2R hits its target 42 times and its stop 243 times; every
trailing policy exits through its (ratcheting) stop almost exclusively.

## 3. What the control shows

The control is the most important number in this table. **Holding to the
horizon with no exit logic at all yields +0.277 R/trade** — within 0.08R of the
best trailing policy.

So the honest decomposition is:

- **The entry, not the exit, carries the expectancy.** Removing all exit logic
  still leaves the setups profitable on this sample.
- **The trailing policy's contribution is risk reduction, not return
  enhancement.** Its worst trade is −6.56R; the control's is −28.35R. Its best
  trade is +8.66R; the control's is +65.57R. It compresses the distribution
  from both ends.

That is still a real and valuable finding — a tighter trail converts a
high-variance positive-expectancy entry into something tradeable at a defined
size — but it is *not* the claim "trailing stops make more money than fixed
targets because they let winners run". Fixed targets are catastrophic here for
a different reason: they hold a wide structural stop (median 2.12 ATR) to a
nearby target, so the position needs a 2R move to pay for a −1R risk it takes
80% of the time.

## 4. Why fixed targets fail

A fixed-R target does not change the risk, only the payoff. With a structural
stop 2.12 ATR away and a target 2R away, the position must travel roughly 4.2
ATR in its favour while only travelling 2.1 ATR against it stops out — and on
this data it stops out 80% of the time. **Capping the reward while leaving a
wide stop is the worst combination available**, which is exactly what the table
shows (−0.61 to −0.66 R/trade across all four fixed variants).

## 5. Caveats (all of them)

1. **301 candidates over 4.22 years** is a thin sample; per-trade expectancy of
   ±0.36R has a wide confidence interval.
2. **One ICT configuration**, chosen by the same hands that measured the
   outcome. It was not predeclared before the data was examined.
3. **No out-of-sample validation.** All 4.22 years were used to find this.
4. **Multiple testing**: 9 exit policies were compared; the largest of 9 noisy
   estimates is biased upward.
5. **Costs are simplified** — one spread and one commission, no slippage, no
   variable swap, no gap-through-stop modelling beyond what the bars imply.
6. The control's own positive expectancy (+0.277R) is itself an unvalidated
   in-sample estimate and must not be read as an edge.

## 6. Conclusion

On this sample, a tight trailing stop is the only exit family that turns these
entries into a defined-risk, positive-expectancy proposition, and fixed-R
targets are actively harmful. That is enough to justify a **predeclared
prospective forward test** of the trailing exit on fresh data with a fixed
sample size — and nothing more. Promotion requires the out-of-sample,
predeclared, haircut-adjusted process in `docs/VALIDATION_REPORT.md` §4.