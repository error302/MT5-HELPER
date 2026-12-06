"""Performance deterioration detection (master directive section 20).

Pure functions over rolling performance windows. Evidence-based: nothing is
flagged below the configured minimum sample, a single losing trade is never
evidence, and only CRITICAL findings may suspend a strategy. Suspension must be
recorded with its reason and require revalidation before resuming.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PerformanceWindow(BaseModel):
    """Rolling performance metrics at one point in time."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    trades: int = Field(ge=0)
    wins: int = Field(ge=0)
    net: float = Field(allow_inf_nan=False)
    gross_profit: float = Field(ge=0, allow_inf_nan=False)
    gross_loss: float = Field(ge=0, allow_inf_nan=False)
    equity: float = Field(gt=0, allow_inf_nan=False)
    peak_equity: float = Field(gt=0, allow_inf_nan=False)
    win_rate: float = Field(ge=0, le=1, allow_inf_nan=False)
    expectancy: float = Field(allow_inf_nan=False)
    brier: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)

    @property
    def profit_factor(self) -> float | None:
        return (self.gross_profit / self.gross_loss) if self.gross_loss > 0 else None

    @property
    def drawdown_fraction(self) -> float:
        return max(0.0, (self.peak_equity - self.equity) / self.peak_equity)


class DeteriorationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    min_trades: int = Field(default=30, ge=1)
    min_profit_factor: float = Field(default=1.0, gt=0)
    max_drawdown_fraction: float = Field(default=0.05, gt=0, le=1)
    win_rate_drop: float = Field(default=0.15, gt=0, le=1)
    expectancy_drop_fraction: float = Field(default=0.5, gt=0, le=1)
    calibration_brier_worsening: float = Field(default=0.05, gt=0)


class DeteriorationFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1)
    severity: Literal["info", "warning", "critical"]
    message: str = Field(min_length=1)


def detect_deterioration(
    current: PerformanceWindow,
    baseline: PerformanceWindow | None,
    config: DeteriorationConfig,
) -> list[DeteriorationFinding]:
    """Evidence-based findings; order is stable (sample, expectancy, dd, pf, drift)."""
    findings: list[DeteriorationFinding] = []

    if current.trades < config.min_trades:
        findings.append(
            DeteriorationFinding(
                code="DET_INSUFFICIENT_SAMPLE",
                severity="info",
                message=f"{current.trades} trades is below the {config.min_trades} minimum; no conclusion yet",
            )
        )
        # Metrics on tiny samples are noise; report only the sample warning.
        return findings

    if current.expectancy < 0:
        findings.append(
            DeteriorationFinding(
                code="DET_NEGATIVE_EXPECTANCY",
                severity="critical",
                message=f"expectancy {current.expectancy:.2f} is negative over {current.trades} trades",
            )
        )

    if current.drawdown_fraction > config.max_drawdown_fraction:
        findings.append(
            DeteriorationFinding(
                code="DET_DRAWDOWN_BREACH",
                severity="critical",
                message=(
                    f"drawdown {current.drawdown_fraction:.1%} exceeds "
                    f"{config.max_drawdown_fraction:.0%} limit"
                ),
            )
        )

    pf = current.profit_factor
    if pf is not None and pf < config.min_profit_factor:
        findings.append(
            DeteriorationFinding(
                code="DET_PROFIT_FACTOR_LOW",
                severity="warning",
                message=f"profit factor {pf:.2f} below {config.min_profit_factor:.2f}",
            )
        )

    if baseline is not None:
        if baseline.win_rate - current.win_rate > config.win_rate_drop:
            findings.append(
                DeteriorationFinding(
                    code="DET_WIN_RATE_DROP",
                    severity="warning",
                    message=(
                        f"win rate fell {baseline.win_rate - current.win_rate:.1%} "
                        f"(baseline {baseline.win_rate:.1%} -> {current.win_rate:.1%})"
                    ),
                )
            )
        if baseline.expectancy > 0 and current.expectancy < baseline.expectancy * (
            1.0 - config.expectancy_drop_fraction
        ):
            findings.append(
                DeteriorationFinding(
                    code="DET_EXPECTANCY_DROP",
                    severity="warning",
                    message=(
                        f"expectancy {current.expectancy:.2f} fell more than "
                        f"{config.expectancy_drop_fraction:.0%} from baseline {baseline.expectancy:.2f}"
                    ),
                )
            )
        if (
            baseline.brier is not None
            and current.brier is not None
            and current.brier - baseline.brier > config.calibration_brier_worsening
        ):
            findings.append(
                DeteriorationFinding(
                    code="DET_CALIBRATION_DRIFT",
                    severity="warning",
                    message=(
                        f"Brier score worsened {current.brier - baseline.brier:.3f} "
                        f"(baseline {baseline.brier:.3f} -> {current.brier:.3f})"
                    ),
                )
            )

    return findings


def should_suspend(findings: list[DeteriorationFinding]) -> bool:
    """Only critical findings suspend a strategy; warnings are reviewed."""
    return any(f.severity == "critical" for f in findings)


def suspension_record(findings: list[DeteriorationFinding]) -> dict:
    """Persistable record: reason, codes, and the required recovery path."""
    return {
        "suspended": should_suspend(findings),
        "codes": [f.code for f in findings if f.severity == "critical"],
        "reasons": [f.message for f in findings if f.severity == "critical"],
        "resume_requires": "revalidation in an isolated environment plus operator approval",
    }