"""Chronological replay research (PLAN.md Task 6).

Walks closed M15 bars forward in time, builds a point-in-time snapshot at each
bar, runs the deterministic ``decide`` pipeline, and simulates any actionable
decision with the paper fill engine. Nothing is shuffled: the walk is strictly
time-ordered and never reads a bar before its close.

Splitting follows the plan: the newest ``holdout_fraction`` of bars is reserved
untouched, earlier bars are used for expanding-window evaluation with horizon
purging (label overlap of ``horizon_bars`` removed between train and test).

Results are honest by construction: costs, gaps, spread and time exits are all
charged, and a failed strategy simply reports negative expectancy. Passing these
tests is not financial evidence (PLAN.md section 9).
"""

from __future__ import annotations

import bisect
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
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
    Side,
    SymbolSpec,
    SourceHealth,
    SourceStatus,
)
from xauusd.execution.paper import PaperTrade, contract_value_per_price_unit, simulate_trade
from xauusd.risk import RiskState, compute_budgets

UTC = timezone.utc

M15_MINUTES = 15


def broker_day_for(at: datetime) -> str:
    """Broker-day key for a historical moment.

    The key MUST be derived from the moment being replayed, never from
    ``datetime.now()``: a replay that keyed days off wall-clock time would give
    every bar the same day and turn the per-day fill cap into a per-experiment
    cap. The boundary here is the UTC calendar date, which is the same convention
    ``RiskState.broker_day`` documents.
    """
    return at.astimezone(UTC).strftime("%Y-%m-%d")
HORIZON_BARS = 16
# Bounded causal history for replay features (~9.4 days of M15): comfortably
# covers every warmup requirement (H1 EMA50+slope, pivots, 4-day prior levels,
# H4 context) while keeping each replay step O(window) instead of O(history).
FEATURE_WINDOW_BARS = 900
# Chronological replay cost assumptions (2026-11-10 review).
# Live demo spread observed at 0.40 (var/reports/no_trades_resolution_20261102.json
# quote 3958.27/3958.67); the old 0.20 default flattered results by half the
# real cost. Commission reserve per the demo cost assumptions ($10/lot RT).
DEFAULT_SPREAD = 0.40
DEFAULT_COMMISSION_PER_LOT = Decimal("10")


# ------------------------------------------------------------------ aggregation


def _bucket(time: datetime, minutes: int) -> datetime:
    """Floor ``time`` to a clock-aligned bucket of ``minutes``."""
    floor = time.replace(minute=0, second=0, microsecond=0)
    if minutes < 60:
        return floor + timedelta(minutes=(time.minute // minutes) * minutes)
    hours = minutes // 60
    return floor - timedelta(hours=time.hour % hours)


def aggregate_bars(m15: list[Bar], timeframe: str, minutes: int) -> list[Bar]:
    """Aggregate closed M15 bars into a higher timeframe aligned to clock buckets."""
    out: list[Bar] = []
    current: list[Bar] = []
    key: datetime | None = None
    for b in m15:
        k = _bucket(b.time, minutes)
        if key is None:
            key = k
        if k != key:
            out.append(_merge(current, key, timeframe))
            current = []
            key = k
        current.append(b)
    if current and key is not None:
        out.append(_merge(current, key, timeframe))
    return out


def _merge(group: list[Bar], key: datetime, timeframe: str) -> Bar:
    return Bar(
        symbol=group[0].symbol,
        timeframe=timeframe,
        time=key,
        open=group[0].open,
        high=max(b.high for b in group),
        low=min(b.low for b in group),
        close=group[-1].close,
        tick_volume=sum(b.tick_volume for b in group),
        closed=True,
    )


class _PrefixAggregator:
    """Incremental higher-timeframe aggregation for a growing chronological prefix.

    ``at(index)`` returns exactly what ``aggregate_bars(m15[:index+1], ...)``
    would return - complete buckets from a single precomputed pass plus the
    merged tail of the still-open bucket - in amortized O(1) instead of
    re-aggregating the whole prefix at every step (the replay hot path).
    """

    def __init__(self, m15: list[Bar], timeframe: str, minutes: int) -> None:
        self._m15 = m15
        self._tf = timeframe
        self._minutes = minutes
        self._full = aggregate_bars(m15, timeframe, minutes)
        self._pointer = 0
        self._done: list[Bar] = []
        self._offset = 0

    def at(self, index: int, *, lo_index: int = 0) -> list[Bar]:
        """Prefix aggregation bounded to the causal window [lo_index, index].

        Exactly what ``aggregate_bars(m15[lo_index:index+1])`` returns, without
        re-aggregating: complete buckets come from one pass, the bucket that
        contains the window start is re-merged from visible bars only, and the
        still-open bucket is merged as a tail.
        """
        close_time = self._m15[index].time + timedelta(minutes=M15_MINUTES)
        current_bucket = _bucket(self._m15[index].time, self._minutes)
        window_bucket = _bucket(self._m15[lo_index].time, self._minutes)
        # A full-pass bucket is final for this prefix when it is time-complete
        # or when a later bucket is already visible (bars are time-ordered).
        while self._pointer < len(self._full) and (
            self._full[self._pointer].time + timedelta(minutes=self._minutes) <= close_time
            or self._full[self._pointer].time < current_bucket
        ):
            self._done.append(self._full[self._pointer])
            self._pointer += 1
        while self._offset < len(self._done) and self._done[self._offset].time < window_bucket:
            self._offset += 1

        # Clip the bucket containing the window start to visible bars only.
        end = lo_index
        while end <= index and _bucket(self._m15[end].time, self._minutes) == window_bucket:
            end += 1
        first = self._m15[lo_index:end]
        out: list[Bar] = [_merge(first, window_bucket, self._tf)] if first else []
        out += [b for b in self._done[self._offset :] if b.time > window_bucket]

        if current_bucket != window_bucket and current_bucket + timedelta(minutes=self._minutes) > close_time:
            start = index
            while start > lo_index and _bucket(self._m15[start - 1].time, self._minutes) == current_bucket:
                start -= 1
            out.append(_merge(self._m15[start : index + 1], current_bucket, self._tf))
        return out


# ------------------------------------------------------------------ splits


def split_chronological(
    bars: list[Bar], holdout_fraction: float = 0.2
) -> tuple[list[Bar], list[Bar]]:
    """Reserve the newest fraction as untouched holdout."""
    if not 0.0 < holdout_fraction < 1.0:
        raise ValueError("holdout_fraction must be in (0, 1)")
    n = len(bars)
    cut = int(n * (1.0 - holdout_fraction))
    return bars[:cut], bars[cut:]


def purge_overlap(train: list[Bar], test: list[Bar], horizon_bars: int = HORIZON_BARS) -> list[Bar]:
    """Drop the last ``horizon_bars`` training bars whose labels would overlap test.

    Assumes the bars are contiguous in time and ordered.
    """
    if not train or not test:
        return train
    cut_time = test[0].time
    keep = [b for b in train if b.time < cut_time - timedelta(minutes=M15_MINUTES * horizon_bars)]
    return keep


def expanding_window_folds(
    bars: list[Bar], n_folds: int = 3, horizon_bars: int = HORIZON_BARS
) -> list[tuple[list[Bar], list[Bar]]]:
    """Time-ordered expanding-window folds with horizon purging."""
    if n_folds < 1:
        raise ValueError("n_folds must be >= 1")
    n = len(bars)
    fold_size = n // (n_folds + 1)
    folds: list[tuple[list[Bar], list[Bar]]] = []
    for i in range(1, n_folds + 1):
        train = bars[: fold_size * i]
        test = bars[fold_size * i : fold_size * (i + 1)]
        folds.append((purge_overlap(train, test, horizon_bars), test))
    return folds


# ------------------------------------------------------------------ snapshot building


def _quote_at(b: Bar, spread: float) -> Quote:
    close_time = b.time + timedelta(minutes=M15_MINUTES)
    return Quote(
        symbol=b.symbol,
        bid=b.close,
        ask=b.close + spread,
        time=close_time,
        received_at=close_time,
    )


def _account(login: int, equity: float, balance: float, mode: AccountMode, at: datetime) -> AccountSnapshot:
    return AccountSnapshot(
        login=login,
        server="replay",
        company="replay",
        currency="USD",
        mode=mode,
        balance=balance,
        equity=equity,
        margin=0.0,
        margin_free=equity,
        margin_level=None,
        leverage=100,
        open_positions=0,
        pending_orders=0,
        server_time_utc=at,
        snapshot_at=at,
    )


def snapshot_at_index(
    *,
    m15: list[Bar],
    index: int,
    spread: float,
    account: AccountSnapshot,
    symbol_spec: SymbolSpec,
    dataset_version: str,
    open_positions: int = 0,
    synthetic_calendar: bool = False,
    events: list[MarketEvent] | None = None,
    window: int = FEATURE_WINDOW_BARS,
    h1_aggregator: "_PrefixAggregator | None" = None,
    h4_aggregator: "_PrefixAggregator | None" = None,
) -> MarketSnapshot:
    """Point-in-time snapshot: only bars closed at or before ``index`` are visible.

    Only the most recent ``window`` bars are included: the strategy's warmup
    needs (M15 EMA20/ATR14, H1 EMA50 + 3-bar slope, 5-bar stops, H1 pivots,
    4-day prior-day levels, H4 context) are far smaller than the window, and
    EMA/ATR are causal recursions whose seed influence decays to zero over it.
    Bounding the window keeps replay linear instead of quadratic in history
    length; it never exposes future bars.

    ``h1_aggregator``/``h4_aggregator`` let a replay reuse incremental prefix
    aggregation (identical output, amortized O(1)); they must be built from the
    same full ``m15`` list. Omitted, aggregation is computed from the window.
    """
    lo = max(0, index + 1 - window)
    visible = m15[lo : index + 1]
    bar = m15[index]
    close_time = bar.time + timedelta(minutes=M15_MINUTES)
    acct = account.model_copy(update={"open_positions": open_positions, "snapshot_at": close_time})
    h1 = h1_aggregator.at(index, lo_index=lo) if h1_aggregator is not None else aggregate_bars(visible, "H1", 60)
    h4 = h4_aggregator.at(index, lo_index=lo) if h4_aggregator is not None else aggregate_bars(visible, "H4", 240)
    if synthetic_calendar and events:
        raise ValueError("synthetic_calendar and events are mutually exclusive; never silently drop events")
    if synthetic_calendar:
        health = [SourceHealth(name="calendar", status=SourceStatus.OK,
                               last_success_utc=close_time, detail="SYNTHETIC empty calendar; not evidence")]
        events_out: list[MarketEvent] = []
    elif events is not None:
        # Replay of a real schedule (e.g. FRED): the schedule was known in
        # advance, so coverage counts as fresh at this bar's close.
        health = [SourceHealth(name="calendar", status=SourceStatus.OK,
                               last_success_utc=close_time, detail="replayed point-in-time schedule")]
        events_out = list(events)
    else:
        health = []
        events_out = []
    # Hot path: skip re-validation of already-validated components (every Bar,
    # Quote, SourceHealth and MarketEvent here was validated when created; the
    # account is a model_copy of a validated snapshot). Equivalence with full
    # validation is asserted in tests/replay/test_research.py.
    return MarketSnapshot.model_construct(
        symbol=symbol_spec.symbol,
        quote=_quote_at(bar, spread),
        bars={
            "M15": visible,
            "H1": h1,
            "H4": h4,
        },
        symbol_spec=symbol_spec,
        account=acct,
        source_health=health,
        events=events_out,
        dataset_version=dataset_version,
        snapshot_at=close_time,
    )


# ------------------------------------------------------------------ results


@dataclass(frozen=True)
class Trade:
    decision_id: str
    side: str
    signal_time: datetime
    entry_time: datetime
    entry: float
    exit_time: datetime
    exit: float
    exit_reason: str
    lots: str
    cash_risk: float
    net_pnl: float
    r_multiple: float
    session: str


@dataclass(frozen=True)
class BacktestResult:
    trades: list[Trade]
    equity_curve: list[tuple[datetime, float]]
    starting_equity: float
    ending_equity: float
    metrics: dict
    blocked_counts: dict = field(default_factory=dict)
    # Halts are reported, never silent. When the equity drawdown halt latches,
    # every later bar in the dataset is still iterated but can no longer trade,
    # so a full-history run can actually measure only its first weeks.
    halted_at: datetime | None = None
    halt_reason: str | None = None
    bars_after_halt: int = 0
    risk_reviews: list[dict] = field(default_factory=list)

    @property
    def review_warning(self) -> str | None:
        """None when the replay needed no simulated review; otherwise names them."""
        if not self.risk_reviews:
            return None
        return (
            f"{len(self.risk_reviews)} simulated owner review(s) released the drawdown halt "
            f"(first at {self.risk_reviews[0]['at']}). The reported figures cover the whole "
            "dataset only because a human review was ASSUMED at each halt; live trading "
            "keeps the latch until a real review happens."
        )

    @property
    def halt_fraction(self) -> float:
        """Share of the dataset that produced no eligible entries because a halt
        had already latched. A high value means the run is not a measurement of
        the whole period."""
        total = len(self.equity_curve) + self.bars_after_halt
        return (self.bars_after_halt / total) if total > 0 else 0.0

    @property
    def halt_warning(self) -> str | None:
        if self.halted_at is None:
            return None
        return (
            f"{self.halt_reason or 'RISK_HALT'} latched at {self.halted_at.isoformat()}: "
            f"{self.bars_after_halt} later bars could not enter. The reported metrics "
            "describe only the period before the halt, not the full dataset."
        )


def _session(hour: int) -> str:
    if 0 <= hour < 8:
        return "asia"
    if 8 <= hour < 13:
        return "london"
    if 13 <= hour < 21:
        return "newyork"
    return "late"


def compute_metrics(trades: list[Trade], starting_equity: float, ending_equity: float) -> dict:
    n = len(trades)
    if n == 0:
        return {
            "trades": 0, "win_rate": None, "net": 0.0, "gross_profit": 0.0,
            "gross_loss": 0.0, "profit_factor": None, "expectancy": None,
            "avg_r": None, "max_drawdown": 0.0, "ending_equity": ending_equity,
        }
    nets = [t.net_pnl for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x < 0]
    gross_profit = sum(wins)
    gross_loss = -sum(losses)
    net = sum(nets)
    # drawdown from the running equity implied by trade sequence
    equity = starting_equity
    peak = starting_equity
    max_dd = 0.0
    for x in nets:
        equity += x
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    rs = [t.r_multiple for t in trades]
    return {
        "trades": n,
        "win_rate": len(wins) / n,
        "net": net,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else None,
        "expectancy": net / n,
        "avg_r": sum(rs) / n,
        "max_drawdown": max_dd,
        "ending_equity": ending_equity,
    }


def session_breakdown(trades: list[Trade]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for t in trades:
        s = out.setdefault(t.session, {"trades": 0, "net": 0.0, "wins": 0})
        s["trades"] += 1
        s["net"] += t.net_pnl
        if t.net_pnl > 0:
            s["wins"] += 1
    return out


# ------------------------------------------------------------------ backtest


def _near_events(events: list[MarketEvent], times: list[datetime], at: datetime) -> list[MarketEvent]:
    """Events inside the risk gate's widest window around ``at`` (O(log n)).

    The gate only reacts within -30 min (high impact) / +2 h (FOMC conference
    buffer), so passing the whole multi-year schedule to every bar would be
    pure waste. Semantics are identical to passing all events.
    """
    if not events:
        return []
    lo = bisect.bisect_left(times, at - timedelta(hours=1))
    hi = bisect.bisect_right(times, at + timedelta(hours=3))
    return events[lo:hi]


def run_backtest(
    *,
    m15: list[Bar],
    config: Config,
    symbol_spec: SymbolSpec,
    spread: float = DEFAULT_SPREAD,
    starting_balance: float = 10000.0,
    login: int = 12345678,
    max_bars: int = HORIZON_BARS,
    commission_per_lot: Decimal = DEFAULT_COMMISSION_PER_LOT,
    swap_per_lot_per_bar: Decimal = Decimal("0"),
    dataset_version: str = "replay-synthetic",
    synthetic_calendar: bool = False,
    events: list[MarketEvent] | None = None,
    progress: Callable[[int, int], None] | None = None,
    simulate_risk_review: bool = False,
    review_note: str = "replay-simulated owner review after drawdown halt",
    reviewer: str = "replay-owner",
) -> BacktestResult:
    """Walk closed M15 bars, decide, and simulate fills. One position at a time.

    ``simulate_risk_review`` is RESEARCH-ONLY and defaults to off. The equity
    drawdown halt blocks every entry while equity sits 5% below the high-water
    mark, and the watermark only rises, so a single ordinary drawdown can stop a
    full-history replay for the rest of the dataset - the ``halt_fraction``
    field reports exactly that. Live trading keeps the latch exactly as it is:
    the default here is unchanged, and the live executor never passes this flag.

    When enabled, the replay models the documented human recovery procedure
    (``RiskState.review_and_reset``) at the bar where the halt would first trip,
    recording every review in ``risk_reviews`` so no result can quietly rely on
    it. The reset happens on the halt bar itself - the most generous assumption
    a replay can make about when a human would intervene.
    """
    if synthetic_calendar and "synthetic" not in dataset_version.lower():
        raise ValueError("synthetic calendar requires a synthetic dataset label")
    cvu = contract_value_per_price_unit(symbol_spec.tick_size, symbol_spec.tick_value)
    balance = starting_balance
    equity = starting_balance
    trades: list[Trade] = []
    equity_curve: list[tuple[datetime, float]] = []
    blocked_counts: dict[str, int] = {}
    halted_at: datetime | None = None
    halt_reason: str | None = None
    bars_after_halt = 0
    risk_reviews: list[dict] = []

    i = 0
    h1_agg = _PrefixAggregator(m15, "H1", 60)
    h4_agg = _PrefixAggregator(m15, "H4", 240)
    ordered_events = sorted(events, key=lambda e: e.scheduled_utc) if events else []
    event_times = [e.scheduled_utc for e in ordered_events]
    risk_state = RiskState(
        broker_day=broker_day_for(m15[0].time),
        high_water_equity=starting_balance,
    )
    while i < len(m15):
        if progress is not None and i % 5000 == 0:
            progress(i, len(m15))
        # Roll the broker day on HISTORICAL time, every bar. Without this the
        # day counters never reset and the per-day fill cap becomes a
        # per-experiment cap (exactly 3 fills for the whole history).
        bar_day = broker_day_for(m15[i].time)
        if bar_day != risk_state.broker_day:
            risk_state = risk_state.next_broker_day(bar_day)
        account = _account(login, equity, balance, AccountMode.DEMO, m15[i].time)
        snap = snapshot_at_index(
            m15=m15, index=i, spread=spread, account=account,
            symbol_spec=symbol_spec, dataset_version=dataset_version,
            synthetic_calendar=synthetic_calendar,
            events=(
                _near_events(events, event_times, m15[i].time + timedelta(minutes=M15_MINUTES))
                if events is not None
                else None
            ),
            h1_aggregator=h1_agg, h4_aggregator=h4_agg,
        )
        decision = decide(snap, config, now=snap.snapshot_at,
                          risk_state=risk_state,
                          conversion_rate=Decimal("1.0"))
        # Research-only recovery. Applied AFTER the real gate has blocked, so a
        # review is only ever assumed on a bar where the latch genuinely fired -
        # never on a bar the halt would not have been consulted for, which would
        # quietly raise the account's loss allowance.
        if (
            simulate_risk_review
            and any(b.split(":")[0] == "GATE_DRAWDOWN_HALT" for b in decision.blockers)
        ):
            risk_state = risk_state.review_and_reset(
                reviewed_by=reviewer, note=review_note,
                current_equity=equity, at=m15[i].time,
            )
            risk_reviews.append(
                {"at": m15[i].time.isoformat(), "equity": round(equity, 2)}
            )
            decision = decide(snap, config, now=snap.snapshot_at,
                              risk_state=risk_state,
                              conversion_rate=Decimal("1.0"))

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
                trades.append(Trade(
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
                ))
                balance += trade.net_pnl
                equity = balance
                risk_state = risk_state.apply_trade(trade.net_pnl, equity_after=equity)
                # advance past the held bars so the one-position rule holds
                held = max(1, trade.bars_held)
                i += held + 1
                equity_curve.append((m15[min(i, len(m15) - 1)].time, equity))
                continue
        else:
            for code in decision.blockers:
                key = code.split(":")[0]
                blocked_counts[key] = blocked_counts.get(key, 0) + 1
            # Record a latching halt explicitly. Continuing the loop is correct
            # (the metrics describe the pre-halt period), but it must not look
            # like the rest of history was tested.
            if halted_at is None:
                for code in decision.blockers:
                    key = code.split(":")[0]
                    if key in ("GATE_DRAWDOWN_HALT", "GATE_DAY_LOSS_HALT"):
                        halted_at = m15[i].time
                        halt_reason = key
                        break
            if halted_at is not None:
                bars_after_halt += 1

        i += 1

    return BacktestResult(
        trades=trades,
        equity_curve=equity_curve,
        starting_equity=starting_balance,
        ending_equity=equity,
        metrics=compute_metrics(trades, starting_balance, equity),
        blocked_counts=blocked_counts,
        halted_at=halted_at,
        halt_reason=halt_reason,
        bars_after_halt=bars_after_halt,
        risk_reviews=risk_reviews,
    )


# ------------------------------------------------------------------ report


def result_to_dict(result: BacktestResult) -> dict:
    return {
        "starting_equity": result.starting_equity,
        "ending_equity": result.ending_equity,
        "metrics": result.metrics,
        "session_breakdown": session_breakdown(result.trades),
        "blocked_counts": result.blocked_counts,
        "halt": {
            "halted_at": result.halted_at.isoformat() if result.halted_at else None,
            "halt_reason": result.halt_reason,
            "bars_after_halt": result.bars_after_halt,
            "halt_fraction": round(result.halt_fraction, 4),
            "risk_reviews": result.risk_reviews,
            "review_warning": result.review_warning,
        },
        "trades": [
            {**asdict(t), "signal_time": t.signal_time.isoformat(),
             "entry_time": t.entry_time.isoformat(), "exit_time": t.exit_time.isoformat()}
            for t in result.trades
        ],
    }


def write_report(result: BacktestResult, path: Path | str, *, label: str = "synthetic") -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"label": label, **result_to_dict(result)}
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p
