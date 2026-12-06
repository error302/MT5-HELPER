"""Task 6 research runner: fetch broker history and run the chronological replay.

Read-only. Attempts >=3 years of M15 history, reserves the newest 20% as an
untouched holdout (partitioned by trade time so warmup bars remain available),
and writes labelled reports under ``var/reports/``. Nothing is purchased and no
orders are ever placed.

Usage:
    .venv\\Scripts\\python scripts/run_research.py --years 3
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.config import load_config  # noqa: E402
from xauusd.data.mt5_feed import FeedError, Mt5Feed  # noqa: E402
from xauusd.domain import AccountMode  # noqa: E402
from xauusd.research import compute_metrics, run_backtest, split_chronological, write_report  # noqa: E402

UTC = timezone.utc


def _partition(trades, cut_time):
    train = [t for t in trades if t.entry_time < cut_time]
    holdout = [t for t in trades if t.entry_time >= cut_time]
    return train, holdout


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=float, default=3.0)
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--spread", type=float, default=0.40)
    ap.add_argument("--holdout", type=float, default=0.2)
    ap.add_argument(
        "--synthetic-calendar",
        action="store_true",
        help="research only: empty SYNTHETIC calendar (no news protection); results are labelled accordingly",
    )
    ap.add_argument(
        "--fred-calendar",
        action="store_true",
        help="use the real FRED release schedule (point-in-time) for event gating; key read from var/secrets/fred.env",
    )
    args = ap.parse_args()
    if args.synthetic_calendar and args.fred_calendar:
        ap.error("--synthetic-calendar and --fred-calendar are mutually exclusive")

    config = load_config()
    feed = Mt5Feed(expected_mode=AccountMode.DEMO)
    try:
        feed.connect()
    except FeedError as exc:
        print(f"BLOCKED: terminal unavailable: {exc}")
        return 2

    try:
        broker_symbol = feed.resolve_symbol(args.symbol, config.symbol_map.get(args.symbol))
        spec = feed.get_symbol_spec(broker_symbol)
        target = int(args.years * 365 * 24 * 4)
        chunk = 40000
        bars: list = []
        start = 0
        while len(bars) < target:
            want = min(chunk, target - len(bars))
            part = feed.get_bars(broker_symbol, "M15", want, start=start)
            if not part:
                break
            bars = part + bars
            start += len(part)
            if len(part) < want:
                break  # broker history exhausted
        if not bars:
            print("BLOCKED: broker returned no M15 history")
            return 2
        print(f"fetched {len(bars)} M15 bars: {bars[0].time} .. {bars[-1].time}")

        train_bars, holdout_bars = split_chronological(bars, args.holdout)
        cut_time = holdout_bars[0].time
        coverage_years = (bars[-1].time - bars[0].time).days / 365.25

        events = None
        calendar_label = "no-calendar"
        if args.fred_calendar:
            from xauusd.data.fred_calendar import (
                FredCalendarProvider,
                calendar_records_to_market_events,
                load_fred_key,
            )

            key = load_fred_key(ROOT / "var" / "secrets" / "fred.env")
            span_days = (bars[-1].time - bars[0].time).days + 30
            provider = FredCalendarProvider(
                key,
                lookback_days=span_days,
                lookahead_days=2,
                fetch_actuals=False,  # the entry gate needs the schedule only
            )
            records = provider.fetch(datetime.now(timezone.utc))
            events = calendar_records_to_market_events(records)
            calendar_label = f"fred-calendar({len(events)} events)"

        result = run_backtest(
            m15=bars,
            config=config,
            symbol_spec=spec,
            spread=args.spread,
            commission_per_lot=Decimal("10"),
            swap_per_lot_per_bar=Decimal("0"),
            dataset_version=(
                f"synthetic-calendar broker-M15-{len(bars)}"
                if args.synthetic_calendar
                else f"{calendar_label} broker-M15-{len(bars)}"
            ),
            synthetic_calendar=args.synthetic_calendar,
            events=events,
        )
        train_trades, holdout_trades = _partition(result.trades, cut_time)

        out_dir = Path("var/reports")
        write_report(result, out_dir / "validation_report_full.json", label="historical-full")
        write_report(
            result, out_dir / "validation_report_train.json", label="historical-train-is-slice-of-full"
        )

        summary = {
            "coverage_years": round(coverage_years, 2),
            "bars": len(bars),
            "holdout_start": cut_time.isoformat(),
            "full": result.metrics,
            "train": compute_metrics(train_trades, result.starting_equity, result.ending_equity),
            "holdout": compute_metrics(holdout_trades, result.starting_equity, result.ending_equity),
            "blocked_counts": result.blocked_counts,
        }
        (out_dir / "validation_summary.json").write_text(
            json.dumps(summary, indent=2, default=str), encoding="utf-8"
        )
        print(json.dumps(summary, indent=2, default=str))
        return 0
    finally:
        feed.disconnect()


if __name__ == "__main__":
    sys.exit(main())
