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
from enum import Enum
from pathlib import Path
from typing import Any

UTC = timezone.utc
DEFAULT_RESULTS_DIR = Path("var/reports")
DEFAULT_COMPARISON = DEFAULT_RESULTS_DIR / "lab_comparison.json"
ACTIVE_RECORD = DEFAULT_RESULTS_DIR / "active_strategy.json"


class StrategyNotPromotedError(Exception):
    """The configured strategy has no passing promotion evidence."""


class EligibilityState(str, Enum):
    """Distinct permission levels. Profitability promotion is only one of them.

    Experimental demo trading is a *data-collection* activity: it needs correct
    execution, explicit rules, valid sizing, mandatory stops, verified demo
    identity, account risk controls, audit logging and explicit owner
    activation. It does not need the strategy to already be profitable - if it
    did, prospective evidence could never be collected.
    """

    RESEARCH_ONLY = "RESEARCH_ONLY"
    SHADOW_ELIGIBLE = "SHADOW_ELIGIBLE"
    EXPERIMENTAL_DEMO_ELIGIBLE = "EXPERIMENTAL_DEMO_ELIGIBLE"
    PROSPECTIVE_VALIDATION_ELIGIBLE = "PROSPECTIVE_VALIDATION_ELIGIBLE"
    LIVE_ELIGIBLE = "LIVE_ELIGIBLE"
    SUSPENDED = "SUSPENDED"

    @property
    def may_execute_demo(self) -> bool:
        return self in (
            EligibilityState.EXPERIMENTAL_DEMO_ELIGIBLE,
            EligibilityState.PROSPECTIVE_VALIDATION_ELIGIBLE,
            EligibilityState.LIVE_ELIGIBLE,
        )

    @property
    def evidence_stream(self) -> str:
        if self is EligibilityState.EXPERIMENTAL_DEMO_ELIGIBLE:
            return "EXPLORATORY_DEMO"
        if self in (
            EligibilityState.PROSPECTIVE_VALIDATION_ELIGIBLE,
            EligibilityState.LIVE_ELIGIBLE,
        ):
            return "FORMAL_PROSPECTIVE"
        return "RESEARCH"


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


def classify_eligibility(
    evidence: PromotionEvidence | None,
    *,
    config: Any = None,
    strategy_registered: bool = False,
    execution_logic_tested: bool = False,
    sizing_valid: bool = False,
    mandatory_stops_enforced: bool = False,
    demo_identity_verified: bool = False,
    risk_controls_present: bool = False,
    audit_logging_present: bool = False,
    owner_activated: bool = False,
    suspended: bool = False,
) -> tuple[EligibilityState, list[str]]:
    """Classify what this strategy is allowed to do, with every failed reason.

    Formal promotion (ELIGIBLE verdict) is sufficient for prospective
    validation but is *not* necessary for a controlled demo experiment. The
    experimental tier requires execution competence and safety controls, which
    are prerequisites the caller must verify and pass in explicitly.
    """
    if suspended:
        return EligibilityState.SUSPENDED, ["suspended by operator/risk halt"]

    reasons: list[str] = []
    if not strategy_registered:
        reasons.append("strategy is not registered with explicit rules")
    if not execution_logic_tested:
        reasons.append("execution logic for this entry type is not tested")
    if not sizing_valid:
        reasons.append("position sizing is not valid")
    if not mandatory_stops_enforced:
        reasons.append("mandatory protective stops are not enforced")
    if not demo_identity_verified:
        reasons.append("demo account identity is not verified")
    if not risk_controls_present:
        reasons.append("account-level risk controls are not present")
    if not audit_logging_present:
        reasons.append("audit logging is not present")
    if not owner_activated:
        reasons.append("owner has not explicitly activated demo research")

    promoted = bool(evidence and evidence.promoted)
    live_approved = bool(getattr(config, "live_approval", None)) if config is not None else False

    if promoted and live_approved and not reasons:
        return EligibilityState.LIVE_ELIGIBLE, []
    if promoted and not reasons:
        return EligibilityState.PROSPECTIVE_VALIDATION_ELIGIBLE, []
    if not reasons:
        # Controlled experiment: safe to run, unproven by design. Its results
        # are exploratory evidence and must never be relabelled as validation.
        return EligibilityState.EXPERIMENTAL_DEMO_ELIGIBLE, []
    if promoted and demo_identity_verified and owner_activated:
        # Promoted evidence exists, but an execution prerequisite is missing:
        # shadow/prospective observation only until it is satisfied.
        return EligibilityState.SHADOW_ELIGIBLE, reasons
    if strategy_registered:
        return EligibilityState.SHADOW_ELIGIBLE, reasons
    return EligibilityState.RESEARCH_ONLY, reasons


def require_experimental_demo(
    config: Any,
    evidence: PromotionEvidence | None,
    *,
    strategy_registered: bool,
    execution_logic_tested: bool,
    sizing_valid: bool,
    mandatory_stops_enforced: bool,
    demo_identity_verified: bool,
    risk_controls_present: bool,
    audit_logging_present: bool,
    owner_activated: bool,
    suspended: bool = False,
) -> EligibilityState:
    """Fail closed unless controlled demo experimentation is eligible."""
    state, reasons = classify_eligibility(
        evidence,
        config=config,
        strategy_registered=strategy_registered,
        execution_logic_tested=execution_logic_tested,
        sizing_valid=sizing_valid,
        mandatory_stops_enforced=mandatory_stops_enforced,
        demo_identity_verified=demo_identity_verified,
        risk_controls_present=risk_controls_present,
        audit_logging_present=audit_logging_present,
        owner_activated=owner_activated,
        suspended=suspended,
    )
    if not state.may_execute_demo:
        strategy = str(getattr(config, "strategy_version", ""))
        detail = evidence.describe() if evidence else "no measured evidence"
        raise StrategyNotPromotedError(
            f"experimental demo execution refused for {strategy!r} (state={state.value}); "
            f"{detail}; blockers: {'; '.join(reasons) or 'none recorded'}"
        )
    return state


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
    eligibility_state: EligibilityState | None = None,
    eligibility_reasons: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """The written-down record of the active choice and its evidence."""
    promoted = evidence.promoted if evidence else False
    return {
        "recorded_at": (now or datetime.now(UTC)).isoformat(),
        "strategy_version": str(getattr(config, "strategy_version", "")),
        "mode": str(getattr(getattr(config, "mode", None), "value", getattr(config, "mode", ""))),
        "operating_mode": str(getattr(config, "operating_mode", "RESEARCH")),
        "execution_requested": execution,
        # ``allowed`` means formally promoted. Experimental demo permission is
        # recorded separately so the two are never conflated.
        "allowed": promoted,
        "eligibility_state": eligibility_state.value if eligibility_state else None,
        "experimental_demo_allowed": bool(eligibility_state and eligibility_state.may_execute_demo),
        "evidence_stream": eligibility_state.evidence_stream if eligibility_state else "RESEARCH",
        "eligibility_reasons": list(eligibility_reasons),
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
    eligibility_state: EligibilityState | None = None,
    eligibility_reasons: list[str] | tuple[str, ...] = (),
) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = activation_record(
        config,
        evidence,
        execution=execution,
        eligibility_state=eligibility_state,
        eligibility_reasons=eligibility_reasons,
    )
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(p)
    return p