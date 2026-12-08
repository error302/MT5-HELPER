"""Multi-strategy opportunity scanner with heuristic ranking.

The single-strategy decision loop can only ever propose one setup. Gold,
however, produces many candidate setups a day (the opportunity scan found
~18-25/day for one family), and taking the first one the loop happens to see is
not selection - it is arbitrariness dressed as discipline.

This scanner runs every registered generator over the same snapshot, evaluates
each candidate through the real risk engine, deduplicates overlapping signals
that describe substantially the same opportunity, and ranks the survivors with
**explicit heuristic** features: regime alignment, reward-to-risk, stop distance
in ATR, signal freshness, entry precision and spread cost.

Ranking is heuristic. No calibrated probability exists for these strategies, so
``probability`` stays ``None`` and every record says so. Fabricating a percentage
would be worse than admitting the ranking is judgement.

The scanner never places orders. Its output feeds ``decision.decide`` (which
re-evaluates the chosen candidate through every gate) and the dashboard.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable

from xauusd.domain import Candidate, Decision, MarketSnapshot, Side
from xauusd.features import build_features
from xauusd.risk import RiskState, evaluate
from xauusd.strategy import STRATEGY_VERSION, generate_candidate as frozen_generate

UTC = timezone.utc
HEURISTIC_LABEL = "heuristic ranking (no calibrated probability)"


@dataclass(frozen=True)
class RankedOpportunity:
    strategy: str
    candidate: Candidate
    decision: Decision
    score: float
    approved: bool
    blockers: list[str]
    reasons: list[str]
    reward_risk: float
    stop_atr: float
    spread_atr: float
    freshness_bars: float
    regime_aligned: bool
    duplicate_of: str | None = None
    probability: None = None
    ranking_kind: str = HEURISTIC_LABEL


@dataclass(frozen=True)
class ScanResult:
    opportunities: list[RankedOpportunity]
    errors: dict[str, str] = field(default_factory=dict)
    regime: str | None = None

    @property
    def representatives(self) -> list[RankedOpportunity]:
        """Non-duplicate opportunities, best first."""
        return [o for o in self.opportunities if o.duplicate_of is None]

    @property
    def best(self) -> RankedOpportunity | None:
        reps = self.representatives
        return reps[0] if reps else None

    def by_side(self, side: str) -> RankedOpportunity | None:
        for opp in self.representatives:
            if opp.candidate.side.value == side:
                return opp
        return None


def _default_generators() -> dict[str, Callable[[MarketSnapshot, dict[str, Any]], Candidate | None]]:
    from xauusd.strategies_lab import default_registry

    registry = default_registry()
    out: dict[str, Callable] = {}
    for spec in registry.all():
        generator = registry.get(spec.name)[1]
        params = spec.params
        out[spec.name] = (lambda g, p: (lambda snap, feats: g(snap, feats, p)))(generator, params)
    out.setdefault(STRATEGY_VERSION, frozen_generate)
    return out


def _freshness_bars(candidate: Candidate, snapshot: MarketSnapshot) -> float:
    signal = candidate.signal_bar_time or candidate.created_at
    delta = snapshot.snapshot_at - signal
    return max(0.0, delta.total_seconds() / 900.0)  # M15 bars


def _score(
    *,
    candidate: Candidate,
    features: dict[str, Any],
    snapshot: MarketSnapshot,
    spread_atr: float,
) -> tuple[float, list[str], bool, float, float, float]:
    atr = float(candidate.atr or 0.0) or 1e-9
    risk = abs(candidate.entry - candidate.stop)
    reward = abs(candidate.target - candidate.entry)
    rr = reward / risk if risk > 0 else 0.0
    stop_atr = risk / atr
    freshness = _freshness_bars(candidate, snapshot)
    regime = str(features.get("h1", {}).get("regime", "neutral"))
    side_ok = (candidate.side is Side.BUY and regime == "bull") or (
        candidate.side is Side.SELL and regime == "bear"
    )
    opposite = (candidate.side is Side.BUY and regime == "bear") or (
        candidate.side is Side.SELL and regime == "bull"
    )

    score = 0.0
    reasons: list[str] = []
    if side_ok:
        score += 2.0
        reasons.append(f"H1 regime {regime} aligns")
    elif opposite:
        score -= 2.0
        reasons.append(f"H1 regime {regime} opposes the signal")
    else:
        reasons.append("H1 regime neutral")

    score += min(rr, 3.0) * 0.5
    reasons.append(f"reward/risk {rr:.2f}")

    if 0.8 <= stop_atr <= 2.0:
        score += 1.0
        reasons.append(f"stop distance {stop_atr:.2f} ATR in the preferred band")
    elif 0.5 <= stop_atr <= 3.0:
        score += 0.5
        reasons.append(f"stop distance {stop_atr:.2f} ATR acceptable")
    else:
        score -= 1.0
        reasons.append(f"stop distance {stop_atr:.2f} ATR outside the preferred band")

    if freshness <= 1.0:
        score += 1.0
        reasons.append("fresh signal")
    elif freshness <= 4.0:
        score += 0.5
        reasons.append("recent signal")
    elif freshness > 8.0:
        score -= 1.0
        reasons.append("stale signal")

    ema20 = features.get("m15", {}).get("last_ema20")
    if ema20:
        dist = abs(candidate.entry - float(ema20)) / atr
        if dist <= 0.25:
            score += 0.5
            reasons.append("entry close to M15 EMA20")
        elif dist > 1.5:
            score -= 0.5
            reasons.append("entry extended from EMA20")

    score -= min(spread_atr * 2.0, 2.0)
    reasons.append(f"spread {spread_atr:.2f} ATR")
    return score, reasons, side_ok, rr, stop_atr, freshness


def scan(
    snapshot: MarketSnapshot,
    config: Any,
    *,
    features: dict[str, Any] | None = None,
    risk_state: RiskState | None = None,
    now: datetime | None = None,
    strategies: list[str] | None = None,
    generators: dict[str, Callable[[MarketSnapshot, dict[str, Any]], Candidate | None]] | None = None,
) -> ScanResult:
    """Run every eligible generator, risk-evaluate, deduplicate and rank."""
    features = features if features is not None else build_features(snapshot)
    names = list(
        strategies
        or getattr(config, "experimental_strategies", [])
        or [getattr(config, "strategy_version", STRATEGY_VERSION)]
    )
    available = generators if generators is not None else _default_generators()
    regime = str(features.get("h1", {}).get("regime", "neutral"))
    spread = float(snapshot.quote.ask - snapshot.quote.bid)

    found: list[RankedOpportunity] = []
    errors: dict[str, str] = {}
    for name in names:
        fn = available.get(name)
        if fn is None:
            errors[name] = "unknown strategy (not registered)"
            continue
        try:
            candidate = fn(snapshot, features)
        except Exception as exc:  # one bad generator must not kill the scan
            errors[name] = f"{type(exc).__name__}: {exc}"
            continue
        if candidate is None:
            continue
        decision = evaluate(
            snapshot, candidate, config,
            now=now or snapshot.snapshot_at,
            risk_state=risk_state,
            conversion_rate=Decimal("1.0"),
        )
        atr = float(candidate.atr or 0.0) or 1e-9
        score, reasons, aligned, rr, stop_atr, freshness = _score(
            candidate=candidate, features=features, snapshot=snapshot,
            spread_atr=spread / atr,
        )
        approved = decision.action in (decision.action.BUY, decision.action.SELL) and not decision.blockers
        found.append(
            RankedOpportunity(
                strategy=name,
                candidate=candidate,
                decision=decision,
                score=score,
                approved=bool(approved),
                blockers=list(decision.blockers),
                reasons=[*reasons, *decision.reasons[:2]],
                reward_risk=rr,
                stop_atr=stop_atr,
                spread_atr=spread / atr,
                freshness_bars=freshness,
                regime_aligned=aligned,
            )
        )

    found.sort(key=lambda o: o.score, reverse=True)
    deduped: list[RankedOpportunity] = []
    for opp in found:
        duplicate_of = None
        for kept in deduped:
            if kept.candidate.side is not opp.candidate.side:
                continue
            atr = float(opp.candidate.atr or 1.0)
            if (
                abs(opp.candidate.entry - kept.candidate.entry) <= 0.5 * atr
                and abs(opp.candidate.stop - kept.candidate.stop) <= 0.5 * atr
            ):
                duplicate_of = kept.strategy
                break
        deduped.append(
            RankedOpportunity(**{**opp.__dict__, "duplicate_of": duplicate_of})
            if duplicate_of
            else opp
        )
    return ScanResult(opportunities=deduped, errors=errors, regime=regime)


def best_candidate_fn(
    config: Any,
    *,
    risk_state: RiskState | None = None,
    strategies: list[str] | None = None,
) -> Callable[[MarketSnapshot, dict[str, Any]], Candidate | None]:
    """A ``generate_fn`` for ``decision.decide`` returning the best ranked candidate.

    The real risk state is applied again inside ``decide``; here it is only used
    for ranking context, so a candidate that ranking approves but the persisted
    state blocks still surfaces as a blocked decision with its reason.
    """

    def _generate(snapshot: MarketSnapshot, features: dict[str, Any]) -> Candidate | None:
        result = scan(
            snapshot, config, features=features, risk_state=risk_state,
            strategies=strategies,
        )
        _generate.last_result = result  # type: ignore[attr-defined]
        best = result.best
        if best is None:
            return None
        return apply_pending_style(best.candidate, config)

    _generate.last_result = None  # type: ignore[attr-defined]
    return _generate


def apply_pending_style(candidate: Candidate, config: Any) -> Candidate:
    """Rest a market candidate as a pending order when so configured.

    LIMIT rests 0.5 ATR in the trader's favour; STOP rests 0.25 ATR through the
    signal - the offsets measured in the pending-entry study. The candidate id
    is preserved so the same signal cannot be submitted twice in two styles.
    """
    from datetime import timedelta

    from xauusd.domain import EntryType

    style = str(getattr(config, "pending_entry_style", "MARKET") or "MARKET").upper()
    if style == "MARKET" or candidate.entry_type is not EntryType.MARKET:
        return candidate
    atr = float(candidate.atr or 0.0)
    if atr <= 0:
        return candidate
    sign = 1.0 if candidate.side.value == "BUY" else -1.0
    if style == "LIMIT":
        level = candidate.entry - sign * 0.5 * atr
        entry_type = EntryType.LIMIT
    elif style == "STOP":
        level = candidate.entry + sign * 0.25 * atr
        entry_type = EntryType.STOP
    else:
        return candidate
    return candidate.model_copy(
        update={
            "entry_type": entry_type,
            "entry": round(level, 2),
            "expiry": candidate.created_at + timedelta(hours=1),
        }
    )


def scenario_levels(snapshot: MarketSnapshot, features: dict[str, Any]) -> dict[str, Any]:
    """Actionable levels around the current quote (heuristic ATR offsets).

    These are the levels a pending order would rest at under the pending-entry
    study's defaults: stop entries 0.25 ATR through the quote, limit entries
    0.5 ATR favourable. Displayed so the operator can see the plan even when no
    order is executable.
    """
    atr = float(features.get("m15", {}).get("last_atr") or 0.0)
    if atr <= 0:
        bars = snapshot.bars.get("M15", [])
        ranges = [
            max(bars[i].high, bars[i - 1].close) - min(bars[i].low, bars[i - 1].close)
            for i in range(max(1, len(bars) - 14), len(bars))
        ]
        atr = sum(ranges) / len(ranges) if ranges else 0.0
    bid, ask = float(snapshot.quote.bid), float(snapshot.quote.ask)
    return {
        "bid": bid,
        "ask": ask,
        "atr": atr or None,
        "buy_stop": round(ask + 0.25 * atr, 2) if atr else None,
        "sell_stop": round(bid - 0.25 * atr, 2) if atr else None,
        "buy_limit": round(bid - 0.5 * atr, 2) if atr else None,
        "sell_limit": round(ask + 0.5 * atr, 2) if atr else None,
        "kind": HEURISTIC_LABEL,
    }


def setup_state(opp: RankedOpportunity | None, *, decision: Decision | None = None) -> str:
    """Operator-facing state for one opportunity (never a bare WAIT)."""
    if opp is None:
        return "NO_SETUP"
    if opp.approved:
        return "APPROVED"
    joined = " ".join(opp.blockers).upper()
    if "EVENT_BLOCK" in joined or "FOMC" in joined:
        return "BLOCKED_NEWS"
    if "SPREAD" in joined or "STOP_DISTANCE" in joined or "MIN_LOT" in joined:
        return "BLOCKED_RISK"
    if "DRAWDOWN_HALT" in joined or "DAY_LOSS" in joined or "MAX_FILLS" in joined:
        return "BLOCKED_RISK"
    if "ACCOUNT" in joined or "SCOPE" in joined or "IDENTITY" in joined:
        return "BLOCKED_IDENTITY"
    if "MODE" in joined:
        return "BLOCKED_MODE"
    return "AWAITING_CONFIRMATION"
