"""Run the full multi-strategy laboratory comparison over cached broker data.

Replays every registered lab strategy over the 4.22 years of cached XAUUSD
M15 bars with the same risk engine and event gates, then writes the
comparison table (with promotion gates and selection-bias haircut) to
var/reports/lab_comparison.json.

Usage:
    .venv\\Scripts\\python scripts\\run_lab_comparison.py
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.config import load_config  # noqa: E402
from xauusd.domain import SymbolSpec  # noqa: E402
from xauusd.lab_research import (  # noqa: E402
    compare_strategies,
    load_bars_from_cache,
    load_events_for_replay,
    run_strategy_research,
    write_comparison,
)
from xauusd.strategies_lab import default_registry  # noqa: E402


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--strategies", nargs="*", default=None,
        help="subset of registered strategies to replay (default: all)",
    )
    parser.add_argument(
        "--max-bars", type=int, default=0,
        help="replay only the first N bars (0 = all). Disclosed in the output.",
    )
    parser.add_argument(
        "--out", default="lab_comparison.json",
        help="report file name under var/reports (default: lab_comparison.json)",
    )
    parser.add_argument(
        "--config", default="config/default.yaml",
        help="risk/session profile to replay under (use config/active.yaml for the live profile)",
    )
    parser.add_argument(
        "--simulate-review", action="store_true",
        help="model the documented owner review at each drawdown halt so the whole "
             "dataset is measurable. Every assumed review is written into the report. "
             "The default (off) keeps the live latch and measures only the pre-halt period.",
    )
    parser.add_argument(
        "--no-calendar", action="store_true",
        help="replay with NO event gates. Requires --ack-no-calendar. A calendar outage "
             "must never silently mean 'no news', so this is opt-in, opt-in twice, and "
             "every produced figure is an upper bound.",
    )
    parser.add_argument(
        "--ack-no-calendar", action="store_true",
        help="acknowledge that a run with --no-calendar has its event gates disabled",
    )
    args = parser.parse_args()
    if args.no_calendar and not args.ack_no_calendar:
        parser.error("--no-calendar disables every news/event gate; pass "
                     "--ack-no-calendar to accept that the result is an upper bound")

    print("loading cached bars and calendar...", flush=True)
    bars = load_bars_from_cache()
    if args.no_calendar:
        events = []
        print(
            "EVENT GATES DISABLED BY OPERATOR CHOICE: no news/event blocking is applied, "
            "so these figures admit MORE trades than live would allow and are an upper "
            "bound. The research calendar source is currently failing.", flush=True,
        )
    else:
        events = load_events_for_replay()
    if args.max_bars:
        bars = bars[: args.max_bars]
        print(f"NOTE: --max-bars {args.max_bars}: replaying a SUBSAMPLE of {len(bars)} bars", flush=True)
    spec = SymbolSpec(**_SPEC)
    config = load_config(args.config)
    print(f"profile: {args.config} (strategy label: {config.strategy_version})", flush=True)
    strategies = args.strategies or sorted(s.name for s in default_registry().all())
    print(f"bars={len(bars)} events={len(events)} strategies={strategies}", flush=True)

    results = run_strategy_research(
        strategies=strategies,
        m15=bars,
        spec=spec,
        config=config,
        events=events,
        max_bars=16,
        spread=config_dflt_spread(),
        starting_equity=10000.0,
        workdir=ROOT / "var" / "reports",
        simulate_risk_review=args.simulate_review,
        progress=lambda done, total, name: print(
            f"[{done}/{total}] replaying {name} ...", flush=True
        ),
    )
    if args.simulate_review:
        total_reviews = sum(len(r.risk_reviews) for r in results.values())
        print(
            f"ASSUMPTION DISCLOSURE: {total_reviews} owner review(s) were ASSUMED across "
            f"{len(results)} strategies to release the drawdown halt. Live trading keeps "
            "the latch until a real review happens. The figures below cover the whole "
            "dataset only because of that assumption.", flush=True,
        )
    stalled = [o for o in results.values() if o.halt_fraction > 0.5 and not o.risk_reviews]
    if stalled:
        print(
            f"WARNING: {len(stalled)} strateg(ies) could not enter on more than half the "
            f"dataset (latched {', '.join(sorted({o.halt_reason or 'halt' for o in stalled}))}); "
            "their out-of-sample counts are not evidence about the full period.",
            flush=True,
        )
    comparison = compare_strategies(list(results.values()))
    path = write_comparison(comparison, ROOT / "var" / "reports" / args.out)
    print(f"written: {path}", flush=True)
    print(json.dumps(comparison.selection_bias, indent=2), flush=True)
    for outcome, verdict in comparison.outcomes_with_verdicts:
        print(
            f"{outcome.strategy:20s} trades={outcome.trades:4d} holdout={outcome.holdout_trades:4d} "
            f"net={outcome.net:9.2f} exp={outcome.expectancy:8.2f} pf="
            f"{(outcome.gross_profit / outcome.gross_loss) if outcome.gross_loss > 0 else float('nan'):6.2f} "
            f"dd={outcome.max_drawdown:8.2f} stalled={outcome.halt_fraction:5.1%} "
            f"reviews={len(outcome.risk_reviews)} -> {verdict['verdict']}",
            flush=True,
        )
    return 0


_SPEC = dict(
    symbol="XAUUSD",
    description="Gold vs US Dollar",
    currency_profit="USD",
    digits=2,
    point="0.01",
    tick_size="0.01",
    tick_value="1.0",
    volume_step="0.01",
    volume_min="0.01",
    volume_max="100",
    stops_level_points=50,
    freeze_level_points=0,
    trade_allowed=True,
    discovered_at="2026-12-13T00:00:00+00:00",
)


def config_dflt_spread() -> float:
    return 0.40


if __name__ == "__main__":
    raise SystemExit(main())