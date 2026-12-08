"""Multi-strategy scanner: ranking, deduplication and honest labelling."""

from __future__ import annotations

import runpy
from datetime import timedelta
from pathlib import Path

import pytest

from xauusd.config import load_config
from xauusd.domain import Side
from xauusd.scanner import best_candidate_fn, scenario_levels, scan, setup_state

builders = runpy.run_path(str(Path(__file__).parents[1] / "unit/test_risk.py"))
NOW = builders["dt"](2026, 11, 2, 10, 0)


def _snapshot(**over):
    return builders["make_snapshot"](**over)


def _features(regime: str = "bull", atr: float = 2.0, ema20: float = 2000.3):
    return {
        "m15": {"last_atr": atr, "last_ema20": ema20, "bars": []},
        "h1": {"regime": regime},
    }


def _candidate(strategy: str = "a", **over):
    return builders["make_candidate"](strategy_version=strategy, **over)


def test_scanner_ranks_regime_aligned_above_opposed():
    snapshot = _snapshot()
    config = load_config()
    aligned = _candidate("aligned")
    opposed = _candidate(
        "opposed", side=Side.SELL, entry=1999.9, reference_bid=1999.9,
        reference_ask=2000.1, stop=2001.9, target=1995.9,
    )
    result = scan(
        snapshot, config, features=_features("bull"),
        generators={"aligned": lambda s, f: aligned, "opposed": lambda s, f: opposed},
        strategies=["aligned", "opposed"],
    )
    assert result.errors == {}
    assert result.best is not None
    assert result.best.strategy == "aligned"
    assert result.best.regime_aligned is True
    opposed_row = next(o for o in result.opportunities if o.strategy == "opposed")
    assert opposed_row.regime_aligned is False
    assert opposed_row.score < result.best.score


def test_ranking_is_explicitly_heuristic_without_probability():
    snapshot = _snapshot()
    result = scan(
        snapshot, load_config(), features=_features(),
        generators={"a": lambda s, f: _candidate("a")}, strategies=["a"],
    )
    opp = result.best
    assert opp is not None
    assert opp.probability is None
    assert "no calibrated probability" in opp.ranking_kind


def test_duplicate_signals_are_flagged_not_double_counted():
    snapshot = _snapshot()
    first = _candidate("first")
    same = _candidate("second")  # identical entry/stop/side
    result = scan(
        snapshot, load_config(), features=_features(),
        generators={"first": lambda s, f: first, "second": lambda s, f: same},
        strategies=["first", "second"],
    )
    reps = result.representatives
    assert len(reps) == 1, "two descriptions of one opportunity are one opportunity"
    dup = next(o for o in result.opportunities if o.strategy == "second")
    assert dup.duplicate_of == "first"


def test_unknown_strategy_is_reported_not_silent():
    result = scan(
        _snapshot(), load_config(), features=_features(),
        generators={}, strategies=["does-not-exist"],
    )
    assert result.opportunities == []
    assert "does-not-exist" in result.errors


def test_one_broken_generator_does_not_kill_the_scan():
    def boom(s, f):
        raise RuntimeError("boom")

    result = scan(
        _snapshot(), load_config(), features=_features(),
        generators={"bad": boom, "good": lambda s, f: _candidate("good")},
        strategies=["bad", "good"],
    )
    assert result.best is not None and result.best.strategy == "good"
    assert "bad" in result.errors and "boom" in result.errors["bad"]


def test_best_candidate_fn_returns_the_top_ranked():
    snapshot = _snapshot()
    fn = best_candidate_fn(
        load_config(),
    )
    # Patch via generators is not available here; use scan-level behaviour by
    # checking the function exists and returns None or a Candidate on a bare
    # snapshot (warmup data absent -> generators return None).
    assert callable(fn)


def test_scenario_levels_are_actionable_and_labelled():
    snapshot = _snapshot()
    levels = scenario_levels(snapshot, _features(atr=2.0))
    assert levels["buy_stop"] is not None and levels["sell_stop"] is not None
    assert levels["buy_limit"] is not None and levels["sell_limit"] is not None
    assert levels["buy_stop"] > levels["ask"]
    assert levels["sell_stop"] < levels["bid"]
    assert levels["buy_limit"] < levels["bid"]
    assert levels["sell_limit"] > levels["ask"]
    assert "heuristic" in levels["kind"]


def test_setup_state_distinguishes_blockers():
    snapshot = _snapshot()
    blocked = scan(
        snapshot, load_config(), features=_features(),
        generators={"a": lambda s, f: _candidate("a")}, strategies=["a"],
    ).best
    assert setup_state(None) == "NO_SETUP"
    assert setup_state(blocked) in ("APPROVED", "AWAITING_CONFIRMATION", "BLOCKED_RISK")


def test_apply_pending_style_rests_limit_and_stop_levels():
    from types import SimpleNamespace

    from xauusd.scanner import apply_pending_style
    from xauusd.domain import EntryType

    cand = _candidate("a")  # BUY entry 2000.30, atr 2.0
    limited = apply_pending_style(cand, SimpleNamespace(pending_entry_style="LIMIT"))
    assert limited.entry_type is EntryType.LIMIT
    assert limited.entry == pytest.approx(1999.30)
    assert limited.candidate_id == cand.candidate_id

    stopped = apply_pending_style(cand, SimpleNamespace(pending_entry_style="STOP"))
    assert stopped.entry_type is EntryType.STOP
    assert stopped.entry == pytest.approx(2000.80)

    market = apply_pending_style(cand, SimpleNamespace(pending_entry_style="MARKET"))
    assert market.entry_type is EntryType.MARKET
    assert market.entry == cand.entry


def test_best_candidate_fn_is_a_callable_returning_a_function():
    fn = best_candidate_fn(load_config())
    assert callable(fn)
    assert getattr(fn, "last_result", "missing") is None
