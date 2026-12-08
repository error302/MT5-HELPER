# DEMO_RESEARCH — Active Autonomous Demo Trading

**Status: implemented and test-covered; execution is blocked until the owner
confirms the account identity below. Real-money execution remains locked.**

DEMO_RESEARCH separates three permissions that were previously conflated:

| Permission | Meaning |
|---|---|
| Formal promotion | Profitability gates passed (ELIGIBLE). Required for prospective validation and any live consideration. |
| Experimental demo eligibility | Execution logic tested, explicit rules, valid sizing, mandatory stops, verified demo identity, account risk controls, audit logging, explicit owner activation. **Does not require profitability.** |
| Advisory/shadow observation | Always allowed; produces decisions and evidence without sending orders. |

Eligibility states (`src/xauusd/promotion.py`): `RESEARCH_ONLY`,
`SHADOW_ELIGIBLE`, `EXPERIMENTAL_DEMO_ELIGIBLE`,
`PROSPECTIVE_VALIDATION_ELIGIBLE`, `LIVE_ELIGIBLE`, `SUSPENDED`. Evidence
streams are labelled on every cycle (`EXPLORATORY_DEMO` vs `RESEARCH` vs
`FORMAL_PROSPECTIVE`) and are never merged.

## Connected account capability (measured 2026-12-08)

From `scripts/demo_account_report.py` → `var/reports/demo_account_capability.json`:

| Field | Value |
|---|---|
| Terminal | `C:\Program Files\Five Percent Online MetaTrader 5\terminal64.exe` |
| Server | `FivePercentOnline-Real` |
| Login (masked) | `***661` |
| Classification | **DEMO** (`trade_mode=0`), USD, leverage 30 |
| Balance / equity / free margin | $5,000 / $5,000 / $5,000 |
| Account trade_allowed / trade_expert | true / true |
| **Terminal trade_allowed** | **false — enable Algo Trading in the terminal** |
| Margin mode | **RETAIL_NETTING** (see pyramiding note) |
| XAUUSD | available, visible, bid≈3774.86 ask≈3775.45 at report time |
| Volume min/step/max | 0.01 / 0.01 / 100 |

Configured identity in `var/secrets/demo_account.env` still says `***698` /
`MetaQuotes-Demo`. The executor **refuses** (verified: clean `REFUSED: connected
account ***661 is not the expected ***698`) and the forward test now records
`ACCOUNT_IDENTITY_MISMATCH` with an operator alert instead of silently observing
the wrong account.

### Owner activation steps (in order)

1. Confirm `***661` on `FivePercentOnline-Real` is your intended **demo** account.
2. Update `var/secrets/demo_account.env`: `MT5_LOGIN=<full ***661 login>`,
   `MT5_SERVER=FivePercentOnline-Real`. (Never paste a password into chat/files.)
3. Enable **Algo Trading** in the terminal (terminal `trade_allowed` must be true).
4. Set `demo_research_owner_activated: true` in `config/active.yaml`.
5. Run `.venv\Scripts\python scripts\run_demo.py --execute-demo --continuous`.

Until steps 1–4 are done, `--execute-demo` refuses before any order is sent.
That refusal is the safety system working, not a malfunction.

## What DEMO_RESEARCH does

- **Multi-strategy scanner** (`src/xauusd/scanner.py`): every registered family
  (ema-pullback-r1, breakout-retest, sweep-mss, ob-fvg, session-breakout,
  range-reversion, trend-pullback-r2, momentum-breakout-r2) is evaluated on the
  same snapshot, risk-evaluated, deduplicated when several describe the same
  opportunity, and ranked by *heuristic* features (regime alignment, RR, stop
  distance in ATR, freshness, EMA proximity, spread cost). `probability` stays
  `None` — no calibrated estimate exists and none is fabricated.
- **Actionable analysis**: the forward cycle logs the top ranked setups with
  entry/stop/target/RR/score/blockers, proposed buy-stop/sell-stop/buy-limit/
  sell-limit levels, and writes `var/reports/scan_latest.json`. Live shadow
  check found trend regime **bull**, ATR≈10.66, and one approved ob-fvg BUY
  (entry 3774.37, stop 3757.13, target 3808.84, RR≈2.0). That is an opportunity
  record, not a filled trade.
- **Pending orders** (native): Buy/Sell Limit and Buy/Sell Stop placement with
  tick-rounded trigger prices, broker SL/TP attached, specified-time expiry,
  order-check, state-change revalidation, resting-order reconciliation,
  expiry cancellation and operator cancellation. Virtual pending orders are
  journal-only and surface a trigger for confirmation; they never auto-send.
- **Position management**: broker-side SL/TP always attached. With
  `allow_sniper_runners`, positions are evaluated by the exits engine each
  cycle (breakeven/trailing stop moves and policy exits) instead of the old
  arbitrary 4-hour close. Partial take-profit policies remain available in the
  exits engine; the demo executor's runner path currently handles hold,
  stop-move and full exit.
- **Pyramiding**: gated by the pyramiding engine (profitable basket, ≥1R
  progress, fresh confirmation, no averaging down, aggregate risk cap).
  **Disabled on this account**: it is RETAIL_NETTING, where the broker collapses
  same-symbol entries into one net position, so independent campaign entries
  cannot be represented safely yet. `allow_pyramiding` stays false in
  `active.yaml` for this reason; on a hedging account the same gate applies with
  the engine's tests.
- **Dashboard**: decision card now carries `setup_state` (NO_SETUP /
  AWAITING_CONFIRMATION / BLOCKED_RISK / BLOCKED_NEWS / BLOCKED_MODE /
  BLOCKED_IDENTITY / APPROVED), heuristic scenario levels, and
  `live_locked`. Authenticated control endpoints exist for pause, resume,
  emergency stop, close bot positions and cancel pending; they delegate to an
  injected gateway and return 501 when the gateway does not implement them
  (no production gateway is wired yet — the demo runner is the execution path).

## Evidence streams (never combined)

- **A. Execution smoke tests** — explicit authorised demo test orders only; not
  strategy evidence. *Not yet run against the live terminal* (identity
  confirmation + Algo Trading first).
- **B. Exploratory demo trading** — DEMO_RESEARCH experimental strategies.
  This is what `--execute-demo` runs once activation steps complete.
- **C. Formal prospective validation** — frozen promoted configurations only.
  No strategy currently qualifies.

## Definition-of-done status

| Requirement | Status |
|---|---|
| Authenticated connection + identity validation | ✅ feed validates login/mode on every connect |
| Real-time analysis + actionable predictions | ✅ scanner live shadow verified |
| Demo execution smoke test | ⏳ blocked on owner identity confirmation + Algo Trading |
| Broker-side protective stops | ✅ executor always attaches SL/TP and verifies after fill |
| Automatic position monitoring | ✅ sniper/runner path implemented + tested |
| Order modification | ✅ stop modification implemented + tested |
| Pending-order lifecycle | ✅ native + virtual implemented + tested (fake broker) |
| Dashboard synchronization | ⚠️ status/card updated; control endpoints need a wired gateway |
| Persistent journal | ✅ durable SQLite intent-before-send journal |
| Recovery after restart | ✅ reconcile from journal + broker state each cycle |
| Real-money lock | ✅ live requires approval packet + explicit flag; DEMO_RESEARCH cannot combine with LIVE |

Operating metrics: `scripts/demo_metrics.py` →
`var/reports/demo_metrics.json` (forward health, scan counts, journal intent
statuses, closed-trade expectancy). WAIT cycles are never counted as trades and
no minimum daily trade count is targeted.
