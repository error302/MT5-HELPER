"""One read-only native request, isolated so MT5 IPC cannot hang the MCP.

No order API calls and no credentials on stdout, argv or MCP requests.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import dotenv_values
from xauusd.config import load_config
from xauusd.data.mt5_feed import Mt5Feed, FeedError, mask_login
from xauusd.decision import decide
from xauusd.domain import AccountMode, MarketSnapshot


def main(request: dict) -> dict:
    operation = request.get("operation")
    if operation not in {"status", "market", "decision", "results"}:
        return {"ok": False, "blocker": "UNSUPPORTED_OPERATION"}
    if operation == "results":
        from xauusd.demo import read_results
        return read_results(ROOT / "var" / "demo")
    local = dotenv_values(ROOT / "var" / "secrets" / "demo_account.env")
    login = str(local.get("MT5_LOGIN") or "")
    server = str(local.get("MT5_SERVER") or "")
    if not login.isdigit() or not server.strip():
        return {"ok": False, "blocker": "DEMO_ACCOUNT_NOT_CONFIGURED"}
    config = load_config(ROOT / "config" / "default.yaml")
    from xauusd.data.terminal import discover_terminal_path

    feed = Mt5Feed(expected_login=int(login), expected_mode=AccountMode.DEMO,
                   terminal_path=discover_terminal_path(),
                   timestamp_offset_minutes=config.broker_timestamp_offset_minutes)
    try:
        feed.connect()
        account = feed.get_account()
        if account.server != server:
            return {"ok": False, "blocker": "DEMO_SERVER_MISMATCH"}
        import MetaTrader5 as mt5
        terminal = mt5.terminal_info()
        raw = mt5.account_info()
        result = {
            "ok": True, "read_only": True, "live_trading_enabled": False,
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "account": {"login_masked": mask_login(account.login), "mode": "demo",
                        "server": account.server, "currency": account.currency,
                        "balance": account.balance, "equity": account.equity,
                        "open_positions": account.open_positions, "pending_orders": account.pending_orders,
                        "trade_allowed": bool(raw.trade_allowed), "trade_expert": bool(raw.trade_expert)},
            "terminal": {"connected": bool(terminal.connected), "trade_allowed": bool(terminal.trade_allowed),
                         "tradeapi_disabled": bool(terminal.tradeapi_disabled)},
        }
        if operation == "status":
            return result
        symbol = feed.resolve_symbol("XAUUSD", exact=config.symbol_map["XAUUSD"])
        quote = feed.get_quote(symbol)
        bars = {tf: feed.get_bars(symbol, tf, 240) for tf in ("M15", "H1", "H4")}
        spec = feed.get_symbol_spec(symbol)
        if operation == "market":
            result.update(quote=quote.model_dump(mode="json"), symbol_spec=spec.model_dump(mode="json"),
                          closed_bars={tf: [b.model_dump(mode="json") for b in rows[-8:]] for tf, rows in bars.items()})
            return result
        from xauusd.calendar_feed import fetch_calendar
        health, events = fetch_calendar(ROOT / "var" / "calendar")
        snapshot = MarketSnapshot(symbol=symbol, quote=quote, bars=bars, symbol_spec=spec, account=account,
                                  source_health=[health], events=events, dataset_version="prospective-mt5",
                                  snapshot_at=datetime.now(timezone.utc))
        decision = decide(snapshot, config, now=snapshot.snapshot_at)
        result.update(decision=decision.model_dump(mode="json"), calendar=health.model_dump(mode="json"))
        return result
    except FeedError as exc:
        return {"ok": False, "read_only": True, "blocker": "MT5_FEED_ERROR", "detail": str(exc)}
    finally:
        feed.disconnect()


if __name__ == "__main__":
    try:
        request = json.loads(sys.stdin.read(4096))
        response = main(request)
    except Exception as exc:
        response = {"ok": False, "blocker": "MT5_WORKER_ERROR", "error_type": type(exc).__name__}
    print(json.dumps(response, default=str))
