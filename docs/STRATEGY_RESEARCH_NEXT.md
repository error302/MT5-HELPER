# Choosing a strategy from evidence

Status: 2 November 2026. The current `ema-pullback-r1` demo trial has not
demonstrated a profitable edge. Its strategy remains unchanged and live
accounts remain locked. Chart colours or order types do not establish an edge.

## Data acquired

The connected demo broker supplied 80,000 closed M15 bars and 20,000 closed
H1 bars, spanning approximately June 2023–2 November 2026. Raw Parquet files,
hashes and preliminary data checks are under
`var/research/history_inventory_20261102/`.

These files preserve raw broker timestamps. The current UTC+2 calibration
does not certify historical DST offsets. Historical event coverage,
contract/cost assumptions and intrabar fills are also unresolved. No profitable
backtest or best-strategy claim follows from downloading this data.

## Candidate comparison

Freeze a small comparison before inspecting the final holdout:

1. The existing H1 trend / M15 EMA pullback baseline with confirmed market entries.
2. A separately versioned, trend-aligned breakout hypothesis using pending
   stop entries, ATR-based protection, explicit expiry and the same risk caps.
3. Cash/no-trade as the economic control; optional calibrated model only if
   it adds held-out economic value beyond the rules.

A pending-order experiment needs broker-distance, expiry, cancellation,
gap/slippage, timeout, duplicate and simultaneous-trigger tests. Two opposing
orders must not silently double risk; broker-side cancellation is not assumed
atomic. It must not replace the ongoing baseline trial mid-session.

Select using net expectancy after realistic costs, drawdown, stability across
sessions/regimes, sensitivity and uncertainty. Keep the latest 20% untouched;
use chronological expanding windows and purge overlapping outcomes. Disclose
every variant tested rather than repeatedly tuning against the same holdout.

The project's proposed screening criteria include at least 200 out-of-sample
trades, positive net expectancy with a positive lower 95% block-bootstrap
bound, profit factor at least 1.15, positive expectancy with doubled
spread/slippage assumptions, drawdown no greater than 5%, and concentration
checks. These are proposed research conventions, not profit guarantees.

Prospective demo evaluation requires at least eight weeks AND 100 filled
demo trades, plus complete broker journals and recovery evidence. Live use
would still need explicit account-specific cash-risk authorization.

## Chart setup previews

The owner selected visual setups first. A separate, non-executing
`trend-breakout-watch-r0` display is installed; see `SETUP_PREVIEW.md` for its
explicit rules and acceptance limits. No pending-entry strategy is enabled.
The current execution path remains confirmed market entries.

A visual preview should identify its strategy version, direction, conditional
trigger, stop loss, target, invalidation, expiry and all blockers. It must
distinguish a watch level, a risk-approved setup, a submitted pending order and
an actual broker fill. No numeric confidence is shown before calibration.
If the strategy has no valid setup, show WAIT rather than inventing a price
prediction or drawing an apparently approved order.

Buy stops are conditional buy entries above the current ask; sell stops are
conditional sell entries below the current bid. Limit orders and protective
stop losses have different functions. Order-type geometry and the broker's
minimum distances must be verified before any submission.
