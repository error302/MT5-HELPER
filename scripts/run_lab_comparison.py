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
    args = parser.parse_args()

    print("loading cached bars and calendar...", flush=True)
    bars = load_bars_from_cache()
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
        progress=lambda done, total, name: print(
            f"[{done}/{total}] replaying {name} ...", flush=True
        ),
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
            f"dd={outcome.max_drawdown:8.2f} -> {verdict['verdict']}",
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