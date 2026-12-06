"""Sniper entry research tests (ChatGPT directive P5).

Classifies sniper entries before entry (never retrospectively), derives stops
from structural invalidation, and measures the distribution of subsequent
movement relative to initial risk. Outcome must be reported as
adverse/favorable excursion distributions, not as a hit rate.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from xauusd.sniper_research import (
    SniperCandidate,
    SniperStudy,
    evaluate_sniper_bar,
    run_sniper_study,
    summarize_sniper_study,
    write_sniper_report,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)


def bar(i: int, o: float, h: float, l: float, c: float) -> "object":
    from xauusd.domain import Bar

    return Bar(
        symbol="XAUUSD",
        timeframe="M15",
        time=T0 + timedelta(minutes=15 * i),
        open=o,
        high=h,
        low=l,
        close=c,
        tick_volume=100,
        closed=True,
    )


def factors(**over) -> "object":
    from xauusd.sniper import SniperFactors

    base = dict(
        htf_alignment=True,
        liquidity_sweep=True,
        mss=True,
        displacement=True,
        favorable_zone=True,
        zone_confluence=True,
        near_invalidation=True,
        few_obstacles=True,
        vol_adjusted_stop_ok=True,
        substantial_upside=True,
        acceptable_costs=True,
    )
    base.update(over)
    return SniperFactors(**base)


def candidate(**over) -> SniperCandidate:
    base = dict(
        symbol="XAUUSD",
        side="BUY",
        created_at=T0 + timedelta(minutes=15 * 50),
        signal_time=T0 + timedelta(minutes=15 * 50),
        entry=2000.0,
        stop=1990.0,
        atr=10.0,
        factors=factors(),
    )
    base.update(over)
    return SniperCandidate(**base)


SERIES = [bar(i, 2000.0, 2000.5, 1999.5, 2000.0) for i in range(100)]


# ------------------------------------------------------------------ classification


def test_classification_is_before_entry():
    c = candidate()
    study = evaluate_sniper_bar(SERIES, c, horizon=16)
    assert study.classification in ("SNIPER", "NONE")
    assert study.probability is None, "no numerical confidence without validation"


def test_no_entry_when_mss_missing():
    result = evaluate_sniper_bar(SERIES, candidate(factors=factors(mss=False)), horizon=16)
    assert result.classification == "NONE"
    assert any("mss" in r.lower() for r in result.reasons)


def test_no_entry_when_stop_is_inside_noise():
    result = evaluate_sniper_bar(SERIES, candidate(factors=factors(vol_adjusted_stop_ok=False)), horizon=16)
    assert result.classification == "NONE"
    assert any("stop" in r.lower() or "noise" in r.lower() for r in result.reasons)


def test_unvalidated_estimate_has_no_confidence():
    result = evaluate_sniper_bar(SERIES, candidate(), horizon=16)
    assert result.probability is None
    assert result.confidence_label == "unvalidated research estimate"


# ------------------------------------------------------------------ excursion measurement


def test_excursion_ranges_measured():
    result = evaluate_sniper_bar(SERIES, candidate(), horizon=16)
    assert result.adverse_excursion is not None
    assert result.favorable_excursion is not None
    assert result.timeout_outcome in ("timeout", "target", "stop")


def test_run_study_counts_all_candidates(tmp_path):
    results = run_sniper_study(
        m15=SERIES,
        symbol="XAUUSD",
        interval_minutes=15,
        horizon=16,
        now=T0 + timedelta(minutes=15 * 50),
        cache=tmp_path / "sniper_cache.json",
    )
    assert isinstance(results, dict)
    assert "studies" in results
    assert all("exploratory" in v for v in results["studies"].values())


def test_summarize_reports_distribution():
    study = evaluate_sniper_bar(SERIES, candidate(), horizon=16)
    summary = summarize_sniper_study([study])
    assert "n" in summary
    assert "exploratory" in summary


def test_write_report(tmp_path):
    study = evaluate_sniper_bar(SERIES, candidate(), horizon=16)
    path = write_sniper_report([study], tmp_path / "sniper.json")
    import json

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert "exploratory" in payload["label"].lower()
    assert payload["studies"]