"""Apply the promotion gates to already-computed per-strategy replay results.

Separating gate application from the replay matters: the replay over 100k bars
is expensive, while the gates (and any later refinement of them) should be
re-derivable in seconds from the recorded trades. Adding a gate never requires
re-running the research.

Reads var/reports/lab_<strategy>.json as written by scripts/run_lab_comparison.py
and writes var/reports/lab_comparison.json.

Usage:
    .venv\\Scripts\\python scripts\\build_lab_comparison.py [--results-dir var/reports]
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.lab_research import (  # noqa: E402
    compare_strategies,
    evaluate_verdict,
    outcome_from_result,
    write_comparison,
)

DEFAULT_SPREAD = 0.40
HOLDOUT_FRACTION = 0.2


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--results-dir", default=str(ROOT / "var" / "reports"))
    parser.add_argument("--spread", type=float, default=DEFAULT_SPREAD)
    args = parser.parse_args()

    results_dir = Path(args.results_dir)
    files = sorted(results_dir.glob("lab_*.json"))
    files = [f for f in files if f.name != "lab_comparison.json"]
    if not files:
        print(f"no lab_<strategy>.json results found in {results_dir}", file=sys.stderr)
        return 1

    outcomes = [
        outcome_from_result(f, spread=args.spread, holdout_fraction=HOLDOUT_FRACTION)
        for f in files
    ]
    comparison = compare_strategies(outcomes)
    path = write_comparison(comparison, results_dir / "lab_comparison.json")

    print(f"{'strategy':22s} {'trades':>7s} {'OOS':>6s} {'net':>10s} {'exp':>8s} {'2xcost':>8s} {'PF':>6s} {'verdict':>9s}")
    for o, v in sorted(comparison.outcomes_with_verdicts, key=lambda kv: -kv[0].expectancy):
        pf = (o.gross_profit / o.gross_loss) if o.gross_loss > 0 else float("nan")
        two = o.expectancy_double_cost
        print(
            f"{o.strategy:22s} {o.trades:7d} {o.holdout_trades:6d} {o.net:10.2f} {o.expectancy:8.2f} "
            f"{('%.2f' % two) if two is not None else 'n/a':>8s} {pf:6.2f} {v['verdict']:>9s}"
        )
    print()
    print("selection bias:", json.dumps(comparison.selection_bias, indent=2))
    print(f"\nwritten: {path} (gates applied at {datetime.now().astimezone().isoformat()})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())