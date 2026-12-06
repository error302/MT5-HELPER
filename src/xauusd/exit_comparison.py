"""Extended runner exit comparison (ChatGPT directive P6).

One entry, many exit policies. Each policy replays the same bars from the
same entry and stop, and reports R-multiple outcomes after costs. This is the
empirical test of whether letting winners run beats fixed targets - and the
result is exploratory until validated out of sample.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

UTC = timezone.utc
MAX_BARS = 64  # ~16h M15


class ExitPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    kind: Literal["fixed", "atr", "structural", "partial_runner", "reversal", "hold"]
    params: dict[str, float] = {}


@dataclass(frozen=True)
class PolicyExit:
    bar_index: int
    price: float
    r_multiple: float
    reason: str


@dataclass(frozen=True)
class ExitStudy:
    policy: ExitPolicy
    entry: float
    stop: float
    exits: list[PolicyExit]
    costs_total: float
    bars_held: int
    peak_r: float = 0.0
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ExitComparison:
    policies: list[ExitStudy]
    summary: dict[str, dict[str, Any]]
    best_expectancy_policy: str | None
    exploratory: bool = True
    promotion: None = None


def replay_exit_policy(
    bars: list,
    policy: ExitPolicy,
    *,
    entry: float,
    stop: float,
    atr: float,
    commission_per_lot: float = 10.0,
    spread: float = 0.40,
    contract_value: float = 100.0,
    lots: float = 1.0,
    start_index: int = 0,
    max_bars: int = MAX_BARS,
    reversal_bars: int = 3,
) -> ExitStudy:
    """Replay one policy over ``bars`` starting from ``start_index``."""
    window = bars[start_index : start_index + max_bars]
    if not window:
        return ExitStudy(policy=policy, entry=entry, stop=stop, exits=[], costs_total=0.0, bars_held=0)

    kind = policy.kind
    exits: list[PolicyExit] = []
    risk = abs(entry - stop)
    if risk <= 0:
        raise ValueError("entry/stop must differ")
    peak_r = 0.0
    adverse_run = 0
    best_price = entry
    stop_level = stop
    prices = [b.close for b in window]

    for i, b in enumerate(window):
        close = b.close
        # track peak favorable move
        if close > best_price:
            best_price = close
        peak_r = (best_price - entry) / risk

        if kind == "fixed":
            target = entry + float(policy.params.get("r_multiple", 2.0)) * risk
            if b.low <= stop:
                exits.append(_exit(i, stop, -1.0, "stop"))
                break
            if b.high >= target:
                exits.append(_exit(i, target, float(policy.params.get("r_multiple", 2.0)), "target"))
                break
        elif kind == "hold":
            # CONTROL: no stop, no target, exit at the horizon. Any policy that
            # beats this is adding something beyond simply staying in the market.
            pass
        elif kind in ("atr", "structural", "reversal", "partial_runner"):
            # Dynamic trailing: never loosen, ratchet behind price.
            #
            # NO INTRABAR LOOK-AHEAD: the live stop for bar i is derived from the
            # PREVIOUS bar's close (for i=0, from the entry price, which is known
            # at the signal bar's close). Deriving it from bar i's own close and
            # then testing bar i's low against it is look-ahead - it flatters
            # every trailing policy and was measured doing so.
            prev_close = window[i - 1].close if i > 0 else entry
            if kind == "atr":
                mult = float(policy.params.get("atr_multiple", 1.5))
                cand = prev_close - mult * atr
            else:
                cand = prev_close - float(policy.params.get("trail_atr", 1.0)) * atr
            stop_level = max(stop_level, cand)

            if kind == "reversal":
                if i >= reversal_bars:
                    recent = prices[i - reversal_bars + 1 : i + 1]
                    if all(prices[j] < prices[j - 1] for j in range(i - reversal_bars + 1, i + 1)):
                        exits.append(_exit(i, close, (close - entry) / risk, "reversal"))
                        break
                adverse_run = 0
            if b.low <= stop_level:
                exits.append(_exit(i, stop_level, (stop_level - entry) / risk, "stop"))
                break

    else:
        # timeout: exit at the last bar close (like a time exit / session end)
        last = window[-1]
        exits.append(_exit(len(window) - 1, last.close, (last.close - entry) / risk, "timeout"))

    costs = spread * contract_value * lots + commission_per_lot * lots
    # The ranking metric is NET of costs: a gross R comparison would flatter
    # tight-target policies that pay the spread more often per unit of risk.
    costs_in_r = costs / (risk * contract_value * lots) if risk > 0 else 0.0
    exits = [
        PolicyExit(
            bar_index=e.bar_index,
            price=e.price,
            r_multiple=e.r_multiple - costs_in_r,
            reason=e.reason,
        )
        for e in exits
    ]
    return ExitStudy(
        policy=policy,
        entry=entry,
        stop=stop,
        exits=exits,
        costs_total=costs,
        bars_held=len(window),
        peak_r=peak_r - costs_in_r,
    )


def _exit(index: int, price: float, r: float, reason: str) -> PolicyExit:
    return PolicyExit(bar_index=index, price=price, r_multiple=r, reason=reason)


def replay_exit_policies_over_entries(
    bars: list,
    entries: list[tuple[int, float, float, float]],
    policies: list[ExitPolicy],
    *,
    default_atr: float | None = None,
    commission_per_lot: float = 10.0,
    spread: float = 0.40,
    contract_value: float = 100.0,
    lots: float = 1.0,
    max_bars: int = MAX_BARS,
) -> dict[str, dict[str, Any]]:
    """Run every policy over many real entries and aggregate R expectancy.

    ``entries`` is ``(start_index, entry_price, stop_price, atr)`` per setup.
    The ATR is per entry on purpose: a single hardcoded ATR applied to entries
    with different structural stop distances produces a meaningless trailing
    distance (e.g. a $1.50 trail on a $2,000 instrument), which silently turns
    every trailing policy into "exit on the next tick".

    This is the honest test of "let winners run": same entries, same stops,
    only the exit differs, costs charged on every round trip.
    """
    per_policy: dict[str, list[float]] = {p.name: [] for p in policies}
    reasons: dict[str, dict[str, int]] = {p.name: {} for p in policies}
    for start_index, entry, stop, atr in entries:
        for policy in policies:
            study = replay_exit_policy(
                bars,
                policy,
                entry=entry,
                stop=stop,
                atr=atr if atr > 0 else (default_atr or 1.0),
                commission_per_lot=commission_per_lot,
                spread=spread,
                contract_value=contract_value,
                lots=lots,
                start_index=start_index,
                max_bars=max_bars,
            )
            for exit_ in study.exits:
                per_policy[policy.name].append(exit_.r_multiple)
                reasons[policy.name][exit_.reason] = reasons[policy.name].get(exit_.reason, 0) + 1

    summary: dict[str, dict[str, Any]] = {}
    for name, rs in per_policy.items():
        wins = [r for r in rs if r > 0]
        losses = [r for r in rs if r <= 0]
        summary[name] = {
            "n_exits": len(rs),
            "r_expectancy": sum(rs) / len(rs) if rs else 0.0,
            "net_r": sum(rs),
            "win_rate": len(wins) / len(rs) if rs else 0.0,
            "best_r": max(rs) if rs else 0.0,
            "worst_r": min(rs) if rs else 0.0,
            "exit_reasons": reasons[name],
            "exploratory": True,
        }
    return summary


def compare_exit_policies(results: list[ExitStudy]) -> ExitComparison:
    """Rank by R-multiple expectancy across identical entries."""
    summary: dict[str, dict[str, Any]] = {}
    for study in results:
        rs = [e.r_multiple for e in study.exits]
        wins = [r for r in rs if r > 0]
        losses = [r for r in rs if r <= 0]
        summary[study.policy.name] = {
            "n_trades": len(rs),
            "r_expectancy": sum(rs) / len(rs) if rs else 0.0,
            "win_rate": len(wins) / len(rs) if rs else 0.0,
            "best_r": max(rs) if rs else 0.0,
            "worst_r": min(rs) if rs else 0.0,
            "gross_wins_r": sum(wins),
            "gross_losses_r": -sum(losses),
            "peak_r": study.peak_r,
        }
    best = None
    if summary:
        best = max(summary, key=lambda name: summary[name]["r_expectancy"])
    return ExitComparison(policies=list(results), summary=summary, best_expectancy_policy=best)


def write_exit_comparison(comparison: ExitComparison, path: Path | str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "label": "exit policy comparison (exploratory; not a demonstrated edge)",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "best_expectancy_policy": comparison.best_expectancy_policy,
        "exploratory": comparison.exploratory,
        "policies": [
            {
                "policy": s.policy.name,
                "kind": s.policy.kind,
                "params": s.policy.params,
                "exits": [
                    {"bar_index": e.bar_index, "price": e.price, "r_multiple": e.r_multiple, "reason": e.reason}
                    for e in s.exits
                ],
                "costs_total": s.costs_total,
                "peak_r": s.peak_r,
            }
            for s in comparison.policies
        ],
        "summary": comparison.summary,
    }
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p
