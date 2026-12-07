"""Independent reference replay for cross-verification (ChatGPT directive P2).

A deliberately naive implementation: full-history snapshots at every bar,
no causal window, no incremental aggregation, no hot-path shortcuts. It exists
solely to be compared against the optimized replay in ``research.py`` so that
every optimization (windowing, prefix aggregation, model_construct) can be
proven result-equivalent rather than assumed correct.

The reference uses the SAME decision pipeline and the SAME paper fill engine;
only snapshot construction and risk-state bookkeeping differ, and those are
implemented in the simplest possible way here.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable

from xauusd.config import Config
from xauusd.decision import decide
from xauusd.domain import (
    AccountMode,
    AccountSnapshot,
    Action,
    Bar,
    MarketEvent,
    MarketSnapshot,
    Quote,
    SymbolSpec,
    SourceHealth,
    SourceStatus,
)
from xauusd.execution.paper import contract_value_per_price_unit, simulate_trade
from xauusd.research import (
    HORIZON_BARS,
    aggregate_bars,
    broker_day_for,
    compute_metrics,
    BacktestResult,
    Trade,
    _session,
)
from xauusd.risk import RiskState

UTC = timezone.utc
M15_MINUTES = 15


def reference_snapshot_at(
    *,
    m15: list[Bar],
    index: int,
    spread: float,
    account: AccountSnapshot,
    symbol_spec: SymbolSpec,
    dataset_version: str,
    events: list[MarketEvent] | None = None,
) -> MarketSnapshot:
    """Full-history snapshot at ``index``: every closed bar up to and including
    ``index``, with naive full aggregation. Deliberately O(n) per bar."""
    bar = m15[index]
    close_time = bar.time + timedelta(minutes=M15_MINUTES)
    visible = list(m15[: index + 1])
    acct = account.model_copy(update={"snapshot_at": close_time})
    return MarketSnapshot(
        symbol=symbol_spec.symbol,
        quote=Quote(symbol=bar.symbol, bid=bar.close, ask=bar.close + spread, time=close_time, received_at=close_time),
        bars={
            "M15": visible,
            "H1": aggregate_bars(visible, "H1", 60),
            "H4": aggregate_bars(visible, "H4", 240),
        },
        symbol_spec=symbol_spec,
        account=acct,
        source_health=[SourceHealth(name="calendar", status=SourceStatus.OK, last_success_utc=close_time)],
        events=list(events or []),
        dataset_version=dataset_version,
        snapshot_at=close_time,
    )


def reference_backtest(
    *,
    m15: list[Bar],
    config: Config,
    symbol_spec: SymbolSpec,
    spread: float = 0.40,
    starting_balance: float = 10000.0,
    login: int = 12345678,
    max_bars: int = HORIZON_BARS,
    commission_per_lot: Decimal = Decimal("10"),
    swap_per_lot_per_bar: Decimal = Decimal("0"),
    dataset_version: str = "reference",
    events: list[MarketEvent] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> BacktestResult:
    """Straightforward chronological replay with explicit risk-state tracking."""
    cvu = contract_value_per_price_unit(symbol_spec.tick_size, symbol_spec.tick_value)
    balance = starting_balance
    equity = starting_balance
    trades: list[Trade] = []
    equity_curve: list[tuple[datetime, float]] = []
    blocked_counts: dict[str, int] = {}

    # Risk state is explicit here: created, passed to every decision, and
    # updated after every fill, with a new broker-day reset when the date rolls.
    broker_day = broker_day_for(m15[0].time) if m15 else "unknown"
    risk_state = RiskState(broker_day=broker_day, high_water_equity=starting_balance)

    i = 0
    while i < len(m15):
        if progress is not None and i % 5000 == 0:
            progress(i, len(m15))
        close_time = m15[i].time + timedelta(minutes=M15_MINUTES)
        day_key = close_time.strftime("%Y-%m-%d")
        if day_key != risk_state.broker_day:
            risk_state = risk_state.next_broker_day(day_key)
            risk_state = risk_state.model_copy(update={"high_water_equity": max(risk_state.high_water_equity, equity)})

        account = AccountSnapshot(
            login=login,
            server="reference",
            company="reference",
            currency="USD",
            mode=AccountMode.DEMO,
            balance=balance,
            equity=equity,
            margin=0.0,
            margin_free=max(equity, 0.0),
            margin_level=None,
            leverage=100,
            open_positions=0,
            pending_orders=0,
            server_time_utc=close_time,
            snapshot_at=close_time,
        )
        snap = reference_snapshot_at(
            m15=m15,
            index=i,
            spread=spread,
            account=account,
            symbol_spec=symbol_spec,
            dataset_version=dataset_version,
            events=events,
        )
        decision = decide(snap, config, now=snap.snapshot_at, risk_state=risk_state, conversion_rate=Decimal("1.0"))

        if decision.action in (Action.BUY, Action.SELL) and decision.candidate is not None:
            trade = simulate_trade(
                side=decision.candidate.side,
                lots=decision.lots or Decimal("0"),
                entry_price=decision.candidate.entry,
                stop=decision.candidate.stop,
                target=decision.candidate.target,
                decision_time=snap.snapshot_at,
                bars=m15,
                spread=spread,
                tick_size=symbol_spec.tick_size,
                tick_value=symbol_spec.tick_value,
                commission_per_lot=commission_per_lot,
                swap_per_lot_per_bar=swap_per_lot_per_bar,
                max_bars=max_bars,
                expiry=decision.candidate.expiry,
            )
            if not trade.expired_unfilled and trade.exit is not None:
                risk = float(decision.cash_risk or 0.0)
                r_mult = (trade.net_pnl / risk) if risk > 0 else 0.0
                trades.append(
                    Trade(
                        decision_id=decision.decision_id,
                        side=decision.candidate.side.value,
                        signal_time=snap.snapshot_at,
                        entry_time=trade.entry.time,
                        entry=trade.entry.price,
                        exit_time=trade.exit.time,
                        exit=trade.exit.price,
                        exit_reason=trade.exit.reason,
                        lots=str(decision.lots),
                        cash_risk=risk,
                        net_pnl=trade.net_pnl,
                        r_multiple=r_mult,
                        session=_session(trade.entry.time.hour),
                    )
                )
                balance += trade.net_pnl
                equity = balance
                risk_state = risk_state.apply_trade(trade.net_pnl)
                risk_state = risk_state.model_copy(
                    update={"high_water_equity": max(risk_state.high_water_equity, equity)}
                )
                held = max(1, trade.bars_held)
                i += held + 1
                equity_curve.append((m15[min(i, len(m15) - 1)].time, equity))
                continue
        else:
            for code in decision.blockers:
                key = code.split(":")[0]
                blocked_counts[key] = blocked_counts.get(key, 0) + 1

        i += 1

    metrics = compute_metrics(trades, starting_balance, equity)
    return BacktestResult(
        trades=trades,
        equity_curve=equity_curve,
        starting_equity=starting_balance,
        ending_equity=equity,
        metrics=metrics,
        blocked_counts=blocked_counts,
    )


def _trade_key(trade: Trade) -> str:
    """Content identity of a trade: the signal bar plus side. Decision ids are
    per-run UUIDs and intentionally differ between runs."""
    return f"{trade.side}|{trade.signal_time.isoformat()}"


def reconcile_replay_results(optimized: BacktestResult, reference: BacktestResult) -> dict:
    """Compare an optimized replay against the reference. Every difference is
    reported explicitly; equivalence is asserted, never assumed."""
    differences: list[str] = []

    if optimized.metrics.get("trades") != reference.metrics.get("trades"):
        differences.append(
            f"trade count: optimized={optimized.metrics.get('trades')} reference={reference.metrics.get('trades')}"
        )
    opt_keys = {_trade_key(t) for t in optimized.trades}
    ref_keys = {_trade_key(t) for t in reference.trades}
    if opt_keys != ref_keys:
        differences.append(f"trade sets differ: only_optimized={sorted(opt_keys - ref_keys)} only_reference={sorted(ref_keys - opt_keys)}")
    opt_by_key = {_trade_key(t): t for t in optimized.trades}
    ref_by_key = {_trade_key(t): t for t in reference.trades}
    for key in sorted(opt_keys & ref_keys):
        o, r = opt_by_key[key], ref_by_key[key]
        for field in ("net_pnl", "lots", "cash_risk", "entry", "exit", "exit_reason", "r_multiple", "session"):
            if getattr(o, field) != getattr(r, field):
                differences.append(
                    f"trade {key} field {field}: optimized={getattr(o, field)} reference={getattr(r, field)}"
                )
    if abs(optimized.ending_equity - reference.ending_equity) > 1e-6:
        differences.append(
            f"ending equity: optimized={optimized.ending_equity} reference={reference.ending_equity}"
        )
    return {"identical": not differences, "differences": differences}