"""Audit a replay for a latched risk halt.

``run_backtest`` latches an equity-drawdown halt: once it fires, every later bar
is still iterated but can no longer enter. A sweep or comparison that reports
out-of-sample counts is therefore measuring only the period BEFORE the halt,
silently. ``halt_fraction`` says how much of the dataset was never measurable.

This script replays one strategy parameter set over the cached history and
prints the halt state, the blocked-reason counts, and the trade distribution by
quarter, so a "0 out-of-sample trades" result can be attributed to either the
strategy's gates or the risk halt.

Usage:
    .venv\\Scripts\\python scripts\\replay_halt_audit.py --touch 0.05 --obstacle 0 --reclaim 3
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.lab_research import load_bars_from_cache  # noqa: E402
from xauusd.research import run_backtest, split_chronological  # noqa: E402
from xauusd.strategies_lab import (  # noqa: E402
    TrendPullbackParams,
    default_registry,
)

UTC = timezone.utc
_SPEC = dict(
    symbol="XAUUSD", description="Gold", currency_profit="USD", digits=2,
    point="0.01", tick_size="0.01", tick_value="1.0", volume_step="0.01",
    volume_min="0.01", volume_max="100", stops_level_points=50,
    freeze_level_points=0, trade_allowed=True,
    discovered_at="2026-12-13T00:00:00+00:00",
)


def main() -> int:
    args = _parse_args()
    from xauusd.config import load_config
    from xauusd.domain import SymbolSpec

    bars = load_bars_from_cache()
    _train, holdout = split_chronological(bars, 0.2)
    cut = holdout[0].time
    config = load_config()

    params = TrendPullbackParams(
        touch_atr=args.touch, obstacle_atr=args.obstacle, reclaim_bars=args.reclaim
    )
    result = _replay(bars, config, SymbolSpec(**_SPEC), params, args.no_calendar,
                     args.simulate_review)

    print(f"params: touch={args.touch} obstacle={args.obstacle} reclaim={args.reclaim}")
    print(f"bars={len(bars)} oos_cut={cut.isoformat()} trades={len(result.trades)}")
    print()
    print(f"halted_at        : {result.halted_at}")
    print(f"halt_reason      : {result.halt_reason}")
    print(f"bars_after_halt  : {result.bars_after_halt}")
    print(f"halt_fraction    : {result.halt_fraction:.3f}")
    if result.halt_warning:
        print(f"halt_warning     : {result.halt_warning}")
    print(f"risk_reviews     : {len(result.risk_reviews)}")
    for r in result.risk_reviews[:12]:
        print(f"    review at {r['at']} from equity {r['equity']:.2f}")
    if result.review_warning:
        print(f"review_warning   : {result.review_warning}")
    print()
    print("blocked_counts:")
    for key, count in sorted(result.blocked_counts.items(), key=lambda kv: -kv[1]):
        print(f"  {key:28s} {count}")
    print()
    oos = [t for t in result.trades if t.entry_time >= cut]
    print(f"trades before cut: {len(result.trades) - len(oos)}   after cut: {len(oos)}")
    ins = [t for t in result.trades if t.entry_time < cut]
    for label, group in (("in-sample", ins), ("out-of-sample", oos)):
        if not group:
            print(f"{label}: no trades")
            continue
        nets = [t.net_pnl for t in group]
        wins = [x for x in nets if x > 0]
        losses = [x for x in nets if x < 0]
        gp, gl = sum(wins), -sum(losses)
        exp = sum(nets) / len(nets)
        median = sorted(nets)[len(nets) // 2]
        print(f"{label}: n={len(group)} net={sum(nets):+.2f} expectancy={exp:+.2f} "
              f"median={median:+.2f} winrate={100 * len(wins) / len(group):.1f}% "
              f"PF={(gp / gl) if gl > 0 else float('inf'):.2f}")
    quarters = Counter(t.entry_time.strftime("%Y-Q%q") if False else
                       f"{t.entry_time.year}-Q{(t.entry_time.month - 1) // 3 + 1}"
                       for t in result.trades)
    print("trades by quarter:")
    for key in sorted(quarters):
        marker = " <= OOS" if key >= cut.strftime("%Y-Q") + str((cut.month - 1) // 3 + 1) else ""
        print(f"  {key}: {quarters[key]}{marker}")
    print()
    print(f"ending_equity={result.ending_equity:.2f} max_drawdown={result.metrics['max_drawdown']:.2f}")
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--touch", type=float, default=0.10)
    parser.add_argument("--obstacle", type=float, default=0.6)
    parser.add_argument("--reclaim", type=int, default=6)
    parser.add_argument("--no-calendar", action="store_true",
                        help="pass an empty event list instead of None, mirroring a "
                             "sweep run whose calendar source failed (upper bound)")
    parser.add_argument("--simulate-review", action="store_true",
                        help="model the documented owner review at each halt so the whole "
                             "dataset is measurable; every review is reported below")
    return parser.parse_args()


def _replay(bars, config, spec, params, no_calendar: bool = False,
            simulate_review: bool = False):
    import xauusd.decision as decision_module

    generator = default_registry().get("trend-pullback-r2")[1]

    def _generate(snapshot, features):
        return generator(snapshot, features, params)

    original = decision_module.generate_candidate
    decision_module.generate_candidate = _generate
    try:
        return run_backtest(
            m15=list(bars), config=config, symbol_spec=spec, spread=0.40,
            starting_balance=10000.0, max_bars=16,
            commission_per_lot=Decimal("10"), dataset_version="halt-audit",
            events=[] if no_calendar else None,
            simulate_risk_review=simulate_review,
        )
    finally:
        decision_module.generate_candidate = original


if __name__ == "__main__":
    raise SystemExit(main())