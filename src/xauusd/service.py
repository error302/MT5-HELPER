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
import html
import ipaddress
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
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


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str | None = None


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

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        """Minimal local dashboard page. Never includes secrets."""
        d = gateway.latest()
        age = _quote_age(d)
        mode = d.mode.value if d else "advisory"
        action = d.action.value if d else "NO_DATA"
        health = "missing" if d is None else ("stale" if age and age > MAX_QUOTE_AGE.total_seconds() else "ok")
        reasons = "".join(f"<li>{html.escape(r)}</li>" for r in (d.reasons if d else []))
        blockers = "".join(f"<li>{html.escape(b)}</li>" for b in (d.blockers if d else []))
        risk = (
            f"lots {html.escape(str(d.lots))} / cash risk {d.cash_risk:.2f} "
            f"({(d.risk_pct_equity or 0):.2f}% equity)"
            if d and d.lots is not None
            else "no executable volume"
        )
        levels = ""
        if d and d.candidate:
            c = d.candidate
            atr = float(c.atr or 0.0)
            bid = float(d.quote_bid or c.entry)
            ask = float(d.quote_ask or c.entry)
            levels = (
                f"<p>entry ({c.entry_type.value}) {c.entry:.2f} &middot; stop {c.stop:.2f} &middot; "
                f"target {c.target:.2f} &middot; expires {c.expiry.isoformat()}</p>"
                f"<p>buy stop {ask + 0.25 * atr:.2f} &middot; sell stop {bid - 0.25 * atr:.2f} &middot; "
                f"buy limit {bid - 0.5 * atr:.2f} &middot; sell limit {ask + 0.5 * atr:.2f} "
                f"(heuristic ATR levels)</p>"
            )
        return _PAGE.format(
            action_color=_action_color(action),
            mode=html.escape(mode.upper()),
            action=html.escape(action),
            health=html.escape(health),
            quote_age=f"{age:.0f}s" if age is not None else "n/a",
            bid=d.quote_bid if d else "n/a",
            ask=d.quote_ask if d else "n/a",
            levels=levels,
            risk=html.escape(risk),
            reasons=reasons or "<li>none</li>",
            blockers=blockers or "<li>none</li>",
        )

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

    # ---------------------------------------------------------- demo controls
    # These delegate to optional gateway methods. A gateway that does not
    # implement them returns 501 rather than pretending an action happened.
    # Real-money execution is never reachable from here: the gateway decides
    # scope, and the demo executor refuses non-demo accounts unconditionally.

    def _run_control(method: str, request: Request, auth_token: str | None, csrf: str | None, **kwargs: Any) -> dict[str, Any]:
        _require_auth(request, auth_token, csrf)
        fn = getattr(gateway, method, None)
        if not callable(fn):
            raise HTTPException(status_code=501, detail=f"gateway does not expose {method}")
        return fn(**kwargs)

    @app.post("/api/control/pause")
    def control_pause(request: Request, x_auth_token: str | None = Header(default=None), x_csrf_token: str | None = Header(default=None)) -> dict[str, Any]:
        return _run_control("pause_entries", request, x_auth_token, x_csrf_token)

    @app.post("/api/control/resume")
    def control_resume(request: Request, x_auth_token: str | None = Header(default=None), x_csrf_token: str | None = Header(default=None)) -> dict[str, Any]:
        return _run_control("resume_entries", request, x_auth_token, x_csrf_token)

    @app.post("/api/control/emergency-stop")
    def control_emergency(request: Request, x_auth_token: str | None = Header(default=None), x_csrf_token: str | None = Header(default=None)) -> dict[str, Any]:
        return _run_control("emergency_stop", request, x_auth_token, x_csrf_token)

    @app.post("/api/control/close-positions")
    def control_close(request: Request, x_auth_token: str | None = Header(default=None), x_csrf_token: str | None = Header(default=None)) -> dict[str, Any]:
        return _run_control("close_bot_positions", request, x_auth_token, x_csrf_token)

    @app.post("/api/control/cancel-pending")
    def control_cancel(request: Request, body: ControlRequest = Body(default_factory=ControlRequest), x_auth_token: str | None = Header(default=None), x_csrf_token: str | None = Header(default=None)) -> dict[str, Any]:
        if not body.key:
            raise HTTPException(status_code=422, detail="key is required")
        return _run_control("cancel_pending", request, x_auth_token, x_csrf_token, key=body.key)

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
        "setup_state": _setup_state(d),
        "scenarios": _scenarios(d),
        "live_locked": d.mode.value != "live",
    }


def _setup_state(d: Decision) -> str:
    if d.action in (Action.BUY, Action.SELL) and not d.blockers:
        return "APPROVED"
    if d.candidate is None:
        return "NO_SETUP"
    joined = " ".join(d.blockers).upper()
    if "EVENT_BLOCK" in joined or "FOMC" in joined:
        return "BLOCKED_NEWS"
    if "ACCOUNT" in joined or "IDENTITY" in joined or "SCOPE" in joined:
        return "BLOCKED_IDENTITY"
    if "MODE" in joined:
        return "BLOCKED_MODE"
    if d.blockers:
        return "BLOCKED_RISK"
    return "AWAITING_CONFIRMATION"


def _scenarios(d: Decision) -> dict[str, Any] | None:
    if d.quote_bid is None or d.quote_ask is None:
        return None
    atr = float(d.candidate.atr) if d.candidate and d.candidate.atr else 0.0
    bid, ask = float(d.quote_bid), float(d.quote_ask)
    return {
        "buy_stop": round(ask + 0.25 * atr, 2),
        "sell_stop": round(bid - 0.25 * atr, 2),
        "buy_limit": round(bid - 0.5 * atr, 2),
        "sell_limit": round(ask + 0.5 * atr, 2),
        "kind": "heuristic ATR levels (no calibrated probability)",
    }
_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>xauusd-assistant</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin: 0; padding: 24px; font: 14px/1.5 ui-monospace, SFMono-Regular, Consolas, monospace;
         background: #0d1117; color: #c9d1d9; }}
  main {{ max-width: 760px; margin: 0 auto; }}
  h1 {{ font-size: 16px; font-weight: 600; letter-spacing: .04em; color: #8b949e; text-transform: uppercase; }}
  .row {{ display: flex; gap: 12px; align-items: baseline; flex-wrap: wrap; }}
  .badge {{ padding: 2px 10px; border: 1px solid #30363d; border-radius: 999px; font-weight: 600; }}
  .mode {{ color: #d29922; border-color: #d29922; }}
  .action {{ font-size: 28px; font-weight: 700;
             color: {action_color}; }}
  .health-ok {{ color: #3fb950; }} .health-stale {{ color: #d29922; }} .health-missing {{ color: #f85149; }}
  section {{ border-top: 1px solid #21262d; padding: 14px 0; }}
  h2 {{ font-size: 12px; font-weight: 600; color: #8b949e; text-transform: uppercase; letter-spacing: .06em; margin: 0 0 6px; }}
  ul {{ margin: 4px 0; padding-left: 20px; }}
  .muted {{ color: #8b949e; }}
</style>
</head>
<body>
<main>
  <h1>xauusd-assistant &middot; local dashboard</h1>
  <div class="row">
    <span class="badge mode">MODE {mode}</span>
    <span class="badge">data <span class="health-{health}">{health}</span></span>
    <span class="badge">quote age {quote_age}</span>
  </div>
  <section>
    <h2>Latest decision</h2>
    <div class="action">{action}</div>
    {levels}
    <p class="muted">bid {bid} &middot; ask {ask}</p>
  </section>
  <section>
    <h2>Risk</h2>
    <p>{risk}</p>
  </section>
  <section>
    <h2>Reasons</h2>
    <ul>{reasons}</ul>
  </section>
  <section>
    <h2>Blockers (never hidden)</h2>
    <ul>{blockers}</ul>
  </section>
  <section>
    <p class="muted">Advisory only unless an authenticated operator submits an unexpired,
    fresh-quote decision. Pending orders and stops stay broker-side during outages.</p>
  </section>
</main>
</body>
</html>"""

def _action_color(action: str) -> str:
    return {
        "BUY": "#3fb950",
        "SELL": "#f85149",
        "WAIT": "#d29922",
        "EXIT": "#58a6ff",
    }.get(action, "#c9d1d9")
