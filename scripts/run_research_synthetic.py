"""Generate a SYNTHETIC validation report artifact (PLAN.md Task 6).

Demonstrates the replay harness end-to-end on deterministic synthetic data when
broker history is unavailable. The output is labelled ``synthetic`` and must not
be read as historical or live evidence.

Usage:
    .venv\\Scripts\\python scripts/run_research_synthetic.py
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.config import load_config  # noqa: E402
from xauusd.domain import SymbolSpec  # noqa: E402
from xauusd.research import compute_metrics, run_backtest, split_chronological, write_report  # noqa: E402
from xauusd.synthetic import T0, synthetic_bull_with_signal  # noqa: E402


def make_spec() -> SymbolSpec:
    return SymbolSpec(
        symbol="XAUUSD", description="synthetic", currency_profit="USD", digits=2,
        point=Decimal("0.01"), tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
        stops_level_points=0, freeze_level_points=0, trade_allowed=True, discovered_at=T0,
    )


def main() -> int:
    config = load_config()
    bars = synthetic_bull_with_signal()
    result = run_backtest(
        m15=bars, config=config, symbol_spec=make_spec(),
        spread=0.02, starting_balance=10000.0, dataset_version="synthetic-demo",
        synthetic_calendar=True,
    )
    train_bars, holdout_bars = split_chronological(bars, 0.2)
    cut = holdout_bars[0].time
    train = [t for t in result.trades if t.entry_time < cut]
    holdout = [t for t in result.trades if t.entry_time >= cut]

    out = Path("var/reports/validation_report_synthetic.json")
    write_report(result, out, label="SYNTHETIC-demo-not-evidence")
    summary = {
        "label": "SYNTHETIC (not evidence)",
        "bars": len(bars),
        "full": result.metrics,
        "train": compute_metrics(train, result.starting_equity, result.ending_equity),
        "holdout": compute_metrics(holdout, result.starting_equity, result.ending_equity),
        "blocked_counts": result.blocked_counts,
    }
    Path("var/reports/validation_summary_synthetic.json").write_text(
        json.dumps(summary, indent=2, default=str), encoding="utf-8"
    )
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
