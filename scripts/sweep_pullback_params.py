"""Parameter sensitivity sweep for trend-pullback-r2.

The rules were tight because the tolerances were chosen by feel, not measured.
Rather than loosen a guardrail to make the bot look busier, this sweeps the
parameter space over the cached 99,999 bars and reports how fire-rate and
out-of-sample expectancy move with each tolerance.

That converts an argument about parameter values into evidence. Nothing here
weakens the promotion gate: a strategy that fires more often is still blocked
from executing unless it passes promotion.

Each cell is written to disk as soon as it finishes, and rows are skipped when
``--resume`` is given, so a run that is interrupted keeps its evidence and a
batch can be continued in a later shell invocation.

Usage:
    .venv\\Scripts\\python scripts\\sweep_pullback_params.py --resume

Both disclosures are mandatory in spirit: pass ``--simulate-review`` so the
drawdown halt does not silently freeze each cell after the first 5% pullback
(96.9% of the dataset was untradeable in that state), and be aware that a
failing calendar source means the event gates are off, making every figure an
upper bound. Each cell records its own halt and review counts in the report.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import time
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

GRID_TOUCH = (0.05, 0.10, 0.25)
GRID_OBSTACLE = (0.0, 0.3, 0.6)
GRID_RECLAIM = (3, 6)

# A full cell costs 6-9 minutes over 99,999 bars, so the wide grid that used to
# live here (5 x 4 x 3 = 60 cells, ~6 hours) was abandoned. Measured evidence
# (docs/ENTRY_RULE_EVIDENCE.md) already showed the loosest settings lose more
# than the configured ones, so a wide grid buys little. This reduced grid spans
# the configured cell plus both directions of looseness.


def main() -> int:
    from xauusd.config import load_config
    from xauusd.domain import SymbolSpec

    args = _parse_args()

    bars = load_bars_from_cache()
    train, holdout = split_chronological(bars, 0.2)
    cut = holdout[0].time
    spec = SymbolSpec(**_SPEC)
    config = load_config()
    events = load_events()

    print(f"bars={len(bars)} train={len(train)} holdout={len(holdout)} (cut {cut.date()})")
    print(f"events={len(events)} grid={len(GRID_TOUCH) * len(GRID_OBSTACLE) * len(GRID_RECLAIM)} cells",
          flush=True)

    out_path = ROOT / "var" / "reports" / f"pullback_param_sweep{args.tag}.json"
    rows: list[dict] = []
    if args.resume and out_path.exists():
        rows = json.loads(out_path.read_text(encoding="utf-8"))
        print(f"resuming: {len(rows)} cells already recorded in {out_path.name}", flush=True)

    header = f"{'touch':>6s} {'obst':>5s} {'recl':>5s} | {'trades':>7s} {'OOS':>5s} {'net':>10s} {'OOSexp':>8s} {'PF':>6s} {'maxDD':>8s} {'sec':>6s}"
    print(header)
    print("-" * len(header), flush=True)

    combos = list(itertools.product(GRID_TOUCH, GRID_OBSTACLE, GRID_RECLAIM))
    done = {(r["touch"], r["obstacle"], r["reclaim"]) for r in rows}
    pending = [c for c in combos if c not in done]
    if args.limit:
        pending = pending[: args.limit]
    print(f"cells to run this invocation: {len(pending)}", flush=True)

    started = time.monotonic()
    for index, (touch, obstacle, reclaim) in enumerate(pending, start=1):
        params = TrendPullbackParams(touch_atr=touch, obstacle_atr=obstacle, reclaim_bars=reclaim)
        cell_started = time.monotonic()
        result = _replay(bars, config, spec, params, events, args.simulate_review)
        elapsed = time.monotonic() - cell_started
        if result.halt_fraction > 0.5 and not result.risk_reviews:
            print(
                f"    WARNING: this cell could not enter on {result.halt_fraction:.0%} of "
                f"the dataset ({result.halt_reason or 'halt'} latched). Its out-of-sample "
                "count is not evidence about the full period; re-run with --simulate-review.",
                flush=True,
            )
        trades = result.trades
        oos = [t for t in trades if t.entry_time >= cut]
        nets = [t.net_pnl for t in trades]
        gp = sum(x for x in nets if x > 0)
        gl = -sum(x for x in nets if x < 0)
        oos_exp = (sum(t.net_pnl for t in oos) / len(oos)) if oos else 0.0
        row = {
            "touch": touch, "obstacle": obstacle, "reclaim": reclaim,
            "trades": len(trades), "oos": len(oos), "net": round(sum(nets), 2),
            "oos_exp": round(oos_exp, 4), "pf": round(gp / gl, 4) if gl > 0 else None,
            "dd": result.metrics["max_drawdown"], "sec": round(elapsed, 1),
            "halt_fraction": round(result.halt_fraction, 4),
            "risk_reviews": len(result.risk_reviews),
        }
        rows.append(row)
        pf = f"{gp / gl:.2f}" if gl > 0 else "n/a"
        print(
            f"{touch:6.2f} {obstacle:5.2f} {reclaim:5d} | {len(trades):7d} {len(oos):5d} "
            f"{sum(nets):10.2f} {oos_exp:8.2f} {pf:>6s} {result.metrics['max_drawdown']:8.2f} "
            f"{elapsed:6.1f}", flush=True,
        )
        # Durable after every cell: an interrupted run keeps what it measured.
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")
        if index < len(pending):
            remaining = (time.monotonic() - started) / index * (len(pending) - index)
            print(f"    ... {len(pending) - index} cells left, ~{remaining / 60:.1f} min at this pace",
                  flush=True)

    print()
    _annotate(rows)
    print(f"written: {out_path}", flush=True)
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resume", action="store_true",
                        help="skip cells already recorded in the report file")
    parser.add_argument("--limit", type=int, default=0,
                        help="run at most N cells this invocation (0 = all remaining)")
    parser.add_argument("--tag", default="",
                        help="suffix for the report filename (default: none)")
    parser.add_argument("--simulate-review", action="store_true",
                        help="model the owner review at each halt so each cell measures "
                             "the whole dataset; without it a cell can freeze after the "
                             "first 5% drawdown and silently measure only the pre-halt period")
    return parser.parse_args()


_EVENTS: list | None = None


def load_events():
    """The live calendar, loaded once; an outage is reported, not silently empty."""
    global _EVENTS
    if _EVENTS is not None:
        return _EVENTS
    from xauusd.data.calendar_source import load_research_calendar

    try:
        _EVENTS = load_research_calendar(now=datetime.now(UTC))
    except Exception as exc:  # a broken feed must not silently mean 'no news'
        print(f"WARNING: research calendar unavailable ({type(exc).__name__}); "
              "event gates are disabled for this sweep - results are upper bounds", flush=True)
        _EVENTS = []
    return _EVENTS


def _replay(bars, config, spec, params, events, simulate_review: bool = False):
    """Replay with trend-pullback-r2 registered under the given params."""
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
            commission_per_lot=Decimal("10"),
            dataset_version="sweep", events=events,
            simulate_risk_review=simulate_review,
        )
    finally:
        decision_module.generate_candidate = original


def _annotate(rows) -> None:
    """Name what the grid actually shows, including the uncomfortable parts."""
    if not rows:
        return
    most = max(rows, key=lambda r: r["trades"])
    fewest = min(rows, key=lambda r: r["trades"])
    best_oos = max(rows, key=lambda r: r["oos_exp"])
    ratio = most["trades"] / fewest["trades"] if fewest["trades"] else float("inf")
    print("readings:")
    print(f"  loosest settings fire {most['trades']} trades vs {fewest['trades']} for the "
          f"tightest ({ratio:.1f}x) - touch={most['touch']}, obstacle={most['obstacle']}, "
          f"reclaim={most['reclaim']}")
    print(f"  best out-of-sample expectancy {best_oos['oos_exp']:+.2f} "
          f"at touch={best_oos['touch']}, obstacle={best_oos['obstacle']}, "
          f"reclaim={best_oos['reclaim']} on {best_oos['oos']} trades")
    if best_oos["oos"] < 200:
        print(f"  CAUTION: the best cell has only {best_oos['oos']} out-of-sample trades "
              "against a 200-trade promotion minimum - it is not evidence of an edge")
    profitable = [r for r in rows if r["net"] > 0]
    print(f"  {len(profitable)}/{len(rows)} cells are net-profitable in-sample: "
          "a parameter grid this size will always contain winners by chance")


_SPEC = dict(
    symbol="XAUUSD", description="Gold", currency_profit="USD", digits=2,
    point="0.01", tick_size="0.01", tick_value="1.0", volume_step="0.01",
    volume_min="0.01", volume_max="100", stops_level_points=50,
    freeze_level_points=0, trade_allowed=True,
    discovered_at="2026-12-13T00:00:00+00:00",
)


if __name__ == "__main__":
    raise SystemExit(main())