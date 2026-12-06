"""Run the market-behavior and sniper-entry studies over cached broker bars.

Produces the exploratory research artifacts under var/reports/:
- behavior_report.json  : session/day-of-week returns, volatility clustering,
                           breakout continuation, false breakouts,
                           retracement depth
- sniper_research.json  : hourly-cadence candidate scan with forward
                           excursion measurement

Both are labeled exploratory. Nothing here is a demonstrated edge.

Usage:
    .venv\\Scripts\\python scripts\\run_behavior_study.py
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.lab_research import load_bars_from_cache  # noqa: E402
from xauusd.market_behavior import (  # noqa: E402
    breakout_continuation,
    false_breakout_rate,
    retracement_depths,
    session_drift_stability,
    session_returns,
    volatility_clustering,
    write_behaviour_report,
)
from xauusd.sniper_research import run_sniper_study, write_sniper_report  # noqa: E402


def main() -> int:
    print("loading cached bars...", flush=True)
    bars = load_bars_from_cache()
    print(f"bars={len(bars)} span={bars[0].time}..{bars[-1].time}", flush=True)

    studies = [
        session_returns(bars),
        session_drift_stability(bars, session="asia"),
        volatility_clustering(bars, window=96),
        breakout_continuation(bars, lookback=48, horizon=16),
        false_breakout_rate(bars, lookback=48, horizon=16),
        retracement_depths(bars, swing_window=16),
    ]
    for s in studies:
        print(
            f"{s.name:26s} n={s.sample_size:6d} "
            + " ".join(f"{k}={v:.4g}" for k, v in list(s.stats.items())[:3] if isinstance(v, float)),
            flush=True,
        )
        for w in s.warnings:
            print(f"    warning: {w}", flush=True)
    behavior_path = write_behaviour_report(studies, ROOT / "var" / "reports" / "behavior_report.json")
    print(f"written: {behavior_path}", flush=True)

    scan = run_sniper_study(
        m15=bars,
        symbol="XAUUSD",
        horizon=16,
        now=datetime.now(timezone.utc),
        cache=ROOT / "var" / "reports" / "sniper_research.json",
    )
    print(f"sniper candidates={scan['candidates']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())