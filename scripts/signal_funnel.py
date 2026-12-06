"""Signal eligibility funnel (trade scarcity root-cause analysis).

Walks the cached broker bars exactly like the replay (point-in-time, bounded
causal window, FRED event schedule) and counts, per bar, the FIRST stage that
rejected it - mirroring decide()'s order:

    candles -> warmup -> calendar coverage -> event block -> strategy
            -> risk gates -> accepted

It also breaks results down by month and answers the holdout question: why did
the newest 20% period produce zero trades?

Usage:
    .venv\\Scripts\\python scripts/signal_funnel.py [--symbol XAUUSD] [--spread 0.40]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from scripts.run_research import load_bars_cache  # noqa: E402
from xauusd.config import load_config  # noqa: E402
from xauusd.decision import data_blockers  # noqa: E402
from xauusd.domain import AccountMode, SourceHealth, SourceStatus  # noqa: E402
from xauusd.features import InsufficientDataError, build_features  # noqa: E402
from xauusd.research import _account, _near_events, snapshot_at_index, split_chronological  # noqa: E402
from xauusd.risk import evaluate, event_blockers  # noqa: E402
from xauusd.strategy import generate_candidate  # noqa: E402

UTC = timezone.utc


def _high_fomc(events):
    from xauusd.domain import Importance

    high = [
        {"time": e.scheduled_utc, "title": e.title}
        for e in events
        if e.importance is Importance.HIGH and e.currency == "USD" and "FOMC" not in e.title.upper()
    ]
    fomc = [
        {"time": e.scheduled_utc, "title": e.title, "conference_time": e.scheduled_utc}
        for e in events
        if "FOMC" in e.title.upper()
    ]
    return high, fomc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--spread", type=float, default=0.40)
    ap.add_argument("--limit", type=int, default=0, help="debug: only the last N bars")
    args = ap.parse_args()

    config = load_config()
    bars, spec = load_bars_cache(args.symbol)
    if args.limit:
        bars = bars[-args.limit:]

    from datetime import datetime as _dt

    from xauusd.data.fred_calendar import (
        FredCalendarProvider,
        calendar_records_to_market_events,
        load_fred_key,
    )

    try:
        key = load_fred_key(ROOT / "var" / "secrets" / "fred.env")
        events = calendar_records_to_market_events(
            FredCalendarProvider(key, lookback_days=(bars[-1].time - bars[0].time).days + 30,
                                 lookahead_days=2, fetch_actuals=False).fetch(_dt.now(UTC))
        )
    except Exception as exc:
        print(f"BLOCKED: calendar unavailable: {exc}")
        return 2
    events.sort(key=lambda e: e.scheduled_utc)
    event_times = [e.scheduled_utc for e in events]
    print(f"{len(events)} calendar events over the dataset")

    first_reject: Counter[str] = Counter()
    monthly: dict[str, Counter[str]] = defaultdict(Counter)
    yearly: dict[str, Counter[str]] = defaultdict(Counter)
    holdout_start = split_chronological(bars, 0.2)[1][0].time
    holdout: Counter[str] = Counter()

    for i in range(len(bars)):
        bar = bars[i]
        close_time = bar.time + __import__("datetime").timedelta(minutes=15)
        month = bar.time.strftime("%Y-%m")
        year = bar.time.strftime("%Y")

        def record(stage: str) -> None:
            first_reject[stage] += 1
            monthly[month][stage] += 1
            yearly[year][stage] += 1
            if bar.time >= holdout_start:
                holdout[stage] += 1

        account = _account(1, 10000.0, 10000.0, AccountMode.DEMO, bar.time)
        snap = snapshot_at_index(
            m15=bars, index=i, spread=args.spread, account=account, symbol_spec=spec,
            dataset_version="funnel", events=[],
        )
        # calendar coverage is a data gate independent of event content
        coverage = [
            b for b in data_blockers(
                snap.model_copy(update={"source_health": [SourceHealth(name="calendar", status=SourceStatus.OK, last_success_utc=close_time)]}),
                now=close_time,
            )
            if b.startswith("GATE_EVENT_COVERAGE") or b.startswith("DATA_")
        ]
        if coverage:
            record(coverage[0].split(":")[0])
            continue

        high, fomc = _high_fomc(_near_events(events, event_times, close_time))
        ev_blocks = event_blockers(close_time, high_impact_events=high, fomc_events=fomc)
        if ev_blocks:
            record(ev_blocks[0].split(":")[0])
            continue

        try:
            features = build_features(snap)
        except InsufficientDataError:
            record("DATA_WARMUP_INSUFFICIENT")
            continue

        trace: dict[str, int] = {}
        candidate = generate_candidate(snap, features, trace)
        if candidate is None:
            record(next(iter(trace)) if trace else "strategy_unknown")
            continue

        decision = evaluate(snap, candidate, config, now=close_time)
        if decision.action.value in ("BUY", "SELL"):
            record("ACCEPTED")
        else:
            record(decision.blockers[0].split(":")[0] if decision.blockers else f"RISK_{decision.action.value}")

    total = len(bars)
    summary = {
        "bars": total,
        "spread": args.spread,
        "holdout_start": holdout_start.isoformat(),
        "first_rejection": first_reject.most_common(),
        "holdout_rejection": holdout.most_common(),
        "monthly": {m: dict(c) for m, c in sorted(monthly.items())},
        "yearly": {y: dict(c) for y, c in sorted(yearly.items())},
    }
    out = ROOT / "var" / "reports" / f"signal_funnel_spread{args.spread:.2f}.json"
    out.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"\nbars: {total}")
    print(f"{'stage':38s} bars")
    for stage, n in first_reject.most_common():
        print(f"{stage:38s} {n:7d}  {n / total:6.1%}")
    print(f"\nholdout (from {holdout_start.date()}):")
    for stage, n in holdout.most_common():
        print(f"  {stage:36s} {n}")
    print(f"\nwritten: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())