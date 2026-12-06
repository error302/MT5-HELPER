"""Local advisory API and dashboard service (PLAN.md Task 8, section 2).

FastAPI app serving the latest immutable Decision card, account/mode status
and the journal, plus authenticated state-changing endpoints. It NEVER trades
by itself: submissions go through an injected gateway (the risk-checked
executor), and NO_TRADE / WAIT / expired / stale decisions are refused here too.

Security posture:
- binds to 127.0.0.1 by default; a non-loopback bind requires an explicit
  opt-in (``allow_remote=True``) and should only be used behind TLS + auth;
- state changes require an auth token, a CSRF token AND a matching Origin;
- secrets are never placed in browser storage: the UI keeps them in
  HttpOnly cookies (see docs/OPERATIONS.md);
- read endpoints expose no secrets.
"""

from __future__ import annotations

import hmac
import ipaddress
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

from fastapi import Body, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from xauusd.domain import Action, Decision, utc_now

UTC = timezone.utc
MAX_QUOTE_AGE = timedelta(seconds=5)


class NonLocalBindError(Exception):
    """Raised when binding beyond loopback without explicit opt-in."""


class DashboardAuth(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    token: str = Field(min_length=16)
    csrf: str = Field(min_length=16)
    allowed_origin: str = Field(min_length=1)


class DecisionGateway(Protocol):
    """Bridge to the risk-checked execution layer (never raw MT5)."""

    def latest(self) -> Decision | None: ...

    def submit(self, decision: Decision) -> dict[str, Any]: ...

    def kill_switch(self) -> dict[str, Any]: ...


class SubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_id: str


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _secure_equals(a: str | None, b: str) -> bool:
    return a is not None and hmac.compare_digest(a, b)


def create_app(
    *,
    gateway: DecisionGateway,
    auth: DashboardAuth,
    bind_host: str = "127.0.0.1",
    allow_remote: bool = False,
    now_fn: Callable[[], datetime] = utc_now,
) -> FastAPI:
    if not _is_loopback(bind_host) and not allow_remote:
        raise NonLocalBindError(
            f"refusing non-loopback bind {bind_host!r} without allow_remote=True; "
            "the MT5 execution interface must not be exposed directly"
        )

    app = FastAPI(title="xauusd-assistant", docs_url=None, redoc_url=None)
    app.state.bind_host = bind_host

    def _require_auth(request: Request, auth_token: str | None, csrf: str | None) -> None:
        origin = request.headers.get("origin")
        if not _secure_equals(auth_token, auth.token):
            raise HTTPException(status_code=403, detail="missing or invalid auth token")
        if not _secure_equals(csrf, auth.csrf):
            raise HTTPException(status_code=403, detail="missing or invalid CSRF token")
        if origin != auth.allowed_origin:
            raise HTTPException(status_code=403, detail=f"origin {origin!r} not allowed")

    def _quote_age(decision: Decision | None) -> float | None:
        if decision is None or decision.quote_time is None:
            return None
        return max(0.0, (now_fn() - decision.quote_time).total_seconds())

    # ------------------------------------------------------------ read endpoints

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "bind": app.state.bind_host}

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        d = gateway.latest()
        age = _quote_age(d)
        if d is None:
            health_label = "missing"
        elif age is not None and age > MAX_QUOTE_AGE.total_seconds():
            health_label = "stale"
        else:
            health_label = "ok"
        return {
            "mode": (d.mode.value if d else "advisory"),
            "mode_prominent": True,
            "quote_age_seconds": age,
            "data_health": health_label,
            "decision": _card(d) if d else None,
        }

    @app.get("/api/decision")
    def latest_decision() -> dict[str, Any] | None:
        d = gateway.latest()
        return _card(d) if d else None

    # ------------------------------------------------------------ state changes

    @app.post("/api/decision/submit")
    def submit(
        request: Request,
        body: SubmitRequest,
        x_auth_token: str | None = Header(default=None),
        x_csrf_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(request, x_auth_token, x_csrf_token)
        d = gateway.latest()
        if d is None or d.decision_id != body.decision_id:
            raise HTTPException(status_code=404, detail="unknown decision id")
        if d.action in (Action.WAIT, Action.NO_TRADE):
            raise HTTPException(
                status_code=409, detail=f"{d.action.value} decisions carry no executable volume"
            )
        if d.candidate is not None and now_fn() > d.candidate.expiry:
            raise HTTPException(status_code=409, detail="decision expired; generate a fresh one")
        age = _quote_age(d)
        if age is None or age > MAX_QUOTE_AGE.total_seconds():
            raise HTTPException(status_code=409, detail="quote is stale; decision cannot be executed")
        if d.mode.value == "advisory":
            return {"advice_only": True, "submitted": False, "detail": "advisory mode never submits"}
        return gateway.submit(d)

    @app.post("/api/kill-switch")
    def kill_switch(
        request: Request,
        x_auth_token: str | None = Header(default=None),
        x_csrf_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(request, x_auth_token, x_csrf_token)
        return gateway.kill_switch()

    return app


def _card(d: Decision) -> dict[str, Any]:
    """Section 2 trade card - every field, including rejections."""
    c = d.candidate
    return {
        "decision_id": d.decision_id,
        "action": d.action.value,
        "identity": {
            "symbol": d.symbol,
            "mode": d.mode.value,
            "strategy_version": d.strategy_version,
            "dataset_version": d.dataset_version,
            "config_version": d.config_version,
        },
        "price_context": {
            "bid": d.quote_bid,
            "ask": d.quote_ask,
            "utc": d.quote_time.isoformat() if d.quote_time else None,
        },
        "entry": (
            {
                "type": c.entry_type.value,
                "price": c.entry,
                "expiry": c.expiry.isoformat(),
                "trigger": c.trigger_note,
            }
            if c
            else None
        ),
        "protection": (
            {"stop": c.stop, "target": c.target, "atr": c.atr} if c else None
        ),
        "risk": {
            "lots": str(d.lots) if d.lots is not None else None,
            "cash_risk": d.cash_risk,
            "risk_pct_equity": d.risk_pct_equity,
        },
        "evidence": {"reasons": d.reasons, "blockers": d.blockers},
        "forecast": "unvalidated research estimate" if c else None,
    }