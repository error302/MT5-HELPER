"""Compare opportunity-level research against portfolio-constrained execution.

Audit item 3. The constrained replay scores only what the risk engine allowed,
so it cannot tell you whether a strategy lacks signals or the risk limits refuse
them. This script runs the REAL pipeline (real features, real data gates, real
strategy) and records every candidate it proposed, then compares:

  opportunity layer  - every proposed candidate, no risk limits, scored alone
  constrained layer  - what actually filled, gates applied

Uses `Decision.candidate`, which the pipeline retains even when a gate blocks the
trade, so the two layers come from one identical generator rather than two
approximations of it.

Usage:
    .venv\\Scripts\\python scripts\\run_opportunity_comparison.py
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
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


def _opportunities_from_decisions(bars, spec, config, *, strategy, horizon=16, spread=0.40):
    """Every candidate the real pipeline proposed, plus the gate that answered it."""
    import xauusd.decision as decision_module
    import xauusd.research as research
    from xauusd.risk import RiskState, evaluate
    from xauusd.execution.paper import simulate_trade

    original = decision_module.generate_candidate
    from xauusd.strategies_lab import default_registry

    registry = default_registry()
    entry, generator = registry.get(strategy)
    decision_module.generate_candidate = (
        lambda snapshot, features, g=generator, p=entry.params: g(snapshot, features, p)
    )

    record: list[dict] = []
    m15 = list(bars)
    train, holdout = [], []
    import xauusd.research as r

    # chronological 80/20 split on bar time, matching run_backtest
    cut = int(len(m15) * 0.8)
    cut_time = m15[cut].time

    h1_agg = research._PrefixAggregator(m15, "H1", 60)
    h4_agg = research._PrefixAggregator(m15, "H4", 240)
    risk_state = None
    equity = 10000.0
    balance = 10000.0
    filled: list[dict] = []

    try:
        # while-loop, not for: the one-position rule advances past held bars and
        # a `for i in range(...)` would silently overwrite that increment,
        # recording overlapping fills the constrained replay correctly skips.
        i = 0
        while i < len(m15):
            snap = research.snapshot_at_index(
                m15=m15, index=i, spread=spread,
                account=research._account(1, equity, balance, research.AccountMode.DEMO, m15[i].time),
                symbol_spec=spec, dataset_version=f"opp-{strategy}",
                synthetic_calendar=None, events=[],
                h1_aggregator=h1_agg, h4_aggregator=h4_agg,
            )
            day = research.broker_day_for(m15[i].time)
            if risk_state is None:
                from xauusd.risk import RiskState as RS

                risk_state = RS(broker_day=day, high_water_equity=10000.0)
            elif day != risk_state.broker_day:
                risk_state = risk_state.next_broker_day(day)

            d = __import__("xauusd.decision", fromlist=["decide"]).decide(
                snap, config, now=snap.snapshot_at, risk_state=risk_state,
                conversion_rate=Decimal("1.0"),
            )
            cand = d.candidate
            if cand is None:
                i += 1
                continue
            blockers = [b.split(":")[0] for b in d.blockers]

            trade = simulate_trade(
                side=cand.side, lots=Decimal("0.01"), entry_price=cand.entry,
                stop=cand.stop, target=cand.target, decision_time=snap.snapshot_at,
                bars=m15, spread=spread, tick_size=spec.tick_size, tick_value=spec.tick_value,
                commission_per_lot=Decimal("10"), swap_per_lot_per_bar=Decimal("0"),
                max_bars=horizon, expiry=cand.expiry,
            )
            if trade.expired_unfilled or trade.exit is None:
                continue
            risk = abs(cand.entry - cand.stop) * 100.0 * 0.01
            r_mult = trade.net_pnl / risk if risk > 0 else 0.0
            row = {
                "index": i, "side": cand.side.value, "time": snap.snapshot_at.isoformat(),
                "entry": cand.entry, "stop": cand.stop, "r_multiple": r_mult,
                "net_pnl": trade.net_pnl, "bars_held": trade.bars_held,
                "blockers": blockers, "in_train": m15[i].time < cut_time,
            }
            record.append(row)
            if not blockers and d.action in ("BUY", "SELL"):
                filled.append(row)
                balance += trade.net_pnl
                equity = balance
                risk_state = risk_state.apply_trade(trade.net_pnl, equity_after=equity)
                i += max(1, trade.bars_held) + 1
            else:
                i += 1
    finally:
        decision_module.generate_candidate = original

    return record, filled, cut_time


def _stats(rows):
    if not rows:
        return {"n": 0}
    nets = [r["net_pnl"] for r in rows]
    rs = sorted(r["r_multiple"] for r in rows)
    gp = sum(x for x in nets if x > 0)
    gl = -sum(x for x in nets if x < 0)
    return {
        "n": len(rs),
        "net": round(sum(nets), 2),
        "expectancy": round(sum(nets) / len(nets), 3),
        "median_r": round(rs[len(rs) // 2], 3),
        "win_rate": round(sum(1 for x in nets if x > 0) / len(nets), 3),
        "profit_factor": round(gp / gl, 3) if gl > 0 else None,
        "best_trade_share": round(max(nets) / gp, 3) if gp > 0 else None,
    }


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy", default="ob-fvg")
    args = ap.parse_args()

    print(f"loading bars; strategy={args.strategy}", flush=True)
    bars = load_bars_from_cache()
    spec = SymbolSpec(**SPEC)
    config = load_config()
    print(f"bars={len(bars)}", flush=True)

    record, filled, cut = _opportunities_from_decisions(bars, spec, config, strategy=args.strategy)
    print(f"candidates proposed={len(record)}  actually filled={len(filled)}", flush=True)

    from collections import Counter

    reasons = Counter()
    for r in record:
        for b in r["blockers"] or ["(none)"]:
            reasons[b] += 1
    print("\nrejection reasons on proposed candidates:")
    for code, n in reasons.most_common(12):
        print(f"  {code:34s} {n:6d}")

    train_opp = [r for r in record if r["in_train"]]
    payload = {
        "label": (
            "opportunity vs portfolio-constrained comparison. The opportunity "
            "layer is an UPPER BOUND, not an achievable return: overlapping "
            "candidates cannot all be filled and no caps are applied."
        ),
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "strategy": args.strategy,
        "opportunity_layer_all": _stats(record),
        "opportunity_layer_train_only": _stats(train_opp),
        "constrained_layer_filled": _stats(filled),
        "candidates": len(record),
        "filled": len(filled),
        "acceptance_rate": round(len(filled) / len(record), 4) if record else None,
        "holdout_split_utc": cut.isoformat(),
        "note": (
            "Both layers use the identical generator: Decision.candidate is "
            "retained by the pipeline even when a gate blocks the trade, so the "
            "opportunity layer records what was proposed, not a re-implementation."
        ),
    }
    out = ROOT / "var" / "reports" / f"opportunity_vs_constrained_{args.strategy}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps({k: payload[k] for k in (
        "opportunity_layer_all", "opportunity_layer_train_only", "constrained_layer_filled")}, indent=2))
    print(f"\nwritten: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())