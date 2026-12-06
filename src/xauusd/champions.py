"""Champion/challenger model governance (master directive section 19).

New models run in SHADOW mode first. Promotion is a two-step, human-gated
process: ``evaluate_challenger`` only *recommends*; ``promote`` additionally
requires an explicit approval token. Nothing here can deploy a model
automatically, and every promotion is recorded in history with its evidence.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from xauusd.domain import ensure_utc

APPROVAL_TOKEN = "APPROVE-MODEL"
MIN_SHADOW_TRADES = 100


class ModelRecord(BaseModel):
    """Versioned model identity plus its frozen validation metrics."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    brier: float = Field(ge=0, le=1, allow_inf_nan=False)
    net_expectancy: float = Field(allow_inf_nan=False)
    dataset_version: str = Field(min_length=1)
    trained_at: datetime

    @field_validator("trained_at")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v, "trained_at")


class ShadowResult(BaseModel):
    """Observed performance of a challenger running in shadow (no capital)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    trades: int = Field(ge=0)
    brier: float = Field(ge=0, le=1, allow_inf_nan=False)
    net_expectancy: float = Field(allow_inf_nan=False)


class PromotionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    recommended: bool
    reasons: list[str] = Field(default_factory=list)


def evaluate_challenger(
    champion: ModelRecord | None,
    challenger: ModelRecord,
    shadow: ShadowResult,
    *,
    min_shadow_trades: int = MIN_SHADOW_TRADES,
) -> PromotionDecision:
    """Recommend promotion only on sufficient, better out-of-sample evidence."""
    reasons: list[str] = []
    ok = True

    if shadow.trades < min_shadow_trades:
        ok = False
        reasons.append(f"insufficient shadow trades: {shadow.trades} < {min_shadow_trades}")

    if shadow.net_expectancy <= 0:
        ok = False
        reasons.append(f"shadow net expectancy {shadow.net_expectancy:.2f} is not positive")

    if champion is None:
        reasons.append("no champion exists: challenger may become the first champion after approval")
    elif shadow.brier >= champion.brier:
        ok = False
        reasons.append(
            f"challenger shadow brier {shadow.brier:.3f} does not improve on champion {champion.brier:.3f}"
        )
    else:
        reasons.append(
            f"challenger shadow brier {shadow.brier:.3f} improves on champion {champion.brier:.3f}"
        )

    return PromotionDecision(recommended=ok, reasons=reasons)


def promote(
    champion: ModelRecord | None,
    challenger: ModelRecord,
    shadow: ShadowResult,
    *,
    approval: str,
    history: list[str],
    min_shadow_trades: int = MIN_SHADOW_TRADES,
) -> ModelRecord:
    """Explicitly promote a challenger. Never automatic.

    Requires: passing evidence AND ``approval == APPROVAL_TOKEN``. Records the
    promotion (with evidence) in ``history`` and returns the new champion.
    """
    if approval != APPROVAL_TOKEN:
        raise ValueError(
            f"model promotion requires explicit operator approval (approval={APPROVAL_TOKEN!r}); "
            "automatic deployment is forbidden"
        )
    decision = evaluate_challenger(
        champion, challenger, shadow, min_shadow_trades=min_shadow_trades
    )
    if not decision.recommended:
        raise ValueError(f"challenger is not promotable: {'; '.join(decision.reasons)}")

    previous = champion.version if champion else "none"
    history.append(
        f"{challenger.version} promoted over {previous}: shadow brier {shadow.brier:.3f}, "
        f"net expectancy {shadow.net_expectancy:.2f} over {shadow.trades} trades"
    )
    return challenger