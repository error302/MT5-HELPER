"""Sniper entry intelligence and extended runner management (Phase 14).

Pure, independently testable policy logic - no broker calls, no clock:

- entry classification from objective factors KNOWN AT ENTRY (never from the
  outcome): a 0-100 heuristic score that is explicitly NOT a probability;
- extended runner stages with strictly monotonic stop protection (a stop can
  only ever reduce downside exposure);
- runner-specific giveback policies (fixed / ATR / structural / regime /
  basket) so normal trend retracements are not cut by short-term thresholds;
- thesis classification separating healthy pullbacks from structural
  invalidation, mapped to exit actions;
- core-runner partial plans that keep meaningful exposure and respect broker
  volume rules;
- thesis-based holding expiry instead of a universal candle count.

Every factor here is a research hypothesis. Nothing is promoted without the
existing validation gates, and live trading remains locked.
"""

from __future__ import annotations

from enum import Enum
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from xauusd.domain import Side
from xauusd.exits import ExitAction, PositionExitState, ReversalEvidence


# ------------------------------------------------------------------ entry classification


class SniperFactors(BaseModel):
    """Objective entry-time observations (all boolean, all knowable at entry)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    htf_alignment: bool
    liquidity_sweep: bool
    mss: bool
    displacement: bool
    favorable_zone: bool       # discount for BUY, premium for SELL
    zone_confluence: bool      # OB or FVG retracement
    near_invalidation: bool
    few_obstacles: bool
    vol_adjusted_stop_ok: bool  # stop is outside ordinary noise (>= 0.8 ATR)
    substantial_upside: bool
    acceptable_costs: bool


class SniperClass(str, Enum):
    SNIPER = "SNIPER"
    WATCH = "WATCH"
    NOT_SNIPER = "NOT_SNIPER"


class SniperClassification(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    klass: SniperClass
    score: float = Field(ge=0, le=100)
    calibrated: bool = False  # a heuristic score is not a probability
    reasons: list[str] = Field(default_factory=list)


# Weights are hypotheses (directive section 2), not validated.
_WEIGHTS: dict[str, float] = {
    "htf_alignment": 12,
    "liquidity_sweep": 12,
    "mss": 14,
    "displacement": 10,
    "favorable_zone": 8,
    "zone_confluence": 10,
    "near_invalidation": 6,
    "few_obstacles": 8,
    "vol_adjusted_stop_ok": 10,
    "substantial_upside": 6,
    "acceptable_costs": 4,
}


def classify_sniper(factors: SniperFactors) -> SniperClassification:
    """Classify an entry BEFORE it happens. Never accepts an outcome argument."""
    reasons: list[str] = []
    if not factors.vol_adjusted_stop_ok:
        return SniperClassification(
            klass=SniperClass.NOT_SNIPER,
            score=sum(_WEIGHTS[k] for k, v in factors.model_dump().items() if v and k != "vol_adjusted_stop_ok"),
            reasons=["stop is inside ordinary noise (below 0.8 ATR): reward-to-risk would be manufactured"],
        )
    score = sum(_WEIGHTS[name] for name, value in factors.model_dump().items() if value)
    hard_ok = factors.mss and factors.htf_alignment and (factors.liquidity_sweep or factors.zone_confluence)
    if hard_ok and score >= 80:
        klass = SniperClass.SNIPER
        reasons.append("all hard structural requirements met")
    elif hard_ok and score >= 55:
        klass = SniperClass.WATCH
        reasons.append("structural requirements met but supporting evidence is partial")
    else:
        klass = SniperClass.NOT_SNIPER
        missing = [
            name
            for name in ("mss", "htf_alignment", "liquidity_sweep", "zone_confluence")
            if not getattr(factors, name)
        ]
        reasons.append(f"missing hard requirements: {', '.join(missing)}")
    return SniperClassification(klass=klass, score=score, reasons=reasons)


# ------------------------------------------------------------------ runner stages


class RunnerStage(str, Enum):
    INITIAL = "initial"                       # < +1R: keep original structural stop
    BREAKEVEN = "breakeven"                   # +1R..+2R: cost-adjusted break-even
    STRUCTURAL_PROTECTION = "structural"      # +2R..+5R: begin structural protection
    INTERMEDIATE_TRAIL = "intermediate"       # +5R..+10R: trail intermediate structure
    HTF_TRAIL = "htf"                         # +10R..+15R: higher-timeframe trailing
    EXTENDED = "extended"                    # > +15R: hold while the trend is valid


def runner_stage(r: float) -> RunnerStage:
    if r < 1.0:
        return RunnerStage.INITIAL
    if r < 2.0:
        return RunnerStage.BREAKEVEN
    if r < 5.0:
        return RunnerStage.STRUCTURAL_PROTECTION
    if r < 10.0:
        return RunnerStage.INTERMEDIATE_TRAIL
    if r < 15.0:
        return RunnerStage.HTF_TRAIL
    return RunnerStage.EXTENDED


class RunnerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    atr_multiple: float = Field(default=1.5, gt=0)
    giveback_fraction: float = Field(default=0.30, gt=0, le=1)
    initial_stop_kept_until_r: float = Field(default=1.0, ge=0)
    cost_price_units: float = Field(default=0.0, ge=0)


def runner_protective_stop(
    state: PositionExitState,
    *,
    price: float,
    atr: float,
    structural_level: float | None,
    htf_level: float | None,
    config: RunnerConfig,
) -> float | None:
    """Next protective stop for the current stage, or None when unchanged.

    The stage is chosen from the PEAK achieved R (peak net profit / initial
    risk) so a pullback cannot demote an established protection stage.
    Strictly monotonic: BUY can only raise the stop, SELL can only lower it.
    """
    r = state.peak_net_profit / state.initial_risk if state.initial_risk > 0 else 0.0
    stage = runner_stage(r)
    sign = 1.0 if state.side == "BUY" else -1.0
    candidate: float | None = None
    if stage is RunnerStage.INITIAL:
        return None
    if stage is RunnerStage.BREAKEVEN:
        candidate = state.entry + sign * config.cost_price_units
    elif stage is RunnerStage.STRUCTURAL_PROTECTION:
        levels = [x for x in (structural_level, state.entry + sign * config.cost_price_units) if x is not None]
        if levels:
            candidate = max(levels) if sign > 0 else min(levels)
    elif stage in (RunnerStage.INTERMEDIATE_TRAIL, RunnerStage.HTF_TRAIL, RunnerStage.EXTENDED):
        levels = [x for x in (structural_level, htf_level, price - sign * config.atr_multiple * atr) if x is not None]
        if levels:
            candidate = max(levels) if sign > 0 else min(levels)

    if candidate is None:
        return None
    improved = candidate > state.stop if sign > 0 else candidate < state.stop
    return candidate if improved else None


# ------------------------------------------------------------------ giveback policies


class RunnerGivebackPolicy(str, Enum):
    FIXED = "fixed"
    ATR = "atr"
    STRUCTURAL = "structural"
    REGIME = "regime"
    BASKET = "basket"


def permitted_giveback(
    *,
    policy: RunnerGivebackPolicy,
    peak_profit: float,
    current_profit: float,
    fraction: float,
    atr: float,
    atr_multiple: float,
    regime_ok: bool,
    structural_level: float | None,
    price: float | None,
    side: Side,
) -> tuple[float, str]:
    """Permitted giveback amount (profit units); a breach is current < peak - permitted."""
    if peak_profit <= 0:
        return 0.0, "no peak profit"
    base = fraction * peak_profit
    if policy is RunnerGivebackPolicy.FIXED:
        return base, f"fixed giveback {fraction:.0%} of peak"
    if policy is RunnerGivebackPolicy.ATR:
        allowed = max(base, atr_multiple * atr)
        return allowed, f"ATR giveback max(fixed, {atr_multiple} ATR)"
    if policy is RunnerGivebackPolicy.REGIME:
        allowed = base if regime_ok else min(base, 0.5 * base)
        return allowed, "regime giveback (tightened when regime breaks)"
    if policy is RunnerGivebackPolicy.STRUCTURAL:
        if structural_level is None or price is None:
            return base, "structural giveback (no level: fixed fallback)"
        beyond = (price < structural_level) if side is Side.BUY else (price > structural_level)
        return (0.0 if beyond else base), "structural giveback: stop is the structure"
    # BASKET: caller supplies peak/current already aggregated
    return base, "basket giveback"


# ------------------------------------------------------------------ thesis classification


class ThesisClass(str, Enum):
    STRONG_CONTINUATION = "strong_continuation"
    HEALTHY_PULLBACK = "healthy_pullback"
    CONSOLIDATION = "consolidation"
    MOMENTUM_WEAKENING = "momentum_weakening"
    TREND_EXHAUSTION = "trend_exhaustion"
    STRUCTURAL_INVALIDATION = "structural_invalidation"
    EMERGENCY_RISK_EXIT = "emergency_risk_exit"


def classify_thesis(ev: ReversalEvidence, *, htf_intact: bool, exhaustion: bool) -> ThesisClass:
    """Separate temporary LTF retracements from meaningful HTF reversals.

    A short-term opposing candle never terminates a position whose
    higher-timeframe structure is intact; invalidation requires structural
    evidence (or an HTF break with an opposing BOS).
    """
    if ev.volatility_spike:
        return ThesisClass.EMERGENCY_RISK_EXIT
    if (ev.opposing_bos and ev.choch) or (ev.opposing_bos and not htf_intact):
        return ThesisClass.STRUCTURAL_INVALIDATION
    if exhaustion:
        return ThesisClass.TREND_EXHAUSTION
    if ev.momentum_deterioration or ev.trend_strength_falling:
        return ThesisClass.MOMENTUM_WEAKENING
    if ev.failed_breakout:
        return ThesisClass.CONSOLIDATION
    if ev.against_position:
        return ThesisClass.HEALTHY_PULLBACK
    return ThesisClass.STRONG_CONTINUATION


_EXIT_FOR_THESIS: dict[ThesisClass, ExitAction] = {
    ThesisClass.STRONG_CONTINUATION: ExitAction.HOLD,
    ThesisClass.HEALTHY_PULLBACK: ExitAction.HOLD,
    ThesisClass.CONSOLIDATION: ExitAction.HOLD,
    ThesisClass.MOMENTUM_WEAKENING: ExitAction.SUSPEND_PYRAMIDING,
    ThesisClass.TREND_EXHAUSTION: ExitAction.PROTECT_PROFIT,
    ThesisClass.STRUCTURAL_INVALIDATION: ExitAction.CLOSE_POSITION,
    ThesisClass.EMERGENCY_RISK_EXIT: ExitAction.EMERGENCY_EXIT,
}


def runner_exit_policy(thesis: ThesisClass) -> ExitAction:
    """Mandatory risk controls always take precedence over this mapping."""
    return _EXIT_FOR_THESIS[thesis]


# ------------------------------------------------------------------ core runner partials


class RunnerPartialMode(str, Enum):
    FULL_TRAIL = "full_trail"
    CLOSE_25 = "close_25"
    CLOSE_50 = "close_50"
    CLOSE_25_TWICE = "close_25_twice"
    NONE = "none"


def plan_runner_partials(
    mode: RunnerPartialMode,
    *,
    r: float,
    lots: Decimal,
    volume_step: Decimal,
    volume_min: Decimal,
) -> list[tuple[float, Decimal]]:
    """[(R level, lots to close)] still pending at ``r``; empty = none to do.

    The core runner always retains exposure (broker minimum volume respected).
    """
    plans: dict[RunnerPartialMode, list[tuple[float, float]]] = {
        RunnerPartialMode.FULL_TRAIL: [],
        RunnerPartialMode.NONE: [],
        RunnerPartialMode.CLOSE_25: [(3.0, 0.25)],
        RunnerPartialMode.CLOSE_50: [(3.0, 0.50)],
        RunnerPartialMode.CLOSE_25_TWICE: [(2.0, 0.25), (5.0, 0.25)],
    }
    out: list[tuple[float, Decimal]] = []
    remaining = lots
    for level, fraction in plans[mode]:
        if r < level:
            continue
        raw = Decimal(str(float(remaining) * fraction))
        steps = int(raw // volume_step)
        close = volume_step * Decimal(steps)
        if close < volume_min or (remaining - close) < volume_min:
            continue
        out.append((level, close))
        remaining = remaining - close
    return out


# ------------------------------------------------------------------ holding period


def should_expire_position(
    *,
    bars_held: int,
    bars_since_last_progress: int,
    thesis_intact: bool,
    max_bars_without_progress: int,
) -> bool:
    """Thesis-based expiry - no universal candle count.

    A position is only expired when its thesis is invalidated or it has made no
    favorable progress for a configured span (stale-position management).
    """
    if not thesis_intact:
        return True
    return bars_since_last_progress >= max_bars_without_progress