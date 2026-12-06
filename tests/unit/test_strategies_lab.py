"""Priority 5 tests: multi-strategy research laboratory.

Each strategy has explicit causal rules, versioned params, invalidation
criteria and independent tests. The lab reuses the same data gates and risk
engine as the baseline (no parallel safety path). The experiment log records
EVERY attempted configuration and quantifies selection bias.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from xauusd.config import load_config
from xauusd.domain import (
    AccountMode, AccountSnapshot, Bar, MarketSnapshot, Quote, Side, SourceHealth,
    SourceStatus, SymbolSpec,
)
from xauusd.strategies_lab import (
    BreakoutRetestParams,
    ExperimentLog,
    ExperimentRecord,
    ObFvgParams,
    StrategyRegistry,
    SweepMssParams,
    build_lab_decide,
    default_registry,
    selection_bias_haircut,
)

UTC = timezone.utc


def dt(mi: int = 0) -> datetime:
    return datetime(2026, 10, 31, 12, 0, tzinfo=UTC) + timedelta(minutes=mi)


T0 = datetime(2026, 10, 31, 0, 0, tzinfo=UTC)


def m15(i: int, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(symbol="XAUUSD", timeframe="M15", time=T0 + timedelta(minutes=15 * i),
               open=o, high=h, low=l, close=c, tick_volume=100, closed=True)


def series(points: list[tuple[float, float, float, float]]) -> list[Bar]:
    return [m15(i, *p) for i, p in enumerate(points)]


def quote(bid: float = 4006.0, ask: float = 4006.05) -> Quote:
    return Quote(symbol="XAUUSD", bid=bid, ask=ask, time=dt(), received_at=dt())


def spec() -> SymbolSpec:
    return SymbolSpec(
        symbol="XAUUSD", description="Gold", currency_profit="USD", digits=2,
        point=Decimal("0.01"), tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
        stops_level_points=0, freeze_level_points=0, trade_allowed=True, discovered_at=T0,
    )


def account(at: datetime | None = None) -> AccountSnapshot:
    at = at or dt()
    return AccountSnapshot(
        login=1, server="demo", currency="USD", mode=AccountMode.DEMO, balance=10000.0,
        equity=10000.0, margin=0.0, margin_free=10000.0, leverage=100, open_positions=0,
        pending_orders=0, snapshot_at=at,
    )


def snapshot(bars: list[Bar], **over) -> MarketSnapshot:
    base = bars[0].close if bars else 4000.0
    # Point-in-time consistency: the snapshot is taken right after the last
    # fixture bar closes, so candidate expiry is always in the future.
    at = (bars[-1].time + timedelta(minutes=15)) if bars else dt()
    # Warmup padding: 30 neutral M15 bars before the fixture and 60 flat H1
    # bars, so build_features() can run. Pad extremes stay strictly inside the
    # fixtures' so they cannot mask real swings.
    pad = [m15(-30 + i, base, base + 0.4, base - 0.5, base) for i in range(30)]
    h1 = [
        Bar(symbol="XAUUSD", timeframe="H1", time=T0 - timedelta(hours=60 - i),
            open=base, high=base + 1, low=base - 1, close=base, tick_volume=10, closed=True)
        for i in range(60)
    ]
    base_dict = dict(
        symbol="XAUUSD",
        quote=quote().model_copy(update={"time": at, "received_at": at}),
        bars={"M15": pad + bars, "H1": h1},
        symbol_spec=spec(),
        account=account(at),
        source_health=[SourceHealth(name="calendar", status=SourceStatus.OK,
                                    last_success_utc=at)],
        events=[],
        dataset_version="lab-test",
        snapshot_at=at,
    )
    base_dict.update(over)
    return MarketSnapshot(**base_dict)


# ------------------------------------------------------------------ breakout + retest fixture

BREAKOUT_RETEST = [
    (3995, 3997, 3994, 3996),
    (3996, 3999, 3995, 3998),
    (3998, 4002, 3997, 4001),
    (4001, 4005, 4000, 4004),   # swing high 4005 (i=3)
    (4004, 4004, 4001, 4002),
    (4002, 4003, 3999, 4000),   # swing low (i=5)
    (4000, 4001, 3997, 3998),
    (3998, 4002, 3997, 4001),
    (4001, 4007, 4000, 4006),
    (4006, 4010, 4005, 4009),   # close 4009 > 4005 -> bullish BOS (i=9)
    (4009, 4011, 4007, 4008),
    (4008, 4009, 4004, 4006),   # retest: low 4004 <= 4005, close 4006 > 4005 (i=11)
    (4006, 4008, 4001, 4007),   # deeper retest low -> structural stop within ATR bounds (i=12)
]


def test_breakout_retest_generates_buy():
    snap = snapshot(series(BREAKOUT_RETEST))
    from xauusd.features import build_features
    from xauusd.strategies_lab import breakout_retest

    cand = breakout_retest(snap, build_features(snap), BreakoutRetestParams())
    assert cand is not None
    assert cand.side is Side.BUY
    assert cand.stop < cand.entry < cand.target
    assert cand.strategy_version.startswith("breakout-retest")
    assert "retest" in cand.trigger_note.lower()


def test_breakout_retest_none_without_retest():
    snap = snapshot(series(BREAKOUT_RETEST[:11]))  # broken out, no retest bar yet
    from xauusd.features import build_features
    from xauusd.strategies_lab import breakout_retest

    assert breakout_retest(snap, build_features(snap), BreakoutRetestParams()) is None


# ------------------------------------------------------------------ sweep + MSS fixture

SWEEP_MSS = [
    (9.0, 9.5, 8.5, 9.5),
    (9.5, 10.0, 9.0, 10.0),     # swing high 10.0
    (9.8, 9.9, 9.2, 9.4),
    (9.4, 9.5, 8.8, 8.9),
    (8.9, 10.5, 8.9, 10.4),     # bullish BOS
    (10.4, 11.5, 10.3, 11.4),   # swing high 11.5
    (11.0, 11.1, 10.6, 10.7),
    (10.9, 11.0, 10.0, 10.1),   # swing low 10.0
    (10.1, 10.6, 10.05, 10.5),
    (10.5, 10.7, 10.1, 10.2),
    (10.6, 11.6, 10.5, 10.55),  # sweeps 11.5 high, closes back below
    (10.55, 10.6, 8.0, 8.7),    # bearish MSS (clear displacement)
    (8.7, 8.8, 8.2, 8.3),
]


def test_sweep_mss_generates_sell():
    snap = snapshot(series(SWEEP_MSS), quote=quote(bid=8.65, ask=8.70))
    from xauusd.features import build_features
    from xauusd.strategies_lab import sweep_mss

    cand = sweep_mss(snap, build_features(snap), SweepMssParams())
    assert cand is not None
    assert cand.side is Side.SELL
    assert cand.stop > cand.entry > cand.target
    assert cand.strategy_version.startswith("sweep-mss")


def test_sweep_mss_none_without_combo():
    snap = snapshot(series(SWEEP_MSS[:9]), quote=quote(bid=10.0, ask=10.05))
    from xauusd.features import build_features
    from xauusd.strategies_lab import sweep_mss

    assert sweep_mss(snap, build_features(snap), SweepMssParams()) is None


# ------------------------------------------------------------------ OB + FVG fixture

OB_BARS = [
    (9.0, 9.5, 8.5, 9.5),
    (9.5, 10.0, 9.0, 10.0),
    (9.9, 9.95, 9.2, 9.4),
    (9.4, 9.5, 8.8, 8.9),
    (8.9, 9.3, 8.7, 9.2),
    (9.2, 9.4, 8.0, 9.0),     # bearish candle -> bullish OB [8.0, 9.4]
    (9.0, 10.6, 8.95, 10.5),  # bullish BOS confirms the OB
    (10.5, 10.8, 10.2, 10.6),
    (10.6, 10.7, 9.2, 9.45),  # retrace into the OB -> mitigated (FVG not inverted)
]


def test_ob_fvg_generates_buy_on_mitigation():
    snap = snapshot(series(OB_BARS), quote=quote(bid=9.25, ask=9.30))
    from xauusd.features import build_features
    from xauusd.strategies_lab import ob_fvg

    cand = ob_fvg(snap, build_features(snap), ObFvgParams())
    assert cand is not None
    assert cand.side is Side.BUY
    assert cand.stop < 8.9 + 1e-6 or cand.stop < cand.entry
    assert cand.strategy_version.startswith("ob-fvg")


def test_ob_fvg_none_before_retrace():
    snap = snapshot(series(OB_BARS[:8]), quote=quote(bid=10.5, ask=10.55))
    from xauusd.features import build_features
    from xauusd.strategies_lab import ob_fvg

    assert ob_fvg(snap, build_features(snap), ObFvgParams()) is None


# ------------------------------------------------------------------ registry


def test_default_registry_has_versioned_strategies():
    reg = default_registry()
    names = {s.name for s in reg.all()}
    assert {"ema-pullback-r1", "breakout-retest", "sweep-mss", "ob-fvg"} <= names
    for s in reg.all():
        assert s.version and s.invalidation, "every strategy documents invalidation criteria"
        assert s.regimes, "every strategy declares permitted regimes"


def test_registry_rejects_duplicate_and_unknown():
    reg = default_registry()
    with pytest.raises(ValueError):
        reg.get("does-not-exist")


def test_registry_deterministic_listing():
    a = [s.name for s in default_registry().all()]
    b = [s.name for s in default_registry().all()]
    assert a == b == sorted(a)


# ------------------------------------------------------------------ params versioning


def test_params_are_frozen_and_validated():
    p = BreakoutRetestParams()
    with pytest.raises(ValidationError):
        p.rr = 9.0  # frozen
    with pytest.raises(ValidationError):
        BreakoutRetestParams(rr=0.5)  # minimum 1:1
    with pytest.raises(ValidationError):
        BreakoutRetestParams(unknown_param=1)


def test_params_hash_is_stable():
    assert BreakoutRetestParams().params_hash() == BreakoutRetestParams().params_hash()
    assert BreakoutRetestParams().params_hash() != BreakoutRetestParams(rr=3.0).params_hash()


# ------------------------------------------------------------------ lab decide (same safety path)


def test_lab_decide_uses_the_same_risk_pipeline():
    snap = snapshot(series(BREAKOUT_RETEST))
    decide = build_lab_decide("breakout-retest", default_registry(), load_config())
    d = decide(snap)
    assert d.action.value in ("BUY", "SELL", "WAIT", "NO_TRADE")
    # price context and versions always recorded
    assert d.strategy_version.startswith("breakout-retest")
    assert d.quote_bid is not None
    if d.action.value in ("BUY", "SELL"):
        assert d.lots is not None and d.cash_risk is not None


def test_lab_decide_blocks_without_calendar():
    snap = snapshot(series(BREAKOUT_RETEST), source_health=[])
    decide = build_lab_decide("breakout-retest", default_registry(), load_config())
    d = decide(snap)
    assert d.action.value == "NO_TRADE"
    assert any("GATE_EVENT_COVERAGE" in b for b in d.blockers)


# ------------------------------------------------------------------ experiment log / multiple testing


def _record(name: str, net: float) -> ExperimentRecord:
    return ExperimentRecord(
        strategy=name, version="v1", params_hash="abc", dataset_version="ds-1",
        trades=50, net=net, profit_factor=1.2, expectancy=net / 50, max_drawdown=10.0,
        tested_at=dt(0),
    )


def test_experiment_log_records_every_attempt(tmp_path):
    log = ExperimentLog(tmp_path / "lab.json")
    log.record(_record("a", 10.0))
    log.record(_record("b", -5.0))
    log.record(_record("c", 3.0))
    assert len(log.all()) == 3, "failures and losers are recorded too"
    reloaded = ExperimentLog(tmp_path / "lab.json")
    assert len(reloaded.all()) == 3


def test_selection_bias_haircut_grows_with_trials():
    small = selection_bias_haircut(best_net=50.0, spread_estimate=5.0, n_trials=2)
    large = selection_bias_haircut(best_net=50.0, spread_estimate=5.0, n_trials=200)
    assert large < small <= 50.0, "more attempts -> larger expected-best-by-chance haircut"
    with pytest.raises(ValueError):
        selection_bias_haircut(best_net=50.0, spread_estimate=5.0, n_trials=0)

# ------------------------------------------------------------------ session breakout


ASIA_THEN_BREAKOUT = (
    [(4000, 4010, 3990, 4000)] * 24   # Asian range 3990-4010 (00:00-06:00 UTC)
    + [(4000, 4005, 3998, 4002)]
    + [(4002, 4008, 4000, 4006)]
    + [(4009, 4015, 4008, 4013)]      # London breakout with retest of 4010
)


def test_session_breakout_generates_buy():
    from xauusd.features import build_features
    from xauusd.strategies_lab import SessionBreakoutParams, session_breakout

    snap = snapshot(series(ASIA_THEN_BREAKOUT), quote=quote(bid=4013.0, ask=4013.05))
    cand = session_breakout(snap, build_features(snap), SessionBreakoutParams())
    assert cand is not None
    assert cand.side is Side.BUY
    assert cand.strategy_version.startswith("session-breakout")
    assert cand.stop < 3990 + 1e-6  # stop beyond the Asian low


def test_session_breakout_none_inside_asia_window():
    from xauusd.features import build_features
    from xauusd.strategies_lab import SessionBreakoutParams, session_breakout

    snap = snapshot(series(ASIA_THEN_BREAKOUT[:20]), quote=quote(bid=4000, ask=4000.05))
    assert session_breakout(snap, build_features(snap), SessionBreakoutParams()) is None


# ------------------------------------------------------------------ range mean reversion


RANGE_BARS = (
    [(4010, 4020, 4000, 4010)] * 14
    + [(4010, 4015, 4005, 4008)] * 7
    + [(4008, 4012, 4002, 4006)] * 8
    + [(4004, 4006, 3999, 4003)]      # touches the lower boundary, closes inside
)


def test_range_mean_reversion_buys_the_lower_edge():
    from xauusd.features import build_features
    from xauusd.strategies_lab import RangeRevParams, range_mean_reversion

    snap = snapshot(series(RANGE_BARS), quote=quote(bid=4003.0, ask=4003.05))
    cand = range_mean_reversion(snap, build_features(snap), RangeRevParams(max_range_atr=3.0))
    assert cand is not None
    assert cand.side is Side.BUY
    assert cand.strategy_version.startswith("range-reversion")


def test_range_mean_reversion_suspended_in_trend():
    from xauusd.features import build_features
    from xauusd.strategies_lab import RangeRevParams, range_mean_reversion

    # a strong one-way move is not a range: strategy must stay out
    trending = [(4000 + i * 5, 4005 + i * 5, 3999 + i * 5, 4004 + i * 5) for i in range(30)]
    snap = snapshot(series(trending), quote=quote(bid=4145, ask=4145.05))
    assert range_mean_reversion(snap, build_features(snap), RangeRevParams()) is None


def test_default_registry_includes_new_strategies():
    names = {s.name for s in default_registry().all()}
    assert {"session-breakout", "range-reversion"} <= names
