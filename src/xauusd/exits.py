"""Intelligent profit protection, reversal detection and dynamic exits (Phase 13).

Pure decision logic - no broker calls, no network, no wall clock. The engine
observes a position's persisted state, classifies the reversal evidence
objectively, and returns an explained, immutable decision. Hard protective
stops and mandatory risk limits always take precedence.

Trailing stops are strictly monotonic: for BUY they may only move upward, for
SELL only downward. No code path here can loosen an existing stop.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from xauusd.domain import ensure_utc


# ------------------------------------------------------------------ models


class TrailingModel(str, Enum):
    FIXED = "fixed"
    ATR = "atr"
    SWING = "swing"
    STRUCTURE = "structure"
    CHANDELIER = "chandelier"
    VOLATILITY = "volatility"
    BASKET = "basket"


class ReversalClass(str, Enum):
    HEALTHY_PULLBACK = "healthy_pullback"
    CONSOLIDATION = "consolidation"
    WEAKENING_TREND = "weakening_trend"
    POTENTIAL_REVERSAL = "potential_reversal"
    CONFIRMED_INVALIDATION = "confirmed_invalidation"
    ABNORMAL_CONDITIONS = "abnormal_conditions"


class ExitAction(str, Enum):
    HOLD = "HOLD"
    MONITOR = "MONITOR"
    PROTECT_PROFIT = "PROTECT_PROFIT"
    MOVE_STOP_LOSS = "MOVE_STOP_LOSS"
    TAKE_PARTIAL_PROFIT = "TAKE_PARTIAL_PROFIT"
    SUSPEND_PYRAMIDING = "SUSPEND_PYRAMIDING"
    CLOSE_POSITION = "CLOSE_POSITION"
    CLOSE_TRADING_BASKET = "CLOSE_TRADING_BASKET"
    CANCEL_ENTRIES = "CANCEL_ENTRIES"
    EMERGENCY_EXIT = "EMERGENCY_EXIT"


class ProfitProtectionMode(str, Enum):
    CONSERVATIVE = "conservative"
    BALANCED = "balanced"
    TREND_RUNNER = "trend_runner"
    DEFENSIVE = "defensive"


class ExitConfig(BaseModel):
    """Exit research configuration. Defaults are hypotheses, not edge."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: ProfitProtectionMode = ProfitProtectionMode.BALANCED
    breakeven_at_r: float = Field(default=1.0, ge=0)
    trailing_model: TrailingModel = TrailingModel.ATR
    atr_multiple: float = Field(default=2.0, gt=0)
    fixed_distance: float = Field(default=10.0, gt=0)
    max_giveback_fraction: float = Field(default=0.20, gt=0, le=1)
    giveback_min_profit_r: float = Field(default=1.0, ge=0)
    partial_targets: list[tuple[float, float]] = Field(default_factory=lambda: [(2.0, 0.25), (3.0, 0.25)])
    volume_step: Decimal = Field(default=Decimal("0.01"), gt=0)
    volume_min: Decimal = Field(default=Decimal("0.01"), gt=0)
    min_modify_interval_bars: int = Field(default=2, ge=0)

    @field_validator("partial_targets")
    @classmethod
    def _partial_targets(cls, v: list[tuple[float, float]]) -> list[tuple[float, float]]:
        for r, frac in v:
            if r <= 0 or not (0 < frac < 1):
                raise ValueError("partial targets need r>0 and 0<fraction<1")
        if any(v[i][0] >= v[i + 1][0] for i in range(len(v) - 1)):
            raise ValueError("partial targets must be increasing in R")
        if sum(frac for _, frac in v) >= 1:
            raise ValueError("partial fractions must leave a runner (< 100%)")
        return v


class PositionExitState(BaseModel):
    """Persisted per-position management state (survives restart)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticket: int = Field(gt=0)
    side: Literal["BUY", "SELL"]
    entry: float = Field(gt=0, allow_inf_nan=False)
    initial_stop: float = Field(gt=0, allow_inf_nan=False)
    stop: float = Field(gt=0, allow_inf_nan=False)
    target: float = Field(gt=0, allow_inf_nan=False)
    lots: Decimal = Field(gt=0)
    initial_risk: float = Field(gt=0, allow_inf_nan=False)
    opened_at: datetime
    peak_net_profit: float = 0.0
    mfe: float = 0.0
    mae: float = 0.0
    realized_profit: float = 0.0
    partials_taken: list[float] = Field(default_factory=list)
    last_modify_at: datetime | None = None

    @field_validator("opened_at", "last_modify_at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "timestamp")

    def unrealized(self, *, price: float, cvu: float) -> float:
        sign = 1.0 if self.side == "BUY" else -1.0
        return sign * (price - self.entry) * float(self.lots) * cvu

    def mfe_abs_price(self) -> float:
        """Best observed price (entry + favorable excursion)."""
        sign = 1.0 if self.side == "BUY" else -1.0
        return self.entry + sign * self.mfe

    def r_multiple(self, *, price: float, cvu: float) -> float:
        return self.unrealized(price=price, cvu=cvu) / self.initial_risk

    def update(self, *, price: float, cvu: float) -> "PositionExitState":
        current = self.unrealized(price=price, cvu=cvu)
        excursion = price - self.entry if self.side == "BUY" else self.entry - price
        return self.model_copy(
            update={
                "peak_net_profit": max(self.peak_net_profit, current),
                "mfe": max(self.mfe, excursion),
                "mae": min(self.mae, excursion),
            }
        )


class ReversalEvidence(BaseModel):
    """Objective observations supplied by the structure/indicators layers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    against_position: bool = True
    opposing_bos: bool = False
    choch: bool = False
    failed_breakout: bool = False
    momentum_deterioration: bool = False
    rsi_divergence: bool = False
    macd_change: bool = False
    opposing_displacement: bool = False
    rejection_at_level: bool = False
    sweep_against: bool = False
    volatility_spike: bool = False
    trend_strength_falling: bool = False


class ExitDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: ExitAction
    reasons: list[str] = Field(default_factory=list)
    new_stop: float | None = None
    close_lots: Decimal | None = None
    reversal_class: ReversalClass | None = None
    followup_actions: list[ExitAction] = Field(default_factory=list)
    decided_at: datetime

    @field_validator("decided_at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "decided_at")


# ------------------------------------------------------------------ helpers


def _sign(side: str) -> float:
    return 1.0 if side == "BUY" else -1.0


def cost_adjusted_breakeven(state: PositionExitState, *, cost_price_units: float) -> float:
    """Break-even including costs - never simply the raw entry price."""
    return state.entry + _sign(state.side) * cost_price_units


def profit_giveback(
    state: PositionExitState,
    *,
    price: float,
    cvu: float,
    min_profit_r: float = 0.0,
) -> tuple[float, float | None]:
    """Return (giveback amount, giveback percentage or None below the minimum)."""
    current = state.unrealized(price=price, cvu=cvu)
    peak = state.peak_net_profit
    if peak <= 0 or state.r_multiple(price=price, cvu=cvu) < min_profit_r and peak < min_profit_r * state.initial_risk:
        return max(0.0, peak - current), None
    return max(0.0, peak - current), max(0.0, peak - current) / peak


def trailing_candidates(
    state: PositionExitState,
    *,
    atr: float,
    swing_level: float | None,
    structure_level: float | None,
    config: ExitConfig,
    fixed_distance: float | None = None,
) -> dict[TrailingModel, float]:
    """Candidate protective stops per model (not yet monotonic-filtered)."""
    price = state.mfe_abs_price()
    sign = _sign(state.side)
    distance = fixed_distance if fixed_distance is not None else config.fixed_distance
    out: dict[TrailingModel, float] = {
        TrailingModel.ATR: price - sign * config.atr_multiple * atr,
        TrailingModel.FIXED: price - sign * distance,
        TrailingModel.CHANDELIER: price - sign * 3.0 * atr,
        TrailingModel.VOLATILITY: price - sign * max(atr, 1e-9) * config.atr_multiple * 1.5,
    }
    if swing_level is not None:
        out[TrailingModel.SWING] = swing_level
    if structure_level is not None:
        out[TrailingModel.STRUCTURE] = structure_level
    return out


_EXTRA = {}


def best_protective_stop(
    state: PositionExitState, candidates: dict[TrailingModel, float]
) -> float:
    """Strictly monotonic: BUY may only raise the stop, SELL only lower it."""
    stop = state.stop
    for level in candidates.values():
        if state.side == "BUY":
            stop = max(stop, level)
        else:
            stop = min(stop, level)
    return stop


def classify_reversal(ev: ReversalEvidence) -> ReversalClass:
    """Objective, ordered classification (documented and historically testable)."""
    if ev.volatility_spike:
        return ReversalClass.ABNORMAL_CONDITIONS
    if ev.opposing_bos and ev.choch:
        return ReversalClass.CONFIRMED_INVALIDATION
    potential = sum(
        [ev.momentum_deterioration, ev.opposing_displacement, ev.sweep_against, ev.rsi_divergence]
    )
    if potential >= 3:
        return ReversalClass.POTENTIAL_REVERSAL
    weakening = sum([ev.momentum_deterioration, ev.rsi_divergence, ev.macd_change, ev.trend_strength_falling])
    if weakening >= 1:
        return ReversalClass.WEAKENING_TREND
    if ev.failed_breakout:
        return ReversalClass.CONSOLIDATION
    return ReversalClass.HEALTHY_PULLBACK


def plan_partial(
    state: PositionExitState,
    *,
    fraction: float,
    volume_step: Decimal | float,
    volume_min: Decimal | float,
) -> Decimal | None:
    """Volume to close, floored to the broker step; None if it would leave
    less than the minimum (or itself be below the minimum)."""
    step = Decimal(str(volume_step))
    minimum = Decimal(str(volume_min))
    if step <= 0:
        return None
    raw = Decimal(str(float(state.lots) * fraction))
    lots = step * Decimal(int(raw // step))
    if lots < minimum:
        return None
    remainder = state.lots - lots
    if remainder < minimum:
        return None
    return lots


# ------------------------------------------------------------------ main evaluation


def evaluate_exit(
    state: PositionExitState,
    *,
    price: float,
    cvu: float,
    config: ExitConfig,
    atr: float,
    now: datetime | None = None,
    reversal: ReversalEvidence | None = None,
    swing_level: float | None = None,
    structure_level: float | None = None,
    cost_price_units: float = 0.0,
    has_pending_entries: bool = False,
) -> ExitDecision:
    """Explainable exit decision. Priority: hard stop > invalidation/emergency >
    giveback > partials > break-even/trailing > hold."""
    decided_at = now or datetime.now(timezone.utc)
    ev = reversal or ReversalEvidence()
    klass = classify_reversal(ev)
    reasons: list[str] = [f"reversal classification: {klass.value}"]
    followup: list[ExitAction] = []

    # 0. Hard protective stop breached -> emergency (never loosened).
    breached = (state.side == "BUY" and price <= state.stop) or (
        state.side == "SELL" and price >= state.stop
    )
    if breached:
        return ExitDecision(
            action=ExitAction.EMERGENCY_EXIT,
            reasons=[f"protective stop {state.stop} breached at {price}"],
            reversal_class=klass,
            decided_at=decided_at,
        )

    # 1. Abnormal conditions with an open position.
    if klass is ReversalClass.ABNORMAL_CONDITIONS:
        return ExitDecision(
            action=ExitAction.EMERGENCY_EXIT,
            reasons=["abnormal market conditions: emergency exit"],
            reversal_class=klass,
            followup_actions=[ExitAction.CANCEL_ENTRIES] if has_pending_entries else [],
            decided_at=decided_at,
        )

    # 2. Confirmed structural invalidation.
    if klass is ReversalClass.CONFIRMED_INVALIDATION:
        if has_pending_entries:
            followup.append(ExitAction.CANCEL_ENTRIES)
        followup.append(ExitAction.SUSPEND_PYRAMIDING)
        return ExitDecision(
            action=ExitAction.CLOSE_POSITION,
            reasons=["confirmed structural invalidation (opposing BOS + CHoCH)"],
            reversal_class=klass,
            followup_actions=followup,
            decided_at=decided_at,
        )

    # 3. Potential reversal with profit at stake -> protect.
    if klass is ReversalClass.POTENTIAL_REVERSAL and state.peak_net_profit > 0:
        cands = trailing_candidates(
            state, atr=atr, swing_level=swing_level, structure_level=structure_level, config=config
        )
        new_stop = best_protective_stop(state, cands)
        if new_stop != state.stop:
            return ExitDecision(
                action=ExitAction.MOVE_STOP_LOSS,
                reasons=["potential reversal: tighten protective stop (never loosened)"],
                new_stop=new_stop,
                reversal_class=klass,
                decided_at=decided_at,
            )
        return ExitDecision(
            action=ExitAction.PROTECT_PROFIT,
            reasons=["potential reversal: protect accumulated profit"],
            reversal_class=klass,
            decided_at=decided_at,
        )

    # 4. Peak-profit giveback.
    giveback, pct = profit_giveback(
        state, price=price, cvu=cvu, min_profit_r=config.giveback_min_profit_r
    )
    if pct is not None and pct >= config.max_giveback_fraction:
        return ExitDecision(
            action=ExitAction.CLOSE_POSITION,
            reasons=[
                f"profit giveback {pct:.1%} exceeds {config.max_giveback_fraction:.0%} "
                f"({giveback:.2f} of peak {state.peak_net_profit:.2f})"
            ],
            reversal_class=klass,
            decided_at=decided_at,
        )

    r = state.r_multiple(price=price, cvu=cvu)

    # 5. Partial profit at configured R levels (once each).
    for target_r, fraction in config.partial_targets:
        if r >= target_r and target_r not in state.partials_taken:
            lots = plan_partial(
                state, fraction=fraction, volume_step=config.volume_step, volume_min=config.volume_min
            )
            if lots is not None:
                return ExitDecision(
                    action=ExitAction.TAKE_PARTIAL_PROFIT,
                    reasons=[f"reached {target_r:.1f}R: close {fraction:.0%} ({lots} lots)"],
                    close_lots=lots,
                    reversal_class=klass,
                    decided_at=decided_at,
                )

    # 6. Break-even / trailing (monotonic only; engages at the break-even
    #    threshold to avoid excessive stop modifications on tiny moves).
    if r >= config.breakeven_at_r:
        cands = trailing_candidates(
            state, atr=atr, swing_level=swing_level, structure_level=structure_level, config=config
        )
        cands[TrailingModel.BASKET] = cost_adjusted_breakeven(state, cost_price_units=cost_price_units)
        new_stop = best_protective_stop(state, cands)
        if new_stop != state.stop:
            return ExitDecision(
                action=ExitAction.MOVE_STOP_LOSS,
                reasons=[
                    f"at {r:.2f}R: move protective stop {state.stop} -> {new_stop} "
                    f"({config.trailing_model.value} trailing, monotonic)"
                ],
                new_stop=new_stop,
                reversal_class=klass,
                decided_at=decided_at,
            )

    if klass is ReversalClass.WEAKENING_TREND:
        return ExitDecision(
            action=ExitAction.MONITOR,
            reasons=["weakening trend: monitor closely, protection unchanged"],
            reversal_class=klass,
            decided_at=decided_at,
        )

    return ExitDecision(
        action=ExitAction.HOLD,
        reasons=[f"thesis intact at {r:.2f}R: hold"],
        reversal_class=klass,
        decided_at=decided_at,
    )