"""Strategy laboratory research runner tests.

Each strategy family is replayed over the same cached broker data with the
same risk engine, producing per-strategy evidence (trades, expectancy,
profit factor, drawdown) and a selection-bias haircut so the best-looking
result is read against multiple testing.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from xauusd.config import load_config
from xauusd.lab_research import (
    StrategyOutcome,
    compare_strategies,
    evaluate_verdict,
    load_events_for_replay,
    run_strategy_research,
    write_comparison,
)
from xauusd.domain import SymbolSpec
from xauusd.synthetic import synthetic_bull_with_signal

UTC = timezone.utc
CACHE = Path("var/data/broker_M15_XAUUSD.parquet")


def spec() -> SymbolSpec:
    return SymbolSpec(
        symbol="XAUUSD",
        description="Gold",
        currency_profit="USD",
        digits=2,
        point=Decimal("0.01"),
        tick_size=Decimal("0.01"),
        tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"),
        volume_min=Decimal("0.01"),
        volume_max=Decimal("100"),
        stops_level_points=0,
        freeze_level_points=0,
        trade_allowed=True,
        discovered_at=datetime(2025, 11, 1, tzinfo=UTC),
    )


def _has_cache() -> bool:
    return CACHE.exists()


@pytest.fixture(scope="module")
def cache_bars():
    if not _has_cache():
        pytest.skip("cached broker bars not present")
    import pandas as pd

    from xauusd.domain import Bar

    df = pd.read_parquet(CACHE)
    bars = [
        Bar(
            symbol="XAUUSD",
            timeframe="M15",
            time=row.time.to_pydatetime(),
            open=float(row.open),
            high=float(row.high),
            low=float(row.low),
            close=float(row.close),
            tick_volume=int(row.tick_volume),
            closed=True,
        )
        for row in df.itertuples()
    ]
    return bars


@pytest.fixture(scope="module")
def events():
    if not _has_cache():
        pytest.skip("cached broker bars not present")
    return load_events_for_replay()


# ------------------------------------------------------------------ outcome model


def _fixture(name: str, **over) -> dict:
    base = dict(
        strategy=name,
        version="v1",
        trades=10,
        winners=6,
        net=50.0,
        gross_profit=180.0,
        gross_loss=130.0,
        max_drawdown=40.0,
        expectancy=5.0,
        avg_r=0.25,
        best_trade_share=0.2,
        params_hash="abc",
        dataset_version="ds-test",
        holdout_trades=4,
        holdout_expectancy=3.0,
        expectancy_double_cost=5.0,
    )
    base.update(over)
    return base


def _outcome(name: str, **over) -> StrategyOutcome:
    return StrategyOutcome(**_fixture(name, **over))


def test_promotion_gates_applied():
    outcomes = [
        _outcome("weak", trades=10, net=-20.0, expectancy=-2.0),
        _outcome("good", trades=250, net=400.0, gross_profit=900.0, gross_loss=500.0,
                 max_drawdown=30.0, expectancy=5.0, holdout_trades=210, holdout_expectancy=4.0,
                 best_trade_share=0.1),
    ]
    comparison = compare_strategies(outcomes)
    verdicts = {o.strategy: v for o, v in comparison.outcomes_with_verdicts}
    assert verdicts["weak"]["verdict"] == "REJECTED"
    assert verdicts["good"]["verdict"] == "ELIGIBLE"
    assert comparison.experiment_log_entries, "every run is logged as an experiment"


def test_sample_size_gate():
    outcome = _outcome("tiny", trades=3, net=17.0, expectancy=5.79, gross_profit=40.0, gross_loss=23.0)
    comparison = compare_strategies([outcome])
    verdict = comparison.outcomes_with_verdicts[0][1]  # verdict for the single run
    assert "REJECTED" in verdict["verdict"]
    assert verdict["reasons"]


def test_insufficient_gross_loss_is_not_a_promotion():
    """Profit factor is undefined (not infinite) with no losses: no evidence."""
    outcome = _outcome("flawless", trades=10, winners=10, net=100.0, gross_profit=100.0, gross_loss=0.0,
                       expectancy=10.0)
    comparison = compare_strategies([outcome])
    assert "REJECTED" in comparison.outcomes_with_verdicts[0][1]["verdict"]


def test_write_comparison(tmp_path):
    outcomes = [_outcome("a"), _outcome("b", net=80.0)]
    comparison = compare_strategies(outcomes)
    path = write_comparison(comparison, tmp_path / "lab_comparison.json")
    import json

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    assert payload["strategies"] == ["a", "b"]
    assert len(payload["outcomes"]) == 2


def test_run_strategy_research_on_synthetic_series(tmp_path):
    """End-to-end: every registered strategy runs over one small series."""
    from xauusd.strategies_lab import default_registry

    bars = synthetic_bull_with_signal(n_pre=300, n_post=40)
    results = run_strategy_research(
        strategies=sorted(s.name for s in default_registry().all()),
        m15=bars,
        spec=spec(),
        config=load_config(),
        events=[],
        max_bars=16,
        spread=0.02,
        workdir=tmp_path,
    )
    assert isinstance(results, dict)
    assert set(results) == {s.name for s in default_registry().all()}


def test_run_strategy_research_reports_progress(tmp_path):
    """A long multi-strategy run must not be a black box."""
    from xauusd.strategies_lab import default_registry

    bars = synthetic_bull_with_signal(n_pre=300, n_post=40)
    names = sorted(s.name for s in default_registry().all())
    seen: list[str] = []
    run_strategy_research(
        strategies=names,
        m15=bars,
        spec=spec(),
        config=load_config(),
        events=[],
        max_bars=16,
        spread=0.02,
        workdir=tmp_path,
        progress=lambda done, total, name: seen.append(f"{done}/{total}:{name}"),
    )
    assert len(seen) == len(names)
    assert all(entry.split(":")[1] in names for entry in seen)
    assert seen[0].startswith("1/")


def test_doubled_cost_stress_gate():
    """PLAN section 9 / STRATEGY_RESEARCH_NEXT require positive expectancy with
    doubled spread. An edge that survives one spread but not two is not an edge."""
    base = _fixture(
        "cost-stress", trades=250, winners=140,
        net=500.0, gross_profit=900.0, gross_loss=400.0, max_drawdown=30.0,
        avg_r=0.2, best_trade_share=0.15,
        holdout_trades=210, holdout_expectancy=1.5,
    )
    # 250 trades, 1 lot each: doubled spread costs 0.40 * 100 * 1 = $40 more per
    # trade, i.e. $10,000 total against $500 net -> must be rejected.
    outcome = StrategyOutcome(
        **dict(base, expectancy=2.0,
               expectancy_double_cost=2.0 - (0.40 * 100.0 * 250) / 250),
    )
    verdict = evaluate_verdict(outcome)
    assert verdict["verdict"] == "REJECTED"
    assert any("doubled spread" in r for r in verdict["reasons"])

    # Same strategy where the edge is large enough to absorb the stress.
    survivor = StrategyOutcome(
        **dict(base, net=20000.0, expectancy=80.0, expectancy_double_cost=40.0)
    )
    assert evaluate_verdict(survivor)["verdict"] == "ELIGIBLE"


def test_doubled_cost_gate_is_skipped_when_not_measured():
    """An unmeasured cost stress must not silently pass as a success: it is
    reported, not omitted."""
    outcome = StrategyOutcome(
        **_fixture("na", expectancy=3.0, holdout_trades=210, holdout_expectancy=2.0,
                    max_drawdown=30.0, best_trade_share=0.15, net=1000.0,
                    gross_profit=900.0, gross_loss=400.0,
                    expectancy_double_cost=None),
    )
    verdict = evaluate_verdict(outcome)
    assert verdict["verdict"] == "REJECTED", "an unmeasured cost stress cannot be ELIGIBLE"


def test_outcome_from_result_rebuilds_cost_stress_exactly(tmp_path):
    """Gates must be re-derivable from recorded trades without re-replaying.

    The doubled-spread stress is recomputed from each trade's own lot size, so
    it must match the arithmetic, not a modelled average.
    """
    import json

    from xauusd.lab_research import outcome_from_result  # noqa: F401

    result = {
        "metrics": {"trades": 3, "net": 100.0, "expectancy": 100 / 3, "avg_r": 0.5,
                    "max_drawdown": 10.0},
        "blocked_counts": {},
        "trades": [
            {"decision_id": "a", "side": "BUY", "signal_time": "2026-01-01T00:00:00+00:00",
             "entry_time": "2026-01-01T00:00:00+00:00", "entry": 2000.0, "exit": 2005.0,
             "exit_time": "2026-01-01T04:00:00+00:00", "exit_reason": "target",
             "lots": "1.0", "cash_risk": 50.0, "net_pnl": 200.0, "r_multiple": 4.0,
             "session": "london"},
            {"decision_id": "b", "side": "SELL", "signal_time": "2026-02-01T00:00:00+00:00",
             "entry_time": "2026-02-01T00:00:00+00:00", "entry": 2100.0, "exit": 2095.0,
             "exit_time": "2026-02-01T04:00:00+00:00", "exit_reason": "target",
             "lots": "0.5", "cash_risk": 25.0, "net_pnl": 100.0, "r_multiple": 4.0,
             "session": "newyork"},
        ],
    }
    path = tmp_path / "lab_demo.json"
    path.write_text(json.dumps(result), encoding="utf-8")
    outcome = outcome_from_result(path, spread=0.40)
    assert outcome.trades == 2
    assert outcome.net == 300.0
    # 3-trade-per-run arithmetic: extra cost = (0.40 * 100 * 1.0) + (0.40 * 100 * 0.5)
    # = $60 total over 2 trades = $30/trade; expectancy is 150/trade -> 120.
    assert outcome.expectancy == 150.0
    assert outcome.expectancy_double_cost == 120.0
    assert outcome.holdout_trades == 1, "the chronologically last trade is the holdout"
    assert "out-of-sample trades 1" in " ".join(evaluate_verdict(outcome)["reasons"])


def test_load_events_for_replay_refuses_a_broken_release_feed():
    """The live FRED feed returns a FOMC date every day (verified 2026-12-08:
    1463 dates in 1462 days). The sanity check must refuse it rather than hand a
    corrupted calendar to the entry gate - this is the defect that caused the
    2026-12-08 scanner/demo divergence.
    """
    if not _has_cache():
        pytest.skip("cached broker bars not present")
    from xauusd.data.providers import ProviderError

    with pytest.raises(ProviderError, match="feed is broken"):
        load_events_for_replay()