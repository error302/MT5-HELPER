# xauusd-assistant

Local, read-only-first XAUUSD (gold) trading assistant for MetaTrader 5.

It explains BUY / SELL / WAIT / NO TRADE / EXIT decisions, calculates entry,
stop, target and lot size from broker-verified contract economics, and keeps
advisory, paper, demo and live modes strictly separated. **Live mode is locked
at startup and requires explicit owner authorization** (see `docs/OPERATIONS.md`).

This is a research and advisory tool. It makes no promise of predictions,
profits or a win rate. If no tradable edge is demonstrated by the validation
gates in `PLAN.md` section 9, trading stays disabled and the result is reported
honestly.

## Status

Implementation follows `PLAN.md` task by task. See `PROGRESS.md` for the
evidence log (commands, results, artifacts, unresolved blockers).

| Task | Scope | State |
|---|---|---|
| 1-5 | Contracts, read-only feed, provenance, strategy and risk | implemented; safety regressions repaired 2026-11-02 |
| 6 | Replay/research | 99,999-bar causal replay, independently cross-verified; baseline rejected, no demonstrated edge |
| Research | Market behavior, sniper entries, exit policies, multi-strategy comparison | exploratory studies run over real history; see the research reports below |
| MCP | Local demo-scoped observations | registered and protocol-tested |
| 9-10 | Guarded demo executor and prospective journal | trial setup; actual broker lifecycle and long-term performance remain under evaluation |
| 7-8, 11 | Optional model, dashboard, live review | pending; live remains locked |

**All six registered strategies have been tested and all six were rejected** -
each produced 0-3 trades in 4.22 years and failed the 200-out-of-sample-trade
gate by roughly 200x. Live trading remains disabled, and correctly so: no idea
has survived the predeclared, out-of-sample, haircut-adjusted promotion process
in `docs/VALIDATION_REPORT.md` section 4, so there is nothing to promote.

### Research reports

| Report | Question it answers | Reproduce |
|---|---|---|
| [`docs/MARKET_BEHAVIOR_REPORT.md`](docs/MARKET_BEHAVIOR_REPORT.md) | Which popular gold hypotheses are actually true? | `scripts/run_behavior_study.py` |
| [`docs/EXIT_POLICY_RESEARCH.md`](docs/EXIT_POLICY_RESEARCH.md) | Given real setups, does letting winners run beat a fixed target? | `scripts/run_exit_research.py` |
| [`docs/STRATEGY_COMPARISON.md`](docs/STRATEGY_COMPARISON.md) | What did every registered strategy actually produce? | `scripts/run_lab_comparison.py` then `scripts/build_lab_comparison.py` |
| [`docs/VALIDATION_REPORT.md`](docs/VALIDATION_REPORT.md) | Was the replay machinery verified, and what would promotion require? | `tests/replay/test_baseline_reference.py` |

## Quickstart (development)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-lock.txt
.venv\Scripts\python -m pytest -v
```

Default configuration (`config/default.yaml`) runs in **advisory** mode with an
**empty live allowlist**: no execution path is active.

The separate demo runner requires `--execute-demo`, refuses real accounts and
uses the existing locally configured demo only. See [demo operations](docs/OPERATIONS.md)
for its limits, pause control, status files and evidence limitations.

## Layout

- `src/xauusd/domain.py` - validated contracts (strict Pydantic, UTC, Decimal at broker boundaries)
- `src/xauusd/config.py` - mode gating, account allowlists, risk limits
- `src/xauusd/data/` - MT5 feed, external providers, provenant store
- `src/xauusd/` - features, strategy, risk, decision, prediction, execution, research, journal, service, ui
- `tests/` - unit / integration / replay
- `docs/` - DATA_SOURCES, STRATEGY, MODEL_CARD, VALIDATION_REPORT, OPERATIONS, USER_GUIDE, MARKET_BEHAVIOR_REPORT, EXIT_POLICY_RESEARCH
