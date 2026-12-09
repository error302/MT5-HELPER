"""Near-miss diagnostics: what the bot is waiting for, and how close it is.

The owner's complaint is legitimate and specific: "I see potential trades and
you don't." The cause is not that the bot is blind. It is that a rule-based
strategy requires an exact sequence, and the bot reports nothing until every
condition holds at once. A human watching a chart sees "bullish, price above
the EMA"; the bot additionally requires "the pullback actually touched the EMA
within 0.1 ATR, AND the last bar closed above it, AND the last bar is green."
On 2026-12-09 10:35 UTC the market satisfied 2 of 6 of those, so the bot said
nothing at all.

Reporting only "NO SETUP" makes a partially-formed setup indistinguishable from
a market with no thesis. This module reports the distance to fire, so the
operator can see what the engine is watching and judge whether the rule is
right.

Nothing here predicts anything. Every field is a measurement of a condition's
current state, and ``probability`` stays ``None``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from xauusd.domain import MarketSnapshot, Side

UTC = timezone.utc
HEURISTIC_LABEL = "heuristic gate state (no calibrated probability)"


@dataclass(frozen=True)
class Gate:
    """One condition of one strategy, with its current measured state."""

    name: str
    ok: bool
    detail: str
    distance: float | None = None   # in ATR units; None when not measurable


@dataclass(frozen=True)
class StrategyWatch:
    """How close one strategy is to firing."""

    strategy: str
    version: str
    side: str | None
    gates: list[Gate]
    would_fire: bool
    gates_passed: int
    gates_total: int

    @property
    def proximity(self) -> float:
        return self.gates_passed / self.gates_total if self.gates_total else 0.0

    @property
    def blocking_gates(self) -> list[Gate]:
        return [g for g in self.gates if not g.ok]

    def describe(self) -> str:
        if self.would_fire:
            return f"{self.strategy}: WOULD FIRE ({self.side})"
        blocked = ", ".join(g.name for g in self.blocking_gates)
        return f"{self.strategy}: {self.gates_passed}/{self.gates_total} gates; blocking: {blocked}"


@dataclass(frozen=True)
class MarketWatch:
    """The whole market as the strategies see it."""

    at: datetime
    regime: str
    bias: str | None
    atr: float
    ema20: float
    bid: float
    ask: float
    strategies: list[StrategyWatch]
    probability: None = None
    ranking_kind: str = HEURISTIC_LABEL

    @property
    def fireable(self) -> list[StrategyWatch]:
        return [s for s in self.strategies if s.would_fire]

    @property
    def closest(self) -> StrategyWatch | None:
        live = [s for s in self.strategies if not s.would_fire]
        return max(live, key=lambda s: s.proximity) if live else None


def _atr_of(features: dict[str, Any]) -> float:
    return float(features.get("m15", {}).get("last_atr") or 0.0)


def watch_trend_pullback(snapshot: MarketSnapshot, features: dict[str, Any], params: Any) -> StrategyWatch:
    """Gate-by-gate state of ``trend_pullback_r2``.

    Mirrors the strategy's conditions exactly (see strategies_lab.py) so the
    report cannot drift from the rule it describes.
    """
    from xauusd.strategies_lab import _atr, _h1_bias, _immediate_obstacle

    bars = features["m15"]["bars"]
    ema20 = features["m15"]["ema20"]
    atr = _atr(features)
    e20 = float(ema20[-1]) if len(ema20) else 0.0
    bias = _h1_bias(features)
    gates: list[Gate] = []

    gates.append(Gate("warmup", len(bars) >= 40, f"{len(bars)} closed M15 bars", None))
    gates.append(Gate("volatility", atr > 0, f"ATR {atr:.2f}", None))
    gates.append(Gate("h1_bias", bias is not None, f"bias={bias}", None))

    side = None
    if bias and len(bars) >= 40 and atr > 0:
        window = bars[-params.reclaim_bars - 1 : -1]
        ema_window = ema20[-params.reclaim_bars - 1 : -1]
        last, prev = bars[-1], bars[-2]
        side = "BUY" if bias == "bull" else "SELL"
        if side == "BUY":
            band = params.touch_atr * atr
            nearest = min((float(e) - b.low for b, e in zip(window, ema_window)), default=None)
            touched = any(b.low <= float(e) + band for b, e in zip(window, ema_window))
            gates.append(Gate("ema_touch", touched,
                              f"nearest low {abs(nearest):.2f} from EMA20 (band {band:.2f})" if nearest is not None else "no window",
                              abs(nearest) / atr if (nearest is not None and atr > 0) else None))
            gates.append(Gate("close_above_ema", last.close > e20, f"close {last.close:.2f} vs EMA20 {e20:.2f}",
                              (last.close - e20) / atr if atr > 0 else None))
            gates.append(Gate("bullish_close", last.close > last.open,
                              f"close {last.close:.2f} vs open {last.open:.2f}",
                              (last.close - last.open) / atr if atr > 0 else None))
            gates.append(Gate("reclaim", last.close > prev.close,
                              f"close {last.close:.2f} vs prev {prev.close:.2f}",
                              (last.close - prev.close) / atr if atr > 0 else None))
            stop = min(b.low for b in bars[-3:]) - params.buffer_atr * atr
            levels = [features["prior_day"]["high"]] + [
                p.price for p in features["h1_pivots"] if p.kind == "high"
            ]
        else:
            band = params.touch_atr * atr
            nearest = min((b.high - float(e) for b, e in zip(window, ema_window)), default=None)
            touched = any(b.high >= float(e) - band for b, e in zip(window, ema_window))
            gates.append(Gate("ema_touch", touched,
                              f"nearest high {abs(nearest):.2f} from EMA20 (band {band:.2f})" if nearest is not None else "no window",
                              abs(nearest) / atr if (nearest is not None and atr > 0) else None))
            gates.append(Gate("close_below_ema", last.close < e20, f"close {last.close:.2f} vs EMA20 {e20:.2f}",
                              (e20 - last.close) / atr if atr > 0 else None))
            gates.append(Gate("bearish_close", last.close < last.open,
                              f"close {last.close:.2f} vs open {last.open:.2f}",
                              (last.open - last.close) / atr if atr > 0 else None))
            gates.append(Gate("reclaim", last.close < prev.close,
                              f"close {last.close:.2f} vs prev {prev.close:.2f}",
                              (prev.close - last.close) / atr if atr > 0 else None))
            stop = max(b.high for b in bars[-3:]) + params.buffer_atr * atr
            levels = [features["prior_day"]["low"]] + [
                p.price for p in features["h1_pivots"] if p.kind == "low"
            ]
        entry = snapshot.quote.ask if side == "BUY" else snapshot.quote.bid
        obstacle = _immediate_obstacle(
            Side.BUY if side == "BUY" else Side.SELL, entry, atr, levels, params.obstacle_atr
        )
        gates.append(Gate("no_obstacle", obstacle is None, f"nearest obstacle {obstacle}", None))

    passed = sum(1 for g in gates if g.ok)
    return StrategyWatch(
        strategy="trend-pullback-r2",
        version=getattr(params, "version", "r2"),
        side=side,
        gates=gates,
        would_fire=(side is not None and passed == len(gates) and bool(gates)),
        gates_passed=passed,
        gates_total=len(gates),
    )


def build_market_watch(snapshot: MarketSnapshot, features: dict[str, Any], config: Any) -> MarketWatch:
    """Assemble the whole-market diagnostic."""
    from xauusd.strategies_lab import TrendPullbackParams, _h1_bias

    m15 = features.get("m15", {})
    atr = _atr_of(features)
    e20 = float(m15.get("last_ema20") or 0.0)
    strategies = [watch_trend_pullback(snapshot, features, TrendPullbackParams())]
    return MarketWatch(
        at=snapshot.snapshot_at,
        regime=str(features.get("h1", {}).get("regime", "neutral")),
        bias=_h1_bias(features),
        atr=atr,
        ema20=e20,
        bid=float(snapshot.quote.bid),
        ask=float(snapshot.quote.ask),
        strategies=strategies,
    )


def summarise_watch(watch: MarketWatch) -> dict[str, Any]:
    """JSON-ready summary; every gate is a measurement, never a prediction."""
    return {
        "at": watch.at.isoformat(),
        "regime": watch.regime,
        "bias": watch.bias,
        "atr": round(watch.atr, 4),
        "ema20": round(watch.ema20, 4),
        "bid": watch.bid,
        "ask": watch.ask,
        "spread": round(watch.ask - watch.bid, 4),
        "fireable": [s.strategy for s in watch.fireable],
        "closest": watch.closest.describe() if watch.closest else None,
        "strategies": [
            {
                "strategy": s.strategy,
                "side": s.side,
                "would_fire": s.would_fire,
                "gates_passed": s.gates_passed,
                "gates_total": s.gates_total,
                "proximity": round(s.proximity, 4),
                "gates": [
                    {
                        "name": g.name,
                        "ok": g.ok,
                        "detail": g.detail,
                        "distance_atr": round(g.distance, 4) if g.distance is not None else None,
                    }
                    for g in s.gates
                ],
            }
            for s in watch.strategies
        ],
        "probability": None,
        "ranking_kind": watch.ranking_kind,
    }
