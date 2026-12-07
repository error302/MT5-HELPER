# Replay and Risk Integrity Audit

**Status: complete. Two critical deadlock bugs found, fixed and re-tested. Live
trading remains disabled.**

This audit was requested because five independent strategies produced *exactly*
three trades each across 4.22 years. That number was not a discovery about the
market. It was a bug.

## 1. Root cause 1 — the broker day never rolled (per-experiment fill cap)

`run_backtest()` created `RiskState` once with the **first bar's date** and never
called `next_broker_day()`. Verified in git:

```
e2c57ce~1 (no RiskState at all)   : decide(snap, config, now=snap.snapshot_at)
e2c57ce   (RiskState, no rollover): risk_state=risk_state   + broker_day frozen
6945521   (fixed)                : broker_day rolls every bar
```

`fills_today` therefore accumulated for the whole history, so the configured
**3-fills-per-broker-day cap had silently become 3-fills-per-experiment**. After
the third fill every candidate was blocked with `GATE_MAX_FILLS_PER_DAY` for the
remaining four years. This is the direct cause of the three-trade anomaly.

Consequence for the drawdown claim: I previously reported that the maximum
drawdown "collapsed 19.2% → 0.23%". That was wrong. The drawdown was small
because **the replay stopped after three fills**, not because the strategy was
safe under correct risk limits.

Fixed by `research.broker_day_for()`, which derives the day key from the moment
being replayed and never from `datetime.now()`, plus a rollover on every bar.

## 2. Root cause 2 — the consecutive-loss pause never expired (permanent halt)

With the day rolling, `GATE_MAX_FILLS_PER_DAY` fell to zero everywhere and a
different blocker took over:

| Strategy | Bars blocked by `GATE_CONSECUTIVE_LOSS_PAUSE` |
|---|---:|
| ob-fvg | 24,961 |
| breakout-retest | 14,910 |
| sweep-mss | 508 |

The gate tells the operator entries are paused **"until the next broker day"**,
and the config is named `pause_after_consecutive_losses` — but
`RiskState.next_broker_day()` **preserved** `consecutive_losses`, and the only
other thing that cleared it was a winning trade. The pause blocks the very trade
that would clear it. Any strategy that lost twice was therefore frozen for the
rest of the history: **a documented one-day pause implemented as a permanent
halt.**

`next_broker_day()` now resets `consecutive_losses`. The limit is *not* removed:
within a day, two consecutive losses still stop every entry until rollover.
`high_water_equity` deliberately survives the rollover because it is the drawdown
watermark, not a day-scoped counter.

## 3. Why the two baselines differed (89 trades vs 3 trades)

| Run | Config | RiskState | Day rollover | Trades | Net | Max DD |
|---|---|---|---|---:|---:|---:|
| Original | risk at **2%/trade** (PLAN violation) | **never passed** | n/a | 89 | −1,102.03 | 1,919.99 (19.2%) |
| After e2c57ce | 0.25%/trade (correct) | passed | **frozen** | 3 | +17.37 | 23.05 (0.23%) |
| After 6945521 | 0.25%/trade | passed | rolling | 4 | −2.34 | 155.04* |
| After 7721c19 | 0.25%/trade | passed | rolling + pause expires | 54 | −23.13 | 155.04 |

*\*pre-pause-fix figure; see the corrected table below.*

The three configurations are **not comparable**, and none of them supersedes
another silently:

- The 89-trade run had *no* risk gates at all and 8× the intended risk per trade.
  Its 19.2% drawdown is a measurement of a mis-configured, un-gated system.
- The 3-trade run fixed the config but introduced the frozen-day bug, so its
  0.23% drawdown measured a system that stopped trading after three fills.
- Only the final configuration (both deadlocks fixed) measures the system as
  designed. That result is reported below.

## 4. Corrected multi-strategy comparison

All six strategies, 99,999 real M15 bars, identical risk engine, cost model and
event gates, both deadlocks fixed:

| Strategy | Trades | OOS | Net | Expectancy | Exp @2× spread | PF | Max DD | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| ob-fvg | **66** | 14 | +191.51 | 2.90 | 1.70 | 1.36 | 178.27 | REJECTED |
| sweep-mss | **52** | 11 | +74.95 | 1.44 | 0.56 | 1.14 | 152.31 | REJECTED |
| breakout-retest | **61** | 13 | +24.53 | 0.40 | **−0.78** | 1.05 | 137.41 | REJECTED |
| range-reversion | 0 | 0 | 0.00 | — | — | — | 0.00 | REJECTED |
| ema-pullback-r1 | **54** | 11 | −23.13 | −0.43 | −1.24 | 0.96 | 155.04 | REJECTED |
| session-breakout | **7** | 2 | −41.29 | −5.90 | −6.30 | 0.35 | 63.53 | REJECTED |

Selection-bias haircut over 6 trials: best observed expectancy **2.90**, expected
best-of-noise **5.69**, haircut expectancy **−2.79**. The best of six is *worse*
than what noise alone would produce.

### What the corrected funnel shows

| Blocker | ob-fvg | ema | breakout | sweep-mss | session | range |
|---|---:|---:|---:|---:|---:|---:|
| warmup insufficient | 212 | 212 | 212 | 212 | 212 | 212 |
| spread cap | 9,046 | 144 | 5,333 | 477 | 67 | 0 |
| FOMC block | 7,082 | 7,140 | 7,105 | 7,084 | 7,210 | 7,210 |
| high-impact block | 6,016 | 6,058 | 6,030 | 6,013 | 6,110 | 6,110 |
| daily fill cap | 5 | 0 | 0 | 0 | 0 | 0 |
| **drawdown halt** | **16,001** | 40 | **9,718** | 185 | 0 | 0 |
| consecutive-loss pause | 10 | 0 | 8 | 2 | 0 | 0 |
| minimum lot exceeds budget | 0 | 5 | 0 | 12 | 0 | 0 |

The gates now all demonstrably work. `range-reversion` remains the control: zero
event blocks, zero cap blocks, zero trades — it never generates a candidate.

## 5. The three-trade anomaly, answered in full

Every question the audit asked, and the answer:

- **Do daily fill counters reset correctly?** Now yes. They did not before; the
  broker day never rolled (root cause 1).
- **Does replay risk state use historical timestamps or the current system
  date?** It used the historical date of the *first bar only*, then never
  updated. No wall-clock dependency was introduced by the fix:
  `broker_day_for()` reads the bar being replayed.
- **Are historical trading-day boundaries calculated correctly?** Now yes;
  verified across ten consecutive business days, weekends, and month/year
  boundaries (`tests/replay/test_broker_day_reset.py`).
- **Does a persistent risk halt prevent all subsequent entries?** **Yes — twice
  over**, and this was the largest remaining effect after the first fix.
- **Does risk state leak between strategy experiments?** No. Each
  `run_strategy_research` run calls `run_backtest`, which constructs a fresh
  `RiskState` per run; the frozen-day and frozen-pause bugs were *within* a
  single run, not leakage between runs. Verified by a test that asserts a frozen
  day yields exactly three fills and a fresh run starts from zero.
- **Did `--max-bars` / `--strategies` affect the reported results?** They
  select the workload only. Every run reported here used the full 99,999 bars
  and the same `spread=0.40`, `max_bars=16`, `starting_equity=10000`. `--max-bars`
  prints an explicit SUBSAMPLE warning when used.
- **Are orders, fills and rejected candidates counted correctly?** Fills are
  counted once per completed trade in `apply_trade`; rejected candidates are
  counted per blocker in `blocked_counts`. Both now roll and reset correctly.
  The funnel tables above are produced from those counts.
- **Do overlapping opportunities consume trading allowances?** Yes — the
  one-position rule advances past held bars, so an open position consumes the
  day's allowance. This is now addressed properly by the **opportunity research
  layer** (`opportunity_scan.py`), which records every candidate the constrained
  replay discards.

## 6. Regression tests added

- `tests/replay/test_broker_day_reset.py` — ten business days yielding exactly
  three fills each (36 fills, weekends absent, cap exercised); a frozen broker
  day provably stops at three; month/year boundaries roll; the watermark
  survives rollover.
- `tests/replay/test_consecutive_loss_pause.py` — the pause clears on rollover,
  the watermark survives, a win still clears it within the day, and an
  always-losing strategy now enters on more than one trading day.
- `tests/replay/test_baseline_reference.py` — the equivalence test now *produces*
  trades across multiple days. Previously it had zero power: two implementations
  agree trivially on an empty trade list, which is exactly why the frozen-day bug
  went unnoticed between the optimized and reference replays.

## 7. State of the research claims

**Both critical findings above invalidate the previously reported comparison.**
Any figure quoted from `docs/STRATEGY_COMPARISON.md` prior to this audit
described a system that had frozen after three fills (or, before that, had no
risk gates at all). The corrected figures are in §4 above and in
`var/reports/lab_comparison.json`.

No strategy is promoted. The audit's own conclusion stands and is now
*stronger*: after the haircut, the best of six strategies is below the noise
floor, and `breakout-retest` fails the doubled-spread stress test outright.