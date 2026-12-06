# Status report - xauusd-assistant (XAU/USD MT5 trading assistant)

Generated: 2026-12-06 (UTC). Purpose: independent assessment of where the
project stands. All claims below are backed by the repository or by the
evidence log in `PROGRESS.md`.

## 1. What this project is

A local, Windows-first Python assistant for XAU/USD (gold) spot/CFD trading on
MetaTrader 5. It explains BUY / SELL / WAIT / NO TRADE / EXIT decisions,
computes entry, stop, target and lot size from broker-verified contract
economics, and keeps advisory, paper, demo and live modes strictly separated.
Live mode is double-locked (config approval packet + explicit startup flag +
account allowlist).

- Location: `C:\Users\user\Desktop\XAUSD`
- Remote: `https://github.com/error302/MT5-HELPER` (branch `main`)
- Default mode: **advisory** (no execution path active)
- Environment: Python 3.14.7, `MetaTrader5==5.0.6231` (verified compatible),
  FastAPI, Pydantic, pandas/pyarrow, numpy, pytest - all pinned in
  `requirements-lock.txt`

## 2. Headline status

| Area | Status |
|---|---|
| Test suite | **531 passed, 0 failed** |
| Deterministic advisory engine | Implemented (features, strategy, risk, decision orchestrator) |
| Real broker data | 99,999 M15 bars cached (2022-09-14 .. 2026-12-04), hashed manifest |
| Economic calendar | FRED/ALFRED point-in-time adapter (free, owner-approved API key) |
| 3-year replay with real calendar | **In progress at report time** - no final metrics yet |
| Demonstrated trading edge | **None.** No out-of-sample evidence exists yet |
| Prospective demo (>=8 weeks / 100 trades) | **Not started** - needs wall-clock time |
| Live trading | **Disabled.** Requires explicit owner authorization |

The system is deliberately conservative: if no strategy passes the
predeclared validation gates, the honest outcome is a research/advisory tool
labelled "no demonstrated tradable edge".

## 3. Implemented modules (src/xauusd)

| Module | Responsibility |
|---|---|
| `domain.py` | Strict, frozen contracts (Quote, Bar, SymbolSpec, AccountSnapshot, MarketSnapshot, Candidate, Forecast, Decision, OrderIntent, OrderEvent). UTC-normalized timestamps, finite numbers only, Decimal at broker boundaries, cross-field invariants (crossed quotes, stop geometry, zero-volume NO TRADE, EXIT ticket, unvalidated forecasts cannot show confidence) |
| `config.py` | Mode gating, `startup_live_lock`, explicit broker symbol mapping, risk defaults |
| `data/mt5_feed.py` | Read-only MT5 integration: credential-free attach, exact-symbol resolution, 5 s quote staleness gate, closed bars only, metadata discovery, redacted capability report. **Never calls order functions** (asserted by test) |
| `data/store.py` | Append-only Parquet store with full provenance, raw-payload hashes, as-of joins by availability time, idempotent ingestion, content-hash dataset versions, DST/weekend/outage gap classification |
| `data/providers.py` | Provider protocol, heartbeat coverage gates (required blocks entries; optional only labelled), point-in-time event views |
| `data/fred_calendar.py` | FRED/ALFRED calendar: release dates (paginated), DST-aware ET release times, vintage actuals, injectable HTTP (tests use fixtures only) |
| `features.py` | Frozen-baseline features: EMA20/50, Wilder ATR14, H1 regime, confirmed pivots, prior-day levels, display-only H4 context, warmup guards |
| `strategy.py` | Frozen `ema-pullback-r1`: M15 pullback trigger, next executable entry, 5-bar structural stop +/- 0.2 ATR, 0.8-3.0 ATR bounds, 2R target with obstacle rejection, 1-bar expiry, deterministic candidate id |
| `risk.py` | Section 6 gates with machine codes: conversion, exposure, day-loss/drawdown/consecutive-loss/max-fill halts (persisted `RiskState`), stop distance, broker stops level, spread cap, budget, min-lot, free margin, symbol permission, event blocks. Lots always round DOWN |
| `decision.py` | Orchestrator: data gates -> features -> candidate -> risk. Missing mandatory inputs (stale quote, no calendar, warmup) yield NO TRADE |
| `execution/paper.py` | Replay fills: BUY enters ask/exits bid, SELL mirrored, pessimistic ambiguous bars, gap fills worse than stop, no fill before decision availability |
| `execution/store.py` | Persisted execution intents/events, single-writer guard (SQLite WAL) |
| `execution/mt5.py` | Order gateway: account identity + broker-side SL/TP verified, `order_check` preflight, intent persisted BEFORE send, timeout = UNKNOWN (never resubmitted), reconciliation adopts late fills once, kill switch cancels bot pendings but preserves protective stops |
| `research.py` | Chronological replay, holdout + purged expanding folds, metrics, bounded causal window, incremental aggregation |
| `journal.py` | Append-only SQLite audit trail, recursive secret redaction, immutable records, CSV export |
| `safety.py` | Journal-health probe: an unrecordable decision is never acted on |
| `notifications.py` | Bounded non-blocking queue; channel failures contained; secrets redacted; external channels disabled unless configured |
| `monitoring.py` | Deterioration detection (min-sample discipline; only critical findings suspend) |
| `champions.py` | Champion/challenger governance: shadow evidence + explicit approval token, never automatic |
| `prediction.py` | Base-rate + logistic models, pessimistic labelling, purged time-ordered splits, train-only preprocessing, Brier/log-loss/reliability, EMV including timeout, thresholds on validation only |
| `pyramiding.py` | Position expansion: martingale/averaging/grid/hedging impossible by contract; progressive allocations under a 1% cap; basket metrics; hedging vs netting stop rules |
| `exits.py` | Profit protection: monotonic trailing (never loosens), cost-adjusted break-even, giveback thresholds, objective reversal classes, partial-profit planning |
| `market_structure.py` | Non-repainting swings, HH/HL/LH/LL, BOS/CHoCH/MSS, equal highs/lows, sweeps, strong/weak levels, H2..H12 multi-timeframe |
| `ict.py` | FVGs with mitigation/inverse states, order blocks -> breakers, dealing range premium/discount/OTE, DST-aware kill zones, sweep+MSS combos |
| `predictive.py` | Pending-order proposals with direction/stops-level/spread/news/margin validation, non-atomic OCO with reserved risk, virtual pendings, persisted lifecycle, prediction tracking |
| `service.py` | Local-only FastAPI dashboard: full trade card, authenticated state changes (token + CSRF + Origin), refuses NO TRADE/WAIT/expired/stale submissions |

## 4. Test suite composition (531 tests)

- Contracts and config (strict models, live lock, geometry, UTC, NaN rejection)
- MT5 feed against a recording fake (identity checks, staleness, read-only guarantee)
- Point-in-time store (revision leakage, idempotency, manifests, DST gaps)
- Strategy determinism, mirrored SELL, pivots, obstacles, H4 never filters
- Risk gates and sizing (round-down, PLAN's 100/lot-25-budget->0.25 fixture, non-USD conversion, persisted halts)
- Replay fills (ask/bid sides, pessimistic ambiguity, gaps worse than stop)
- Research splits/purging/metrics plus windowed-vs-full-history equivalence
- Executor (timeout unknown, late-fill adoption once, partial fills, restart, kill switch)
- Journal, notifications, monitoring, champions, prediction, pyramiding, exits, structure, ICT, predictive pendings, API/UI, recovery drills

## 5. Evidence collected

- Redacted broker capability report (demo `***698`, XAUUSD, tick 0.01 / value
  0.1 USD, volume 0.01..100 step 0.01) in `var/reports/`.
- Cached broker history with hashed manifest:
  `var/data/broker_M15_XAUUSD.manifest.json` (99,999 bars, sha256 recorded).
- FRED calendar fetch verified: 1,490-2,093 scheduled US events over ~4 years.
- Every module was developed test-first (red -> green) where feasible.

## 6. What is NOT yet true

- **No validated edge.** No replay metrics have been published yet with the
  real calendar; the run is in progress. Earlier uncalendared runs correctly
  produced zero trades (`GATE_EVENT_COVERAGE`), proving the gate works but not
  the strategy.
- No prospective demo evidence (requires >=8 weeks / >=100 trades).
- No live deployment, and none should happen without owner authorization.
- `order_calc_profit`/`order_calc_margin` are simulated from `SymbolSpec` in
  the advisory path; the executor re-checks with real MT5 calls before sending.
- FRED gives date-level release times, not exact minutes: documented default
  times (08:30 ET / 14:00 ET) are used with conservative windows.
- Replay speed is a few minutes per 100k bars (pure Python); acceptable but
  not yet vectorized.
- Macro/headline/positioning feeds are not connected (no purchase made beyond
  the free FRED key).

## 7. Open questions worth independent review

1. Are the predeclared promotion gates (>=200 OOS trades, positive net
   expectancy with positive lower 95% block-bootstrap bound, PF >= 1.15 after
   costs, positive expectancy with doubled costs, DD <= 5%, no trade > 20% of
   profit) reasonable for this instrument and sample?
2. Is the conservative-bar ambiguity assumption (stop first) appropriate, or
   should ticks be used when available?
3. Does the frozen `ema-pullback-r1` have any plausible edge worth further
   parameter work, or should the effort move to structure/liquidity strategies?
4. Is the FRED date-level calendar sufficient for the 30-minute news gate, or
   is a paid minute-level feed justified?
5. Is the pyramiding/exit logic sufficiently protected against correlated
   exposure, given a single instrument?

## 8. How to verify independently

```powershell
# from C:\Users\user\Desktop\XAUSD
.venv\Scripts\python -m pytest            # 531 tests
git log --oneline                        # incremental, attributed commits
```

The `PROGRESS.md` log records each gate with its command and result.
