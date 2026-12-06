"""Monitoring tests: performance deterioration detection and champion/challenger
model governance (directive sections 19-20).

Deterioration must be evidence-based (minimum sample), produce machine codes
with severity, and only critical findings may suspend a strategy. Model
promotion must never be automatic: shadow evidence is necessary, explicit
operator approval is required, and history is kept.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from xauusd.champions import (
    ModelRecord,
    ShadowResult,
    evaluate_challenger,
    promote,
)
from xauusd.monitoring import (
    DeteriorationConfig,
    PerformanceWindow,
    detect_deterioration,
    should_suspend,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def window(**over) -> PerformanceWindow:
    base = dict(
        trades=50, wins=25, net=500.0, gross_profit=2000.0, gross_loss=1500.0,
        equity=10500.0, peak_equity=10600.0,
        win_rate=0.5, expectancy=10.0, brier=0.22,
    )
    base.update(over)
    return PerformanceWindow(**base)


# ------------------------------------------------------------------ deterioration


def test_insufficient_sample_reports_info_only():
    findings = detect_deterioration(window(trades=5), None, DeteriorationConfig(min_trades=30))
    codes = [f.code for f in findings]
    assert "DET_INSUFFICIENT_SAMPLE" in codes
    assert should_suspend(findings) is False


def test_negative_expectancy_suspends():
    findings = detect_deterioration(
        window(expectancy=-2.0, net=-100.0), None, DeteriorationConfig(min_trades=30)
    )
    negative = next(f for f in findings if f.code == "DET_NEGATIVE_EXPECTANCY")
    assert negative.severity == "critical"
    assert should_suspend(findings) is True


def test_drawdown_breach_suspends():
    # 10600 peak -> 9900 equity = 700/10600 > 5%
    findings = detect_deterioration(
        window(equity=9900.0, peak_equity=10600.0), None, DeteriorationConfig(max_drawdown_fraction=0.05)
    )
    assert any(f.code == "DET_DRAWDOWN_BREACH" and f.severity == "critical" for f in findings)
    assert should_suspend(findings) is True


def test_profit_factor_breach_warns():
    findings = detect_deterioration(
        window(gross_profit=900.0, gross_loss=1000.0), None, DeteriorationConfig(min_profit_factor=1.0)
    )
    assert any(f.code == "DET_PROFIT_FACTOR_LOW" and f.severity == "warning" for f in findings)
    assert should_suspend(findings) is False


def test_win_rate_drop_vs_baseline_warns():
    base = window(win_rate=0.55)
    current = window(win_rate=0.35)
    findings = detect_deterioration(current, base, DeteriorationConfig(win_rate_drop=0.15))
    assert any(f.code == "DET_WIN_RATE_DROP" for f in findings)


def test_expectancy_drop_vs_baseline_warns():
    base = window(expectancy=20.0)
    current = window(expectancy=5.0)
    findings = detect_deterioration(current, base, DeteriorationConfig(expectancy_drop_fraction=0.5))
    assert any(f.code == "DET_EXPECTANCY_DROP" for f in findings)


def test_calibration_drift_warns():
    base = window(brier=0.20)
    current = window(brier=0.30)
    findings = detect_deterioration(current, base, DeteriorationConfig(calibration_brier_worsening=0.05))
    assert any(f.code == "DET_CALIBRATION_DRIFT" for f in findings)


def test_healthy_window_has_no_findings():
    findings = detect_deterioration(window(), None, DeteriorationConfig())
    assert findings == []
    assert should_suspend(findings) is False


def test_findings_are_immutable_and_structured():
    findings = detect_deterioration(window(expectancy=-1.0), None, DeteriorationConfig())
    f = findings[0]
    assert f.code and f.message and f.severity in ("info", "warning", "critical")
    with pytest.raises(ValidationError):
        f.severity = "info"


def test_one_losing_trade_is_not_evidence():
    """A single losing trade must not trigger modification (directive section 20)."""
    findings = detect_deterioration(
        window(trades=1, wins=0, net=-50.0, expectancy=-50.0),
        None,
        DeteriorationConfig(min_trades=30),
    )
    assert not any(f.severity == "critical" for f in findings)
    assert should_suspend(findings) is False


# ------------------------------------------------------------------ champion/challenger


def model(mid: str, *, brier: float = 0.20, expectancy: float = 5.0) -> ModelRecord:
    return ModelRecord(
        model_id=mid, version=f"{mid}-v1", brier=brier, net_expectancy=expectancy,
        dataset_version="ds-1", trained_at=NOW,
    )


def shadow(**over) -> ShadowResult:
    base = dict(trades=150, brier=0.18, net_expectancy=6.0)
    base.update(over)
    return ShadowResult(**base)


def test_challenger_with_better_shadow_evidence_is_recommended():
    rec = evaluate_challenger(model("champ"), model("chal", brier=0.21, expectancy=3.0), shadow())
    assert rec.recommended is True
    assert rec.reasons and any("brier" in r.lower() for r in rec.reasons)


def test_challenger_with_worse_brier_rejected():
    rec = evaluate_challenger(model("champ"), model("chal"), shadow(brier=0.25))
    assert rec.recommended is False


def test_challenger_with_insufficient_shadow_trades_rejected():
    rec = evaluate_challenger(model("champ"), model("chal"), shadow(trades=10))
    assert rec.recommended is False
    assert any("shadow" in r.lower() for r in rec.reasons)


def test_challenger_with_negative_expectancy_rejected():
    rec = evaluate_challenger(model("champ"), model("chal"), shadow(net_expectancy=-1.0))
    assert rec.recommended is False


def test_promotion_never_automatic():
    rec = evaluate_challenger(model("champ"), model("chal"), shadow())
    assert rec.recommended is True
    with pytest.raises(ValueError):
        promote(model("champ"), model("chal"), shadow(), approval="auto", history=[])
    with pytest.raises(ValueError):
        promote(model("champ"), model("chal"), shadow(), approval="", history=[])


def test_promotion_with_explicit_approval_records_history():
    history: list[str] = []
    new_champ = promote(model("champ"), model("chal"), shadow(), approval="APPROVE-MODEL", history=history)
    assert new_champ.model_id == "chal"
    assert len(history) == 1
    assert "champ" in history[0] and "chal" in history[0]


def test_promotion_rejected_when_evidence_insufficient():
    history: list[str] = []
    with pytest.raises(ValueError):
        promote(model("champ"), model("chal"), shadow(brier=0.30), approval="APPROVE-MODEL", history=history)
    assert history == []