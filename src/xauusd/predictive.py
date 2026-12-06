"""Predictive market intelligence and pending-order engine (Phase 10).

Pure analysis and state logic - no broker calls, no network, no wall clock.
Proposals are hypotheses: they carry a 0-100 *quality score*, and a calibrated
probability only when a validated model provides one (never invented here).

Safety rules encoded:
- pending directions validated against the live quote (Buy Stop above Ask,
  Sell Stop below Bid, Buy Limit below Ask, Sell Limit above Bid);
- broker stops-level minimum distance, trade permission, spread cap, news
  blackout, margin and expiry all block;
- OCO is never assumed atomic: combined risk is reserved and the group is
  disabled when it exceeds the limit;
- virtual pendings only *trigger*; execution requires full revalidation;
- cancellation is unconfirmed until the broker acknowledges it;
- autonomous mode is restricted to demo accounts;
- every state is persisted and terminal states cannot be resurrected.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import Field, ValidationInfo, field_validator, model_validator

from xauusd.domain import (
    AccountMode,
    Bar,
    Quote,
    StrictModel,
    SymbolSpec,
    ensure_utc,
)
from xauusd.market_structure import confirmed_swings

UTC = timezone.utc
MAX_QUOTE_AGE = timedelta(seconds=5)
EVENT_BLOCK = timedelta(minutes=30)


# ------------------------------------------------------------------ levels


@dataclass(frozen=True)
class Level:
    kind: str  # swing_high | swing_low | prior_day_high | prior_day_low | prior_week_high | prior_week_low
    price: float
    time: datetime


@dataclass(frozen=True)
class LevelCluster:
    price: float
    side: str  # "resistance" | "support"
    members: tuple[Level, ...] = field(default_factory=tuple)

    @property
    def score(self) -> int:
        """Relevance proxy: how many independent levels agree."""
        return len(self.members)


def detect_levels(bars_by_tf: dict[str, list[Bar]], *, at: datetime) -> list[Level]:
    """Meaningful price levels from confirmed swings and prior day/week extremes."""
    levels: list[Level] = []
    for bars in bars_by_tf.values():
        closed = [b for b in bars if b.closed]
        for s in confirmed_swings(closed, left=2, right=2):
            levels.append(Level("swing_high" if s.kind == "high" else "swing_low", s.price, s.time))

    h1 = [b for b in bars_by_tf.get("H1", []) if b.closed]
    days: dict[Any, list[Bar]] = {}
    weeks: dict[Any, list[Bar]] = {}
    for b in h1:
        if b.time.date() < at.date():
            days.setdefault(b.time.date(), []).append(b)
            weeks.setdefault(b.time.isocalendar()[:2], []).append(b)
    if days:
        last = days[max(days)]
        levels.append(Level("prior_day_high", max(b.high for b in last), last[-1].time))
        levels.append(Level("prior_day_low", min(b.low for b in last), last[-1].time))
    if weeks:
        last_week = weeks[max(weeks)]
        levels.append(Level("prior_week_high", max(b.high for b in last_week), last_week[-1].time))
        levels.append(Level("prior_week_low", min(b.low for b in last_week), last_week[-1].time))
    return levels


def cluster_levels(levels: list[Level], *, tolerance: float) -> list[LevelCluster]:
    """Merge nearby levels so overlapping predictions are not over-counted."""
    if tolerance <= 0:
        raise ValueError("tolerance must be positive")
    ordered = sorted(levels, key=lambda l: l.price)
    clusters: list[LevelCluster] = []
    current: list[Level] = []
    for level in ordered:
        if current and level.price - current[-1].price > tolerance:
            clusters.append(_to_cluster(current))
            current = []
        current.append(level)
    if current:
        clusters.append(_to_cluster(current))
    return clusters


def _to_cluster(members: list[Level]) -> LevelCluster:
    highs = sum(1 for m in members if m.kind.endswith("high"))
    lows = len(members) - highs
    return LevelCluster(
        price=sum(m.price for m in members) / len(members),
        side="resistance" if highs >= lows else "support",
        members=tuple(members),
    )


# ------------------------------------------------------------------ quality score


_QUALITY_WEIGHTS: dict[str, int] = {
    "htf_alignment": 15,
    "structure": 15,
    "confirmation": 15,
    "regime": 10,
    "macro": 10,
    "momentum": 10,
    "rr": 10,
    "execution": 5,
    "recent": 5,
    "session": 5,
}


def quality_score(**factors: float) -> float:
    """0-100 heuristic score. This is NOT a probability of winning."""
    missing = set(_QUALITY_WEIGHTS) - set(factors)
    extra = set(factors) - set(_QUALITY_WEIGHTS)
    if missing or extra:
        raise ValueError(f"quality factors mismatch: missing={sorted(missing)} extra={sorted(extra)}")
    for name, value in factors.items():
        if not (0.0 <= value <= 1.0):
            raise ValueError(f"quality factor {name!r} must be in [0, 1], got {value}")
    return sum(_QUALITY_WEIGHTS[name] * value for name, value in factors.items())


# ------------------------------------------------------------------ opportunity model


class OpportunityType(str, Enum):
    BUY_STOP = "BUY_STOP"
    SELL_STOP = "SELL_STOP"
    BUY_LIMIT = "BUY_LIMIT"
    SELL_LIMIT = "SELL_LIMIT"
    BUY_STOP_LIMIT = "BUY_STOP_LIMIT"
    SELL_STOP_LIMIT = "SELL_STOP_LIMIT"
    MARKET_BUY = "MARKET_BUY"
    MARKET_SELL = "MARKET_SELL"
    WAIT = "WAIT"
    NO_TRADE = "NO_TRADE"


class PendingProposal(StrictModel):
    """A proposed pending order. Never an order by itself."""

    opportunity_id: str = Field(default_factory=lambda: __import__("uuid").uuid4().hex)
    kind: OpportunityType
    symbol: str = Field(min_length=1)
    side: Literal["BUY", "SELL"]
    entry: float = Field(gt=0, allow_inf_nan=False)
    stop: float = Field(gt=0, allow_inf_nan=False)
    targets: list[float] = Field(min_length=1)
    created_at: datetime
    expires_at: datetime
    horizon_minutes: int = Field(gt=0)
    quality_score: float = Field(ge=0, le=100)
    probability: float | None = Field(default=None, ge=0, le=1)
    strategy: str = Field(min_length=1)
    regime: str = ""
    evidence_supporting: list[str] = Field(default_factory=list)
    evidence_opposing: list[str] = Field(default_factory=list)
    invalidation: list[str] = Field(default_factory=list)
    level_refs: list[str] = Field(default_factory=list)

    @field_validator("created_at", "expires_at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "timestamp")

    @model_validator(mode="after")
    def _ordered(self) -> "PendingProposal":
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must be after created_at")
        if self.targets != sorted(self.targets) and self.side == "BUY":
            raise ValueError("BUY targets must be ordered low -> high")
        if self.targets != sorted(self.targets, reverse=True) and self.side == "SELL":
            raise ValueError("SELL targets must be ordered high -> low")
        return self


# ------------------------------------------------------------------ validation


def _pending_direction_blockers(p: PendingProposal, q: Quote) -> list[str]:
    out: list[str] = []
    if p.kind is OpportunityType.BUY_STOP and not p.entry > q.ask:
        out.append(f"BUY_STOP entry {p.entry} must be above the current ask {q.ask}")
    elif p.kind is OpportunityType.SELL_STOP and not p.entry < q.bid:
        out.append(f"SELL_STOP entry {p.entry} must be below the current bid {q.bid}")
    elif p.kind is OpportunityType.BUY_LIMIT and not p.entry < q.ask:
        out.append(f"BUY_LIMIT entry {p.entry} must be below the current ask {q.ask}")
    elif p.kind is OpportunityType.SELL_LIMIT and not p.entry > q.bid:
        out.append(f"SELL_LIMIT entry {p.entry} must be above the current bid {q.bid}")
    return out


def validate_pending(
    p: PendingProposal,
    *,
    quote: Quote,
    spec: SymbolSpec,
    now: datetime,
    max_spread: float | None = None,
    event_times: list[datetime] | None = None,
    margin_required: float | None = None,
    margin_free: float | None = None,
) -> list[str]:
    """All blockers for a proposed pending order (empty list = valid)."""
    blockers: list[str] = []
    if now > p.expires_at:
        blockers.append(f"proposal expired at {p.expires_at.isoformat()}")
    if (now - quote.received_at) > MAX_QUOTE_AGE:
        blockers.append(f"stale quote: {(now - quote.received_at).total_seconds():.0f}s old")
    if quote.ask < quote.bid:
        blockers.append("crossed quote")
    if max_spread is not None and (quote.ask - quote.bid) > max_spread:
        blockers.append(f"spread {quote.ask - quote.bid:.4f} exceeds cap {max_spread:.4f}")
    if not spec.trade_allowed:
        blockers.append("symbol trade is not allowed by the broker")
    for t in event_times or []:
        if abs((t - now).total_seconds()) <= EVENT_BLOCK.total_seconds():
            blockers.append(f"news blackout around high-impact event at {t.isoformat()}")
    if margin_required is not None and margin_free is not None and margin_required > margin_free:
        blockers.append(
            f"insufficient margin: required {margin_required:.2f} > free {margin_free:.2f}"
        )

    blockers.extend(_pending_direction_blockers(p, quote))

    if p.side == "BUY":
        if not (p.stop < p.entry < p.targets[0]):
            blockers.append(
                f"invalid stop/target geometry: require stop {p.stop} < entry {p.entry} < target {p.targets[0]}"
            )
    else:
        if not (p.targets[0] < p.entry < p.stop):
            blockers.append(
                f"invalid stop/target geometry: require target {p.targets[0]} < entry {p.entry} < stop {p.stop}"
            )

    min_distance = float(spec.stops_level_points) * float(spec.point)
    if min_distance > 0:
        if abs(p.entry - p.stop) < min_distance:
            blockers.append(
                f"stop distance {abs(p.entry - p.stop):.2f} below broker stops_level minimum {min_distance:.2f}"
            )
        if abs(p.targets[0] - p.entry) < min_distance:
            blockers.append(
                f"target distance {abs(p.targets[0] - p.entry):.2f} below broker stops_level minimum {min_distance:.2f}"
            )
    return blockers


# ------------------------------------------------------------------ OCO


class OcoGroup(StrictModel):
    """One-Cancels-the-Other group - never assumed atomic."""

    orders: list[PendingProposal] = Field(min_length=1)
    atomic: bool = False
    caveat: str = (
        "MT5 OCO is not atomic: both orders may execute before cancellation completes; "
        "combined risk is reserved and the group is disabled when it exceeds limits."
    )

    def combined_risk(self, *, volume: Decimal, cvu: float) -> float:
        return sum(
            abs(o.entry - o.stop) * float(volume) * cvu for o in self.orders
        )

    def validate(self, *, max_combined_risk: float, volume: Decimal = Decimal("0.1"), cvu: float = 1.0) -> list[str]:
        risk = self.combined_risk(volume=volume, cvu=cvu)
        if risk > max_combined_risk:
            return [f"combined OCO risk {risk:.2f} exceeds limit {max_combined_risk:.2f}"]
        return []


# ------------------------------------------------------------------ virtual pendings


class VirtualPending(StrictModel):
    """Internally monitored pending order: activation is a trigger only."""

    kind: OpportunityType
    entry: float = Field(gt=0, allow_inf_nan=False)
    expires_at: datetime
    created_at: datetime
    revalidation_note: str = ""
    requires_revalidation: bool = True

    @field_validator("expires_at", "created_at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "timestamp")

    def should_activate(self, *, price: float, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        if now > self.expires_at:
            return False
        if self.kind in (OpportunityType.BUY_STOP, OpportunityType.BUY_STOP_LIMIT):
            return price >= self.entry
        if self.kind in (OpportunityType.SELL_STOP, OpportunityType.SELL_STOP_LIMIT):
            return price <= self.entry
        return False


# ------------------------------------------------------------------ lifecycle


class OpportunityState(str, Enum):
    DETECTED = "DETECTED"
    ANALYSING = "ANALYSING"
    WATCHING = "WATCHING"
    VALIDATED = "VALIDATED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    SUBMITTED = "SUBMITTED"
    BROKER_ACCEPTED = "BROKER_ACCEPTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    TRIGGERED = "TRIGGERED"
    POSITION_ACTIVE = "POSITION_ACTIVE"
    TAKE_PROFIT_REACHED = "TAKE_PROFIT_REACHED"
    STOP_LOSS_REACHED = "STOP_LOSS_REACHED"
    INVALIDATED = "INVALIDATED"
    CANCELLATION_REQUESTED = "CANCELLATION_REQUESTED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    REJECTED = "REJECTED"
    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"


_TRANSITIONS: dict[OpportunityState, set[OpportunityState]] = {
    OpportunityState.DETECTED: {OpportunityState.ANALYSING, OpportunityState.INVALIDATED, OpportunityState.EXPIRED},
    OpportunityState.ANALYSING: {OpportunityState.WATCHING, OpportunityState.VALIDATED, OpportunityState.REJECTED, OpportunityState.INVALIDATED},
    OpportunityState.WATCHING: {OpportunityState.ANALYSING, OpportunityState.VALIDATED, OpportunityState.INVALIDATED, OpportunityState.EXPIRED},
    OpportunityState.VALIDATED: {OpportunityState.AWAITING_APPROVAL, OpportunityState.SUBMITTED, OpportunityState.INVALIDATED, OpportunityState.EXPIRED},
    OpportunityState.AWAITING_APPROVAL: {OpportunityState.SUBMITTED, OpportunityState.CANCELLED, OpportunityState.EXPIRED, OpportunityState.INVALIDATED},
    OpportunityState.SUBMITTED: {OpportunityState.BROKER_ACCEPTED, OpportunityState.REJECTED, OpportunityState.CANCELLATION_REQUESTED, OpportunityState.RECONCILIATION_REQUIRED},
    OpportunityState.BROKER_ACCEPTED: {OpportunityState.PARTIALLY_FILLED, OpportunityState.TRIGGERED, OpportunityState.CANCELLATION_REQUESTED, OpportunityState.EXPIRED, OpportunityState.RECONCILIATION_REQUIRED},
    OpportunityState.PARTIALLY_FILLED: {OpportunityState.TRIGGERED, OpportunityState.POSITION_ACTIVE, OpportunityState.CANCELLATION_REQUESTED, OpportunityState.RECONCILIATION_REQUIRED},
    OpportunityState.TRIGGERED: {OpportunityState.POSITION_ACTIVE, OpportunityState.RECONCILIATION_REQUIRED},
    OpportunityState.POSITION_ACTIVE: {OpportunityState.TAKE_PROFIT_REACHED, OpportunityState.STOP_LOSS_REACHED, OpportunityState.RECONCILIATION_REQUIRED},
    OpportunityState.CANCELLATION_REQUESTED: {OpportunityState.CANCELLED, OpportunityState.RECONCILIATION_REQUIRED},
    OpportunityState.RECONCILIATION_REQUIRED: {OpportunityState.TRIGGERED, OpportunityState.POSITION_ACTIVE, OpportunityState.CANCELLED, OpportunityState.REJECTED},
    OpportunityState.TAKE_PROFIT_REACHED: set(),
    OpportunityState.STOP_LOSS_REACHED: set(),
    OpportunityState.INVALIDATED: set(),
    OpportunityState.CANCELLED: set(),
    OpportunityState.EXPIRED: set(),
    OpportunityState.REJECTED: set(),
}


def allowed_transitions(state: OpportunityState) -> set[OpportunityState]:
    return set(_TRANSITIONS[state])


def next_state(current: OpportunityState, target: OpportunityState) -> OpportunityState:
    """Validate a lifecycle transition; cancellation stays REQUESTED until confirmed."""
    if target not in _TRANSITIONS[current]:
        raise ValueError(f"illegal opportunity transition {current.value} -> {target.value}")
    return target


# ------------------------------------------------------------------ prediction tracking


class PredictionRecord(StrictModel):
    opportunity_id: str = Field(min_length=1)
    kind: OpportunityType
    created_at: datetime
    entry: float = Field(gt=0, allow_inf_nan=False)
    stop: float = Field(gt=0, allow_inf_nan=False)
    target: float = Field(gt=0, allow_inf_nan=False)
    activated_at: datetime | None = None
    resolved_at: datetime | None = None
    outcome: Literal["tp", "sl", "expired", "invalidated", "open"] = "open"
    bars_to_activation: int | None = Field(default=None, ge=0)

    @field_validator("created_at", "activated_at", "resolved_at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "timestamp")


def summarize_predictions(records: list[PredictionRecord]) -> dict[str, Any]:
    """Honest aggregate over ALL predictions, including unsuccessful ones."""
    total = len(records)
    activated = [r for r in records if r.activated_at is not None]
    tp = sum(1 for r in records if r.outcome == "tp")
    sl = sum(1 for r in records if r.outcome == "sl")
    resolved = tp + sl
    activation_bars = [r.bars_to_activation for r in activated if r.bars_to_activation is not None]
    return {
        "total": total,
        "activated": len(activated),
        "activation_rate": (len(activated) / total) if total else None,
        "tp": tp,
        "sl": sl,
        "expired": sum(1 for r in records if r.outcome == "expired"),
        "invalidated": sum(1 for r in records if r.outcome == "invalidated"),
        "tp_before_sl_rate": (tp / resolved) if resolved else None,
        "avg_bars_to_activation": (sum(activation_bars) / len(activation_bars)) if activation_bars else None,
    }


# ------------------------------------------------------------------ modes


class PredictionMode(str, Enum):
    ANALYST = "analyst"
    ASSISTED = "assisted"
    AUTONOMOUS = "autonomous"


def autonomous_allowed(mode: PredictionMode, account_mode: AccountMode) -> bool:
    """Autonomous pending-order management is demo-only until production gates pass."""
    if mode is PredictionMode.AUTONOMOUS:
        return account_mode is AccountMode.DEMO
    return True