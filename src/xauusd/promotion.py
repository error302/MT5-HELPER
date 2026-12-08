"""Promotion gating: a rejected strategy must not become the active one.

``config/active.yaml`` selected ``trend-pullback-r2`` while its own replay
returned REJECTED with profit factor 0.79 and a negative expectancy. Selecting a
strategy is a promotion decision, so it is gated on evidence, not on a filename.

Two deliberately different behaviours:

- **Advisory observation is allowed** with an unpromoted strategy. That is how
  prospective evidence is accumulated, and blocking it would make promotion
  impossible forever. The health log names the strategy as NOT_PROMOTED.
- **Execution is refused** for an unpromoted strategy. Failing closed here is the
  whole point: nothing may send an order on evidence that says REJECTED.

The active choice and the evidence behind it are written to a record file so the
decision is auditable rather than implicit.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc
DEFAULT_RESULTS_DIR = Path("var/reports")
DEFAULT_COMPARISON = DEFAULT_RESULTS_DIR / "lab_comparison.json"
ACTIVE_RECORD = DEFAULT_RESULTS_DIR / "active_strategy.json"


class StrategyNotPromotedError(Exception):
    """The configured strategy has no passing promotion evidence."""


@dataclass(frozen=True)
class PromotionEvidence:
    strategy: str
    verdict: str
    expectancy: float
    profit_factor: float | None
    holdout_trades: int
    trades: int
    dataset_version: str
    artifact: str
    evaluated_at: str

    @property
    def promoted(self) -> bool:
        return self.verdict == "ELIGIBLE"

    def describe(self) -> str:
        pf = "n/a" if self.profit_factor is None else f"{self.profit_factor:.2f}"
        return (
            f"{self.strategy} verdict={self.verdict} expectancy={self.expectancy:.2f} "
            f"pf={pf} holdout={self.holdout_trades} trades={self.trades}"
        )


def read_evidence(
    strategy: str,
    *,
    comparison: Path | str = DEFAULT_COMPARISON,
) -> PromotionEvidence | None:
    """Return the latest recorded verdict for ``strategy``, or None if unmeasured.

    Reads the written comparison artifact rather than recomputing, so activation
    and the research report can never disagree about what was measured.
    """
    p = Path(comparison)
    if not p.exists():
        return None
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    evaluated_at = ""
    try:
        evaluated_at = datetime.fromtimestamp(p.stat().st_mtime, tz=UTC).isoformat()
    except OSError:
        pass
    for outcome in payload.get("outcomes", []):
        if outcome.get("strategy") != strategy:
            continue
        return PromotionEvidence(
            strategy=strategy,
            verdict=str(outcome.get("verdict", "UNKNOWN")),
            expectancy=float(outcome.get("expectancy") or 0.0),
            profit_factor=(
                float(outcome["gross_profit"] / outcome["gross_loss"])
                if outcome.get("gross_loss")
                else None
            ),
            holdout_trades=int(outcome.get("holdout_trades") or 0),
            trades=int(outcome.get("trades") or 0),
            dataset_version=str(payload.get("dataset_version", "lab")),
            artifact=str(p),
            evaluated_at=evaluated_at,
        )
    return None


def activation_record(
    config: Any,
    evidence: PromotionEvidence | None,
    *,
    execution: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The written-down record of the active choice and its evidence."""
    return {
        "recorded_at": (now or datetime.now(UTC)).isoformat(),
        "strategy_version": str(getattr(config, "strategy_version", "")),
        "mode": str(getattr(getattr(config, "mode", None), "value", getattr(config, "mode", ""))),
        "execution_requested": execution,
        "allowed": evidence.promoted if evidence else False,
        "evidence": asdict(evidence) if evidence else None,
        "reason": (
            evidence.describe()
            if evidence
            else "no measured evidence for this strategy; nothing has been promoted"
        ),
    }


def require_promotion(config: Any, *, comparison: Path | str = DEFAULT_COMPARISON) -> PromotionEvidence:
    """Fail closed unless the configured strategy has ELIGIBLE evidence."""
    strategy = str(getattr(config, "strategy_version", ""))
    evidence = read_evidence(strategy, comparison=comparison)
    if evidence is None:
        raise StrategyNotPromotedError(
            f"strategy {strategy!r} has no measured promotion evidence; "
            "run the lab comparison and review it before activating execution"
        )
    if not evidence.promoted:
        raise StrategyNotPromotedError(
            f"strategy {strategy!r} is not promoted: {evidence.describe()}. "
            "Execution stays disabled; advisory observation is still allowed."
        )
    return evidence


def write_activation_record(
    config: Any,
    evidence: PromotionEvidence | None,
    *,
    execution: bool,
    path: Path | str = ACTIVE_RECORD,
) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = activation_record(config, evidence, execution=execution)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(p)
    return p