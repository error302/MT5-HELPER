"""Run the replay demonstration over cached broker bars (offline).

Usage:
    .venv\\Scripts\\python scripts/run_replay_demo.py [--start 240] [--limit 400]

Writes var/reports/replay_demo.html (self-contained, labelled HISTORICAL
SIMULATION) and does not touch MT5 or place any order.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from scripts.run_research import load_bars_cache  # noqa: E402
from xauusd.config import load_config  # noqa: E402
from xauusd.demo_replay import run_replay_demo, write_demo_html  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--start", type=int, default=900)
    ap.add_argument("--limit", type=int, default=400)
    ap.add_argument("--spread", type=float, default=0.40)
    args = ap.parse_args()

    bars, spec = load_bars_cache(args.symbol)
    result = run_replay_demo(
        m15=bars,
        config=load_config(),
        symbol_spec=spec,
        journal_path=ROOT / "var" / "journal" / "replay_demo.sqlite",
        start_index=args.start,
        limit=args.limit,
        spread=args.spread,
    )
    out = write_demo_html(result, ROOT / "var" / "reports" / "replay_demo.html")
    acted = [s for s in result.steps if s["submitted"] or s["exit_action"]]
    print(f"replayed {result.bars} bars, {len(acted)} acting steps, {len(result.closed)} broker resolutions")
    print(f"view: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())