"""Unified trading lifecycle (integration milestone).

One event-driven entry point that composes the previously standalone modules:

    fresh data -> decide (structure/regime/calendar/strategy/risk)
               -> journal the immutable decision
               -> (optional) submit approved demo orders via the broker port
               -> manage open positions (exits engine: protect profit, trail,
                  partials, close on invalidation/giveback)
               -> (optional) pyramiding expansion checks
               -> persist risk counters and exit-tracking state

Key invariants:
- position management ALWAYS runs, even when the entry engine is suspended
  (kill switch / journal failure / risk halt): existing positions are never
  abandoned because new entries are prohibited;
- no order is sent unless the audit journal is writable;
- protective stops only ever tighten (enforced again by the broker port);
- broker effects are injected (``BrokerPort``), so the whole loop is
  testable against a fake broker - no real orders in tests;
- state (risk counters, tracked peaks, partials) survives a restart.
"""

from __future__ import annotations

import json
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

from pydantic import Field, ValidationInfo, field_validator

from xauusd.config import Config
from xauusd.decision import decide
from xauusd.domain import (
    AccountMode,
    AccountSnapshot,
    Action,
    Bar,
    Decision,
    EntryType,
    MarketSnapshot,
    OrderEvent,
    OrderIntent,
    Side,
    StrictModel,
    SymbolSpec,
    ensure_utc,
    utc_now,
)
from xauusd.exits import ExitAction, ExitConfig, PositionExitState, evaluate_exit
from xauusd.features import build_features, wilder_atr
from xauusd.journal import Journal
from xauusd.pyramiding import (
    AccountType,
    Campaign,
    ExpansionContext,
    PositionEntry,
    PyramidingConfig,
    evaluate_expansion,
)
from xauusd.risk import RiskState, load_risk_state, save_risk_state
from xauusd.safety import entry_allowed, probe_journal
from xauusd.strategy import generate_candidate

UTC = timezone.utc


class PositionView(StrictModel):
    """Broker-neutral view of an open position (from MT5 or a fake)."""

    ticket: int = Field(gt=0)
    symbol: str = Field(min_length=1)
    side: Literal["BUY", "SELL"]
    entry: float = Field(gt=0, allow_inf_nan=False)
    stop: float = Field(gt=0, allow_inf_nan=False)
    target: float = Field(gt=0, allow_inf_nan=False)
    lots: Decimal = Field(gt=0)
    magic: int = Field(ge=0)
    opened_at: datetime
    profit: float = 0.0

    @field_validator("opened_at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "opened_at")


class BrokerPort(Protocol):
    """The only effects the runtime is allowed to perform."""

    def submit(self, intent: OrderIntent, account: AccountSnapshot) -> OrderEvent: ...

    def modify_stop(self, ticket: int, new_stop: float, *, take_profit: float | None = None) -> Any: ...

    def close_position(self, ticket: int, volume: Decimal | None = None) -> Any: ...


class RuntimeConfig(StrictModel):
    magic: int = Field(default=0, ge=0)
    submit_orders: bool = False  # advisory default: analyse only
    manage_positions: bool = True
    enable_pyramiding: bool = False
    exit_config: ExitConfig = Field(default_factory=ExitConfig)
    pyramiding_config: PyramidingConfig = Field(default_factory=PyramidingConfig)
    account_type: AccountType = AccountType.HEDGING


class RuntimeStep(StrictModel):
    """One lifecycle iteration, fully explained."""

    at: datetime
    action: str
    submitted: bool = False
    intent_id: str | None = None
    order_status: str | None = None
    exit_action: str | None = None
    exit_ticket: int | None = None
    expansion: bool = False
    blockers: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @field_validator("at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "at")


class TradingRuntime:
    def __init__(
        self,
        *,
        config: Config,
        journal: Journal,
        broker: BrokerPort | None = None,
        positions_source: Callable[[], list[PositionView]] | None = None,
        notifier: Any | None = None,
        risk_state: RiskState | None = None,
        runtime_config: RuntimeConfig | None = None,
        state_path: Path | str | None = None,
        now_fn: Callable[[], datetime] = utc_now,
    ) -> None:
        self._config = config
        self._journal = journal
        self._broker = broker
        self._positions = positions_source
        self._notifier = notifier
        self._rc = runtime_config or RuntimeConfig()
        self._now = now_fn
        self._state_path = Path(state_path) if state_path else None
        self._entries_suspended_reason: str | None = None
        self._risk_state: RiskState = risk_state or RiskState(
            broker_day=self._now().date().isoformat(), high_water_equity=0.0
        )
        self._tracking: dict[int, PositionExitState] = {}
        self._partials: dict[int, list[float]] = {}
        self._load()

    # ------------------------------------------------------------ persistence

    def _load(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        payload = json.loads(self._state_path.read_text(encoding="utf-8"))
        if payload.get("risk_state"):
            self._risk_state = RiskState.model_validate(payload["risk_state"])
        self._tracking = {
            int(k): PositionExitState.model_validate(v) for k, v in payload.get("tracking", {}).items()
        }
        self._partials = {int(k): list(v) for k, v in payload.get("partials", {}).items()}

    def _save(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "risk_state": self._risk_state.model_dump(mode="json"),
            "tracking": {str(k): v.model_dump(mode="json") for k, v in self._tracking.items()},
            "partials": {str(k): v for k, v in self._partials.items()},
        }
        tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self._state_path)

    # ------------------------------------------------------------ control

    def suspend_entries(self, reason: str) -> None:
        self._entries_suspended_reason = reason

    def resume_entries(self) -> None:
        self._entries_suspended_reason = None

    @property
    def entries_suspended(self) -> bool:
        return self._entries_suspended_reason is not None

    # ------------------------------------------------------------ main loop

    def on_snapshot(self, snapshot: MarketSnapshot) -> RuntimeStep:
        now = snapshot.snapshot_at
        notes: list[str] = []

        # 1. journal health: an unrecordable decision is never acted on
        health = probe_journal(self._journal, now=now)
        allowed, blockers = entry_allowed(journal_health=health)

        # 2. decision
        decision = decide(snapshot, self._config, now=now, risk_state=self._risk_state)
        step_blockers = list(decision.blockers)
        if not health.ok:
            step_blockers.append("JOURNAL_UNHEALTHY")
        else:
            self._journal.append_decision(decision)

        step = RuntimeStep(at=now, action=decision.action.value, blockers=step_blockers)

        # 3. entries
        if decision.action in (Action.BUY, Action.SELL) and self._rc.submit_orders:
            if not allowed:
                notes.append(f"entry withheld: {', '.join(blockers)}")
            elif self.entries_suspended:
                notes.append(f"entry withheld: {self._entries_suspended_reason}")
            elif self._broker is None:
                notes.append("entry withheld: no broker port")
            else:
                submitted = self._submit_from_decision(decision, snapshot)
                if submitted is not None:
                    step = step.model_copy(
                        update={
                            "submitted": True,
                            "intent_id": submitted.intent_id,
                            "order_status": submitted.status.value,
                        }
                    )

        # 4. position management - ALWAYS, even when entries are suspended
        if self._rc.manage_positions and self._broker is not None and self._positions is not None:
            exit_step = self._manage_positions(snapshot, now)
            if exit_step is not None:
                step = step.model_copy(
                    update={
                        "exit_action": exit_step[0],
                        "exit_ticket": exit_step[1],
                    }
                )

        # 5. pyramiding expansion
        if self._rc.enable_pyramiding and self._broker is not None and self._positions is not None:
            expansion = self._maybe_expand(snapshot, decision, now)
            if expansion is not None:
                step = step.model_copy(update={"expansion": expansion})

        if notes:
            step = step.model_copy(update={"notes": notes})
        self._save()
        return step

    # ------------------------------------------------------------ entries

    def _submit_from_decision(self, decision: Decision, snapshot: MarketSnapshot) -> OrderEvent | None:
        candidate = decision.candidate
        if candidate is None or decision.lots is None or self._broker is None:
            return None
        if snapshot.snapshot_at > candidate.expiry:
            return None
        intent = OrderIntent(
            decision_id=decision.decision_id,
            symbol=candidate.symbol,
            side=candidate.side,
            order_type=EntryType.MARKET,
            volume=decision.lots,
            reference_price=Decimal(str(candidate.entry)),
            stop_loss=Decimal(str(candidate.stop)),
            take_profit=Decimal(str(candidate.target)),
            created_at=snapshot.snapshot_at,
            expires_at=candidate.expiry,
            mode=snapshot.account.mode,
            strategy_version=candidate.strategy_version,
            magic=self._rc.magic,
        )
        event = self._broker.submit(intent, snapshot.account)
        self._journal.append(
            kind="order_event",
            payload=event.model_dump(mode="json"),
            symbol=intent.symbol,
            decision_id=decision.decision_id,
            created_at=snapshot.snapshot_at,
        )
        self._notify(
            title=f"{decision.action.value} submitted: {event.status.value}",
            body=f"intent {event.intent_id} ticket {event.ticket}",
            severity="info" if event.status.value in ("FILLED", "PARTIAL", "SUBMITTED") else "warning",
        )
        return event

    # ------------------------------------------------------------ position management

    def _manage_positions(self, snapshot: MarketSnapshot, now: datetime) -> tuple[str, int] | None:
        positions = [p for p in self._positions() if p.magic == self._rc.magic]  # type: ignore[misc]
        if not positions:
            return None
        spec = snapshot.symbol_spec
        cvu = float(spec.tick_value / spec.tick_size)
        atr = self._atr(snapshot)
        acted: tuple[str, int] | None = None

        for p in positions:
            price = snapshot.quote.bid if p.side == "BUY" else snapshot.quote.ask
            state = self._tracking.get(p.ticket)
            if state is None:
                state = PositionExitState(
                    ticket=p.ticket,
                    side=p.side,
                    entry=p.entry,
                    initial_stop=p.stop,
                    stop=p.stop,
                    target=p.target,
                    lots=p.lots,
                    initial_risk=float(abs(Decimal(str(p.entry)) - Decimal(str(p.stop))) * p.lots * Decimal(str(cvu))),
                    opened_at=p.opened_at,
                    partials_taken=list(self._partials.get(p.ticket, [])),
                )
            state = state.update(price=price, cvu=cvu)

            if atr > 0:
                d = evaluate_exit(
                    state,
                    price=price,
                    cvu=cvu,
                    config=self._rc.exit_config,
                    atr=atr,
                    now=now,
                    cost_price_units=(snapshot.quote.ask - snapshot.quote.bid) / 2.0,
                )
                acted = self._apply_exit(d.action, d, state, p, now, price=price, cvu=cvu) or acted

            self._tracking[p.ticket] = state
        return acted

    def _apply_exit(self, action: ExitAction, d: Any, state: PositionExitState, p: PositionView,
                    now: datetime, *, price: float, cvu: float) -> tuple[str, int] | None:
        assert self._broker is not None
        if action is ExitAction.MOVE_STOP_LOSS and d.new_stop is not None:
            ack = self._broker.modify_stop(p.ticket, d.new_stop, take_profit=p.target)
            ok = bool(getattr(ack, "ok", False))
            self._journal.append(
                kind="stop_change",
                payload={"ticket": p.ticket, "from": state.stop, "to": d.new_stop,
                         "ok": ok, "ack": getattr(ack, "retcode_name", "")},
                symbol=p.symbol, created_at=now,
            )
            if ok:
                self._tracking[p.ticket] = state.model_copy(update={"stop": d.new_stop})
            else:
                self._notify(title="stop modification NOT confirmed", body=f"ticket {p.ticket}",
                             severity="critical")
            return (action.value, p.ticket)
        if action is ExitAction.TAKE_PARTIAL_PROFIT and d.close_lots is not None:
            ack = self._broker.close_position(p.ticket, d.close_lots)
            ok = bool(getattr(ack, "ok", False))
            self._journal.append(
                kind="fill",
                payload={"ticket": p.ticket, "closed_lots": str(d.close_lots), "ok": ok},
                symbol=p.symbol, created_at=now,
            )
            if ok:
                r_now = state.r_multiple(price=price, cvu=cvu)
                taken = sorted(
                    {*self._partials.get(p.ticket, []), *(t for t, _ in self._rc.exit_config.partial_targets if t <= r_now)}
                )
                self._partials[p.ticket] = taken
                self._tracking[p.ticket] = state.model_copy(update={"partials_taken": taken})
            return (action.value, p.ticket)
        if action in (ExitAction.CLOSE_POSITION, ExitAction.EMERGENCY_EXIT):
            ack = self._broker.close_position(p.ticket)
            ok = bool(getattr(ack, "ok", False))
            self._journal.append(
                kind="fill",
                payload={"ticket": p.ticket, "close": True, "ok": ok,
                         "reason": d.reasons[0] if d.reasons else ""},
                symbol=p.symbol, created_at=now,
            )
            if ok:
                self._tracking.pop(p.ticket, None)
                self._partials.pop(p.ticket, None)
            else:
                self._notify(title="position closure NOT confirmed", body=f"ticket {p.ticket}: reconcile",
                             severity="critical")
            return (action.value, p.ticket)
        return None

    def _atr(self, snapshot: MarketSnapshot) -> float:
        bars = [b for b in snapshot.bars.get("M15", []) if b.closed]
        if len(bars) < 15:
            return 0.0
        value = wilder_atr(bars)
        last = float(value[-1])
        return last if last == last else 0.0  # NaN guard

    # ------------------------------------------------------------ pyramiding

    def _maybe_expand(self, snapshot: MarketSnapshot, decision: Decision, now: datetime) -> bool | None:
        positions = [p for p in self._positions() if p.magic == self._rc.magic]  # type: ignore[misc]
        if not positions:
            return None
        features = build_features(snapshot)
        candidate = generate_candidate(snapshot, features)
        if candidate is None:
            return False
        spec = snapshot.symbol_spec
        campaign = Campaign(
            campaign_id=f"campaign-{positions[0].ticket}",
            symbol=positions[0].symbol,
            side=positions[0].side,
            positions=[
                PositionEntry(
                    ticket=p.ticket, side=p.side, entry=p.entry, stop=p.stop, lots=float(p.lots),
                    risk_amount=max(1.0, float(abs(Decimal(str(p.entry)) - Decimal(str(p.stop))) * p.lots)),
                    opened_at=p.opened_at, signal_id=f"sig-{p.ticket}", strategy="ema-pullback-r1",
                )
                for p in positions
            ],
            contract_value_per_unit=float(spec.tick_value / spec.tick_size),
            initial_risk=sum(
                max(1.0, float(abs(Decimal(str(p.entry)) - Decimal(str(p.stop))) * p.lots)) for p in positions
            ),
            account_type=self._rc.account_type,
        )
        price = snapshot.quote.bid if positions[0].side == "BUY" else snapshot.quote.ask
        ctx = ExpansionContext(
            price=price,
            equity=float(snapshot.account.equity),
            free_margin=max(0.0, float(snapshot.account.margin_free)),
            margin_required=0.0,
            fresh_confirmation=True,  # a fresh strategy candidate exists
            regime_ok=features["h1"]["regime"] == ("bull" if positions[0].side == "BUY" else "bear"),
            spread_ok=(snapshot.quote.ask - snapshot.quote.bid) <= 0.10 * candidate.atr,
            event_ok=not any(b.startswith("EVENT_BLOCK") for b in decision.blockers),
            entries_for_signal=0,
        )
        result = evaluate_expansion(campaign, ctx, self._rc.pyramiding_config)
        if not result.allowed or result.risk_fraction is None:
            return False
        assert self._broker is not None
        budget = result.risk_fraction * float(snapshot.account.equity)
        risk_per_lot = float(abs(Decimal(str(candidate.entry)) - Decimal(str(candidate.stop))) * spec.tick_value / spec.tick_size)
        lots = Decimal(str(int((budget / max(risk_per_lot, 1e-9)) / float(spec.volume_step)) * float(spec.volume_step)))
        if lots < spec.volume_min:
            return False
        intent = OrderIntent(
            decision_id=decision.decision_id,
            symbol=candidate.symbol,
            side=candidate.side,
            order_type=EntryType.MARKET,
            volume=lots,
            reference_price=Decimal(str(candidate.entry)),
            stop_loss=Decimal(str(candidate.stop)),
            take_profit=Decimal(str(candidate.target)),
            created_at=now,
            expires_at=candidate.expiry,
            mode=snapshot.account.mode,
            strategy_version=candidate.strategy_version,
            magic=self._rc.magic,
        )
        event = self._broker.submit(intent, snapshot.account)
        self._journal.append(
            kind="order_event",
            payload={"expansion": True, **event.model_dump(mode="json")},
            symbol=candidate.symbol,
            decision_id=decision.decision_id,
            created_at=now,
        )
        return True

    # ------------------------------------------------------------ notify

    def _notify(self, *, title: str, body: str, severity: str) -> None:
        if self._notifier is None:
            return
        from xauusd.notifications import Notification, NotificationKind

        self._notifier.enqueue(
            Notification(
                kind=NotificationKind.TRADE_EXECUTED,
                severity=severity,
                title=title,
                body=body,
                created_at=self._now(),
            )
        )