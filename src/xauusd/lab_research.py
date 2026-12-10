"""Multi-strategy research laboratory runner (ChatGPT directive P5/P7/P9).

Replays each registered lab strategy over the SAME cached broker data with
the SAME risk engine, applies the predeclared promotion gates (PLAN section
9), and applies a selection-bias haircut so the best-looking of N results is
read against multiple testing. Failed experiments stay in the registry.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from xauusd.config import Config, load_config
from xauusd.domain import Bar, MarketEvent, SymbolSpec
from xauusd.research import run_backtest, split_chronological
from xauusd.strategies_lab import StrategySpec, default_registry

UTC = timezone.utc
CACHE_BARS = Path("var/data/broker_M15_XAUUSD.parquet")

# Predeclared promotion gates (PLAN.md section 9). These are screening
# conventions, not statistical sufficiency.
MIN_OUT_OF_SAMPLE_TRADES = 200
MIN_PROFIT_FACTOR = 1.15
MAX_DRAWDOWN_FRACTION = 0.05
MAX_BEST_TRADE_SHARE = 0.20
# Contract value per point for XAUUSD (1 lot = 100 oz, so $1 move = $100/lot).
CONTRACT_VALUE_PER_LOT = 100.0


@dataclass(frozen=True)
class StrategyOutcome:
    """Evidence for one strategy version over one dataset."""

    strategy: str
    version: str
    trades: int
    winners: int
    net: float
    gross_profit: float
    gross_loss: float
    max_drawdown: float
    expectancy: float
    avg_r: float
    best_trade_share: float
    params_hash: str
    dataset_version: str
    holdout_trades: int
    holdout_expectancy: float
    expectancy_double_cost: float | None = None
    blocked_counts: dict[str, int] = field(default_factory=dict)
    verdict: dict[str, Any] | None = None
    # Measurement-integrity fields. A latched drawdown halt means the replay
    # could only measure the period before it, so an outcome cannot be read as
    # evidence about the whole dataset while halt_fraction is high.
    halt_fraction: float = 0.0
    halt_reason: str | None = None
    risk_reviews: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class StrategyComparison:
    outcomes: list[StrategyOutcome]
    outcomes_with_verdicts: list[tuple[StrategyOutcome, dict[str, Any]]]
    experiment_log_entries: list[dict[str, Any]]
    selection_bias: dict[str, Any]


# ------------------------------------------------------------------ promotion gates


def evaluate_verdict(outcome: StrategyOutcome, starting_equity: float = 10000.0) -> dict[str, Any]:
    """Apply predeclared gates. Returns the verdict plus every failed reason."""
    reasons: list[str] = []
    if outcome.holdout_trades < MIN_OUT_OF_SAMPLE_TRADES:
        reasons.append(
            f"out-of-sample trades {outcome.holdout_trades} < {MIN_OUT_OF_SAMPLE_TRADES} minimum"
        )
    if outcome.net <= 0:
        reasons.append(f"net expectancy not positive ({outcome.net:.2f})")
    if outcome.expectancy <= 0:
        reasons.append(f"expectancy not positive ({outcome.expectancy:.2f})")
    if outcome.holdout_expectancy <= 0:
        reasons.append(f"holdout expectancy not positive ({outcome.holdout_expectancy:.2f})")
    if outcome.expectancy_double_cost is None:
        reasons.append("cost stress never measured; robustness is unproven")
    elif outcome.expectancy_double_cost <= 0:
        reasons.append(
            f"expectancy not positive at doubled spread "
            f"({outcome.expectancy_double_cost:.2f}): edge does not survive cost stress"
        )
    if outcome.gross_loss > 0:
        pf = outcome.gross_profit / outcome.gross_loss
        if pf < MIN_PROFIT_FACTOR:
            reasons.append(f"profit factor {pf:.2f} < {MIN_PROFIT_FACTOR}")
    else:
        reasons.append("no losing trades recorded: profit factor undefined, no evidence")
    dd_frac = outcome.max_drawdown / starting_equity if starting_equity else 1.0
    if dd_frac > MAX_DRAWDOWN_FRACTION:
        reasons.append(f"drawdown {dd_frac:.1%} > {MAX_DRAWDOWN_FRACTION:.0%}")
    if outcome.best_trade_share > MAX_BEST_TRADE_SHARE:
        reasons.append(
            f"best trade is {outcome.best_trade_share:.0%} of gross profit (>{MAX_BEST_TRADE_SHARE:.0%})"
        )
    return {"verdict": "ELIGIBLE" if not reasons else "REJECTED", "reasons": reasons}


def selection_bias_haircut(
    *, best_expectancy: float, spread_estimate: float, n_trials: int
) -> dict[str, Any]:
    """Expected best-of-N chance advantage for the best of N strategies."""
    if n_trials < 1:
        raise ValueError("n_trials must be >= 1")
    expected_max_z = math.sqrt(2.0 * math.log(n_trials)) if n_trials > 1 else 0.0
    haircut = spread_estimate * expected_max_z
    return {
        "n_trials": n_trials,
        "expected_max_z": expected_max_z,
        "best_observed_expectancy": best_expectancy,
        "chance_expectancy_of_best": haircut,
        "haircut_expectancy": best_expectancy - haircut,
    }


def _expectancy_spread(outcomes: list[StrategyOutcome]) -> float:
    """Dispersion proxy across strategies (used for the haircut)."""
    if len(outcomes) < 2:
        return 0.0
    values = [o.expectancy for o in outcomes]
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
    return math.sqrt(variance)


def compare_strategies(
    outcomes: list[StrategyOutcome], starting_equity: float = 10000.0
) -> StrategyComparison:
    every: list[tuple[StrategyOutcome, dict[str, Any]]] = []
    for outcome in outcomes:
        every.append((outcome, evaluate_verdict(outcome, starting_equity)))
    best = max((o.expectancy for o in outcomes), default=0.0)
    bias = selection_bias_haircut(
        best_expectancy=best, spread_estimate=_expectancy_spread(outcomes), n_trials=len(outcomes)
    )
    experiment_log = [
        {
            "strategy": o.strategy,
            "version": o.version,
            "params_hash": o.params_hash,
            "dataset_version": o.dataset_version,
            "trades": o.trades,
            "holdout_trades": o.holdout_trades,
            "net": o.net,
            "expectancy": o.expectancy,
            "profit_factor": (o.gross_profit / o.gross_loss) if o.gross_loss > 0 else None,
            "max_drawdown": o.max_drawdown,
            "expectancy_double_cost": o.expectancy_double_cost,
            "verdict": v["verdict"],
            "reasons": v["reasons"],
            "measurement": {
                "halt_fraction": round(o.halt_fraction, 4),
                "halt_reason": o.halt_reason,
                "risk_reviews": o.risk_reviews,
            },
        }
        for o, v in every
    ]
    return StrategyComparison(
        outcomes=list(outcomes),
        outcomes_with_verdicts=every,
        experiment_log_entries=experiment_log,
        selection_bias=bias,
    )


def write_comparison(comparison: StrategyComparison, path: Path | str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "strategies": [o.strategy for o in comparison.outcomes],
        "outcomes": [
            {
                "strategy": o.strategy,
                "version": o.version,
                "trades": o.trades,
                "holdout_trades": o.holdout_trades,
                "net": o.net,
                "expectancy": o.expectancy,
                "avg_r": o.avg_r,
                "max_drawdown": o.max_drawdown,
                "gross_profit": o.gross_profit,
                "gross_loss": o.gross_loss,
                "best_trade_share": o.best_trade_share,
                "verdict": v["verdict"],
                "reasons": v["reasons"],
                "halt_fraction": round(o.halt_fraction, 4),
                "halt_reason": o.halt_reason,
                "risk_reviews": o.risk_reviews,
            }
            for o, v in comparison.outcomes_with_verdicts
        ],
        "selection_bias": comparison.selection_bias,
        "experiment_log": comparison.experiment_log_entries,
    }
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p


# ------------------------------------------------------------------ runner


def load_bars_from_cache(cache: Path = CACHE_BARS) -> list[Bar]:
    import pandas as pd

    if not cache.exists():
        raise FileNotFoundError(f"cached broker bars not found: {cache}")
    df = pd.read_parquet(cache)
    return [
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


def load_events_for_replay(days: int = 4 * 365) -> list[MarketEvent]:
    """Replay the FRED calendar that the signal gate uses."""
    from xauusd.data.fred_calendar import (
        FredCalendarProvider,
        calendar_records_to_market_events,
        load_fred_key,
    )

    key = load_fred_key("var/secrets/fred.env")
    provider = FredCalendarProvider(key, lookback_days=days, lookahead_days=2, fetch_actuals=False)
    return calendar_records_to_market_events(provider.fetch(datetime.now(UTC)))


def outcome_from_result(
    path: Path | str,
    *,
    spread: float = 0.40,
    holdout_fraction: float = 0.2,
) -> StrategyOutcome:
    """Rebuild the evidence record from a written replay result.

    Separating gate application from the replay matters: the replay over 100k
    bars is expensive, while the gates (and any later refinement of them) must
    be re-derivable in seconds from the recorded trades. Adding a gate never
    requires re-running the research.

    The doubled-spread stress is recomputed here from each trade's own lot
    size, so it stays exact rather than becoming a modelled average.
    """
    import json

    p = Path(path)
    payload = json.loads(p.read_text(encoding="utf-8"))
    trades = payload.get("trades", [])
    metrics = payload.get("metrics", {})
    strategy = p.stem[len("lab_"):] if p.stem.startswith("lab_") else p.stem

    nets = [float(t["net_pnl"]) for t in trades]
    entry_times = sorted(str(t["entry_time"]) for t in trades)
    # The holdout is the chronological last holdout_fraction of ENTRIES,
    # matching split_chronological(m15, fraction) used during the replay.
    cut_index = int(len(entry_times) * (1.0 - holdout_fraction))
    cut_time = entry_times[cut_index] if cut_index < len(entry_times) else None
    holdout = [t for t in trades if cut_time is not None and str(t["entry_time"]) >= cut_time]
    holdout_nets = [float(t["net_pnl"]) for t in holdout]

    gross_profit = sum(x for x in nets if x > 0)
    gross_loss = -sum(x for x in nets if x < 0)
    best_share = (max(nets) / gross_profit) if nets and gross_profit > 0 else 0.0
    # Everything derived from the recorded trades, so a stale or differently
    # computed summary field in the result cannot silently change a verdict.
    net = sum(nets)
    expectancy = (net / len(trades)) if trades else 0.0
    if trades:
        extra = sum(spread * CONTRACT_VALUE_PER_LOT * float(t["lots"]) for t in trades)
        expectancy_double = expectancy - extra / len(trades)
    else:
        expectancy_double = None

    return StrategyOutcome(
        strategy=strategy,
        version="v1",
        trades=len(trades),
        winners=sum(1 for x in nets if x > 0),
        net=net,
        gross_profit=gross_profit,
        gross_loss=gross_loss,
        max_drawdown=float(metrics.get("max_drawdown", 0.0)),
        expectancy=expectancy,
        avg_r=(sum(float(t["r_multiple"]) for t in trades) / len(trades)) if trades else 0.0,
        best_trade_share=best_share,
        params_hash="rebuilt-from-result",
        dataset_version=f"lab-{strategy}-v1",
        holdout_trades=len(holdout),
        holdout_expectancy=(sum(holdout_nets) / len(holdout_nets)) if holdout_nets else 0.0,
        expectancy_double_cost=expectancy_double,
        blocked_counts=payload.get("blocked_counts", {}),
    )


def run_strategy_research(
    *,
    strategies: list[str],
    m15: list[Bar],
    spec: SymbolSpec,
    config: Config | None = None,
    events: list[MarketEvent] | None = None,
    max_bars: int = 16,
    spread: float = 0.40,
    starting_equity: float = 10000.0,
    workdir: Path | None = None,
    progress: Any = None,
    simulate_risk_review: bool = False,
) -> dict[str, StrategyOutcome]:
    """Replay each strategy over the same data with the same risk engine.

    The strategy generator is substituted into ``research.generate_candidate``
    for the duration of each run, so the data gates, warmup handling, risk
    engine, cost model and event gates are identical for every strategy.

    ``progress`` is called with ``(done, total, name)`` before each strategy so
    a long run is never a black box.

    ``simulate_risk_review`` defaults to off, which is what live mirrors: the
    drawdown halt latches and the replay can only measure the period before it
    (reported per strategy via ``halt_fraction``). Enabling it models the
    documented owner review at each halt so the whole dataset is measurable;
    every review lands in the outcome and in the written artifact.
    """
    import xauusd.decision as decision_module

    if config is None:
        config = load_config()
    registry = default_registry()
    _, holdout_bars = split_chronological(m15, 0.2)
    cut_time = holdout_bars[0].time
    results: dict[str, StrategyOutcome] = {}

    for done, name in enumerate(strategies, start=1):
        if progress is not None:
            progress(done, len(strategies), name)
        spec_entry, generator = registry.get(name)

        def _candidate(snapshot, features, _generator=generator, _params=spec_entry.params):
            return _generator(snapshot, features, _params)

        original = decision_module.generate_candidate
        decision_module.generate_candidate = _candidate  # type: ignore[assignment]
        try:
            result = run_backtest(
                m15=list(m15),
                config=config,
                symbol_spec=spec,
                spread=spread,
                starting_balance=starting_equity,
                max_bars=max_bars,
                commission_per_lot=Decimal("10"),
                dataset_version=f"lab-{name}-{spec_entry.version}",
                events=events or [],
                simulate_risk_review=simulate_risk_review,
            )
        finally:
            decision_module.generate_candidate = original  # type: ignore[assignment]

        trades = result.trades
        holdout_trades = [t for t in trades if t.entry_time >= cut_time]
        nets = [t.net_pnl for t in trades]
        holdout_nets = [t.net_pnl for t in holdout_trades]
        gross_profit = sum(x for x in nets if x > 0)
        gross_loss = -sum(x for x in nets if x < 0)
        best_share = (max(nets) / gross_profit) if nets and gross_profit > 0 else 0.0
        expectancy = result.metrics["expectancy"] or 0.0
        # Doubled-spread stress (STRATEGY_RESEARCH_NEXT / PLAN section 9): the
        # extra cost is exactly one more spread per round trip, charged at each
        # trade's own lot size, so the estimate is exact rather than modelled.
        if trades:
            extra = sum(spread * CONTRACT_VALUE_PER_LOT * float(t.lots) for t in trades)
            expectancy_double = expectancy - extra / len(trades)
        else:
            expectancy_double = None
        results[name] = StrategyOutcome(
            strategy=name,
            version=spec_entry.version,
            trades=len(trades),
            winners=sum(1 for x in nets if x > 0),
            net=sum(nets),
            gross_profit=gross_profit,
            gross_loss=gross_loss,
            max_drawdown=result.metrics["max_drawdown"],
            expectancy=result.metrics["expectancy"] or 0.0,
            expectancy_double_cost=expectancy_double,
            avg_r=result.metrics["avg_r"] or 0.0,
            best_trade_share=best_share,
            params_hash=spec_entry.params.params_hash(),
            dataset_version=f"lab-{name}-{spec_entry.version}",
            holdout_trades=len(holdout_trades),
            holdout_expectancy=(sum(holdout_nets) / len(holdout_nets)) if holdout_nets else 0.0,
            blocked_counts=result.blocked_counts,
            halt_fraction=result.halt_fraction,
            halt_reason=result.halt_reason,
            risk_reviews=result.risk_reviews,
        )
        if workdir is not None:
            workdir = Path(workdir)
            workdir.mkdir(parents=True, exist_ok=True)
            from xauusd.research import result_to_dict

            (workdir / f"lab_{name}.json").write_text(
                json.dumps(result_to_dict(result), indent=2), encoding="utf-8"
            )
    return results