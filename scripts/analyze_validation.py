"""Analyze a saved replay report into the review's required statistics.

Reads var/reports/validation_report_full.json and prints/writes:
- headline metrics, monthly and yearly performance, session breakdown
- bootstrap confidence intervals for expectancy (iid and block bootstrap,
  the block variant respects serial dependence)
- profit concentration (share of net from the best trade)
- honesty notes for statistics that CANNOT be derived from the saved data

Usage:
    .venv\\Scripts\\python scripts/analyze_validation.py [report.json]
"""

from __future__ import annotations

import json
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = ROOT / "var" / "reports" / "validation_report_full.json"
OUT = ROOT / "var" / "reports" / "validation_analysis.md"

SEED = 20261206
N_BOOT = 10000
BLOCK = 5


def bootstrap_ci(values: list[float], *, block: int = 1, n: int = N_BOOT, seed: int = SEED) -> tuple[float, float, float]:
    """(mean, lower 95%, upper 95%) percentile bootstrap; block>1 respects serial dependence."""
    if not values:
        return (0.0, 0.0, 0.0)
    rng = random.Random(seed)
    means = []
    size = len(values)
    for _ in range(n):
        if block == 1:
            sample = [values[rng.randrange(size)] for _ in range(size)]
        else:
            sample = []
            while len(sample) < size:
                start = rng.randrange(size)
                sample.extend(values[start : start + block])
            sample = sample[:size]
        means.append(sum(sample) / len(sample))
    means.sort()
    return (sum(values) / size, means[int(0.025 * n)], means[int(0.975 * n) - 1])


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT
    if not path.exists():
        print(f"report not found: {path}")
        return 2
    report = json.loads(path.read_text(encoding="utf-8"))
    trades = report["trades"]
    metrics = report["metrics"]
    pnls = [float(t["net_pnl"]) for t in trades]
    rs = [float(t["r_multiple"]) for t in trades]

    monthly: dict[str, list[float]] = defaultdict(list)
    yearly: dict[str, list[float]] = defaultdict(list)
    sessions: dict[str, list[float]] = defaultdict(list)
    exit_reasons: dict[str, int] = defaultdict(int)
    for t in trades:
        when = str(t["entry_time"])[:7]
        monthly[when].append(float(t["net_pnl"]))
        yearly[when[:4]].append(float(t["net_pnl"]))
        sessions[t["session"]].append(float(t["net_pnl"]))
        exit_reasons[t["exit_reason"]] += 1

    mean, lo_iid, hi_iid = bootstrap_ci(pnls)
    _, lo_blk, hi_blk = bootstrap_ci(pnls, block=BLOCK)
    best = max(pnls) if pnls else 0.0
    net = sum(pnls)

    lines: list[str] = []
    lines.append(f"# Validation analysis - {path.name}\n")
    lines.append(f"- trades: **{len(trades)}**")
    lines.append(f"- net: **{net:.2f}** | profit factor: {metrics['profit_factor']}")
    lines.append(f"- expectancy: **{metrics['expectancy']:.2f}** USD ({metrics['avg_r']:.3f} R)")
    lines.append(f"- max drawdown: {metrics['max_drawdown']:.2f}")
    lines.append(f"- expectancy 95% CI (iid bootstrap): [{lo_iid:.2f}, {hi_iid:.2f}]")
    lines.append(f"- expectancy 95% CI (block-{BLOCK} bootstrap): [{lo_blk:.2f}, {hi_blk:.2f}]")
    lines.append(
        "- best trade share of gross profit: "
        + (f"{best / metrics['gross_profit']:.0%}" if metrics.get("gross_profit") else "n/a")
    )
    lines.append("")
    lines.append("## Exit reasons\n")
    for reason, count in sorted(exit_reasons.items()):
        lines.append(f"- {reason}: {count}")
    lines.append("")
    lines.append("## Monthly net\n")
    lines.append("| month | trades | net |")
    lines.append("|---|---:|---:|")
    for month in sorted(monthly):
        v = monthly[month]
        lines.append(f"| {month} | {len(v)} | {sum(v):.2f} |")
    lines.append("")
    lines.append("## Yearly net\n")
    lines.append("| year | trades | net |")
    lines.append("|---|---:|---:|")
    for year in sorted(yearly):
        v = yearly[year]
        lines.append(f"| {year} | {len(v)} | {sum(v):.2f} |")
    lines.append("")
    lines.append("## By session\n")
    lines.append("| session | trades | net | win rate |")
    lines.append("|---|---:|---:|---:|")
    for s in sorted(sessions):
        v = sessions[s]
        wins = sum(1 for x in v if x > 0)
        lines.append(f"| {s} | {len(v)} | {sum(v):.2f} | {wins / len(v):.0%} |")
    lines.append("")
    lines.append("## Honesty notes\n")
    lines.append(
        "- Market-regime attribution is NOT derivable from the saved report: the replay "
        "does not store the regime per trade. Adding it is required for the regime table."
    )
    lines.append(
        "- A holdout with zero trades cannot be assessed: the sample is too small for any "
        "out-of-sample conclusion."
    )
    lines.append(
        "- These bootstrap intervals assume the 37 observed trades are representative; with "
        "so few trades they are wide and fragile."
    )

    text = "\n".join(lines)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(text)
    print(f"\nwritten: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())