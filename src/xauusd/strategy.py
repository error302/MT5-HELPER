"""Frozen baseline strategy: EMA pullback continuation (PLAN.md section 5).

Research starting point, NOT a proven profitable strategy. Rules are frozen
as ``ema-pullback-r1`` before any evaluation (Task 6). Pure functions only:
no broker calls, no network, no wall clock. All timing derives from the
snapshot, so identical snapshots yield identical candidates, including the
content-derived candidate id.

Responsibility split:
- this module PROPOSES candidates (rules 1-5) and stamps signal identity;
- expiry (one M15 bar), cancellation on >0.25 ATR price move / regime change
  (rule 3) and time exit after 16 bars (rule 6) are enforced by the decision
  and execution layers (Tasks 5/6/9), which re-validate against live state;
- event and rollover blocks (rules 8-9) and all sizing live in the risk
  engine (Task 5).
"""

from __future__ import annotations

import hashlib
from typing import Any

from xauusd.domain import Candidate, MarketSnapshot, Side
from xauusd.features import STOP_LOOKBACK_BARS, Pivot

STRATEGY_VERSION = "ema-pullback-r1"

STOP_BUFFER_ATR = 0.2
MIN_STOP_ATR = 0.8
MAX_STOP_ATR = 3.0
TARGET_RISK_MULTIPLE = 2.0
M15_MINUTES = 15

_TIMEFRAME_MINUTES = {"M1": 1, "M5": 5, "M15": M15_MINUTES, "H1": 60, "H4": 240}


def stop_distance_ok(distance: float, atr: float) -> bool:
    """Frozen rule 4: structural stop must sit 0.8-3.0 ATR from entry.

    Note: given the trigger geometry (close beyond prior high/low after an
    EMA20 touch), extreme ratios are rare; these bounds primarily guard
    against degraded volatility estimates (e.g. near warmup or data spikes).
    """
    if atr <= 0:
        return False
    return MIN_STOP_ATR * atr <= distance <= MAX_STOP_ATR * atr


def candidate_identity(strategy_version: str, symbol: str, side: Side, signal_bar_time: Any) -> str:
    """Deterministic id: identical setups always map to the same identity,
    which the risk layer later uses to block same-signal re-entry (rule 7)."""
    payload = f"{strategy_version}|{symbol}|{side.value}|{signal_bar_time.isoformat()}"
    return "cand-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _obstacle_between(side: Side, entry: float, target: float, obstacles: list[float | None]) -> float | None:
    for level in obstacles:
        if level is None:
            continue
        if side is Side.BUY and entry < level < target:
            return level
        if side is Side.SELL and target < level < entry:
            return level
    return None


def _buy_trigger(signal, prev, ema20: float) -> bool:
    return signal.low <= ema20 and signal.close > ema20 and signal.close > prev.high


def _sell_trigger(signal, prev, ema20: float) -> bool:
    return signal.high >= ema20 and signal.close < ema20 and signal.close < prev.low


def generate_candidate(
    snapshot: MarketSnapshot,
    features: dict[str, Any],
    trace: dict[str, int] | None = None,
) -> Candidate | None:
    """Evaluate the frozen setup on the latest closed M15 bar.

    Returns None when the setup does not qualify (regime, trigger, stop or
    obstacle rules). Candidate construction validates geometry via the domain
    contract, so an invalid proposal cannot escape as a model.

    ``trace`` (optional) counts the first rejection reason per call - it is
    evidence for the signal funnel and never changes the outcome.
    """

    def _reject(key: str) -> None:
        if trace is not None:
            trace[key] = trace.get(key, 0) + 1
        return None

    m15 = features["m15"]
    h1 = features["h1"]
    bars = m15["bars"]
    if len(bars) < STOP_LOOKBACK_BARS + 2:
        return _reject("strategy_short_bars")
    signal = bars[-1]
    prev = bars[-2]
    ema20 = m15["last_ema20"]
    atr = m15["last_atr"]
    timeframe_minutes = _TIMEFRAME_MINUTES.get(signal.timeframe)
    if timeframe_minutes is None or not ema20 > 0 or not atr > 0:
        return _reject("strategy_bad_indicators")

    regime = h1["regime"]
    side: Side | None = None
    if regime == "bull" and _buy_trigger(signal, prev, ema20):
        side = Side.BUY
    elif regime == "bear" and _sell_trigger(signal, prev, ema20):
        side = Side.SELL
    if side is None:
        if regime == "neutral":
            return _reject("strategy_regime_neutral")
        return _reject("strategy_no_trigger")

    quote = snapshot.quote
    entry = quote.ask if side is Side.BUY else quote.bid

    last_five = bars[-STOP_LOOKBACK_BARS:]
    if side is Side.BUY:
        structural = min(b.low for b in last_five)
        stop = structural - STOP_BUFFER_ATR * atr
    else:
        structural = max(b.high for b in last_five)
        stop = structural + STOP_BUFFER_ATR * atr
    distance = abs(entry - stop)
    if distance <= 0 or not stop_distance_ok(distance, atr):
        return _reject("strategy_stop_distance")

    if side is Side.BUY:
        target = entry + TARGET_RISK_MULTIPLE * distance
    else:
        target = entry - TARGET_RISK_MULTIPLE * distance

    prior_day = features["prior_day"]
    pivots: list[Pivot] = features["h1_pivots"]
    if side is Side.BUY:
        obstacles = [prior_day["high"], *[p.price for p in pivots if p.kind == "high"]]
    else:
        obstacles = [prior_day["low"], *[p.price for p in pivots if p.kind == "low"]]
    blocker = _obstacle_between(side, entry, target, obstacles)
    if blocker is not None:
        return _reject("strategy_obstacle")

    expiry = signal.time + timedelta_minutes(timeframe_minutes * 2)
    note = (
        f"{side.value} trigger: M15 {'low' if side is Side.BUY else 'high'} touched "
        f"EMA20 ({ema20:.2f}); close {signal.close:.2f} "
        f"{'above' if side is Side.BUY else 'below'} EMA20 and "
        f"{'above prior high' if side is Side.BUY else 'below prior low'} "
        f"{prev.high if side is Side.BUY else prev.low:.2f}"
    )
    return Candidate(
        candidate_id=candidate_identity(STRATEGY_VERSION, snapshot.symbol, side, signal.time),
        symbol=snapshot.symbol,
        side=side,
        entry=entry,
        reference_bid=quote.bid,
        reference_ask=quote.ask,
        stop=stop,
        target=target,
        atr=atr,
        expiry=expiry,
        created_at=snapshot.snapshot_at,
        strategy_version=STRATEGY_VERSION,
        trigger_note=note,
        signal_bar_time=signal.time,
    )


def timedelta_minutes(minutes: int):
    from datetime import timedelta

    return timedelta(minutes=minutes)
