"""Decision orchestrator (PLAN.md Task 5, section 4).

Deterministic pipeline:
    data gates -> build_features -> generate_candidate -> risk evaluate -> Decision

Pure functions only: no broker calls, no network, no wall clock beyond an
explicit ``now``. Missing mandatory inputs (stale quote, unhealthy required
source, insufficient warmup) produce NO_TRADE rather than a fabricated signal
(PLAN.md section 1: "Missing mandatory inputs, stale quotes, unknown symbol
economics, unresolved order state or unavailable required event coverage
blocks new entries").
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from xauusd.config import Config
from xauusd.domain import Action, Decision, MarketSnapshot, SourceStatus
from xauusd.features import InsufficientDataError, build_features
from xauusd.risk import RiskState, evaluate
from xauusd.strategy import generate_candidate

UTC = timezone.utc

MAX_QUOTE_AGE = timedelta(seconds=5)


def data_blockers(snapshot: MarketSnapshot, *, now: datetime) -> list[str]:
    """Mandatory-input gates that must pass before any strategy evaluation."""
    blockers: list[str] = []
    age = max(now - snapshot.quote.received_at, now - snapshot.quote.time)
    if age > MAX_QUOTE_AGE:
        blockers.append(f"DATA_STALE_QUOTE:{age.total_seconds():.0f}s")
    if snapshot.quote.time > now + timedelta(seconds=2) or snapshot.quote.received_at > now + timedelta(seconds=2):
        blockers.append("DATA_CLOCK_DRIFT:quote timestamp is in the future")
    calendar = [sh for sh in snapshot.source_health if sh.name == "calendar"]
    if not calendar:
        blockers.append("GATE_EVENT_COVERAGE:calendar missing")
    elif any(sh.status is not SourceStatus.OK or sh.last_success_utc is None
             or not timedelta(seconds=-2) <= now - sh.last_success_utc <= timedelta(minutes=5)
             for sh in calendar):
        blockers.append("GATE_EVENT_COVERAGE:calendar unavailable or stale")
    for sh in snapshot.source_health:
        if sh.status is SourceStatus.ERROR:
            blockers.append(f"DATA_SOURCE_ERROR:{sh.name}")
        elif sh.status is SourceStatus.MISSING:
            blockers.append(f"DATA_SOURCE_MISSING:{sh.name}")
    return blockers


def _no_trade(
    snapshot: MarketSnapshot,
    config: Config,
    *,
    reason: str,
    blocker: str,
    now: datetime,
) -> Decision:
    return Decision(
        created_at=now,
        symbol=snapshot.symbol,
        action=Action.NO_TRADE,
        mode=config.mode,
        candidate=None,
        lots=None,
        cash_risk=None,
        risk_pct_equity=None,
        reasons=[reason],
        blockers=[blocker],
        strategy_version=config.strategy_version,
        dataset_version=snapshot.dataset_version,
        config_version=config.config_version,
        quote_bid=snapshot.quote.bid,
        quote_ask=snapshot.quote.ask,
        quote_time=snapshot.quote.time,
        position_ticket=None,
    )


def decide(
    snapshot: MarketSnapshot,
    config: Config,
    *,
    now: datetime | None = None,
    risk_state: RiskState | None = None,
    conversion_rate: Decimal | None = None,
    generate_fn: Callable[[MarketSnapshot, dict], Any] | None = None,
) -> Decision:
    """Run the full deterministic pipeline and return one immutable Decision."""
    if now is None:
        now = datetime.now(UTC)

    # ----- data gates (mandatory inputs)
    blockers = data_blockers(snapshot, now=now)
    if blockers:
        return _no_trade(
            snapshot,
            config,
            reason=f"required input gate failed: {'; '.join(blockers)}",
            blocker=blockers[0].split(":")[0],
            now=now,
        )

    # ----- features (warmup, regime)
    try:
        features = build_features(snapshot)
    except InsufficientDataError as exc:
        return _no_trade(
            snapshot,
            config,
            reason=str(exc),
            blocker="DATA_WARMUP_INSUFFICIENT",
            now=now,
        )

    # ----- candidate + risk
    try:
        # ``generate_fn`` lets a runner select a registered strategy without
        # changing the module-level default; the replay harness and tests keep
        # substituting this module's ``generate_candidate`` directly.
        candidate = (generate_fn or generate_candidate)(snapshot, features)
    except ValueError as exc:
        return _no_trade(
            snapshot,
            config,
            reason=f"strategy rejected snapshot: {exc}",
            blocker="STRATEGY_INVALID_INPUT",
            now=now,
        )

    return evaluate(
        snapshot,
        candidate,
        config,
        now=now,
        risk_state=risk_state,
        conversion_rate=conversion_rate,
    )
