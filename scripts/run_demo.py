"""Observe or execute the frozen strategy on the one configured demo account.

Default is observation. --execute-demo is an explicit process-start switch.
No arguments can enable a real account or supply discretionary orders.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.chdir(ROOT)

from dotenv import dotenv_values
from xauusd.calendar_feed import fetch_calendar, URL
from xauusd.config import load_config
from xauusd.data.mt5_feed import Mt5Feed, mask_login
from xauusd.data.mt5_feed import FeedError, TerminalDisconnectedError
from xauusd.data.terminal import discover_terminal_path, remember_terminal_path
from xauusd.decision import decide
from xauusd.demo import DemoExecutor, Journal, read_results
from xauusd.domain import AccountMode, MarketSnapshot
from xauusd.schedule import TrialSchedule
from xauusd.strategy_dispatch import candidate_generator

ACTIVE_CONFIG = ROOT / "config" / "active.yaml"

UTC = timezone.utc
DIRECTORY = ROOT / "var" / "demo"


def code_digest():
    paths = sorted((ROOT / "src" / "xauusd").rglob("*.py"))
    paths += [ROOT / "config/default.yaml", Path(__file__).resolve()]
    digest = hashlib.sha256()
    for path in paths:
        digest.update(str(path.relative_to(ROOT)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def account_directory(login: int) -> Path:
    """Per-account journal directory.

    A journal is bound to one account identity forever (mixing two accounts in
    one journal would corrupt the evidence). Switching the configured demo
    account therefore starts a fresh journal in its own directory and leaves
    the previous account's journal untouched.
    """
    tag = hashlib.sha256(str(int(login)).encode()).hexdigest()[:12]
    return DIRECTORY / f"account_{tag}"


def write_status(payload, directory: Path = DIRECTORY):
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / "latest.tmp"
    temporary.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    temporary.replace(directory / "latest.json")


def connect_when_terminal_available(feed, journal, *, poll_seconds: float = 20.0) -> None:
    """Connect, waiting patiently while the operator has MT5 closed.

    The feed is attach-only by policy: it must never launch the terminal, because
    the operator closes MT5 when they are done with it. That makes a closed
    terminal a WAIT, not an exit - if the runner quit on a closed terminal, the
    bot would stop working every time the operator closed MT5 and would need
    someone to re-run the command by hand, which is not "resume when I reopen it".

    Only the "terminal is not running" case waits. A terminal that is running but
    refusing authorization, or attached to the wrong account, is still raised
    immediately: those need operator action and must not be retried forever.
    """
    first = True
    while True:
        try:
            feed.connect()  # validates login + DEMO mode against the configured identity
            return
        except TerminalDisconnectedError as exc:
            if "not running" not in str(exc):
                raise
            if first:
                journal.event("waiting_for_terminal", {"reason": str(exc)})
                print(f"WAITING: {exc}", flush=True)
                first = False
            time.sleep(poll_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-demo", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--hours", type=float, default=8)
    parser.add_argument("--continuous", action="store_true", help="Ongoing demo session; all risk and position-exit checks remain active")
    args = parser.parse_args()
    if not 0 < args.hours <= 24:
        parser.error("hours must be between zero and 24")
    local = dotenv_values(ROOT / "var/secrets/demo_account.env")
    login = str(local.get("MT5_LOGIN") or "")
    server = str(local.get("MT5_SERVER") or "").strip()
    if not login.isdigit() or not server:
        raise SystemExit(
            "Configure the existing demo account locally (MT5_LOGIN, MT5_SERVER); "
            "no passwords in chat."
        )
    # The demo/live decision is enforced by account trade_mode + login identity
    # in the feed and executor, not by a server-name string a broker can name
    # anything. The configured name is recorded in the approval for the audit.
    config = load_config(ACTIVE_CONFIG).model_copy(update={"mode": AccountMode.DEMO})
    # Experimental-demo eligibility is separate from formal profitability
    # promotion: a REJECTED strategy may run a controlled demo experiment once
    # execution competence, verified demo identity, risk controls, audit
    # logging and explicit owner activation are all satisfied. Identity is
    # verified by the feed below (expected login + DEMO mode); the decisive
    # gate runs after connect, before any order can be sent.
    from xauusd.promotion import (
        StrategyNotPromotedError,
        classify_eligibility,
        read_evidence,
        require_experimental_demo,
        write_activation_record,
    )

    evidence = read_evidence(config.strategy_version)
    if args.execute_demo:
        state, reasons = classify_eligibility(
            evidence, config=config,
            strategy_registered=config.strategy_version in (config.experimental_strategies or []),
            execution_logic_tested=True, sizing_valid=True, mandatory_stops_enforced=True,
            demo_identity_verified=False, risk_controls_present=True,
            audit_logging_present=True,
            owner_activated=bool(config.demo_research_owner_activated),
        )
        write_activation_record(
            config, evidence, execution=True,
            eligibility_state=state, eligibility_reasons=reasons,
        )
    else:
        write_activation_record(config, evidence, execution=False)
    journal_directory = account_directory(int(login))
    try:
        journal = Journal(journal_directory, expected_login=int(login))
    except RuntimeError as exc:
        raise SystemExit(f"REFUSED: {exc}") from exc
    digest = code_digest()
    started = datetime.now(UTC)
    schedule = TrialSchedule.starting(started,hours=args.hours,continuous=args.continuous)
    deadline = schedule.deadline
    approval = {"scope":"DEMO ONLY", "server":server, "login_masked":mask_login(int(login)),
                "strategy_version":config.strategy_version, "code_sha256":digest,
                "configured_server":server,
                "started_at_utc":started.isoformat(), "deadline_utc":deadline.isoformat() if deadline else None,
                "continuous":args.continuous,
                "execution_requested":args.execute_demo,
                "max_fills_per_rolling_24h":config.risk.max_fills_per_broker_day,
                "risk_pct_per_trade":config.risk.planned_risk_per_trade*100,
                "loss_halt_pct":config.risk.broker_day_loss_halt*100,
                "drawdown_halt_pct":config.risk.equity_drawdown_halt*100,
                "volume_policy":"minimum valid broker volume within budget",
                "cash_ceiling_usd":config.risk.cash_ceiling_usd,
                "cost_assumptions":"$10/lot round-trip commission reserve plus 10 adverse ticks",
                "calendar_source":URL, "owner_scope":"2026-11-02 chat authorization for demo strategy trials",
                "operating_mode":config.operating_mode,
                "evidence_stream":(state.evidence_stream if args.execute_demo else "RESEARCH"),
                "eligibility_state":(state.value if args.execute_demo else None),
                "allow_pending_orders":config.allow_pending_orders,
                "allow_virtual_pending_orders":config.allow_virtual_pending_orders,
                "allow_pyramiding":config.allow_pyramiding,
                "allow_sniper_runners":config.allow_sniper_runners,
                "new_entries_end_at_utc":schedule.entry_cutoff.isoformat() if schedule.entry_cutoff else None}
    journal.event("session_start", approval)
    (journal_directory / "session.json").write_text(json.dumps(approval,indent=2),encoding="utf-8")
    (journal_directory / "runner.pid").write_text(str(os.getpid()),encoding="ascii")
    terminal_path = discover_terminal_path()
    if terminal_path:
        remember_terminal_path(terminal_path)
    feed = Mt5Feed(expected_login=int(login), expected_mode=AccountMode.DEMO,
                   terminal_path=terminal_path,
                   timestamp_offset_minutes=config.broker_timestamp_offset_minutes)
    try:
        # Attach-only: never launch the terminal. When the operator has MT5
        # closed the runner WAITS here and resumes the moment they reopen it,
        # instead of exiting and needing to be restarted by hand.
        connect_when_terminal_available(feed, journal)
        if args.execute_demo:
            try:
                state = require_experimental_demo(
                    config, evidence,
                    strategy_registered=config.strategy_version in (config.experimental_strategies or []),
                    execution_logic_tested=True, sizing_valid=True,
                    mandatory_stops_enforced=True, demo_identity_verified=True,
                    risk_controls_present=True, audit_logging_present=True,
                    owner_activated=bool(config.demo_research_owner_activated),
                )
            except StrategyNotPromotedError as exc:
                raise SystemExit(f"REFUSED: {exc}") from exc
            write_activation_record(config, evidence, execution=True, eligibility_state=state)
        import MetaTrader5 as mt5
        symbol = feed.resolve_symbol("XAUUSD", exact=config.symbol_map["XAUUSD"])
        def snapshot():
            # The one shared live calendar: same source, same validation and the
            # same health contract as the forward test, so the two paths cannot
            # disagree about news coverage (the 2026-12-08 divergence).
            from xauusd.data.calendar_source import load_live_calendar

            health, events = load_live_calendar(now=datetime.now(UTC), cache_dir=ROOT / "var/calendar")
            bars = {tf:feed.get_bars(symbol,tf,240) for tf in ("M15","H1","H4")}
            spec = feed.get_symbol_spec(symbol)
            account = feed.get_account()
            quote = feed.get_quote(symbol)
            return MarketSnapshot(symbol=symbol, quote=quote, bars=bars, symbol_spec=spec,
                                  account=account, source_health=[health], events=events,
                                  dataset_version="prospective-mt5", snapshot_at=datetime.now(UTC))
        if config.operating_mode == "DEMO_RESEARCH":
            from xauusd.scanner import best_candidate_fn

            generate_fn = best_candidate_fn(config)
        else:
            generate_fn = candidate_generator(config)
        executor = DemoExecutor(
            mt5, journal, expected_login=int(login), config=config, snapshot_fn=snapshot,
            decide_fn=partial(decide, generate_fn=generate_fn),
        )
        while True:
            now = datetime.now(UTC)
            # The digest still gates entries: editing source mid-session blocks
            # new risk until the process is restarted on the reviewed code.
            unchanged = code_digest() == digest
            entry_window = schedule.allows_entries(now)
            try:
                result = executor.cycle(execute=args.execute_demo,
                                        allow_entries=entry_window and unchanged,
                                        force_exit=schedule.finished(now))
            except Exception as exc:
                # A closed terminal is the operator's doing, not a failure: name it
                # so the status panel says "waiting for you", not an error code.
                text = str(exc) if isinstance(exc, FeedError) else ""
                blocker = "WAITING_FOR_TERMINAL" if "not running" in text else type(exc).__name__
                result = {"status":"BLOCKED", "blocker":blocker,
                          "detail":text or "Cycle failed; new entries blocked. Broker stops are retained."}
                journal.event("cycle_error", result)
            try:
                forecast = json.loads((ROOT / "var/reports/forecast_latest.json").read_text(encoding="utf-8"))
            except Exception:
                forecast = None
            payload = {"updated_at_utc":datetime.now(UTC).isoformat(), "running":True,
                       "forecast":forecast,
                       "account_mode":"demo", "login_masked":mask_login(int(login)),
                       "execution_requested":args.execute_demo, "source_unchanged":unchanged,
                       "strategy_version":config.strategy_version, "code_sha256":digest,
                       "continuous":args.continuous, "entry_window_open":entry_window,
                       "deadline_utc":deadline.isoformat() if deadline else None, "result":result}
            write_status(payload, journal_directory)
            print(json.dumps(payload, default=str), flush=True)
            if args.once:
                break
            if schedule.finished(now):
                # One reconciled, ticket-specific close attempt is allowed at
                # shutdown. Any remaining/unknown exposure requires review;
                # never blindly repeat a close or remove broker protection.
                positions = mt5.positions_get()
                if positions is None or positions:
                    journal.event("session_attention", {"reason":"end of session; verify remaining exposure in MT5"})
                break
            time.sleep(20)
        write_status({**payload, "running":False, "results":read_results(journal_directory)}, journal_directory)
    except Exception as exc:
        # Identity/authorization refusals are operator action items, not
        # tracebacks. Broker-side protective stops are untouched either way.
        from xauusd.data.mt5_feed import AccountMismatchError, AuthorizationFailedError

        if isinstance(exc, (AccountMismatchError, AuthorizationFailedError)):
            raise SystemExit(f"REFUSED: {exc}") from exc
        raise
    finally:
        feed.disconnect()
        journal.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
