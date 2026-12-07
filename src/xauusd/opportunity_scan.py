"""Opportunity research: what the signals asked for, before limits.

Portfolio-constrained replay tells you what the account did. It cannot tell you
what the strategy wanted, because the daily fill cap, exposure limits and
one-position rule discard most candidates before they are ever recorded. With a
3-fills-per-day cap a strategy that finds 40 setups a day is scored on 3 of them,
which makes its expectancy describe the selection rather than the signal.

This module records every causally detected candidate and evaluates its outcome
independently, with no risk limits applied. The result is **opportunity-level
research**: an upper bound on what the strategy could express, explicitly NOT an
achievable account return, because

- overlapping candidates cannot all be filled,
- concurrent positions would breach the aggregate open-risk cap,
- the daily fill cap discards most of them in practice,
- and margin, financing and correlation are not modelled here.

It is compared against the constrained simulation to separate "the strategy has
no signals" from "the strategy has signals that the risk limits refuse".
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from xauusd.domain import SymbolSpec
from xauusd.execution.paper import simulate_trade

UTC = timezone.utc
CONTRACT_VALUE_PER_LOT = 100.0


@dataclass(frozen=True)
class Opportunity:
    """One causally detected candidate, whether or not it could ever be filled."""

    index: int
    side: str
    signal_time: datetime
    entry: float
    stop: float
    target: float
    lots: float
    cash_risk: float
    net_pnl: float
    r_multiple: float
    bars_held: int
    exit_reason: str
    exit_time: datetime
    blocking_reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class OpportunityStudy:
    """The full opportunity record plus what the risk limits did with it."""

    strategy: str
    opportunities: list[Opportunity]
    accepted: list[Opportunity]
    blocked_by_reason: dict[str, int]
    stats: dict[str, Any]

    @property
    def exploratory(self) -> bool:
        return True


def scan_opportunities(
    *,
    m15: list,
    spec: SymbolSpec,
    generate: Any,
    spread: float = 0.40,
    starting_equity: float = 10000.0,
    horizon: int = 16,
    lots: float = 0.01,
    max_candidates: int = 200000,
) -> list[Opportunity]:
    """Detect candidates causally and score each in isolation.

    ``generate(snapshot, index)`` must return ``(side, entry, stop, target)`` or
    ``None``. No risk gates are consulted: this is the opportunity layer.
    """
    import xauusd.research as research

    out: list[Opportunity] = []
    for index in range(len(m15)):
        if len(out) >= max_candidates:
            break
        bar = m15[index]
        signal_time = bar.time
        produced = generate(m15, index)
        if produced is None:
            continue
        side, entry, stop, target = produced
        risk = abs(entry - stop)
        if risk <= 0:
            continue
        cash_risk = risk * CONTRACT_VALUE_PER_LOT * lots
        trade = simulate_trade(
            side=side,
            lots=Decimal(str(lots)),
            entry_price=entry,
            stop=stop,
            target=target,
            decision_time=signal_time,
            bars=m15,
            spread=spread,
            tick_size=spec.tick_size,
            tick_value=spec.tick_value,
            commission_per_lot=Decimal("10"),
            swap_per_lot_per_bar=Decimal("0"),
            max_bars=horizon,
            expiry=None,
        )
        if trade.expired_unfilled or trade.exit is None:
            continue
        r = trade.net_pnl / cash_risk if cash_risk > 0 else 0.0
        out.append(
            Opportunity(
                index=index,
                side=side,
                signal_time=signal_time,
                entry=entry,
                stop=stop,
                target=target,
                lots=lots,
                cash_risk=cash_risk,
                net_pnl=trade.net_pnl,
                r_multiple=r,
                bars_held=trade.bars_held,
                exit_reason=trade.exit.reason,
                exit_time=trade.exit.time,
            )
        )
    return out


def summarize_opportunities(
    opportunities: list[Opportunity],
    accepted: list[Opportunity],
    *,
    starting_equity: float = 10000.0,
    strategy: str = "",
) -> OpportunityStudy:
    """Compare what the signals asked for against what the risk limits allowed.

    Overlapping opportunities are reported rather than netted: two candidates
    resolved from the same bar cannot both be filled, so their gross sum is not
    an achievable return.
    """
    nets = [o.net_pnl for o in opportunities]
    rs = [o.r_multiple for o in opportunities]
    gross_profit = sum(x for x in nets if x > 0)
    gross_loss = -sum(x for x in nets if x < 0)
    best_share = (max(nets) / gross_profit) if nets and gross_profit > 0 else 0.0
    # Overlap: candidates whose forward windows intersect.
    overlaps = 0
    for a, b in zip(opportunities, opportunities[1:]):
        if b.signal_time <= a.exit_time:
            overlaps += 1

    stats = {
        "opportunities": len(opportunities),
        "accepted": len(accepted),
        "acceptance_rate": (len(accepted) / len(opportunities)) if opportunities else None,
        "net": sum(nets),
        "expectancy": (sum(nets) / len(nets)) if nets else None,
        "median_r": sorted(rs)[len(rs) // 2] if rs else None,
        "win_rate": (sum(1 for x in nets if x > 0) / len(nets)) if nets else None,
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else None,
        "best_trade_share": best_share,
        "overlapping_pairs": overlaps,
        "max_concurrent_possible": _max_concurrent(opportunities),
        "note": (
            "opportunity-level research. Overlapping candidates cannot all be "
            "filled, so these figures are an upper bound, not an achievable return."
        ),
    }
    return OpportunityStudy(
        strategy=strategy,
        opportunities=list(opportunities),
        accepted=list(accepted),
        blocked_by_reason={},
        stats=stats,
    )


def _max_concurrent(opportunities: list[Opportunity]) -> int:
    """How many opportunities would be open simultaneously at peak."""
    events: list[tuple[datetime, int]] = []
    for o in opportunities:
        events.append((o.signal_time, 1))
        events.append((o.exit_time, -1))
    events.sort(key=lambda e: (e[0], -e[1]))
    depth = peak = 0
    for _, delta in events:
        depth += delta
        peak = max(peak, depth)
    return peak


def write_opportunity_report(study: OpportunityStudy, path: Path | str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "label": (
            "opportunity research (unrestricted). NOT an achievable account "
            "return: overlapping and correlated candidates are counted gross, "
            "and daily fill caps are not applied."
        ),
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "strategy": study.strategy,
        "summary": study.stats,
        "sample_opportunities": [
            {
                "index": o.index,
                "side": o.side,
                "signal_time": o.signal_time.isoformat(),
                "entry": o.entry,
                "stop": o.stop,
                "r_multiple": o.r_multiple,
                "exit_reason": o.exit_reason,
                "bars_held": o.bars_held,
            }
            for o in study.opportunities[:200]
        ],
    }
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p