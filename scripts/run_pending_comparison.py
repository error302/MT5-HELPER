"""Market vs limit vs stop entries on real daily setups.

The owner's hypothesis: there are potential trades every day, and the bot should
place limit/stop orders rather than only chasing market entries. That is a
measurable claim, so measure it:

- same candidates, same stops, same targets, same costs
- MARKET fills at the next bar open
- LIMIT rests below the signal (BUY) / above it (SELL)
- STOP rests above the signal (BUY) / below it (SELL), only filling on a break

Fill rate, expectancy, median R and win rate are compared, so a better fill price
can be weighed against the fills that never happen.

Usage:
    .venv\\Scripts\\python scripts\\run_pending_comparison.py --bars 20000
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.config import load_config  # noqa: E402
from xauusd.domain import SymbolSpec  # noqa: E402
from xauusd.lab_research import load_bars_from_cache  # noqa: E402

UTC = timezone.utc
SPEC = dict(
    symbol="XAUUSD", description="Gold", currency_profit="USD", digits=2,
    point="0.01", tick_size="0.01", tick_value="1.0", volume_step="0.01",
    volume_min="0.01", volume_max="100", stops_level_points=50,
    freeze_level_points=0, trade_allowed=True,
    discovered_at="2026-12-13T00:00:00+00:00",
)


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", type=int, default=20000, help="trailing bar count (subsample)")
    ap.add_argument("--strategy", default="ob-fvg")
    args = ap.parse_args()

    all_bars = load_bars_from_cache()
    bars = list(all_bars[-args.bars:])
    print(f"using the last {len(bars)} bars ({bars[0].time.date()} .. {bars[-1].time.date()})", flush=True)

    from xauusd.strategies_lab import default_registry

    registry = default_registry()
    entry, generator = registry.get(args.strategy)
    config = load_config()
    spec = SymbolSpec(**SPEC)

    import xauusd.research as research
    from xauusd.features import InsufficientDataError, build_features

    candidates: list[dict] = []
    h1_agg = research._PrefixAggregator(bars, "H1", 60)
    h4_agg = research._PrefixAggregator(bars, "H4", 240)

    print("collecting candidates...", flush=True)
    warmup_skipped = 0
    for i in range(len(bars)):
        snap = research.snapshot_at_index(
            m15=bars, index=i, spread=0.40,
            account=research._account(1, 10000.0, 10000.0, research.AccountMode.DEMO, bars[i].time),
            symbol_spec=spec, dataset_version="pending-study",
            synthetic_calendar=None, events=[],
            h1_aggregator=h1_agg, h4_aggregator=h4_agg,
        )
        features = None
        try:
            features = build_features(snap)
        except InsufficientDataError:
            warmup_skipped += 1
            continue
        cand = generator(snap, features, entry.params)
        if cand is None:
            continue
        when = cand.created_at
        expiry = when + timedelta(hours=1)
        # LIMIT rests a discount away from the signal; STOP rests beyond it.
        atr = cand.atr
        side = cand.side.value
        sign = 1 if side == "BUY" else -1
        candidates.append({
            "side": side, "entry": cand.entry, "stop": cand.stop, "target": cand.target,
            "time": when, "expiry": expiry,
            "limit_level": cand.entry - sign * 0.5 * atr,
            "stop_level": cand.entry + sign * 0.25 * atr,
        })

    print(f"candidates collected: {len(candidates)} "
          f"(~{len(candidates) / max(1, (bars[-1].time - bars[0].time).days):.1f}/day)", flush=True)

    from xauusd.pending_entries import compare_entry_styles

    comparison = compare_entry_styles(candidates=candidates, bars=bars, spread=0.40)
    print()
    print(f"{'style':8s} {'cands':>7s} {'filled':>7s} {'fill%':>7s} {'net':>10s} {'exp':>8s} {'medR':>7s} {'win%':>6s}")
    for style, s in comparison.items():
        print(
            f"{style:8s} {s['candidates']:7d} {s['filled']:7d} "
            f"{(s['fill_rate'] or 0) * 100:6.1f}% {s['net']:10.2f} "
            f"{str(s['expectancy']):>8s} {str(s['median_r']):>7s} "
            f"{(s['win_rate'] or 0) * 100:5.1f}%"
        )

    out = ROOT / "var" / "reports" / "pending_entry_comparison.json"
    payload = {
        "label": (
            "pending vs market entry comparison over a trailing subsample. "
            "Exploratory; not an achievable account return (no risk caps applied)."
        ),
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "strategy": args.strategy,
        "bars": len(bars),
        "span": [bars[0].time.isoformat(), bars[-1].time.isoformat()],
        "candidates": len(candidates),
        "results": comparison,
        "note": (
            "Identical candidates, stops, targets and costs; only the entry style "
            "differs. A higher fill price must be weighed against the fills that "
            "never happen."
        ),
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nwritten: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())