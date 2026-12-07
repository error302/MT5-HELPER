"""Opportunity research layer: signals before risk limits."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from xauusd.domain import SymbolSpec
from xauusd.opportunity_scan import (
    Opportunity,
    _max_concurrent,
    scan_opportunities,
    summarize_opportunities,
    write_opportunity_report,
)
from tests.replay.test_broker_day_reset import multi_day_series, spec

UTC = timezone.utc
T0 = datetime(2026, 1, 5, tzinfo=UTC)


def test_scan_records_every_candidate_without_limits():
    """The opportunity layer must NOT consult risk gates; it records all of them."""
    bars = multi_day_series(business_days=4, warmup_days=2)

    def every_bar(m15, index):
        b = m15[index]
        return ("BUY", b.close, b.close - 1.0, b.close + 3.0)

    found = scan_opportunities(
        m15=bars, spec=spec(), generate=every_bar, spread=0.02, lots=0.01, horizon=4
    )
    # One candidate per bar: the opportunity layer applies no cap at all.
    assert len(found) > 100, f"expected an unrestricted scan, got {len(found)}"


def test_scan_respects_horizon_and_skips_unfilled():
    bars = multi_day_series(business_days=3, warmup_days=2)

    def every_bar(m15, index):
        b = m15[index]
        return ("SELL", b.close, b.close + 1.0, b.close - 3.0)

    found = scan_opportunities(
        m15=bars, spec=spec(), generate=every_bar, spread=0.02, lots=0.01, horizon=4
    )
    assert found
    for o in found:
        assert o.bars_held <= 4, "the horizon is a bound, not a suggestion"


def test_max_concurrent_counts_simultaneous_positions():
    def opp(start_min, end_min, r=1.0):
        return Opportunity(
            index=0, side="BUY", signal_time=T0 + timedelta(minutes=start_min),
            entry=2000.0, stop=1990.0, target=2030.0, lots=0.01, cash_risk=10.0,
            net_pnl=1.0, r_multiple=r, bars_held=1, exit_reason="target",
            exit_time=T0 + timedelta(minutes=end_min),
        )

    # Three overlapping then one after.
    seq = [opp(0, 100), opp(10, 110), opp(20, 120), opp(200, 300)]
    assert _max_concurrent(seq) == 3


def test_summary_flags_overlap_as_an_upper_bound():
    def opp(i, start, end):
        return Opportunity(
            index=i, side="BUY", signal_time=T0 + timedelta(minutes=start),
            entry=2000.0, stop=1990.0, target=2030.0, lots=0.01, cash_risk=10.0,
            net_pnl=5.0, r_multiple=0.5, bars_held=1, exit_reason="target",
            exit_time=T0 + timedelta(minutes=end),
        )

    ops = [opp(0, 0, 100), opp(1, 50, 150)]
    study = summarize_opportunities(ops, accepted=[ops[0]], strategy="s")
    assert study.stats["overlapping_pairs"] == 1
    assert study.stats["max_concurrent_possible"] == 2
    assert "upper bound" in study.stats["note"]
    assert study.exploratory is True


def test_empty_scan_does_not_crash():
    study = summarize_opportunities([], accepted=[], strategy="empty")
    assert study.stats["opportunities"] == 0
    assert study.stats["expectancy"] is None
    assert study.stats["acceptance_rate"] is None


def test_report_writes_and_labels_itself(tmp_path):
    bars = multi_day_series(business_days=2, warmup_days=2)

    def every_bar(m15, index):
        b = m15[index]
        return ("BUY", b.close, b.close - 1.0, b.close + 3.0)

    ops = scan_opportunities(m15=bars, spec=spec(), generate=every_bar, horizon=2)
    study = summarize_opportunities(ops, accepted=[ops[0]] if ops else [], strategy="s")
    path = write_opportunity_report(study, tmp_path / "opp.json")
    import json

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert "NOT an achievable account" in payload["label"]
    assert "upper bound" in payload["summary"]["note"]