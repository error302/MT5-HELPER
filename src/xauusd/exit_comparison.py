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
    kind: Literal["fixed", "atr", "structural", "partial_runner", "reversal"]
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
        elif kind in ("atr", "structural", "reversal", "partial_runner"):
            # Dynamic trailing: never loosen, ratchet behind price.
            if kind == "atr":
                mult = float(policy.params.get("atr_multiple", 1.5))
                cand = close - mult * atr
            else:
                cand = close - float(policy.params.get("trail_atr", 1.0)) * atr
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
    return ExitStudy(
        policy=policy,
        entry=entry,
        stop=stop,
        exits=exits,
        costs_total=costs,
        bars_held=len(window),
        peak_r=peak_r,
    )


def _exit(index: int, price: float, r: float, reason: str) -> PolicyExit:
    return PolicyExit(bar_index=index, price=price, r_multiple=r, reason=reason)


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