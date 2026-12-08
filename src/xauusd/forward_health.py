"""Forward-test health reporting.

A process exiting 0 is NOT evidence of a successful forward test. Before this
module, ``run_forward_test.py`` returned 0 for both "recorded a real decision"
and "market closed / stale quote", so the automation reported success while
recording zero usable observations for two days.

Health is derived from recorded observations, never from exit codes, and is
persisted so it survives restarts and is readable without running the cycle.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

UTC = timezone.utc
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3


class Health(str, Enum):
    HEALTHY = "HEALTHY"
    MARKET_CLOSED = "MARKET_CLOSED"
    DEGRADED = "DEGRADED"
    AUTHORIZATION_FAILED = "AUTHORIZATION_FAILED"
    ACCOUNT_IDENTITY_MISMATCH = "ACCOUNT_IDENTITY_MISMATCH"
    STALE_DATA = "STALE_DATA"
    CONNECTION_LOST = "CONNECTION_LOST"
    NO_SUCCESSFUL_CYCLES = "NO_SUCCESSFUL_CYCLES"


@dataclass
class ForwardHealth:
    """Counters and timestamps describing what the forward test has actually seen."""

    scheduled_cycles: int = 0
    completed_cycles: int = 0
    fresh_quotes: int = 0
    closed_candles: int = 0
    wait_decisions: int = 0
    no_trade_decisions: int = 0
    buy_candidates: int = 0
    sell_candidates: int = 0
    blocked_cycles: int = 0
    authorization_failures: int = 0
    stale_quotes: int = 0
    connection_losses: int = 0
    market_closed_cycles: int = 0
    market_open_cycles: int = 0
    consecutive_failures: int = 0
    last_success_utc: str | None = None
    last_connection_utc: str | None = None
    last_cycle_utc: str | None = None
    last_quote_utc: str | None = None
    last_reasons: list[str] = field(default_factory=list)
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES

    # ---------------------------------------------------------------- recording

    def record_connection_ok(self, now: datetime | None = None) -> None:
        self.last_connection_utc = _iso(now)

    def record_scheduled(self, now: datetime | None = None) -> None:
        self.scheduled_cycles += 1
        self.last_cycle_utc = _iso(now)

    def record_success(
        self,
        *,
        now: datetime | None = None,
        fresh_quote: bool = True,
        closed_candles: int = 0,
        action: str = "WAIT",
    ) -> None:
        self.completed_cycles += 1
        self.consecutive_failures = 0
        self.last_success_utc = _iso(now)
        self.last_reasons = []
        if fresh_quote:
            self.fresh_quotes += 1
            self.last_quote_utc = _iso(now)
        self.closed_candles += int(closed_candles)
        if action == "WAIT":
            self.wait_decisions += 1
        elif action in ("NO_TRADE", "NO_TRADE_UNKNOWN", "NO_TRADE_BLOCKED"):
            self.no_trade_decisions += 1
        elif action == "BUY":
            self.buy_candidates += 1
        elif action == "SELL":
            self.sell_candidates += 1
        self.market_open_cycles += 1

    def record_market_closed(self, *, now: datetime | None = None) -> None:
        self.market_closed_cycles += 1
        # A market-closed cycle is not a failure of the harness; it never clears
        # the consecutive-failure streak either, because the operator still has
        # no fresh observation.
        self.last_cycle_utc = _iso(now)

    def record_blocked(self, *, reason: str = "", now: datetime | None = None) -> None:
        self.blocked_cycles += 1
        self.consecutive_failures += 1
        if reason:
            self.last_reasons.append(reason)

    def record_authorization_failure(self, *, now: datetime | None = None) -> None:
        self.authorization_failures += 1
        self.consecutive_failures += 1
        self.last_reasons.append("AUTHORIZATION_FAILED")

    def record_stale_quote(self, *, now: datetime | None = None) -> None:
        self.stale_quotes += 1
        self.consecutive_failures += 1
        self.last_reasons.append("STALE_DATA")

    def record_connection_lost(self, *, now: datetime | None = None) -> None:
        self.connection_losses += 1
        self.consecutive_failures += 1
        self.last_reasons.append("CONNECTION_LOST")

    # ------------------------------------------------------------------ verdict

    @property
    def classification(self) -> Health:
        return classify_health(self)

    @property
    def alert(self) -> bool:
        return self.consecutive_failures >= self.max_consecutive_failures

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["classification"] = self.classification.value
        payload["alert"] = self.alert
        return payload


def classify_health(h: ForwardHealth) -> Health:
    """Derive health from observations. Exit codes are never an input.

    ``classification`` names the dominant state (cause), while ``alert`` is the
    orthogonal alarm: three consecutive failures raise the alarm whatever the
    cause, so a cause is never hidden behind a generic label.
    """
    if h.scheduled_cycles == 0 and h.completed_cycles == 0:
        return Health.NO_SUCCESSFUL_CYCLES
    never_succeeded = h.completed_cycles == 0
    if h.authorization_failures and (never_succeeded or h.last_success_utc is None):
        return Health.AUTHORIZATION_FAILED
    if h.connection_losses and never_succeeded:
        return Health.CONNECTION_LOST
    if h.stale_quotes and never_succeeded:
        return Health.STALE_DATA
    if h.market_closed_cycles and never_succeeded:
        return Health.MARKET_CLOSED
    if never_succeeded:
        return Health.NO_SUCCESSFUL_CYCLES
    # Something has worked at least once. Report the dominant cause only while
    # failures are accumulating: once a fresh success clears the streak, past
    # failures must not keep the harness labelled as broken.
    if h.consecutive_failures > 0:
        if any("ACCOUNT_IDENTITY_MISMATCH" in r for r in h.last_reasons):
            return Health.ACCOUNT_IDENTITY_MISMATCH
        if h.blocked_cycles > h.completed_cycles:
            return Health.DEGRADED
        if h.stale_quotes > h.completed_cycles:
            return Health.STALE_DATA
        if h.market_closed_cycles > h.completed_cycles:
            return Health.MARKET_CLOSED
        if h.authorization_failures > h.completed_cycles:
            return Health.AUTHORIZATION_FAILED
        if h.connection_losses > h.completed_cycles:
            return Health.CONNECTION_LOST
    if h.alert:
        return Health.DEGRADED
    return Health.HEALTHY


def load_health(path: Path | str) -> ForwardHealth:
    p = Path(path)
    if not p.exists():
        return ForwardHealth()
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return ForwardHealth()
    known = {k: v for k, v in payload.items() if k in ForwardHealth.__dataclass_fields__}
    return ForwardHealth(**known)


def save_health(h: ForwardHealth, path: Path | str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(h.to_dict(), indent=2), encoding="utf-8")
    tmp.replace(p)


def health_summary(h: ForwardHealth) -> str:
    """One operator-readable line."""
    fields = [
        f"classification={h.classification.value}",
        f"cycles={h.completed_cycles}/{h.scheduled_cycles}",
        f"fresh_quotes={h.fresh_quotes}",
        f"closed_candles={h.closed_candles}",
        f"wait={h.wait_decisions}",
        f"no_trade={h.no_trade_decisions}",
        f"buy={h.buy_candidates}",
        f"sell={h.sell_candidates}",
        f"blocked={h.blocked_cycles}",
        f"auth_failures={h.authorization_failures}",
        f"stale={h.stale_quotes}",
        f"conn_lost={h.connection_losses}",
        f"market_closed={h.market_closed_cycles}",
        f"consecutive_failures={h.consecutive_failures}",
        f"last_success={h.last_success_utc or 'never'}",
        f"last_connection={h.last_connection_utc or 'never'}",
    ]
    return " ".join(fields)


def _iso(now: datetime | None) -> str:
    return (now or datetime.now(UTC)).isoformat()
