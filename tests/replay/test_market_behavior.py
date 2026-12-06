"""Market behavior research tests (ChatGPT directive P4).

Objective statistical studies over cached XAUUSD bars: session returns,
day-of-week effects, volatility clustering, trend persistence, breakout
continuation, false-breakout frequency, retracement depth, MFE/MAE. Every
study must report sample sizes and must not present exploratory relationships
as established edges.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from pathlib import Path

from xauusd.market_behavior import (
    StudyResult,
    classify_session,
    breakout_continuation,
    retracement_depths,
    session_returns,
    session_drift_stability,
    volatility_clustering,
    false_breakout_rate,
    summarize_study,
    write_behaviour_report,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)  # Monday


def bars(prices: list[float], minutes: int = 15) -> list:
    from xauusd.domain import Bar

    out = []
    for i, p in enumerate(prices):
        out.append(
            Bar(
                symbol="XAUUSD",
                timeframe="M15",
                time=T0 + timedelta(minutes=minutes * i),
                open=p,
                high=p + 0.5,
                low=p - 0.5,
                close=p,
                tick_volume=100,
                closed=True,
            )
        )
    return out


UP = [100.0 + i for i in range(100)]


# ------------------------------------------------------------------ session classification


def test_classify_session_utc_boundaries():
    assert classify_session(datetime(2026, 1, 5, 2, 0, tzinfo=UTC)) == "asia"
    assert classify_session(datetime(2026, 1, 5, 9, 0, tzinfo=UTC)) == "london"
    assert classify_session(datetime(2026, 1, 5, 14, 0, tzinfo=UTC)) == "newyork"
    assert classify_session(datetime(2026, 1, 5, 22, 0, tzinfo=UTC)) == "late"


def test_session_returns_reports_sample_sizes():
    result = session_returns(bars(UP))
    assert result.name == "session_returns"
    for bucket in result.buckets:
        assert "n" in bucket
        assert "mean_return" in bucket
    assert result.sample_size > 0


def test_session_returns_refuses_tiny_samples():
    tiny = bars([100.0, 100.5, 101.0])
    result = session_returns(tiny)
    assert any("insufficient" in w.lower() or "sample" in w.lower() for w in result.warnings)


def test_day_of_week_breakdown_exists():
    result = session_returns(bars(UP + [200.0 + i for i in range(200)]))
    days = {b.get("dow") for b in result.buckets}
    assert days and days != {None}


# ------------------------------------------------------------------ trend / volatility


def test_volatility_clustering_reports_autocorrelation():
    result = volatility_clustering(bars(UP), window=20)
    assert result.name == "volatility_clustering"
    assert "autocorr" in result.stats
    assert result.sample_size >= 0


def test_breakout_continuation_measures_forward_return():
    prices = [100.0] * 30 + [102.0] * 30 + [104.0] * 30
    result = breakout_continuation(bars(prices), lookback=20, horizon=4)
    assert result.name == "breakout_continuation"
    assert "continuation_rate" in result.stats
    assert 0.0 <= result.stats["continuation_rate"] <= 1.0


def test_false_breakout_rate_bounds():
    prices = [100.0] * 30 + [102.0, 101.0, 100.5, 100.2, 100.1] + [100.0] * 30
    result = false_breakout_rate(bars(prices), lookback=20, horizon=4)
    assert "false_breakout_rate" in result.stats
    assert 0.0 <= result.stats["false_breakout_rate"] <= 1.0


def test_retracement_depths_are_bounded():
    prices = [100.0 + i for i in range(60)] + [130.0 - (130.0 - 150.0) * (i / 60.0) for i in range(60)]
    result = retracement_depths(bars(prices), swing_window=10)
    assert "median_depth_pct" in result.stats
    assert result.stats["median_depth_pct"] >= 0


# ------------------------------------------------------------------ reporting


# ------------------------------------------------------------------ stability


def test_session_drift_stability_reports_years_and_paired_test():
    """A session-drift claim must survive year stability and same-day pairing."""
    prices = [100.0 + 0.01 * i for i in range(400)]
    result = session_drift_stability(bars(prices), session="asia")
    assert result.name == "session_drift_stability"
    assert result.stats["years"], "per-year breakdown is the falsification test"
    assert result.stats["paired_days"] > 0
    assert "in_session_mean_bp" in result.stats


def year_bars(per_year: int = 400) -> list:
    """Bars spread across three calendar years (M15 spacing within each)."""
    from xauusd.domain import Bar

    out: list = []
    for year in (2023, 2024, 2025):
        start = datetime(year, 1, 3, tzinfo=UTC)  # a Monday
        for i in range(per_year):
            out.append(
                Bar(
                    symbol="XAUUSD",
                    timeframe="M15",
                    time=start + timedelta(minutes=15 * i),
                    open=100.0,
                    high=100.5,
                    low=99.5,
                    close=100.0,
                    tick_volume=100,
                    closed=True,
                )
            )
    return out


def test_session_drift_stability_warns_when_not_persistent():
    """Drift concentrated in one regime must be flagged, not reported as an edge."""
    series = year_bars()
    # Year 1 trends up; years 2 and 3 are flat -> the drift is regime-specific.
    trended = []
    for b in series:
        if b.time.year == 2023:
            trended.append(
                type(b)(
                    **{
                        **b.__dict__,
                        "close": b.close + 0.05,
                        "high": b.high + 0.05,
                        "low": b.low + 0.05,
                    }
                )
            )
        else:
            trended.append(b)
    result = session_drift_stability(trended, session="asia")
    assert set(result.stats["years"]) == {"2023", "2024", "2025"}
    assert any("unstable" in w.lower() for w in result.warnings), (
        f"expected a regime warning, got {result.warnings}"
    )


def test_session_drift_stability_is_exploratory():
    prices = [100.0 + 0.01 * i for i in range(400)]
    summary = summarize_study(session_drift_stability(bars(prices)))
    assert summary["exploratory"] is True


def test_summarize_study_flags_exploratory():
    result = StudyResult(
        name="session_returns",
        stats={"n": 10},
        buckets=[],
        warnings=[],
        sample_size=10,
    )
    summary = summarize_study(result)
    assert summary["exploratory"] is True  # no validation claim


def test_write_behaviour_report(tmp_path):
    results = [session_returns(bars(UP)), volatility_clustering(bars(UP))]
    path = write_behaviour_report(results, tmp_path / "behavior.json")
    import json

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    assert payload["studies"]
    assert all(s.get("sample_size") is not None for s in payload["studies"])