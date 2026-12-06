"""Like-for-like cost stress on the SAVED trades (no re-run needed).

The 0.80-spread replay is NOT a like-for-like stress: a wider spread changes
entry, stop and target derivation, so it selects a different trade set
(15 vs 37 trades). This script keeps the SAME trades and simply charges each
one an extra 0.40 spread per round trip, which is the fair cost-sensitivity
test.

Usage:
    .venv\\Scripts\\python scripts/stress_saved_trades.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

EXTRA_SPREAD = 0.40   # default replay spread 0.40 -> effectively 0.80
CVU = 100.0          # XAUUSD contract value per price unit (tick 0.01, value 1.0)


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--report", default=str(ROOT / "var" / "reports" / "validation_report_full_spread0.40-fred.json"))
    ap.add_argument("--out", default=str(ROOT / "var" / "reports" / "validation_cost_stress.json"))
    args = ap.parse_args()
    report = Path(args.report)
    if not report.exists():
        print(f"missing {report}; run the baseline replay first")
        return 2
    trades = json.loads(report.read_text(encoding="utf-8"))["trades"]
    if not trades:
        print("no trades to stress")
        return 2
    base_nets = [float(t["net_pnl"]) for t in trades]
    stressed = [n - EXTRA_SPREAD * CVU * float(t["lots"]) for t, n in zip(trades, base_nets)]
    wins = [x for x in stressed if x > 0]
    losses = [x for x in stressed if x < 0]

    summary = {
        "trades": len(trades),
        "base_net": round(sum(base_nets), 2),
        "base_expectancy": round(sum(base_nets) / len(base_nets), 2),
        "stressed_net": round(sum(stressed), 2),
        "stressed_expectancy": round(sum(stressed) / len(stressed), 2),
        "stressed_win_rate": round(len(wins) / len(stressed), 4),
        "stressed_profit_factor": round(sum(wins) / -sum(losses), 3) if losses else None,
        "extra_spread_per_round_trip": EXTRA_SPREAD,
        "note": "same trades, cost inflated only - the fair stress test",
    }
    Path(args.out).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())