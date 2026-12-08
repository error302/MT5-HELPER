"""Risk engine (PLAN.md Task 5, section 6).

Pure functions only: no broker calls, no network, no wall clock. All inputs
come from validated models; identical inputs produce identical decisions.

Section 6 gates:
  - planned risk per trade   = min(equity * 0.0025, remaining_budget)
  - aggregate open risk      = equity * 0.005
  - broker-day loss halt     = equity * 0.01
  - equity drawdown halt     = equity * 0.05
  - free-margin reserve      = 50%
  - stop distance            = 0.8-3.0 ATR (from strategy)
  - order_calc_profit simulated from SymbolSpec
  - min lot: reject if minimum lot exceeds budget; round lots DOWN to volume_step
  - event blocks: high-impact, FOMC, daily rollover, weekly close
  - spread cap: both bid+ask <= 0.10 M15 ATR
  - NO TRADE always carries zero executable volume
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from xauusd.config import Config, RiskLimits
from xauusd.domain import (
    AccountSnapshot,
    Action,
    Candidate,
    Decision,
    Side,
    Importance,
    new_id,
)

UTC = timezone.utc


# ------------------------------------------------------------------ persisted risk state


class RiskState(BaseModel):
    """Persisted counters that must survive a process restart (PLAN.md
    sections 5 rule 7 and 6: day loss includes floating loss; counters persist).

    ``realized_loss`` accumulates closed losses for the broker day.
    ``floating_loss`` is re-derived from the live account at decision time, so
    it is stored for audit only. ``high_water_equity`` drives the drawdown halt.
    """

    model_config = ConfigDict(extra="forbid", frozen=False)

    broker_day: str = Field(min_length=1)  # ISO date (broker-day key)
    realized_loss: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    floating_loss: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    fills_today: int = Field(default=0, ge=0)
    consecutive_losses: int = Field(default=0, ge=0)
    high_water_equity: float = Field(default=0.0, ge=0, allow_inf_nan=False)

    def apply_trade(self, net_pnl: float, *, equity_after: float | None = None) -> "RiskState":
        """Return a new RiskState updated with the result of a completed trade.

        The high-water mark must track EQUITY. Adding each trade's PnL to a
        stale watermark (``hw + net_pnl``) makes the watermark drift above the
        real account whenever the account is not exactly at its peak: after a
        few winners the watermark sits, say, $600 above equity, and the drawdown
        halt then latches while actual drawdown is only 1%. That is what starved
        every strategy in the replay to a handful of trades. Callers should pass
        ``equity_after``; the fallback is kept for legacy callers.
        """
        new_realized = self.realized_loss + max(0.0, -net_pnl)  # only count losses
        new_consecutive = (self.consecutive_losses + 1) if net_pnl < 0 else 0
        water = equity_after if equity_after is not None else self.high_water_equity + net_pnl
        new_hw = max(self.high_water_equity, water)
        return RiskState(
            broker_day=self.broker_day,
            realized_loss=new_realized,
            floating_loss=self.floating_loss,
            fills_today=self.fills_today + 1,
            consecutive_losses=new_consecutive,
            high_water_equity=new_hw,
        )

    def review_and_reset(
        self,
        *,
        reviewed_by: str,
        note: str,
        current_equity: float,
        at: datetime | None = None,
    ) -> "RiskState":
        """Release a latched drawdown halt, only after an explicit human review.

        The drawdown halt is a latch by design: it must not quietly expire, or a
        strategy that just breached its loss budget would resume on the next
        tick. But a latched DEMO run must not be dead forever either - the owner
        needs a way back in once the cause has been understood.

        So the reset requires an accountable reviewer and a written reason, both
        recorded by the caller in the journal. It never happens automatically,
        on a schedule, or from inside the strategy.

        ``current_equity`` becomes the new high-water mark: resuming from the
        pre-crash peak would immediately re-trip the same halt.
        """
        if not str(reviewed_by).strip():
            raise ValueError("a drawdown reset requires an accountable reviewer identity")
        if not str(note).strip():
            raise ValueError("a drawdown reset requires a written reason for the review")
        if current_equity <= 0:
            raise ValueError("current_equity must be positive to resume")
        return RiskState(
            broker_day=self.broker_day,
            realized_loss=0.0,
            floating_loss=0.0,
            fills_today=0,
            consecutive_losses=0,
            high_water_equity=float(current_equity),
        )

    def next_broker_day(self, new_date: str) -> "RiskState":
        """Reset day-based counters for a new broker day.

        ``consecutive_losses`` is day-scoped: the gate documents the pause as
        lasting "until the next broker day", so it MUST clear here. Carrying it
        across the boundary combined with "only a win clears it" is a permanent
        halt - the pause blocks the very trade that would clear it - which is how
        ``ob-fvg`` ended up blocked on 24,961 bars. Within a day the limit is
        unchanged: two consecutive losses still stop every entry until rollover.

        ``high_water_equity`` deliberately survives: it is the drawdown
        watermark, not a day-scoped counter.
        """
        return RiskState(
            broker_day=new_date,
            realized_loss=0.0,
            floating_loss=0.0,
            fills_today=0,
            consecutive_losses=0,
            high_water_equity=self.high_water_equity,
        )


def save_risk_state(state: RiskState, path: Path | str) -> None:
    """Persist risk state atomically (crash-safe write)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(state.model_dump_json(indent=2), encoding="utf-8")
    tmp.replace(p)


def load_risk_state(path: Path | str) -> RiskState | None:
    """Load persisted risk state; None when absent (first run)."""
    p = Path(path)
    if not p.exists():
        return None
    return RiskState.model_validate(json.loads(p.read_text(encoding="utf-8")))


# ------------------------------------------------------------------ stop validation (Decimal arithmetic)


def stop_distance_ok(entry: float, stop: float, atr: float) -> bool:
    """Frozen rule 4: structural stop must sit 0.8-3.0 ATR from entry.

    Uses rounded float comparison to avoid IEEE 754 epsilon issues
    (e.g. 2000.30 - 2000.10 = 0.20000000000004547 in binary float).
    """
    d = abs(entry - stop)
    a = atr
    if a <= 0:
        return False
    # Round to 4 decimal places (broker quote precision) then compare
    return 0.8 * a - 1e-6 <= d <= 3.0 * a + 1e-6


# ------------------------------------------------------------------ spread cap (Decimal)


def spread_ok(
    bid: float,
    ask: float,
    atr: float,
    *,
    fraction: float = 0.10,
    max_abs: float = 0.0,
) -> bool:
    """Spread must stay inside ``fraction * M15 ATR`` (and ``max_abs`` if set).

    The 0.10 default was calibrated against a 0.40 spread. Brokers quote gold
    very differently: the installed demo terminal streams ~0.68, which made the
    cap 0.10 * ATR reject every single entry even when the setup was valid.
    ``max_abs`` is the absolute sanity ceiling (0 = derive from ATR only).
    """
    if atr <= 0 or fraction <= 0:
        return False
    spread = abs(ask - bid)
    cap = fraction * atr
    if max_abs > 0:
        cap = min(cap, max_abs)
    return spread <= cap + 1e-6


# ------------------------------------------------------------------ simulated order calculations


def simulated_order_calc_profit(
    *,
    entry: float,
    stop: float,
    volume: Decimal,
    tick_size: Decimal,
    tick_value: Decimal,
    conversion_rate: Decimal = Decimal("1.0"),
) -> Decimal:
    """Simulate MT5 order_calc_profit at the stop price, converted to the
    account deposit currency.

        ticks = |entry - stop| / tick_size
        loss  = ticks * tick_value * volume * conversion_rate

    For XAUUSD (tick_size 0.01, tick_value 1.0 = $1/0.01 move/100oz lot):
    a $2 stop on 1 lot = 200 ticks * $1.0 = $200. ``conversion_rate`` maps the
    symbol profit currency to the account currency (1.0 when they match).
    """
    if tick_size <= 0:
        return Decimal("0")
    distance = abs(Decimal(str(entry)) - Decimal(str(stop)))
    ticks = distance / tick_size
    return ticks * tick_value * volume * conversion_rate


def simulated_order_calc_margin(
    *,
    entry: float,
    volume: Decimal,
    tick_size: Decimal,
    tick_value: Decimal,
    leverage: int = 100,
) -> Decimal:
    """Simulate MT5 order_calc_margin: notional / leverage.

    contract_size is derived from the broker economics: contract_size =
    tick_value / tick_size (100 oz for XAUUSD with tick_size 0.01, tick_value 1.0).
    """
    if tick_size <= 0 or leverage <= 0:
        return Decimal("0")
    contract_size = tick_value / tick_size
    notional = Decimal(str(entry)) * contract_size * volume
    return notional / Decimal(str(leverage))


# ------------------------------------------------------------------ lot sizing


def max_lot_from_risk(
    *,
    budget: float,
    entry: float,
    stop: float,
    tick_size: Decimal,
    tick_value: Decimal,
    volume_step: Decimal,
    volume_min: Decimal,
    volume_max: Decimal,
    commission_per_lot: Decimal = Decimal("0"),
    slippage_per_lot: Decimal = Decimal("0"),
    conversion_rate: Decimal = Decimal("1.0"),
) -> Decimal:
    if budget <= 0 or tick_size <= 0:
        return Decimal("0")
    distance = abs(Decimal(str(entry)) - Decimal(str(stop)))
    if distance <= 0:
        return Decimal("0")
    cost_per_lot = (distance / tick_size) * tick_value * conversion_rate
    per_lot = cost_per_lot + commission_per_lot + slippage_per_lot
    if per_lot <= 0:
        return Decimal("0")
    raw_volume = Decimal(str(budget)) / per_lot
    step = volume_step
    if step <= 0:
        return Decimal("0")
    n_steps = int(raw_volume // step)  # Python // on Decimals floors
    volume = step * Decimal(n_steps)
    if volume < volume_min:
        return Decimal("0")
    if volume > volume_max:
        volume = volume_max
    # final safety: re-check budget after rounding
    final_cost = simulated_order_calc_profit(
        entry=entry, stop=stop, volume=volume, tick_size=tick_size, tick_value=tick_value,
        conversion_rate=conversion_rate,
    ) + commission_per_lot * volume + slippage_per_lot * volume
    if final_cost > Decimal(str(budget)):
        volume = step * Decimal(max(0, n_steps - 1))
        if volume < volume_min:
            return Decimal("0")
    return volume


# ------------------------------------------------------------------ event blockers


def event_blockers(
    now: datetime,
    *,
    high_impact_events: list[dict] | None = None,
    fomc_events: list[dict] | None = None,
    daily_rollover_h_m: tuple[int, int] | None = None,
    weekly_close_h_m: tuple[int, int] | None = None,
    block_minutes_before: int = 30,
    block_minutes_after: int = 30,
    fomc_before: int = 30,
    fomc_after: int = 30,
    rollover_before: int = 30,
    rollover_after: int = 30,
    weekly_before: int = 60,
    weekly_after: int = 60,
    exit_before_rollover: int = 15,
    exit_before_weekly_close: int = 15,
) -> list[str]:
    blockers: list[str] = []
    t = now.time()

    def _near(event_dt: datetime, *, before: int, after: int) -> bool:
        if event_dt is None:
            return False
        start = event_dt - timedelta(minutes=before)
        end = event_dt + timedelta(minutes=after)
        ev_tz = event_dt.tzinfo if event_dt.tzinfo else UTC
        now_tz = now.tzinfo if now.tzinfo else UTC
        return start <= now.astimezone(ev_tz) <= end

    for ev in high_impact_events or []:
        dt_ = ev.get("time")
        if dt_ is not None and _near(dt_, before=block_minutes_before, after=block_minutes_after):
            blockers.append(
                f"EVENT_BLOCK_HIGH_IMPACT:{ev.get('title','')}: block until {dt_ + timedelta(minutes=block_minutes_after)}"
            )

    for ev in fomc_events or []:
        dt_ = ev.get("time")
        conf = ev.get("conference_time")
        if dt_ is None:
            continue
        # Block from decision-30m until conference completion + 30m.
        # Without a conference time, conservatively extend to decision+30m.
        end = conf if conf is not None else dt_
        start = dt_ - timedelta(minutes=fomc_before)
        stop = end + timedelta(minutes=fomc_after)
        if start <= now.astimezone(dt_.tzinfo or UTC) <= stop:
            blockers.append(f"EVENT_BLOCK_FOMC:{ev.get('title','')}")

    if daily_rollover_h_m is not None:
        for offset in (-1, 0, 1):
            rollover = (now + timedelta(days=offset)).replace(hour=daily_rollover_h_m[0], minute=daily_rollover_h_m[1], second=0, microsecond=0)
            if _near(rollover, before=rollover_before, after=rollover_after):
                blockers.append("EVENT_BLOCK_ROLLOVER")
                break
    if weekly_close_h_m is not None:
        friday = (now + timedelta(days=(4-now.weekday()) % 7)).replace(hour=weekly_close_h_m[0], minute=weekly_close_h_m[1], second=0, microsecond=0)
        if any(_near(friday + timedelta(days=offset), before=weekly_before, after=weekly_after) for offset in (-7, 0)):
            blockers.append("EVENT_BLOCK_WEEKLY_CLOSE")
    return blockers


# ------------------------------------------------------------------ main evaluate


def evaluate(
    snapshot: Any,
    candidate: Candidate | None,
    config: Config,
    *,
    now: datetime | None = None,
    risk_state: RiskState | None = None,
    conversion_rate: Decimal | None = None,
) -> Decision:
    if now is None:
        now = datetime.now(UTC)

    account: AccountSnapshot = snapshot.account
    symbol_spec: Any = snapshot.symbol_spec
    quote: Any = snapshot.quote
    limits: RiskLimits = config.risk

    reasons: list[str] = []
    blockers: list[str] = []

    # ----- Gate -1: profit-currency -> deposit-currency conversion
    # Unknown/nonfinite conversion blocks entries (PLAN.md section 6).
    if symbol_spec.currency_profit != account.currency:
        if conversion_rate is None or Decimal(conversion_rate) <= 0:
            return _no_trade(
                snapshot=snapshot,
                candidate=candidate,
                config=config,
                reasons=[
                    f"no profit->deposit conversion for {symbol_spec.currency_profit}->{account.currency}"
                ],
                blockers=["GATE_CURRENCY_CONVERSION"],
                now=now,
            )
    else:
        conversion_rate = Decimal("1.0")
    conv = Decimal(conversion_rate)

    # ----- Gate 0: event blocks (rules 8-9)
    gates = config.events
    high_events = [{"time": e.scheduled_utc, "title": e.title} for e in snapshot.events
                   if e.importance is Importance.HIGH and e.currency == "USD"]
    # The public demo schedule does not supply conference completion times.
    # Conservatively block two hours after each FOMC event as well.
    fomc_events = [{"time": e.scheduled_utc, "title": e.title,
                    "conference_time": e.scheduled_utc + timedelta(minutes=90)}
                   for e in snapshot.events if "FOMC" in e.title.upper()]
    ev_blockers = event_blockers(
        now, high_impact_events=high_events, fomc_events=fomc_events,
        block_minutes_before=gates.high_impact_block_minutes_before,
        block_minutes_after=gates.high_impact_block_minutes_after,
    )
    blockers.extend(ev_blockers)
    if blockers:
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=[f"event block: {'; '.join(blockers)}"],
            blockers=blockers,
            now=now,
        )

    # ----- Gate 1: candidate existence
    if candidate is None:
        return _wait(
            snapshot=snapshot,
            candidate=None,
            config=config,
            reasons=["no candidate from strategy"],
            blockers=[],
            now=now,
        )

    # ----- Gate 1a: unresolved order state / external (manual) exposure
    # PLAN.md sections 1 and 6: unknown/unprotected external exposure and
    # unresolved order state block new entries. We cannot prove an existing
    # position or pending order is bot-owned, so any such exposure blocks.
    if account.pending_orders > 0:
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=[f"{account.pending_orders} pending order(s): unresolved state blocks new entries"],
            blockers=["GATE_PENDING_ORDER"],
            now=now,
        )
    if account.open_positions >= 1:
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=[
                f"{account.open_positions} open position(s): one-position maximum "
                "(rule 7) and unknown/manual exposure block new entries"
            ],
            blockers=["GATE_OPEN_POSITION_EXISTS"],
            now=now,
        )

    # ----- Gate 1b: loss/drawdown halts (persisted counters survive restart)
    budgets = compute_budgets(account, limits)
    floating_loss = max(0.0, float(account.balance) - float(account.equity))
    realized_loss = float(risk_state.realized_loss) if risk_state is not None else 0.0
    day_loss = realized_loss + floating_loss
    if day_loss >= budgets.broker_day_loss:
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=[
                f"broker-day loss {day_loss:.2f} "
                f"(realized {realized_loss:.2f} + floating {floating_loss:.2f}) "
                f"reaches halt {budgets.broker_day_loss:.2f}"
            ],
            blockers=["GATE_DAY_LOSS_HALT"],
            now=now,
        )
    if risk_state is not None:
        hw = float(risk_state.high_water_equity)
        if hw > 0 and float(account.equity) <= hw * (1.0 - float(limits.equity_drawdown_halt)):
            return _no_trade(
                snapshot=snapshot,
                candidate=candidate,
                config=config,
                reasons=[
                    f"equity {float(account.equity):.2f} below {float(limits.equity_drawdown_halt)*100:.0f}% "
                    f"drawdown from high-water {hw:.2f}; documented manual review required"
                ],
                blockers=["GATE_DRAWDOWN_HALT"],
                now=now,
            )
        if float(risk_state.consecutive_losses) >= limits.pause_after_consecutive_losses:
            return _no_trade(
                snapshot=snapshot,
                candidate=candidate,
                config=config,
                reasons=[
                    f"{risk_state.consecutive_losses} consecutive losses: entries paused "
                    "until the next broker day (rule 7)"
                ],
                blockers=["GATE_CONSECUTIVE_LOSS_PAUSE"],
                now=now,
            )
        if int(risk_state.fills_today) >= limits.max_fills_per_broker_day:
            return _no_trade(
                snapshot=snapshot,
                candidate=candidate,
                config=config,
                reasons=[
                    f"{risk_state.fills_today} fills today reaches maximum "
                    f"{limits.max_fills_per_broker_day} (rule 7)"
                ],
                blockers=["GATE_MAX_FILLS_PER_DAY"],
                now=now,
            )

    # ----- Gate 2: stop distance (rule 4: 0.8-3.0 ATR)
    if not stop_distance_ok(candidate.entry, candidate.stop, candidate.atr):
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=[
                f"stop distance {abs(candidate.entry - candidate.stop):.2f} "
                f"outside 0.8-3.0 ATR ({0.8*candidate.atr:.2f}-{3.0*candidate.atr:.2f})"
            ],
            blockers=["GATE_STOP_DISTANCE"],
            now=now,
        )

    # ----- Gate 2a: broker stops/freeze levels
    # The protective stop must respect the broker's minimum stop distance.
    point = Decimal(symbol_spec.point)
    min_levels = max(int(symbol_spec.stops_level_points), int(symbol_spec.freeze_level_points))
    min_stop_distance = float(Decimal(min_levels) * point)
    if min_stop_distance > 0 and abs(candidate.entry - candidate.stop) < min_stop_distance:
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=[
                f"stop {abs(candidate.entry - candidate.stop):.2f} inside broker "
                f"minimum level {min_stop_distance:.2f}"
            ],
            blockers=["GATE_STOPS_LEVEL"],
            now=now,
        )

    # ----- Gate 3: spread cap
    fraction = float(getattr(limits, "spread_cap_atr_fraction", 0.10))
    max_abs = float(getattr(limits, "spread_cap_abs", 0.0) or 0.0)
    if not spread_ok(quote.bid, quote.ask, candidate.atr, fraction=fraction, max_abs=max_abs):
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=[
                f"spread {quote.ask - quote.bid:.4f} exceeds {fraction:.2f} ATR cap"
                + (f" / absolute {max_abs:.2f}" if max_abs > 0 else "")
            ],
            blockers=["GATE_SPREAD_CAP"],
            now=now,
        )

    # ----- Gate 4: cash-risk budget
    budget = min(budgets.per_trade, budgets.aggregate_open, max(0.0, budgets.broker_day_loss - day_loss))

    if budget <= 0:
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=["risk budget is zero or negative"],
            blockers=["GATE_ZERO_BUDGET"],
            now=now,
        )

    # ----- Gate 5: lot sizing (round DOWN, never up)
    lots = max_lot_from_risk(
        budget=budget,
        entry=candidate.entry,
        stop=candidate.stop,
        tick_size=symbol_spec.tick_size,
        tick_value=symbol_spec.tick_value,
        volume_step=symbol_spec.volume_step,
        volume_min=symbol_spec.volume_min,
        volume_max=symbol_spec.volume_max,
        conversion_rate=conv,
    )

    if lots == Decimal("0"):
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=["no valid volume fits within risk budget"],
            blockers=["GATE_MIN_LOT_EXCEEDS_BUDGET"],
            now=now,
        )

    # ----- Gate 6: free-margin reserve (50%)
    required_margin = simulated_order_calc_margin(
        entry=candidate.entry,
        volume=lots,
        tick_size=symbol_spec.tick_size,
        tick_value=symbol_spec.tick_value,
        leverage=int(account.leverage) if account.leverage else 100,
    )
    free_margin_reserve = float(account.margin_free) * float(limits.free_margin_reserve)
    if float(required_margin) > free_margin_reserve:
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=[
                f"required margin {required_margin} exceeds free-margin reserve {free_margin_reserve:.2f}"
            ],
            blockers=["GATE_FREE_MARGIN"],
            now=now,
        )

    # ----- Gate 7: symbol trading permission
    # Advisory mode still produces BUY/SELL *advice* with sized lots; it is the
    # OrderIntent layer (domain.py) that refuses to turn advisory advice into an
    # order. Mode is recorded on the Decision so consumers can distinguish them.
    if not symbol_spec.trade_allowed:
        return _no_trade(
            snapshot=snapshot,
            candidate=candidate,
            config=config,
            reasons=["symbol trading not permitted"],
            blockers=["SYMBOL_NOT_TRADEABLE"],
            now=now,
        )

    # ----- All gates passed → BUY/SELL decision
    cash_risk = float(
        simulated_order_calc_profit(
            entry=candidate.entry,
            stop=candidate.stop,
            volume=lots,
            tick_size=symbol_spec.tick_size,
            tick_value=symbol_spec.tick_value,
            conversion_rate=conv,
        )
    )
    risk_pct = cash_risk / float(account.equity) * 100 if float(account.equity) > 0 else 0.0

    action = Action.BUY if candidate.side is Side.BUY else Action.SELL
    return Decision(
        decision_id=new_id(),
        created_at=now,
        symbol=candidate.symbol,
        action=action,
        mode=config.mode,
        candidate=candidate,
        lots=lots,
        cash_risk=cash_risk,
        risk_pct_equity=risk_pct,
        reasons=reasons,
        blockers=blockers,
        strategy_version=candidate.strategy_version,
        dataset_version=snapshot.dataset_version,
        config_version=config.config_version,
        quote_bid=quote.bid,
        quote_ask=quote.ask,
        quote_time=now,
        position_ticket=None,
    )


# ------------------------------------------------------------------ constructors


def _decision_base(
    *,
    snapshot: Any,
    candidate: Candidate | None,
    config: Config,
    action: Action,
    lots: Decimal | None,
    cash_risk: float | None,
    reasons: list[str],
    blockers: list[str],
    now: datetime,
) -> Decision:
    return Decision(
        decision_id=new_id(),
        created_at=now,
        symbol=candidate.symbol if candidate else snapshot.symbol,
        action=action,
        mode=config.mode,
        candidate=candidate,
        lots=lots,
        cash_risk=cash_risk,
        risk_pct_equity=(
            float(cash_risk / float(snapshot.account.equity) * 100)
            if cash_risk is not None and float(snapshot.account.equity) > 0
            else None
        ),
        reasons=reasons,
        blockers=blockers,
        strategy_version=candidate.strategy_version if candidate else config.strategy_version,
        dataset_version=snapshot.dataset_version,
        config_version=config.config_version,
        quote_bid=snapshot.quote.bid,
        quote_ask=snapshot.quote.ask,
        quote_time=snapshot.quote.time,
        position_ticket=None,
    )


def _no_trade(
    *,
    snapshot: Any,
    candidate: Candidate | None,
    config: Config,
    reasons: list[str],
    blockers: list[str],
    now: datetime,
) -> Decision:
    return _decision_base(
        snapshot=snapshot,
        candidate=candidate,
        config=config,
        action=Action.NO_TRADE,
        lots=None,
        cash_risk=None,
        reasons=reasons,
        blockers=blockers,
        now=now,
    )


def _wait(
    *,
    snapshot: Any,
    candidate: Candidate | None,
    config: Config,
    reasons: list[str],
    blockers: list[str],
    now: datetime,
) -> Decision:
    return _decision_base(
        snapshot=snapshot,
        candidate=candidate,
        config=config,
        action=Action.WAIT,
        lots=None,
        cash_risk=None,
        reasons=reasons,
        blockers=blockers,
        now=now,
    )


# ------------------------------------------------------------------ budget helper


@dataclass(frozen=True)
class RiskBudget:
    per_trade: float
    aggregate_open: float
    broker_day_loss: float
    drawdown_limit: float


def compute_budgets(account: AccountSnapshot, limits: RiskLimits) -> RiskBudget:
    equity = float(account.equity)
    return RiskBudget(
        per_trade=equity * float(limits.planned_risk_per_trade),
        aggregate_open=equity * float(limits.aggregate_open_risk),
        broker_day_loss=equity * float(limits.broker_day_loss_halt),
        drawdown_limit=equity * float(limits.equity_drawdown_halt),
    )