# Finding an actual edge on XAUUSD

**Status: research direction, not a strategy. Nothing here is implemented or
promoted. Live trading stays disabled.**

## 1. Questioning the last two days of work, honestly

Two new strategies and a forecast model added a lot of machinery. The measured
results:

| Component | Measured outcome |
|---|---|
| trend-pullback-r2 | 69 trades, 40.6% win rate, PF 0.79, −$5.97/trade |
| direction model (1h/4h/8h/16h) | accuracy 45.7–48.5%, Brier worse than the base rate |
| Corrected six-strategy comparison | best of six is *below* the noise floor after the haircut |

**Adding strategies is not adding edge.** The last two days produced more ways to
lose money and a model that predicts nothing. That is a real result, and it says
the bottleneck is not strategy count, signal frequency, or ML architecture.

The 110× increase in signal frequency (2/month → 255/month) made things *worse*,
not better: it converted a slow bleed into a fast one. That is the single most
informative measurement in the project so far. **If you take nothing else from
this document: loosening the entry trigger until it fires often enough is not a
path to profitability, and no amount of activity will change that.**

### Is this the right direction?

No — not as currently framed. "Get consistent trades" is a frequency goal, and
frequency is the one thing the data already says does not help. The right goal is
**a measured positive expectancy per unit of risk, with enough samples to trust
it**. Those are different objectives, and the second one may well mean *fewer*
trades.

### Is there a simpler approach?

Yes. The current system runs a large gate stack (spread cap, obstacle scan, news
blackout, regime filter, H1 bias, session filter, stop geometry, drawdown halt,
day-loss halt, fill cap, loss pause) before a candidate is even scored. Each gate
was added for a defensible reason, but nobody has measured which gates actually
pay for themselves. A system with that many filters can produce a decent-looking
result from a mediocre signal by accident of selection — and cannot be falsified
cheaply, because any change moves ten things at once.

The simpler approach is to **measure one gate at a time against a no-gate
control**, and delete the gates that do not pay.

## 2. Would cheaper costs, a longer horizon, or different sessions help more?

Ranked by expected size of effect, from the data we already have:

**Costs — largest and most certain.** `breakout-retest` went from +0.40 expectancy
to **−0.78** at doubled spread. The current spread cap is calibrated to a ~0.68
quote, and 0.40 spread plus $10/lot commission is a material share of a 1.6R
payoff. If the true round-trip cost can be halved (a tighter-spread broker, a
raw-spread-plus-commission account, or simply entering only when spread is at its
daily minimum), several currently-negative strategies flip sign *without changing
a single signal*. This is the cheapest, highest-certainty improvement available
and it requires no new alpha at all.

**Longer horizon — likely large.** Every current test holds for 16 M15 bars
(4 hours). At that horizon, spread+commission is a large fraction of the move.
Doubling the holding period roughly halves the cost *per unit of price movement*,
while leaving the signal's information content intact. We have never measured
16h, 1-day or multi-day holds, so the claim "gold has no edge" is actually "gold
has no edge **at 4 hours**", which is a much narrower and less useful statement.

**Sessions — real but conditional.** The measured fact: Asia hours carry 80.9% of
the 4.22-year drift on 26.2% of bars (t=+3.56). That is a large structural
asymmetry. It did not survive a naive cost test, but a *longer-horizon* Asia
position has a completely different cost ratio than the 4-hour version we
rejected. This is untested, not disproven.

So yes: **costs and horizon are likely to matter much more than another strategy.**

## 3. Concrete edge candidates, with honest tests

Each includes why it could work, how it would be falsified, and a rough effort
estimate. **None of these is started.**

### A. Cost minimisation as a primary strategy (highest certainty)
- **Why**: at 1.6R with ~0.40 spread + commission, costs are a large fraction of
  the payoff. Halving them is a direct, measurable expectancy gain that does not
  depend on being right about direction.
- **Test**: replay the existing six strategies with spread as the *only* variable
  (0.20 / 0.40 / 0.68 / 1.20). Report the expectancy-vs-spread curve per strategy
  and the break-even spread for each. If a strategy's break-even spread is above
  the achievable quote, it is a candidate for a cheaper venue, not a better
  signal. No new entries are designed.
- **Effort**: ~1 day. Infrastructure already exists (`--spread` in the runner).

### B. Horizon sweep before any new strategy
- **Why**: cost per unit of price movement falls with holding time. A signal that
  loses at 4h may be profitable at 16h without any other change.
- **Test**: hold each of the six strategies for 4h / 16h / 1d / 3d, same entries,
  same stops, identical everything else. Include overnight financing (swap) in the
  cost model — it is currently zero in the replay, which flatters long holds, so
  it must be added or the comparison is dishonest.
- **Effort**: ~2 days, mostly because swap must be modelled honestly.

### C. Gate ablation study (the simplification that pays for itself)
- **Why**: nobody has measured which of the ~12 gates actually improve expectancy.
  Some are certain to be net-negative, and removing them simplifies the system
  while *increasing* signal flow without loosening anything.
- **Test**: ablate one gate at a time against a no-gate control on the same
  dataset. Report delta-expectancy, delta-trades and delta-drawdown per gate.
  Delete any gate whose delta-expectancy is negative and whose risk contribution
  is not positive. Publish the table so future edits cannot silently re-add them.
- **Effort**: ~2 days. This is the highest-value *simplification* available.

### D. Asia-session position with a longer holding period
- **Why**: the drift is real (t=+3.56) but the 4-hour version failed on costs.
  Holding the Asia drift for days changes the cost ratio entirely.
- **Test**: predeclare entry time, exit time, horizon and sample size *before*
  looking. Compare Asia-only against the same-hour-of-day control in other
  sessions (placebo), so we test *timing*, not just long exposure to a bull market.
  Apply the multiple-testing haircut explicitly.
- **Effort**: ~2 days, plus wall-clock forward evidence if it survives.

### E. Volatility-scaled sizing instead of signal changes
- **Why**: the one robust finding in the whole project is volatility clustering
  (autocorr 0.33). That is a *risk* signal, not a direction signal — and it is
  exactly the kind of edge that shows up in drawdown and Sharpe rather than in
  win rate.
- **Test**: hold the signal fixed and scale position size by realised volatility
  (smaller size in high-vol regimes). Compare expectancy, drawdown and
  risk-adjusted return against fixed sizing. This can improve results *without
  claiming any new predictive ability*.
- **Effort**: ~1–2 days. Low risk of fooling ourselves because no direction is
  predicted.

### F. Sniper/runner exit research, done properly
- **Why**: the exit study's trailing stop was the only exit whose *median* trade
  was profitable (+0.84R), while fixed-R targets had median −1.05R. That is a real
  candidate — but it was measured on 301 in-sample candidates across 9 policies,
  so it is a hypothesis, not a result.
- **Test**: predeclare the exit policy set and the sample, then re-measure on
  fresh data only. Report median R, the full distribution, MFE/MAE, and the
  profit-capture efficiency, not just the mean.
- **Effort**: ~2 days plus forward wall-clock time.

### G. Do nothing with the capital (the control that should be explicit)
- **Why**: every strategy is currently compared against other strategies, never
  against "flat, earning nothing". Several of them lose. Flat is a real position
  with zero drawdown and zero cost.
- **Test**: include the flat control in every comparison table, and require any
  promoted strategy to beat it after costs *and* after the multiple-testing
  haircut. This is already partially implemented as the hold-to-horizon control;
  it should be mandatory.
- **Effort**: ~1 hour. Highest value-per-minute in the list.

## 4. What this means for the next two days

Stop adding strategies and stop adding ML. In order:

1. Measure the cost sensitivity curve (A) — one day, no new alpha needed.
2. Sweep the holding horizon (B) — two days, and add swap honestly.
3. Ablate the gates (C) — two days, and *delete* the ones that do not pay.
4. Only then consider whether any new signal is worth designing at all.

If those four do not produce a positive, sample-supported, haircut-adjusted
expectancy, the honest conclusion is that this dataset/venue does not currently
support a tradeable system, and the right answer is to stay flat rather than to
keep editing the bot until it trades.

**Being active is not the goal. Being right is. The data will tell us which.**