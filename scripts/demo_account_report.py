"""Redacted capability report for the connected MT5 terminal.

Prints (and writes) what the terminal is actually attached to: executable path,
broker server, masked login, demo/real classification, trading permissions,
symbol availability and account margin mode. Login numbers are masked with the
same helper the feed uses; no credentials are read or printed.

This exists because the configured demo identity and the connected terminal
disagreed (config ***698 / MetaQuotes-Demo vs terminal ***661 /
FivePercentOnline-Real). The executor correctly refuses to guess. This report
gives the owner the exact values to confirm or correct in
``var/secrets/demo_account.env``.

Usage:
    .venv\\Scripts\\python scripts\\demo_account_report.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _margin_mode_name(value: int) -> str:
    return {
        1: "EXCHANGE",
        2: "RETAIL_NETTING",
        3: "RETAIL_HEDGING",
    }.get(value, f"UNKNOWN({value})")


def _trade_mode_name(value: int) -> str:
    return {0: "DEMO", 1: "CONTEST", 2: "LIVE"}.get(value, f"UNKNOWN({value})")


def build_report() -> dict:
    import MetaTrader5 as mt5

    from xauusd.data.mt5_feed import mask_login
    from xauusd.data.terminal import discover_terminal_path

    path = discover_terminal_path()
    if path and not mt5.initialize(path=path, timeout=10000):
        return {"ok": False, "blocker": "TERMINAL_INITIALIZE_FAILED", "error": mt5.last_error(), "terminal_path": path}
    if not path and not mt5.initialize(timeout=10000):
        return {"ok": False, "blocker": "TERMINAL_INITIALIZE_FAILED", "error": mt5.last_error(), "terminal_path": path}

    try:
        info = mt5.account_info()
        term = mt5.terminal_info()
        symbol = "XAUUSD"
        spec = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol) if spec else None
        return {
            "ok": info is not None,
            "terminal_path": path,
            "terminal_connected": bool(getattr(term, "connected", False)) if term else False,
            "terminal_trade_allowed": bool(getattr(term, "trade_allowed", False)) if term else False,
            "terminal_tradeapi_disabled": bool(getattr(term, "tradeapi_disabled", False)) if term else False,
            "account": (
                {
                    "login_masked": mask_login(int(info.login)),
                    "server": info.server,
                    "company": getattr(info, "company", None),
                    "currency": getattr(info, "currency", None),
                    "leverage": getattr(info, "leverage", None),
                    "trade_mode": _trade_mode_name(int(info.trade_mode)),
                    "trade_allowed": bool(getattr(info, "trade_allowed", False)),
                    "trade_expert": bool(getattr(info, "trade_expert", False)),
                    "margin_mode": _margin_mode_name(int(getattr(info, "margin_mode", -1))),
                    "balance": float(getattr(info, "balance", 0.0) or 0.0),
                    "equity": float(getattr(info, "equity", 0.0) or 0.0),
                    "margin_free": float(getattr(info, "margin_free", 0.0) or 0.0),
                }
                if info
                else None
            ),
            "symbol": (
                {
                    "symbol": symbol,
                    "available": spec is not None,
                    "visible": bool(getattr(spec, "visible", False)) if spec else False,
                    "trade_mode": int(getattr(spec, "trade_mode", -1)) if spec else None,
                    "bid": float(tick.bid) if tick else None,
                    "ask": float(tick.ask) if tick else None,
                    "spread_points": (float(tick.ask) - float(tick.bid)) if tick else None,
                    "volume_min": float(getattr(spec, "volume_min", 0) or 0) if spec else None,
                    "volume_step": float(getattr(spec, "volume_step", 0) or 0) if spec else None,
                    "volume_max": float(getattr(spec, "volume_max", 0) or 0) if spec else None,
                    "stops_level_points": int(getattr(spec, "stops_level_points", 0) or 0) if spec else None,
                    "freeze_level_points": int(getattr(spec, "freeze_level_points", 0) or 0) if spec else None,
                }
                if spec
                else {"symbol": symbol, "available": False}
            ),
            "proposed_env": (
                {
                    "MT5_LOGIN": "<the full login shown in your terminal for the account above>",
                    "MT5_SERVER": info.server if info else None,
                }
                if info
                else None
            ),
            "note": (
                "Confirm this is your intended DEMO account before updating "
                "var/secrets/demo_account.env. Do not paste passwords into chat or files."
            ),
        }
    finally:
        mt5.shutdown()


def main() -> int:
    report = build_report()
    out = ROOT / "var" / "reports" / "demo_account_capability.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    print(f"\nwritten: {out}")
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())