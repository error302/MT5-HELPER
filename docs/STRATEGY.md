# Strategy and risk reference (frozen baseline)

This document describes the deterministic advisory engine implemented in
Tasks 4-5. It is a **research starting point, not a proven profitable
strategy**. Nothing here predicts prices, promises profits or implies a win
rate. All logic is pure and reproducible: identical snapshots produce
identical candidates and decisions.

Strategy version: `ema-pullback-r1` (`src/xauusd/strategy.py`).

## 1. Pipeline

```
MarketSnapshot
   -> data gates            (fresh quote, healthy required sources)   [decision.py]
   -> build_features        (EMA20/EMA50, Wilder ATR14, regime, pivots) [features.py]
   -> generate_candidate    (frozen setup rules 1-5)                  [strategy.py]
   -> evaluate              (section 6 risk gates)                    [risk.py]
   -> Decision              (immutable; BUY/SELL/WAIT/NO_TRADE/EXIT)
```

No broker, network or wall-clock access occurs in any of these functions. All
timing derives from the snapshot.

## 2. Frozen setup rules (PLAN.md section 5)

1. **Regime (H1).** EMA20, EMA50 and Wilder ATR14 from completed bars.
   BUY regime: `EMA20 > EMA50`, `close > EMA50`, `EMA50` above its value three
   closed H1 bars earlier. SELL is the exact inverse. Anything else is neutral.
   H4 context is computed and displayed but is **never** a filter.
2. **Trigger (M15).** BUY: the completed M15 low touches/crosses EMA20, the
   close finishes above EMA20 and above the previous bar's high. SELL: mirrored.
3. **Entry.** Next executable ask (BUY) or bid (SELL), never the signal close.
   Candidates expire one M15 bar after the signal bar closes.
4. **Stop.** BUY: lowest low of the last five closed M15 bars minus 0.2 ATR.
   SELL: highest high plus 0.2 ATR. Reject distances outside 0.8-3.0 ATR.
   A structural stop is never squeezed to fit a larger lot.
5. **Target.** Two times the entry-to-stop distance. Reject if a known
   prior-day high/low or a confirmed H1 pivot lies between entry and target.
   Pivots need two bars on each side and become available only after the second
   right-side bar closes.

Deferred to later versioned experiments: partial exits, trailing stops, and
optimising H4 into the filter.

## 3. Warmup and data gates

- M15: at least 26 closed bars (EMA20 20 + 5-bar stop window + prior bar).
- H1: at least 54 closed bars (EMA50 50 + 3-bar slope + current).
- H4: optional; missing H4 is labelled "unavailable", never blocking.
- Quote age must be <= 5 seconds (PLAN.md section 3).
- A required source in ERROR/MISSING blocks entries; STALE optional sources are
  labelled only.

## 4. Risk gates (PLAN.md section 6)

Evaluated in order; the first failure returns WAIT or NO_TRADE.

| Gate | Code | Rule |
|---|---|---|
| Conversion | `GATE_CURRENCY_CONVERSION` | Profit->deposit conversion must be known when currencies differ. |
| Exposure | `GATE_PENDING_ORDER` / `GATE_OPEN_POSITION_EXISTS` | Unresolved orders and unknown/manual open positions block new entries (rule 7 one-position max). |
| Day-loss halt | `GATE_DAY_LOSS_HALT` | realized + floating loss >= 1% equity. Floating loss = max(0, balance - equity). |
| Drawdown halt | `GATE_DRAWDOWN_HALT` | equity <= high-water * (1 - 5%); needs manual review. |
| Consecutive loss | `GATE_CONSECUTIVE_LOSS_PAUSE` | Pause after 2 consecutive losses until next broker day (rule 7). |
| Max fills | `GATE_MAX_FILLS_PER_DAY` | At most 3 fills per broker day (rule 7). |
| Event block | `EVENT_BLOCK_HIGH_IMPACT` / `EVENT_BLOCK_FOMC` | High-impact: 30m before to 30m after. FOMC: 30m before decision to conference completion + 30m. |
| Stop distance | `GATE_STOP_DISTANCE` | 0.8-3.0 ATR from entry. |
| Stops level | `GATE_STOPS_LEVEL` | Stop distance >= broker `stops_level_points`/`freeze_level_points`. |
| Spread cap | `GATE_SPREAD_CAP` | Both bid and ask spread <= 0.10 * M15 ATR. |
| Budget | `GATE_ZERO_BUDGET` | Planned risk budget must be positive. |
| Min lot | `GATE_MIN_LOT_EXCEEDS_BUDGET` | Reject when no broker volume step fits the budget. |
| Free margin | `GATE_FREE_MARGIN` | Required margin <= 50% of free margin. |
| Symbol | `SYMBOL_NOT_TRADEABLE` | Symbol trading permission must be granted. |

Persisted counters (`RiskState` in `risk.py`, `save_risk_state`/`load_risk_state`)
carry the broker-day realized loss, fill count, consecutive losses and
high-water equity across restarts, so halts survive a process restart.

Budgets (research defaults, owner review required):

- planned risk per trade: 0.25% equity
- aggregate open risk: 0.50% equity
- broker-day loss halt: 1.0% equity
- equity drawdown halt: 5.0% equity
- free-margin reserve: 50%

### Sizing

`max_lot_from_risk` mirrors the PLAN section 6 box:

```
budget = min(equity * 0.0025, remaining_day_budget, remaining_open_risk_budget)
cost(v) = ticks(entry, stop) * tick_value * v + commission(v) + slippage(v)
choose the largest broker volume step v with cost(v) <= budget
required_margin(v) <= free_margin * 0.50
```

Lots are always rounded **down** to a valid broker `volume_step`; never up. If
the minimum lot does not fit, the result is NO_TRADE with zero executable
volume. `order_calc_profit` and `order_calc_margin` are simulated from the
broker `SymbolSpec` (`ticks = |entry-stop| / tick_size`,
`contract_size = tick_value / tick_size`) so the logic is testable offline; the
Task 9 execution layer re-runs the real MT5 functions before submission.

### Action semantics

- **BUY / SELL** - setup complete and every gate passed; carries sized `lots`
  and `cash_risk`. Advisory mode still produces these (it **advises**); the
  `OrderIntent` contract refuses to turn advisory advice into an order.
- **WAIT** - setup incomplete (no candidate this bar).
- **NO_TRADE** - a data, event, market or risk gate failed. Always zero
  executable volume.
- **EXIT** - closes a reconciled existing position (Task 9).

## 5. What this baseline does *not* claim

- No probability, calibration or edge is asserted; forecasts arrive in Task 7
  and are gated on demonstrated held-out value.
- Event gates are wired to accept a calendar; without a licensed calendar
  provider they are inert. Coverage gaps are labelled, not hidden.
- Passing these unit tests is **not** financial evidence. Promotion requires
  the Task 6 replay and Task 10 prospective gates in PLAN.md section 9.
