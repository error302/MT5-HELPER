"""Operating metrics for demo experimentation, from the journals themselves.

Counts come from persisted records (demo journal intents/deals, forward-test
health, latest scan), never from a process exit code. WAIT cycles are not
trades and detected opportunities are not profits; both are reported in their
own fields so the dashboard cannot make a quiet session look busy.

Usage:
    .venv\\Scripts\\python scripts\\demo_metrics.py
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.forward_health import load_health  # noqa: E402


def _demo_journal_metrics(directory: Path) -> dict:
    db_path = directory / "journal.sqlite3"
    if not db_path.exists():
        return {"journal_present": False}
    out: dict = {"journal_present": True}
    with sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3) as db:
        db.row_factory = sqlite3.Row
        intents = [dict(r) for r in db.execute("SELECT status, COUNT(*) AS n FROM intents GROUP BY status")]
        out["intent_statuses"] = {r["status"]: int(r["n"]) for r in intents}
        out["orders_submitted"] = sum(
            n for s, n in out["intent_statuses"].items()
            if s not in {"REJECTED"}
        )
        out["orders_rejected"] = out["intent_statuses"].get("REJECTED", 0)
        out["pending_activated"] = sum(
            n for s, n in out["intent_statuses"].items() if s in {"FILLED", "PARTIAL", "CLOSED", "CLOSED_RISK"}
        )
        deals = [json.loads(r[0]) for r in db.execute("SELECT payload FROM deals")]
    grouped: dict[int, dict] = {}
    for d in deals:
        g = grouped.setdefault(d["position_id"], {"in": 0.0, "out": 0.0, "net": 0.0})
        if d.get("entry") == 0:
            g["in"] += float(d.get("volume") or 0)
        if d.get("entry") == 1:
            g["out"] += float(d.get("volume") or 0)
        g["net"] += sum(float(d.get(k) or 0) for k in ("profit", "commission", "swap", "fee"))
    closed = [g["net"] for g in grouped.values() if g["in"] > 0 and g["out"] >= g["in"] - 1e-8]
    out["closed_trades"] = len(closed)
    out["profitable_trades"] = sum(1 for x in closed if x > 0)
    out["losing_trades"] = sum(1 for x in closed if x <= 0)
    out["net_after_costs"] = round(sum(closed), 2)
    out["expectancy_per_closed_trade"] = round(sum(closed) / len(closed), 3) if closed else None
    return out


def main() -> int:
    health = load_health(ROOT / "var" / "reports" / "forward_health.json")
    scan_path = ROOT / "var" / "reports" / "scan_latest.json"
    scan = {}
    if scan_path.exists():
        try:
            scan = json.loads(scan_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            scan = {}
    demo_root = ROOT / "var" / "demo"
    candidates = [demo_root, *sorted(demo_root.glob("account_*"))] if demo_root.exists() else []
    journals = [p for p in candidates if (p / "journal.sqlite3").exists()]
    demo_dir = max(journals, key=lambda p: (p / "journal.sqlite3").stat().st_mtime) if journals else demo_root
    demo = _demo_journal_metrics(demo_dir)
    demo["journal_directory"] = str(demo_dir.relative_to(ROOT)) if demo_dir.exists() else str(demo_dir)
    payload = {
        "evidence_streams": {
            "execution_smoke_tests": "manual, explicitly authorised demo test orders only",
            "exploratory_demo": "DEMO_RESEARCH experimental strategies (virtual funds, demo account)",
            "formal_prospective": "promoted frozen configurations only; never merged with exploratory",
        },
        "forward_testing": health.to_dict(),
        "scan": {
            "opportunities_latest_cycle": len(scan.get("opportunities", [])),
            "regime": scan.get("regime"),
            "generated_at_utc": scan.get("generated_at_utc"),
        },
        "demo_journal": demo,
        "note": (
            "WAIT cycles are not trades and detected opportunities are not profits. "
            "No minimum daily trade count is targeted."
        ),
    }
    out = ROOT / "var" / "reports" / "demo_metrics.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(payload, indent=2))
    print(f"\nwritten: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())