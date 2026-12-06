# Operations runbook

Operating the xauusd-assistant safely: controls, monitoring, recovery and
readiness. No claim of production readiness is made - see the checklist.

## 1. Modes and authorization

| Mode | Execution | How to enable |
|---|---|---|
| advisory (default) | none - explained decisions only | default |
| paper | simulated fills | runtime config |
| demo | orders on a demo account | `submit_orders=True` + verified demo account |
| live | real money | config `live_approval` packet **and** `startup_live_lock(..., enable_live=True)` **and** owner authorization |

Live mode never activates from a config change or restart alone.

## 2. Controls (separate on purpose)

- **Pause entries**: `TradingRuntime.suspend_entries("reason")` - the position
  manager keeps protecting open trades.
- **Cancel bot pending orders**: `Mt5Executor.kill_switch(account)` - removes
  only orders carrying the bot magic; open positions keep their broker-side
  stops.
- **Close bot positions**: `kill_switch(..., close_positions=True,
  confirm="CLOSE-BOT-POSITIONS")` - explicit, never implicit, and only when
  the acknowledgement is confirmed.
- **Stopping the application does NOT close broker positions.** Broker-side
  stops remain the protection while the bot is offline.

## 3. Daily monitoring checklist

| Signal | Where | Threshold |
|---|---|---|
| Quote age | feed / API status | <= 5 s during trading |
| Calendar coverage | source health | required calendar fresh (<= 5 min) |
| Clock skew | capability report | server time unknown -> use tick times |
| Terminal health | smoke script | connected |
| Unresolved intents | execution store | any TIMEOUT/UNKNOWN requires reconciliation before new orders |
| Unprotected exposure | positions | any position without broker-side SL is an incident |
| Day loss / drawdown | RiskState | decisions carry `GATE_DAY_LOSS_HALT` / `GATE_DRAWDOWN_HALT`; do not resume without documented review |
| Journal health | `safety.probe_journal` | unhealthy journal blocks entries |

## 4. Recovery procedures

| Failure | Action |
|---|---|
| Terminal / IPC timeout | log into the terminal (owner, locally), rerun `scripts/mt5_smoke_readonly.py`; no resubmission of unresolved intents |
| Order timeout (unknown state) | do NOT resubmit; run `Mt5Executor.reconcile(account)`; only adopt broker-confirmed tickets |
| Late fill after cancellation | reconcile; never retry a close blindly |
| Journal/disk failure | entries are blocked automatically; repair the path/permissions, then restart |
| Duplicate process | the second process is refused by the single-writer guard |
| Clock drift | blocked by the data gate; fix system time/NTP |
| Spread spike | blocked by the spread cap; wait for normal conditions |
| Drawdown halt | recover the halt decision; resuming requires documented manual review |

## 5. Data and backups

- Broker bars: `var/data/broker_M15_XAUUSD.parquet` + hashed manifest
  (`--from-cache` replays offline and refuses changed files).
- Journal: `var/journal/*.sqlite`; execution: `var/execution/exec.sqlite`.
- Back up `var/` regularly and test restoration on demo before relying on it.
- Credentials live only in gitignored `var/secrets/` - never in the repo.

## 6. Forward testing (required before live)

- The plan requires **>= 8 weeks AND >= 100 filled demo trades**; the master
  directive requires **three months**. The more conservative combination is
  applied: **max(three months, 100 trades)** unless the owner explicitly
  approves otherwise.
- Do not increase trade frequency to meet the count.
- A strategy change restarts forward testing for that version.

## 7. Readiness checklist (honest status)

| Requirement | Status | Evidence |
|---|---|---|
| Account identity verified at startup | yes | `mt5_feed` tests, live smoke |
| Execution mode separation | yes | config + domain contracts |
| Persistent risk state | yes | `RiskState` save/load, restart tests |
| Broker-side protective stops | yes (required on entry) | executor tests |
| Recovery from interrupted execution | yes | reconciliation tests |
| Concurrent pending exposure handled | yes | non-atomic OCO reserves combined risk |
| Market closure handling | yes | stale-quote gate |
| Calendar coverage gate | yes | decision/data tests |
| Clock accuracy check | yes | clock-drift gate |
| Dashboard authentication | yes | token + CSRF + Origin tests |
| Credential protection | yes | gitignored secrets, redaction |
| Historical validation | **FAILED** (no edge) | `docs/VALIDATION_REPORT.md` |
| Prospective demo | **NOT DONE** | requires elapsed time |
| Live authorization | **NOT GRANTED** | owner decision only |

**Verdict: research/advisory platform. Not production eligible.**
