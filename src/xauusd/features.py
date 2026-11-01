"""Closed-bar features and regimes for the frozen baseline strategy
(PLAN.md section 5, rules 1 and 5; Task 4).

Pure functions only: no broker calls, no network, no wall clock. All inputs
come from the validated MarketSnapshot; identical snapshots produce identical
feature dicts.

Frozen definitions (strategy version ``ema-pullback-r1``):
- EMA(period): seeded with the SMA of the first ``period`` closed values,
  then alpha = 2/(period+1). Available from the ``period``-th closed bar.
- Wilder ATR14: TR[0] = high-low; TR[i] = max(h-l, |h-prev_close|, |l-prev_close|).
  Seeded as the SMA of the first 14 TRs, then ATR[i] = (ATR[i-1]*13 + TR[i])/14.
- H1 BUY regime: EMA20 > EMA50 AND close > EMA50 AND EMA50 > its value three
  closed bars earlier. SELL is the exact inverse. Anything else is neutral.
- H4 context is computed for display only and is NEVER a filter (rule 1).
- Prior-day high/low: extremes of the most recent calendar day with closed H1
  bars within the 4 days before the reference day (weekend/holiday tolerant).
- H1 pivots: local extremes with strictly higher/lower neighbors two bars on
  each side; confirmed only when the second right-side bar has closed.

Warmup requirements (InsufficientDataError otherwise):
- M15: >= 26 closed bars (EMA20 20 + 5-bar stop window + prior bar)
- H1:  >= 54 closed bars (EMA50 50 + 3-bar slope + current)
- H4:  optional; missing H4 is labelled, never blocking
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import numpy as np

from xauusd.domain import Bar, MarketSnapshot

UTC = timezone.utc

STRATEGY_VERSION = "ema-pullback-r1"

EMA20_PERIOD = 20
EMA50_PERIOD = 50
ATR_PERIOD = 14
STOP_LOOKBACK_BARS = 5
H1_SLOPE_LOOKBACK = 3
MIN_M15_CLOSED = EMA20_PERIOD + STOP_LOOKBACK_BARS + 1  # 26
MIN_H1_CLOSED = EMA50_PERIOD + H1_SLOPE_LOOKBACK + 1  # 54
MIN_H4_CLOSED = EMA50_PERIOD  # context display only
PRIOR_DAY_LOOKBACK_DAYS = 4


class InsufficientDataError(ValueError):
    """Raised when closed-bar warmup requirements are not met."""


@dataclass(frozen=True)
class Pivot:
    time: datetime
    price: float
    kind: str  # "high" | "low"
    confirmed_at: datetime  # close time of the 2nd right-side bar


def ema(values: np.ndarray, period: int) -> np.ndarray:
    out = np.full(values.shape[0], np.nan)
    if values.shape[0] < period:
        return out
    alpha = 2.0 / (period + 1.0)
    out[period - 1] = values[:period].mean()
    for i in range(period, values.shape[0]):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def true_ranges(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray) -> np.ndarray:
    tr = np.empty(highs.shape[0])
    tr[0] = highs[0] - lows[0]
    prev_close = closes[:-1]
    tr[1:] = np.maximum.reduce(
        [
            highs[1:] - lows[1:],
            np.abs(highs[1:] - prev_close),
            np.abs(lows[1:] - prev_close),
        ]
    )
    return tr


def wilder_atr(bars: list[Bar], period: int = ATR_PERIOD) -> np.ndarray:
    out = np.full(len(bars), np.nan)
    if len(bars) < period:
        return out
    highs = np.array([b.high for b in bars])
    lows = np.array([b.low for b in bars])
    closes = np.array([b.close for b in bars])
    tr = true_ranges(highs, lows, closes)
    out[period - 1] = tr[:period].mean()
    for i in range(period, len(bars)):
        out[i] = (out[i - 1] * (period - 1) + tr[i]) / period
    return out


def _closed(bars: list[Bar]) -> list[Bar]:
    return [b for b in bars if b.closed]


def _closes(bars: list[Bar]) -> np.ndarray:
    return np.array([b.close for b in bars])


def h1_regime(bars: list[Bar], ema20: np.ndarray, ema50: np.ndarray) -> str:
    """Frozen rule 1. Returns 'bull', 'bear' or 'neutral'."""
    e20 = float(ema20[-1])
    e50 = float(ema50[-1])
    close = float(bars[-1].close)
    e50_back = float(ema50[-1 - H1_SLOPE_LOOKBACK])
    if e20 > e50 and close > e50 and e50 > e50_back:
        return "bull"
    if e20 < e50 and close < e50 and e50 < e50_back:
        return "bear"
    return "neutral"


def confirmed_h1_pivots(bars: list[Bar]) -> list[Pivot]:
    """Local extremes with two bars on each side; available only after the
    second right-side bar closes (frozen rule 5)."""
    pivots: list[Pivot] = []
    n = len(bars)
    for i in range(2, n - 2):
        b = bars[i]
        left1, left2 = bars[i - 1], bars[i - 2]
        right1, right2 = bars[i + 1], bars[i + 2]
        if b.high > left1.high and b.high > left2.high and b.high > right1.high and b.high > right2.high:
            pivots.append(Pivot(time=b.time, price=b.high, kind="high", confirmed_at=_close_time(right2, 60)))
        if b.low < left1.low and b.low < left2.low and b.low < right1.low and b.low < right2.low:
            pivots.append(Pivot(time=b.time, price=b.low, kind="low", confirmed_at=_close_time(right2, 60)))
    return pivots


def _close_time(bar: Bar, minutes: int) -> datetime:
    return bar.time + timedelta(minutes=minutes)


def prior_day_levels(
    h1_bars: list[Bar],
    *,
    reference_date: date,
) -> dict[str, Any]:
    """Extremes of the most recent calendar day with closed H1 bars within the
    4 days before ``reference_date``. Unknown levels are None (never guessed)."""
    days: dict[date, list[Bar]] = {}
    for b in _closed(h1_bars):
        d = b.time.date()
        if reference_date - timedelta(days=PRIOR_DAY_LOOKBACK_DAYS) <= d < reference_date:
            days.setdefault(d, []).append(b)
    if not days:
        return {"high": None, "low": None, "date": None}
    latest = max(days)
    day_bars = days[latest]
    return {
        "high": max(b.high for b in day_bars),
        "low": min(b.low for b in day_bars),
        "date": latest.isoformat(),
    }


def h4_context(h4_bars: list[Bar] | None) -> dict[str, Any]:
    """Display-only H4 context (frozen rule 1: never a filter)."""
    bars = _closed(h4_bars or [])
    if len(bars) < MIN_H4_CLOSED:
        return {"available": False, "ema20": None, "ema50": None, "close": None, "relation": "unavailable"}
    closes = _closes(bars)
    e20 = ema(closes, EMA20_PERIOD)
    e50 = ema(closes, EMA50_PERIOD)
    e20_last, e50_last = float(e20[-1]), float(e50[-1])
    close_last = float(closes[-1])
    if e20_last > e50_last and close_last > e50_last:
        relation = "bullish"
    elif e20_last < e50_last and close_last < e50_last:
        relation = "bearish"
    else:
        relation = "mixed"
    return {
        "available": True,
        "ema20": e20_last,
        "ema50": e50_last,
        "close": close_last,
        "relation": relation,
    }


def build_features(snapshot: MarketSnapshot) -> dict[str, Any]:
    """Compute all frozen-baseline features from a validated snapshot.

    Raises InsufficientDataError when warmup requirements are not met, and
    ValueError when bar symbols do not match the snapshot symbol.
    """
    symbol = snapshot.symbol
    for key, bars in snapshot.bars.items():
        for b in bars:
            if b.symbol != symbol:
                raise ValueError(f"bar symbol {b.symbol!r} != snapshot symbol {symbol!r} in {key}")

    m15 = _closed(snapshot.bars.get("M15", []))
    h1 = _closed(snapshot.bars.get("H1", []))
    h4 = _closed(snapshot.bars.get("H4", []))

    if len(m15) < MIN_M15_CLOSED:
        raise InsufficientDataError(
            f"M15 warmup insufficient: {len(m15)} closed bars, need >= {MIN_M15_CLOSED}"
        )
    if len(h1) < MIN_H1_CLOSED:
        raise InsufficientDataError(
            f"H1 warmup insufficient: {len(h1)} closed bars, need >= {MIN_H1_CLOSED}"
        )

    m15_closes = _closes(m15)
    m15_ema20 = ema(m15_closes, EMA20_PERIOD)
    m15_atr = wilder_atr(m15, ATR_PERIOD)

    h1_closes = _closes(h1)
    h1_ema20 = ema(h1_closes, EMA20_PERIOD)
    h1_ema50 = ema(h1_closes, EMA50_PERIOD)

    reference_date = m15[-1].time.date()

    return {
        "strategy_version": STRATEGY_VERSION,
        "m15": {
            "bars": m15,
            "ema20": m15_ema20,
            "atr": m15_atr,
            "last_ema20": float(m15_ema20[-1]),
            "last_atr": float(m15_atr[-1]),
        },
        "h1": {
            "bars": h1,
            "ema20": h1_ema20,
            "ema50": h1_ema50,
            "regime": h1_regime(h1, h1_ema20, h1_ema50),
        },
        "h4_context": h4_context(h4),
        "prior_day": prior_day_levels(h1, reference_date=reference_date),
        "h1_pivots": confirmed_h1_pivots(h1),
    }
