"""One forward-test cycle on the demo account (advisory, read-only).

Connects to the running MT5 terminal, reads fresh data, runs the full decision
pipeline, journals the immutable decision and appends a status line. It never
places orders: forward testing records how the advisory engine performs on
live data over time. Scheduled to run at every M15 close.

Exit codes: 0 = cycle recorded (even if the decision was NO_TRADE or the market
was closed), 2 = terminal/calendar unavailable (written to the log, retried
next cycle).

Usage:
    .venv\\Scripts\\python scripts/run_forward_test.py
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

UTC = timezone.utc
LOG = ROOT / "var" / "reports" / "forward_test.log"
JOURNAL = ROOT / "var" / "journal" / "forward.sqlite"
CACHE = ROOT / "var" / "data" / "calendar_cache.json"
HEALTH = ROOT / "var" / "reports" / "forward_health.json"
FORECAST = ROOT / "var" / "reports" / "forecast_latest.json"
MODEL = ROOT / "var" / "models" / "direction_v1.json"
ACTIVE_CONFIG = ROOT / "config" / "active.yaml"


def _log(line: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(f"{datetime.now(UTC).isoformat()} {line}\n")


def _calendar_events(now: datetime):
    """FRED schedule, cached for one hour (never blocks the cycle on the network)."""
    from xauusd.data.fred_calendar import (
        FredCalendarProvider,
        calendar_records_to_market_events,
        load_fred_key,
    )

    if CACHE.exists():
        cached = json.loads(CACHE.read_text(encoding="utf-8"))
        stamp = datetime.fromisoformat(cached["fetched_at"])
        if now - stamp < timedelta(hours=1):
            from xauusd.domain import MarketEvent

            return [MarketEvent.model_validate(e) for e in cached["events"]]
    key = load_fred_key(ROOT / "var" / "secrets" / "fred.env")
    records = FredCalendarProvider(key, lookback_days=14, lookahead_days=30, fetch_actuals=False).fetch(now)
    events = calendar_records_to_market_events(records)
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(
        json.dumps({"fetched_at": now.isoformat(), "events": [e.model_dump(mode="json") for e in events]}),
        encoding="utf-8",
    )
    return events


def main() -> int:
    from xauusd.config import load_config
    from xauusd.data.mt5_feed import FeedError, Mt5Feed, StaleQuoteError
    from xauusd.decision import decide
    from xauusd.domain import AccountMode, MarketSnapshot, SourceHealth, SourceStatus
    from xauusd.forward_health import (
        ForwardHealth,
        health_summary,
        load_health,
        save_health,
    )
    from xauusd.journal import Journal
    from xauusd.strategy_dispatch import candidate_generator

    now = datetime.now(UTC)
    config = load_config(ACTIVE_CONFIG)
    health = load_health(HEALTH)
    health.record_scheduled(now)
    save_health(health, HEALTH)

    # Advisory observation is allowed even with an unpromoted strategy - that is
    # how prospective evidence accrues - but the log must never let it be
    # mistaken for a promoted system.
    from xauusd.promotion import read_evidence, write_activation_record

    evidence = read_evidence(config.strategy_version)
    write_activation_record(config, evidence, execution=False)
    if evidence is None or not evidence.promoted:
        _log(f"PROMOTION {evidence.describe() if evidence else 'unmeasured'}")
    else:
        _log(f"PROMOTION {evidence.describe()}")

    feed = Mt5Feed.from_config(
        config,
        expected_mode=AccountMode.DEMO,
        max_quote_age_seconds=5.0,
    )
    try:
        feed.connect()
    except FeedError as exc:
        _log(f"BLOCKED terminal: {exc}")
        # -6 Authorization failed is distinguishable from a plain outage, so the
        # operator sees which one it is instead of a generic "blocked".
        health.record_authorization_failure(now)
        save_health(health, HEALTH)
        _log(f"health {health_summary(health)}")
        return 2
    health.record_connection_ok(now)
    try:
        symbol = feed.resolve_symbol("XAUUSD", config.symbol_map.get("XAUUSD"))
        spec = feed.get_symbol_spec(symbol)
        account = feed.get_account(expected_mode=AccountMode.DEMO)
        try:
            quote = feed.get_quote(symbol)
        except StaleQuoteError as exc:
            _log(f"market closed / stale quote: {exc}")
            health.record_stale_quote(now)
            save_health(health, HEALTH)
            _log(f"health {health_summary(health)}")
            return 0
        try:
            m15 = feed.get_bars(symbol, "M15", 900)
            h1 = feed.get_bars(symbol, "H1", 300)
            h4 = feed.get_bars(symbol, "H4", 100)
        except FeedError as exc:
            _log(f"BLOCKED bars: {exc}")
            health.record_blocked(reason="bars unavailable", now=now)
            save_health(health, HEALTH)
            _log(f"health {health_summary(health)}")
            return 2
        try:
            events = _calendar_events(now)
            calendar_health = SourceHealth(name="calendar", status=SourceStatus.OK, last_success_utc=now)
        except Exception as exc:  # calendar outage blocks entries, never crashes the cycle
            events = []
            calendar_health = SourceHealth(name="calendar", status=SourceStatus.ERROR, detail=str(exc)[:200])
        snapshot = MarketSnapshot(
            symbol=symbol,
            quote=quote,
            bars={"M15": m15, "H1": h1, "H4": h4},
            symbol_spec=spec,
            account=account,
            source_health=[calendar_health],
            events=events,
            dataset_version=f"forward-{now:%Y%m%d}",
            snapshot_at=now,
        )
        decision = decide(
            snapshot, config, now=now,
            generate_fn=candidate_generator(config),
        )
        # Directional forecast: informational only. It never gates an entry;
        # the risk engine owns that and is unchanged.
        forecast = None
        try:
            from xauusd.direction import load_model, predict

            forecast = predict(load_model(MODEL), m15)
        except Exception as exc:  # a forecast failure must never block a cycle
            forecast = {"error": str(exc)[:200]}
        if forecast is not None:
            FORECAST.parent.mkdir(parents=True, exist_ok=True)
            FORECAST.write_text(
                json.dumps(
                    {
                        **forecast,
                        "decision_action": decision.action.value,
                        "blockers": decision.blockers,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            _log(
                f"forecast direction={forecast.get('direction')} "
                f"p_up={forecast.get('probability_up')} validated={forecast.get('validated')}"
            )
        journal = Journal(JOURNAL)
        try:
            journal.append_decision(decision)
        finally:
            journal.close()
        # A real cycle is only counted once a decision has actually been
        # produced from a fresh quote; the exit code alone says nothing.
        health.record_success(
            now=now,
            fresh_quote=True,
            closed_candles=len([b for b in m15 if b.closed]),
            action=decision.action.value,
        )
        save_health(health, HEALTH)
        _log(
            f"cycle action={decision.action.value} blockers={decision.blockers or '-'} "
            f"bid={quote.bid} ask={quote.ask} lots={decision.lots} cash_risk={decision.cash_risk}"
        )
        _log(f"health {health_summary(health)}")
        if health.alert:
            _log(
                f"ALERT consecutive_failures={health.consecutive_failures} "
                f">= limit {health.max_consecutive_failures}"
            )
        return 0
    finally:
        feed.disconnect()


if __name__ == "__main__":
    sys.exit(main())