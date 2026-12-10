# Entry-rule evidence: why "loosen the gates" was not the fix

Date: 2026-12-10
Scope: `trend-pullback-r2` entry tolerance (`touch_atr`, `obstacle_atr`,
`reclaim_bars`) and the measurement integrity of the replay that judges it.

The owner's instruction was to fix the entry rules after `market_watch.py`
showed the bot two-tenths of a point from firing. This document records what
measuring those rules actually produced, including the parts that do not support
loosening them.

---

## 1. A measurement defect was found before any rule was changed

`run_backtest` halts all entries while equity sits more than
`equity_drawdown_halt` (5%) below `high_water_equity`, and the watermark only
rises. On 2026-12-10 the audit script `scripts/replay_halt_audit.py` measured
the configured strategy (`touch_atr=0.10`, `obstacle_atr=0.6`, `reclaim_bars=6`):

```
halted_at        : 2026-01-16 12:45:00+00:00
halt_reason      : GATE_DRAWDOWN_HALT
bars_after_halt  : 21051
halt_fraction    : 0.969
trades before cut: 671   after cut: 0
```

**96.9% of the dataset produced no eligible entries**, all of it after a single
5% drawdown on 2026-01-16. In that state the strategy reported 671 trades and
**0 out-of-sample trades**, and the out-of-sample window was never tested at
all.

This invalidates the *stated reason* for the earlier rejections. The
multi-strategy comparison recorded "all REJECTED on 0-14 out-of-sample trades
against a 200 minimum". That verdict reached the right destination through a
broken measurement: the strategies were not found weak, they were never
measured. The verdict **REJECTED** stands; the recorded *reason* does not, and
`docs/STRATEGY_COMPARISON.md` must not be quoted as evidence of insufficient
sample size.

Consequence worth stating plainly: because the halt latches permanently, **no**
strategy could ever reach the 200 out-of-sample trades that `promotion.py`
demands, so promotion was unreachable by construction - not by merit.

### The repair, and what was deliberately not changed

`run_backtest` gained `simulate_risk_review` (research-only, **default off**), which
`scripts/replay_halt_audit.py` and `scripts/run_lab_comparison.py
--simulate-review` can enable. When enabled it applies the existing documented
recovery procedure, `RiskState.review_and_reset`, and records every review in
`BacktestResult.risk_reviews`, surfaced in the written artifact under `halt`.

`scripts/sweep_pullback_params.py` was also given the same disclosure: a cell
whose dataset froze now prints a warning naming the stall instead of quietly
reporting an out-of-sample count that is not evidence about the full period.

- The live latch is untouched: the default is off, and the live executor never
  passes the flag. No guardrail was relaxed to make a result look better.
- The review is applied **only where the latch actually blocked an entry**, never
  on a bar the halt would not have been consulted for, so the replay cannot
  quietly raise the account's loss allowance.
- Every enabled run is forced to name its assumption: `review_warning` reads
  "N simulated owner review(s) released the drawdown halt ... a human review was
  ASSUMED". `result_to_dict` carries the reviews in the artifact.
- The reset uses the halt bar itself - the most generous assumption available
  about when a human would intervene, so these figures are an upper bound on
  measured performance, not a conservative one.

Pinned by `tests/replay/test_halt_reporting.py::test_drawdown_halt_freeze_is_the_default`
(latch preserved) and `::test_simulated_review_is_opt_in_and_always_named`
(opt-in, named, and it demonstrably measures more of the dataset).

---

## 2. What the rules measure once the dataset is actually tested

Cached 99,999 M15 bars (2022-09-14 to 2026-12-04), 4.22 years, chronological
80/20 split with the cut at 2026-02-02. Every cell below used the same replay
(0.40 spread, $10 commission/lot, $10,000 start, one position, fixed 2R target
with a structural stop and a 16-bar time limit) with `simulate_risk_review`
enabled so the whole 4.22 years was measurable.

| cell | touch | obstacle | reclaim | trades | OOS n | OOS net | OOS exp | OOS median | WR | PF | end equity | maxDD | reviews |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | 0.05 | 0.0 | 3 | 1169 | 475 | −578.61 | **−1.22** | −13.46 | 36.4% | 0.89 | 9270.76 | 1595.42 | 3 |
| C (configured) | 0.10 | 0.6 | 6 | 977 | 393 | −344.64 | **−0.88** | −14.09 | 36.4% | 0.92 | 9417.50 | 1375.74 | 2 |
| B | 0.25 | 0.3 | 6 | 1227 | 492 | −889.10 | **−1.81** | −13.64 | 35.6% | 0.83 | 8764.32 | 1824.62 | 4 |

Source: `var/reports/entry_rule_evidence.txt`.

### Reading 1: the frequency the owner asked for is available, and it loses money

The configured strategy does not fire twice a month when the dataset is actually
tested. It fires **393 out-of-sample trades over the holdout's 20,000 bars
(2026-02-02 → 2026-12-04, 220 trading days) — about 1.8 per trading day** — and
loses $0.88 per trade while doing it. Cell A loosens every tolerance at once,
fires 475 out-of-sample trades (2.2/day), and loses $1.22 per trade. The active
participation the owner wants is not blocked by the rules; it is priced at
roughly −$1/trade.

### Reading 2: loosening the gates made the result worse, on both axes

Cell A is the loosest setting measured and it is worse than the configured cell
on out-of-sample expectancy (−1.22 vs −0.88), profit factor (0.89 vs 0.92),
ending equity (9270.76 vs 9417.50) and maximum drawdown (1595.42 vs 1375.74).
Cell B, the loosest overall mix, is the worst of the three on every one of those
measures.

So the specific repair requested - collapse the three same-bar reclaim
conditions and relax the obstacle veto - has now been measured in the direction
that would collapse them, and it moves expectancy in the wrong direction. **The
three conditions are not redundant in effect; they are a filter that removal
makes money-losing.**

The three conditions on the last bar (`close > EMA20`, `close > open`,
`close > prev close`) are kept as-is. The `no_obstacle` veto is kept at
`obstacle_atr=0.6`; setting it to 0.0 is cell A and it is worse.

### Reading 3: this is not an entry problem first

Every cell above used the fixed-R exit (2R target, structural stop, 16-bar time
limit) that `execution/paper.py` implements. The separate exit research already
recorded fixed-R targets at a **−1.05R median** on real candidates while a 1.5
ATR trail measured **+0.841R median** (`docs/EXIT_POLICY_RESEARCH.md`). The
negative expectancy above is consistent with the exit policy, not only with the
entry rules.

---

## 3. The full-dataset re-run of every strategy

Re-running the whole comparison with the halt repaired
(`scripts/run_lab_comparison.py --strategies ... --simulate-review
--no-calendar --ack-no-calendar`) produced
`var/reports/lab_comparison_review.json`. Every strategy is still REJECTED, but
now on real evidence rather than on a frozen dataset:

| Strategy | Trades | Holdout | Net | Expectancy | PF | Max DD | Reviews |
|---|---:|---:|---:|---:|---:|---:|---:|
| ob-fvg | 1288 | 506 | −816.36 | −0.63 | 0.94 | 1231.17 | 4 |
| breakout-retest | 1428 | 553 | −1032.44 | −0.72 | 0.93 | 1972.57 | 4 |
| sweep-mss | 110 | 49 | −4.77 | −0.04 | 1.00 | 221.53 | 0 |
| ema-pullback-r1 | 89 | 35 | −76.84 | −0.86 | 0.91 | 176.14 | 0 |
| range-reversion | 0 | 0 | 0.00 | — | — | 0.00 | 0 |
| session-breakout | 7 | 3 | −41.29 | −5.90 | 0.35 | 63.53 | 0 |

**No strategy has positive expectancy.** Not one, on 506/553/49/35/3
out-of-sample trades, with the event gates off and the halt released - the most
favourable measurement the system can produce.

### The small-sample illusion this replaces

The strongest-looking number in `docs/STRATEGY_COMPARISON.md` was ob-fvg:
66 trades, +191.51 net, **+2.90 expectancy**, PF 1.36, "REJECTED" only for
sample size. Measured properly it is **−0.63 expectancy on 506 holdout trades**.
The earlier table was not measuring an edge; it was measuring 66 trades that
happened to fall in a favourable stretch before the halt froze everything else.
The direction of the error was optimistic, which is exactly why it had to be
caught rather than argued about.

Note also that range-reversion fires zero times in 4.22 years and
session-breakout seven times, so both were always going to fail the sample-size
gate for a genuine reason; they are the only two whose earlier verdict was
correct as recorded.

## 4. What this document does not claim

- **No edge is claimed anywhere.** Every measured cell and every measured strategy
  has negative out-of-sample expectancy. `probability` remains `None` throughout;
  nothing here predicts.
- **The re-run was produced before a refinement to the review placement** (it now
  fires only where the latch actually blocked, rather than on any bar below the
  threshold). ob-fvg was re-run afterwards and reproduced identically (1288 trades,
  506 holdout, −0.63), and the default trend-pullback cell was likewise unchanged, so
  the numbers above are believed to be unaffected; the other four strategies were not
  individually re-run under the refined code.
- **These figures are an upper bound, twice over.** The event/news gates were
  disabled because the research calendar source is currently failing
  (`ProviderError`), which can only admit more trades than live would allow; and
  the drawdown halt was released by an assumed human review. Both caveats are
  printed by the tooling, not added afterwards.
- **Three cells are not a sweep.** A 60-cell grid at ~6-9 min per cell is hours
  of compute for a strategy whose two loosest settings already lose more than
  the configured one. The grid was abandoned as low-value rather than run.
- **Live trading is unaffected and stays locked.** No account is traded, no
  settings changed, no guardrail altered by this work.

## 5. Operational consequence

The path to "consistent trades" cannot be loosening `trend-pullback-r2`'s entry
gates; that manufactures activity and losses. The two candidate levers, in
order of measured promise, are (1) the exit policy, where a 1.5 ATR trail
already shows +0.841R median against fixed-R's −1.05R, and (2) repairing the
research calendar so event-gated results can be produced at all.

Until one of those changes the sign of out-of-sample expectancy, every strategy
stays REJECTED, the demo executor stays blocked by the promotion gate, and live
execution stays locked. That is the system working as the owner required.