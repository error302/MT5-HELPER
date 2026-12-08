"""Read-only explanation of why the configured strategy is (not) triggering.

Prints the live H1 bias, the M15 pullback/reclaim state and whether the active
strategy produced a candidate on the latest closed bar. It sends nothing and
changes no risk state.

Usage:
    .venv\\Scripts\\python scripts/diagnose_strategy.py
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from dotenv import dotenv_values  # noqa: E402

from xauusd.config import load_config  # noqa: E402
from xauusd.data.mt5_feed import Mt5Feed  # noqa: E402
from xauusd.data.terminal import discover_terminal_path  # noqa: E402
from xauusd.domain import AccountMode, MarketSnapshot  # noqa: E402
from xauusd.features import build_features  # noqa: E402
from xauusd.strategy import STRATEGY_VERSION, generate_candidate  # noqa: E402
from xauusd.strategy_dispatch import candidate_generator  # noqa: E402

CONFIG = ROOT / "config" / "active.yaml"


def main() -> int:
    creds = dotenv_values(ROOT / "var/secrets/demo_account.env")
    login = str(creds.get("MT5_LOGIN") or "")
    if not login.isdigit():
        raise SystemExit("MT5_LOGIN missing from var/secrets/demo_account.env")
    cfg = load_config(CONFIG)
    feed = Mt5Feed(
        expected_login=int(login),
        expected_mode=AccountMode.DEMO,
        terminal_path=discover_terminal_path(),
        timestamp_offset_minutes=cfg.broker_timestamp_offset_minutes,
    )
    try:
        feed.connect()
        symbol = cfg.symbol_map["XAUUSD"]
        bars = {tf: feed.get_bars(symbol, tf, 240) for tf in ("M15", "H1")}
        spec = feed.get_symbol_spec(symbol)
        account = feed.get_account()
        quote = feed.get_quote(symbol)
        now = datetime.now(timezone.utc)
        snap = MarketSnapshot(
            symbol=symbol, quote=quote, bars=bars, symbol_spec=spec, account=account,
            source_health=[], events=[], dataset_version="diagnostic-only", snapshot_at=now,
        )
        features = build_features(snap)
        m15, h1 = features["m15"], features["h1"]
        previous, last = m15["bars"][-2:]
        e20 = m15["last_ema20"]
        generator = candidate_generator(cfg)
        candidate = (generator or generate_candidate)(snap, features)
        out = {
            "generated_at_utc": now.isoformat(),
            "purpose": "Structural diagnostics only; no order and no risk approval",
            "configured_strategy": cfg.strategy_version,
            "server": account.server,
            "account_mode": account.mode.value,
            "quote": {"bid": quote.bid, "ask": quote.ask, "spread": round(quote.ask - quote.bid, 4)},
            "h1": {
                "bar_utc": h1["bars"][-1].time.isoformat(),
                "close": h1["bars"][-1].close,
                "ema20": float(h1["ema20"][-1]),
                "ema50": float(h1["ema50"][-1]),
                "ema50_slope_3": float(h1["ema50"][-1] - h1["ema50"][-4]),
                "regime": h1["regime"],
            },
            "m15": {
                "bar_utc": last.time.isoformat(),
                "close": last.close,
                "ema20": float(e20),
                "atr": float(m15["last_atr"]),
                "buy_window": {
                    "pulled_back_to_ema": bool(last.low <= e20),
                    "closed_above_ema": bool(last.close > e20),
                    "closed_above_previous_close": bool(last.close > previous.close),
                },
                "sell_window": {
                    "pulled_back_to_ema": bool(last.high >= e20),
                    "closed_below_ema": bool(last.close < e20),
                    "closed_below_previous_close": bool(last.close < previous.close),
                },
            },
            "candidate_present": candidate is not None,
            "candidate": json.loads(candidate.model_dump_json()) if candidate else None,
        }
        print(json.dumps(out, indent=2))
    finally:
        feed.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
