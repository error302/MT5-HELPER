# Pending Entry Research — Market vs Limit vs Stop

**Status: exploratory opportunity research. No strategy is promoted and no
pending orders are placed by this code. Live trading remains disabled.**

## Why this was tested

The objection is correct: lack of trades in the constrained replay does **not**
mean the market offers no setups. For `ob-fvg` alone, the generator proposed:

- **25.1 candidates per trading day** over the full 4.22-year sample in the
  opportunity scan;
- **18.3 candidates per day** in the trailing 30,000-bar pending-entry sample.

The constrained replay filled far fewer because it applies the one-position
rule, event/spread gates, daily fill limits, loss pauses and drawdown halts.
Those are separate questions:

1. *Does the signal propose tradable opportunities?* Often, yes — daily.
2. *Does filling them make money after costs, overlap and risk limits?* Not
   demonstrated.

Pending entries change the second question, not the existence of setups. A
limit order may get a better price but fills selectively; a stop order waits for
confirmation but pays through the level. Both had to be measured rather than
assumed.

## Simulator correction

The first pending-entry run delegated the exit simulation to the market-fill
model, which filled a triggered stop order at the trigger bar's open. That can
invent price improvement: a BUY stop whose bar opens below the level and trades
up through it filled at the open instead of the trigger. The simulator now
charges the executable trigger level (with gap-through handling), evaluates
stop/target on the executable side, and resolves ambiguous bars stop-first.
Regression tests pin BUY and SELL stop fills at the trigger level.

Numbers from the flawed simulator were discarded and rerun.

## Corrected result — trailing 30,000 bars

Dataset: last 30,000 cached M15 bars, 2025-09-01 to 2026-12-04. Identical
`ob-fvg` candidates, stops, targets, $0.40 spread and $10/lot commission; only
the entry style differs. Limit rests 0.5 ATR favourable, stop rests 0.25 ATR
through the signal, both expire after one hour.

| Entry style | Candidates | Filled | Fill rate | Net (0.01 lot, gross overlaps) | Expectancy/filled trade | Median R | Win rate |
|---|---:|---:|---:|---:|---:|---:|---:|
| Market | 8,378 | 8,355 | 99.7% | +3,997.56 | +0.478 | −0.432 | 41.3% |
| Limit | 8,378 | 5,796 | 69.2% | +4,297.59 | +0.741 | −1.012 | 33.9% |
| Stop | 8,378 | 6,838 | 81.6% | +2,480.76 | +0.363 | −0.213 | 44.5% |

Artifact: `var/reports/pending_entry_comparison.json`.
Reproduce: `.venv\Scripts\python scripts\run_pending_comparison.py --bars 30000`.

## Interpretation

- **Limit entries look best on gross expectancy** in this overlapping
  opportunity sample (+0.741 per filled trade vs +0.478 market), because the
  filled subset is larger-win/lower-frequency. But its **median R is −1.012**
  and win rate is only 33.9%: the mean is tail-driven, exactly the pattern this
  project has learned not to trust.
- **Stop entries do not beat market entries** after the fill correction
  (+0.363 vs +0.478 expectancy; median still negative).
- These are **opportunity-level gross sums with overlapping candidates**, not
  account returns. At ~18 candidates/day most cannot be filled under a
  one-position/portfolio rule, and no daily fill cap, margin, drawdown halt or
  exposure limit was applied.
- The trailing window is dominated by a strong gold bull market. It is a
  screening sample, not out-of-sample validation.

## What would be required before placing pending orders

1. A portfolio-constrained pending-order replay (one resting order at a time,
   expiry/cancel rules, fill-cap and halt accounting) showing positive
   expectancy after costs and the multiple-testing haircut.
2. Demo executor support for pending order types, expiry, fill reconciliation
   and cancellation — the current demo executor is market-only.
3. The configured account identity reconciled with the terminal (currently the
   executor correctly refuses when they differ).
4. Promotion evidence passing the predeclared gates.

Until then the forward test will continue to publish predictions/decisions and
blockers, but it will not place pending orders. The absence of orders is a
safety and evidence state, not a claim that setups do not exist.
