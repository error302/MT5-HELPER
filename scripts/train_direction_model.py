"""Train and evaluate the next-hour directional forecast on cached M15 bars.

Writes ``var/models/direction_v1.json`` (used by the live cycle) and a readable
report to ``var/reports/direction_model.json``.

Usage:
    .venv\\Scripts\\python scripts/train_direction_model.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xauusd.direction import fit_model, save_model  # noqa: E402
from xauusd.lab_research import load_bars_from_cache  # noqa: E402

MODEL = ROOT / "var" / "models" / "direction_v1.json"
REPORT = ROOT / "var" / "reports" / "direction_model.json"


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--horizon", type=int, default=4, help="bars ahead to label")
    parser.add_argument("--flat-atr", type=float, default=0.10, help="drop moves below this ATR")
    parser.add_argument("--write", action="store_true", help="save as the live model")
    args = parser.parse_args()
    bars = load_bars_from_cache()
    print(f"bars={len(bars)} {bars[0].time.date()} -> {bars[-1].time.date()}", flush=True)
    model = fit_model(
        bars,
        dataset_version=f"broker-M15-{bars[-1].time:%Y%m%d}",
        horizon_bars=args.horizon,
        flat_atr=args.flat_atr,
    )
    if not args.write:
        m = model["metrics"]
        print(
            f"horizon={args.horizon} flat_atr={args.flat_atr} samples={m['samples']} "
            f"accuracy={m['accuracy']:.3f} brier={m['brier_model']:.4f} "
            f"base_brier={m['brier_base_rate']:.4f} validated={m['validated']}",
            flush=True,
        )
        return 0
    save_model(model, MODEL)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(model["metrics"], indent=2), encoding="utf-8")
    m = model["metrics"]
    print(
        f"samples={m['samples']} train={m['train_samples']} test={m['test_samples']}\n"
        f"accuracy={m['accuracy']:.3f} base_rate={m['base_rate']:.3f}\n"
        f"brier model={m['brier_model']:.4f} base={m['brier_base_rate']:.4f} "
        f"-> validated={m['validated']}",
        flush=True,
    )
    for band in m["reliability"]:
        print(
            f"  {band['range']:>10s} n={band['count']:6d} "
            f"pred={band['mean_predicted']} obs={band['observed']}",
            flush=True,
        )
    print(f"written: {MODEL}\nreport:  {REPORT}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
