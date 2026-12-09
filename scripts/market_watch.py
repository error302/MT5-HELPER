"""Live near-miss diagnostic: what the bot is waiting for, and how close.

Answers the operator's question directly - "I see potential trades and you
don't" - by reporting every gate of every watched strategy with its measured
state, instead of a bare NO SETUP.

Nothing here predicts. Every field is a measurement of a condition's current
state, and ``probability`` stays None.

Usage:
    .venv\\Scripts\\python scripts\\market_watch.py
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.data.calendar_source import load_live_calendar  # noqa: E402
from xauusd.data.mt5_feed import Mt5Feed, mask_login  # noqa: E402
from xauusd.domain import AccountMode, MarketSnapshot, SourceHealth, SourceStatus  # noqa: E402
from xauusd.features import build_features  # noqa: E402
from xauusd.near_miss import build_market_watch, summarise_watch  # noqa: E402


def main() -> int:
    from xauusd.config import load_config

    config = load_config(ROOT / "config" / "active.yaml")
    now = datetime.now(timezone.utc)
    feed = Mt5Feed.from_config(config, expected_mode=AccountMode.DEMO)
    feed.connect()
    try:
        symbol = feed.resolve_symbol("XAUUSD", config.symbol_map.get("XAUUSD"))
        spec = feed.get_symbol_spec(symbol)
        account = feed.get_account()
        quote = feed.get_quote(symbol)
        calendar_health, events = load_live_calendar(now=now, cache_dir=ROOT / "var" / "calendar")
        snapshot = MarketSnapshot(
            symbol=symbol, quote=quote,
            bars={"M15": feed.get_bars(symbol, "M15", 900),
                  "H1": feed.get_bars(symbol, "H1", 300),
                  "H4": feed.get_bars(symbol, "H4", 100)},
            symbol_spec=spec, account=account, source_health=[calendar_health], events=events,
            dataset_version=f"market-watch-{now:%Y%m%d}", snapshot_at=now,
        )
        features = build_features(snapshot)
        watch = build_market_watch(snapshot, features, config)
        out = summarise_watch(watch)

        out_path = ROOT / "var" / "reports" / "market_watch.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            __import__("json").dumps(out, indent=2), encoding="utf-8"
        )

        print(f"{now.isoformat()}  bid={quote.bid:.2f} ask={quote.ask:.2f} "
              f"spread={quote.ask - quote.bid:.2f}")
        print(f"account={mask_login(account.login)} ({account.server}) mode={account.mode.value}")
        print(f"calendar={calendar_health.status.name}")
        print(f"H1 bias={out['bias']}  regime={out['regime']}  ATR={out['atr']:.2f}  "
              f"EMA20={out['ema20']:.2f}")
        print()
        for s in out["strategies"]:
            verdict = "WOULD FIRE" if s["would_fire"] else (
                f"{s['gates_passed']}/{s['gates_total']} gates met"
            )
            print(f"{s['strategy']:20s} {verdict}  (side={s['side']})")
            for g in s["gates"]:
                mark = "ok  " if g["ok"] else "MISS"
                dist = (f"  [{g['distance_atr']:.2f} ATR away]" if g["distance_atr"] is not None else "")
                print(f"    {mark} {g['name']:18s} {g['detail']}{dist}")
        if out["closest"]:
            print()
            print(f"closest: {out['closest']}")
        print()
        print(f"written: {out_path}")
    finally:
        feed.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())