"""Exit-policy research over real causal sniper candidates.

Takes the 301 sweep->MSS candidates detected causally across 99,999 real
XAUUSD bars, and replays every exit policy from each candidate's entry and
structural stop. Same entries, same stops, only the exit differs.

Answers the only question that matters: does letting winners run produce a
better NET expectancy after costs than a fixed target?

Usage:
    .venv\\Scripts\\python scripts\\run_exit_research.py
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.exit_comparison import (  # noqa: E402
    ExitPolicy,
    replay_exit_policies_over_entries,
    write_exit_comparison,
    compare_exit_policies,
)
from xauusd.lab_research import load_bars_from_cache  # noqa: E402
from xauusd.sniper_research import ict_sniper_candidates  # noqa: E402


def main() -> int:
    print("loading bars and detecting causal candidates...", flush=True)
    bars = load_bars_from_cache()
    candidates = ict_sniper_candidates(bars)
    print(f"bars={len(bars)} candidates={len(candidates)}", flush=True)

    # Entry index: the first bar at/after the signal time (the bar whose close
    # is the entry). Stops and ATR are whatever the causal analysis found at
    # that bar - no retrofitted values.
    entries: list[tuple[int, float, float, float]] = []
    for c in candidates:
        created = c.signal_time or c.created_at
        idx = next((i for i, b in enumerate(bars) if b.time >= created), None)
        if idx is None or idx >= len(bars) - 20:
            continue
        if abs(c.entry - c.stop) <= 0 or c.atr <= 0:
            continue
        entries.append((idx, c.entry, c.stop, c.atr))
    print(f"usable entries (with forward room): {len(entries)}", flush=True)
    risks = [abs(e - s) for _, e, s, _ in entries]
    if risks:
        print(
            f"entry risk: min={min(risks):.2f} median={sorted(risks)[len(risks) // 2]:.2f} "
            f"max={max(risks):.2f} | atr min={min(a for *_ , a in entries):.2f} "
            f"max={max(a for *_, a in entries):.2f}",
            flush=True,
        )

    policies = [
        ExitPolicy(name="hold_to_horizon (control)", kind="hold"),
        ExitPolicy(name="fixed_2R", kind="fixed", params={"r_multiple": 2.0}),
        ExitPolicy(name="fixed_3R", kind="fixed", params={"r_multiple": 3.0}),
        ExitPolicy(name="fixed_5R", kind="fixed", params={"r_multiple": 5.0}),
        ExitPolicy(name="fixed_10R", kind="fixed", params={"r_multiple": 10.0}),
        ExitPolicy(name="atr_1.5_trail", kind="atr", params={"atr_multiple": 1.5}),
        ExitPolicy(name="atr_0.75_trail", kind="atr", params={"atr_multiple": 0.75}),
        ExitPolicy(name="structural_trail", kind="structural", params={"trail_atr": 1.0}),
        ExitPolicy(name="reversal_exit", kind="reversal", params={}),
    ]
    summary = replay_exit_policies_over_entries(
        bars, entries, policies, spread=0.40, max_bars=64
    )
    print()
    print(f"{'policy':18s} {'n':>5s} {'netR':>10s} {'R/trade':>9s} {'win%':>7s} {'best':>7s} {'worst':>8s}")
    for name, s in sorted(summary.items(), key=lambda kv: -kv[1]["r_expectancy"]):
        print(
            f"{name:18s} {s['n_exits']:5d} {s['net_r']:10.2f} {s['r_expectancy']:9.3f} "
            f"{s['win_rate'] * 100:6.1f}% {s['best_r']:7.2f} {s['worst_r']:8.2f}"
        )
    print()
    for name, s in sorted(summary.items()):
        print(f"  {name:18s} exits by reason: {s['exit_reasons']}")

    out = ROOT / "var" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    path = out / "exit_comparison_real.json"
    import json

    path.write_text(
        json.dumps(
            {
                "label": (
                    "exit policy comparison over real causal sniper candidates "
                    "(exploratory; not a demonstrated edge)"
                ),
                "generated_at_utc": datetime.now(timezone.utc).isoformat(),
                "entries": len(entries),
                "policies": summary,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nwritten: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())