"""Probe broker XAUUSD tick history availability and quality (Priority 4).

Read-only. Attempts chunked copy_ticks_range over a recent window, audits the
result (coverage, missing intervals, duplicates, ordering, spreads, sessions),
stores it as compressed Parquet with a hashed manifest, and reports the
terminal history setting that may cap the M15 dataset.

Usage:
    .venv\\Scripts\\python scripts/probe_tick_history.py [--days 5]
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.data.mt5_feed import FeedError, Mt5Feed  # noqa: E402
from xauusd.data.ticks import audit_ticks, save_ticks, ticks_from_mt5  # noqa: E402

UTC = timezone.utc
CHUNK = timedelta(hours=6)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--symbol", default="XAUUSD")
    args = ap.parse_args()

    feed = Mt5Feed.from_config(load_config(), max_quote_age_seconds=5.0)
    try:
        feed.connect()
    except FeedError as exc:
        print(f"BLOCKED: terminal unavailable: {exc}")
        return 2

    try:
        broker_symbol = feed.resolve_symbol(args.symbol)
        mt5 = feed._module()  # same connected module; read-only calls only below

        # Terminal history cap: explains a 99,999-bar dataset.
        ti = mt5.terminal_info()
        maxbars = getattr(ti, "maxbars", None) if ti is not None else None
        print(f"terminal_info.maxbars = {maxbars}  (charts & history limit)")
        print(f"terminal_info.maxbars field value {99999} bars would indicate the cap" if maxbars else "")

        # Broker server-time offset, inferred from the newest closed M15 bar:
        # its close should be ~now in server time.
        now = datetime.now(UTC)
        recent = feed.get_bars(broker_symbol, "M15", 2)
        offset = timedelta(0)
        if recent:
            server_latest_close = recent[-1].time + timedelta(minutes=15)
            delta_min = round((server_latest_close - now).total_seconds() / 900) * 15
            offset = timedelta(minutes=delta_min)
            if abs(delta_min) > 240:
                offset = timedelta(0)
                print("WARNING: inferred server offset implausible; assuming UTC")
        print(f"assumed server timestamp offset: {offset}")

        start = now - timedelta(days=args.days)
        ticks = []
        cursor = start
        empty_chunks = 0
        while cursor < now:
            chunk_end = min(cursor + CHUNK, now)
            raw = mt5.copy_ticks_range(broker_symbol, int(cursor.timestamp()), int(chunk_end.timestamp()), mt5.COPY_TICKS_ALL)
            if raw is not None and len(raw):
                ticks.extend(ticks_from_mt5(raw, timestamp_offset=offset))
            else:
                empty_chunks += 1
            cursor = chunk_end
        print(f"chunks with no ticks: {empty_chunks}")

        if not ticks:
            print("BLOCKED: broker returned no tick history (retain conservative candle assumptions)")
            return 2

        audit = audit_ticks(ticks)
        print(audit)
        manifest = save_ticks(
            ticks, ROOT / "var" / "data" / f"ticks_{args.symbol}_probe.parquet",
            symbol=broker_symbol, source=f"mt5 copy_ticks_range {args.days}d",
        )
        print(f"saved {len(ticks)} ticks; manifest {manifest}")
        return 0
    finally:
        feed.disconnect()


if __name__ == "__main__":
    sys.exit(main())