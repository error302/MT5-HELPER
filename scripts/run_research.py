"""Task 6 research runner: fetch (or reuse) broker history and run the
chronological replay.

Read-only. Attempts >=3 years of M15 history, caches it as Parquet with a
hashed manifest (so replay results are reproducible offline), reserves the
newest 20% as an untouched holdout, and writes labelled reports under
``var/reports/``. Nothing is purchased and no orders are ever placed.

Usage:
    .venv\\Scripts\\python scripts/run_research.py --years 3 --fred-calendar
    .venv\\Scripts\\python scripts/run_research.py --from-cache --fred-calendar
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.config import load_config  # noqa: E402
from xauusd.data.mt5_feed import FeedError, Mt5Feed  # noqa: E402
from xauusd.domain import AccountMode, Bar, SymbolSpec  # noqa: E402
from xauusd.research import compute_metrics, run_backtest, split_chronological, write_report  # noqa: E402

UTC = timezone.utc
DATA_DIR = ROOT / "var" / "data"


def _cache_paths(symbol: str) -> tuple[Path, Path]:
    return DATA_DIR / f"broker_M15_{symbol}.parquet", DATA_DIR / f"broker_M15_{symbol}.manifest.json"


def save_bars_cache(symbol: str, bars: list[Bar], spec: SymbolSpec) -> Path:
    """Persist bars + spec with a content hash so replay is reproducible offline."""
    import pandas as pd

    parquet, manifest_path = _cache_paths(symbol)
    parquet.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(
        [
            {
                "time": b.time,
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "tick_volume": b.tick_volume,
            }
            for b in bars
        ]
    )
    df.to_parquet(parquet, index=False)
    digest = hashlib.sha256(parquet.read_bytes()).hexdigest()
    manifest = {
        "symbol": symbol,
        "broker_symbol": spec.symbol,
        "bars": len(bars),
        "first": bars[0].time.isoformat(),
        "last": bars[-1].time.isoformat(),
        "sha256": digest,
        "saved_at_utc": datetime.now(UTC).isoformat(),
        "spec": json.loads(spec.model_dump_json()),
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest_path


def load_bars_cache(symbol: str) -> tuple[list[Bar], SymbolSpec]:
    import pandas as pd

    parquet, manifest_path = _cache_paths(symbol)
    if not parquet.exists() or not manifest_path.exists():
        raise SystemExit(f"no cached bars for {symbol}; run once without --from-cache")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    digest = hashlib.sha256(parquet.read_bytes()).hexdigest()
    if digest != manifest["sha256"]:
        raise SystemExit("cached bars changed since the manifest was written; refusing to replay")
    spec = SymbolSpec.model_validate(manifest["spec"])
    df = pd.read_parquet(parquet)
    bars = [
        Bar(
            symbol=spec.symbol,
            timeframe="M15",
            time=row.time.to_pydatetime(),
            open=float(row.open),
            high=float(row.high),
            low=float(row.low),
            close=float(row.close),
            tick_volume=int(row.tick_volume),
            closed=True,
        )
        for row in df.itertuples()
    ]
    print(f"loaded {len(bars)} cached M15 bars ({manifest['first']} .. {manifest['last']}, sha256 {digest[:12]})")
    return bars, spec


def fetch_bars(symbol: str, years: float) -> tuple[list[Bar], SymbolSpec]:
    feed = Mt5Feed.from_config(load_config(), expected_mode=AccountMode.DEMO)
    try:
        feed.connect()
    except FeedError as exc:
        raise SystemExit(f"BLOCKED: terminal unavailable: {exc}") from exc
    try:
        broker_symbol = feed.resolve_symbol(symbol, load_config().symbol_map.get(symbol))
        spec = feed.get_symbol_spec(broker_symbol)
        target = int(years * 365 * 24 * 4)
        chunk = 40000
        bars: list[Bar] = []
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
            raise SystemExit("BLOCKED: broker returned no M15 history")
        return bars, spec
    finally:
        feed.disconnect()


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
    ap.add_argument("--from-cache", action="store_true", help="replay cached bars; never touches MT5")
    ap.add_argument("--fetch-only", action="store_true", help="fetch and cache bars, then stop (no replay)")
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
    if args.from_cache:
        bars, spec = load_bars_cache(args.symbol)
    else:
        bars, spec = fetch_bars(args.symbol, args.years)
        print(f"fetched {len(bars)} M15 bars: {bars[0].time} .. {bars[-1].time}")
        manifest = save_bars_cache(args.symbol, bars, spec)
        print(f"cached bars + manifest: {manifest}")
        if args.fetch_only:
            return 0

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
        records = provider.fetch(datetime.now(UTC))
        events = calendar_records_to_market_events(records)
        calendar_label = f"fred-calendar({len(events)} events)"

    def progress(done: int, total: int) -> None:
        print(f"replay {done}/{total} bars ({done / total:.0%})", flush=True)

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
        progress=progress,
    )
    train_trades, holdout_trades = _partition(result.trades, cut_time)

    out_dir = ROOT / "var" / "reports"
    # Configuration-specific names: a stress run must never overwrite the
    # baseline report (spread and calendar are part of the dataset identity).
    suffix = f"spread{args.spread:.2f}"
    if args.fred_calendar:
        suffix += "-fred"
    elif args.synthetic_calendar:
        suffix += "-synthetic-calendar"
    else:
        suffix += "-no-calendar"
    write_report(result, out_dir / f"validation_report_full_{suffix}.json", label=f"historical-full {suffix}")
    write_report(
        result, out_dir / f"validation_report_train_{suffix}.json", label="historical-train-is-slice-of-full"
    )

    summary = {
        "config": suffix,
        "coverage_years": round(coverage_years, 2),
        "bars": len(bars),
        "calendar": calendar_label,
        "holdout_start": cut_time.isoformat(),
        "full": result.metrics,
        "train": compute_metrics(train_trades, result.starting_equity, result.ending_equity),
        "holdout": compute_metrics(holdout_trades, result.starting_equity, result.ending_equity),
        "blocked_counts": result.blocked_counts,
    }
    (out_dir / f"validation_summary_{suffix}.json").write_text(
        json.dumps(summary, indent=2, default=str), encoding="utf-8"
    )
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())