"""Market structure intelligence (Phase 12).

Mathematically defined, non-repainting structure detection on closed bars:

- swings: a bar is a swing high/low only if strictly extreme versus ``left``
  bars on each side; it becomes available only when the ``right`` bars close.
- labelling: HH/HL/LH/LL against the previous swing of the same kind.
- events: BOS (continuation break), CHoCH (character change after an opposing
  trend) and MSS (CHoCH with displacement - a range > 2 ATR).
- equal highs/lows: price clusters within a tolerance (inferred liquidity,
  not verified institutional orders).
- liquidity sweeps: a bar wicks beyond a confirmed level and closes back
  inside; a level swept repeatedly without a closing break is a failed
  breakout.
- strong/weak levels: broken by a close = weak, unbroken = strong.

Reuses ``research.aggregate_bars`` for higher/custom timeframes (H2..H12).
Pure functions only: no broker calls, no network, no wall clock.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum

from xauusd.domain import Bar
from xauusd.features import wilder_atr

_TIMEFRAME_MINUTES = {
    "M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H2": 120, "H3": 180,
    "H4": 240, "H6": 360, "H8": 480, "H12": 720, "D1": 1440, "W1": 10080,
}

DISPLACEMENT_ATR = 2.0


class StructureKind(str, Enum):
    BOS = "BOS"
    CHOCH = "CHoCH"
    MSS = "MSS"


@dataclass(frozen=True)
class Swing:
    index: int
    time: datetime
    price: float
    kind: str          # "high" | "low"
    confirmed_at: datetime
    label: str = ""    # HH | HL | LH | LL
    strength: str = "strong"  # strong (unbroken) | weak (broken by a close)


@dataclass(frozen=True)
class StructureEvent:
    kind: StructureKind
    direction: str      # "bullish" | "bearish"
    level: float
    broken_at: datetime
    confirmed_at: datetime
    swing_index: int


@dataclass(frozen=True)
class LiquiditySweep:
    side: str           # "buy_side" (high swept) | "sell_side" (low swept)
    level: float
    time: datetime
    reclaimed: bool
    failed_breakout: bool = False


@dataclass(frozen=True)
class EqualLevel:
    kind: str           # "high" | "low"
    price: float
    members: tuple[Swing, ...]


@dataclass(frozen=True)
class StructureResult:
    bars: list[Bar]
    swings: list[Swing] = field(default_factory=list)
    events: list[StructureEvent] = field(default_factory=list)
    sweeps: list[LiquiditySweep] = field(default_factory=list)
    equal_levels: list[EqualLevel] = field(default_factory=list)


def _interval(bars: list[Bar]) -> timedelta:
    if len(bars) < 2:
        return timedelta(minutes=15)
    deltas = [b.time - a.time for a, b in zip(bars, bars[1:]) if b.time > a.time]
    if not deltas:
        return timedelta(minutes=15)
    deltas.sort()
    return deltas[len(deltas) // 2]


def confirmed_swings(bars: list[Bar], *, left: int = 2, right: int = 2) -> list[Swing]:
    """Strict local extremes, available only after the right-side bars close."""
    if left < 1 or right < 1:
        raise ValueError("left/right must be >= 1")
    step = _interval(bars)
    swings: list[Swing] = []
    for i in range(left, len(bars) - right):
        b = bars[i]
        neighbours = bars[i - left : i] + bars[i + 1 : i + 1 + right]
        if b.high > max(n.high for n in neighbours):
            swings.append(Swing(i, b.time, b.high, "high", bars[i + right].time + step))
        elif b.low < min(n.low for n in neighbours):
            swings.append(Swing(i, b.time, b.low, "low", bars[i + right].time + step))
    return swings


def label_swings(swings: list[Swing]) -> list[Swing]:
    """HH/HL/LH/LL versus the previous swing of the same kind."""
    last_high: float | None = None
    last_low: float | None = None
    out: list[Swing] = []
    for s in sorted(swings, key=lambda x: x.index):
        if s.kind == "high":
            label = "HH" if last_high is None or s.price > last_high else "LH"
            last_high = s.price
        else:
            label = "HL" if last_low is None or s.price > last_low else "LL"
            last_low = s.price
        out.append(replace(s, label=label))
    return out


def equal_levels(swings: list[Swing], *, tolerance: float) -> list[EqualLevel]:
    """Cluster same-kind swing prices within ``tolerance`` (inferred liquidity)."""
    groups: list[EqualLevel] = []
    for kind in ("high", "low"):
        items = sorted((s for s in swings if s.kind == kind), key=lambda s: s.price)
        cluster: list[Swing] = []
        for s in items:
            if cluster and abs(s.price - cluster[-1].price) > tolerance:
                if len(cluster) >= 2:
                    groups.append(EqualLevel(kind, sum(x.price for x in cluster) / len(cluster), tuple(cluster)))
                cluster = []
            cluster.append(s)
        if len(cluster) >= 2:
            groups.append(EqualLevel(kind, sum(x.price for x in cluster) / len(cluster), tuple(cluster)))
    return groups


def analyse_structure(bars: list[Bar], *, left: int = 2, right: int = 2) -> StructureResult:
    """Full causal structure pass over closed bars."""
    step = _interval(bars)
    swings = confirmed_swings(bars, left=left, right=right)
    atr = wilder_atr(bars) if len(bars) >= 15 else None

    events: list[StructureEvent] = []
    sweeps: list[LiquiditySweep] = []
    broken: set[int] = set()
    trend: str | None = None
    last_high: Swing | None = None
    last_low: Swing | None = None
    pending = list(swings)

    for j, b in enumerate(bars):
        closed_at = b.time + step

        rng = b.high - b.low
        atr_now = float(atr[j]) if atr is not None and j < len(atr) and atr[j] == atr[j] else None
        if atr_now is None:
            # Early history: Wilder ATR is not warm yet - fall back to the mean
            # range of the bars seen so far (documented, deterministic).
            recent = bars[max(0, j - 13) : j + 1]
            atr_now = sum(x.high - x.low for x in recent) / len(recent)
        displaced = atr_now > 0 and rng > DISPLACEMENT_ATR * atr_now

        if last_high is not None and b.close > last_high.price:
            if trend == "bear":
                kind = StructureKind.MSS if displaced else StructureKind.CHOCH
            else:
                kind = StructureKind.BOS
            events.append(StructureEvent(kind, "bullish", last_high.price, closed_at, closed_at, last_high.index))
            broken.add(last_high.index)
            trend = "bull"
            last_high = None
        elif last_high is not None and b.high > last_high.price:
            sweeps.append(LiquiditySweep("buy_side", last_high.price, closed_at, reclaimed=b.close < last_high.price))

        if last_low is not None and b.close < last_low.price:
            if trend == "bull":
                kind = StructureKind.MSS if displaced else StructureKind.CHOCH
            else:
                kind = StructureKind.BOS
            events.append(StructureEvent(kind, "bearish", last_low.price, closed_at, closed_at, last_low.index))
            broken.add(last_low.index)
            trend = "bear"
            last_low = None
        elif last_low is not None and b.low < last_low.price:
            sweeps.append(LiquiditySweep("sell_side", last_low.price, closed_at, reclaimed=b.close > last_low.price))

        # Activate swings confirmed AT this bar's close only after using the
        # bar: a swing confirmed by bar j is not known while bar j is trading.
        while pending and pending[0].confirmed_at <= closed_at:
            s = pending.pop(0)
            if s.kind == "high" and (last_high is None or s.index > last_high.index):
                last_high = s
            elif s.kind == "low" and (last_low is None or s.index > last_low.index):
                last_low = s

    # A level swept repeatedly without any closing break = failed breakout.
    by_level: dict[tuple[str, float], list[int]] = {}
    for k, s in enumerate(sweeps):
        by_level.setdefault((s.side, s.level), []).append(k)
    sweeps = [
        replace(s, failed_breakout=True) if len(by_level[(s.side, s.level)]) >= 2 else s for s in sweeps
    ]

    labelled = [
        replace(s, strength="weak" if s.index in broken else "strong") for s in label_swings(swings)
    ]
    tolerance = 0.1 * float(atr[-1]) if atr is not None and atr[-1] == atr[-1] else 0.1
    return StructureResult(
        bars=bars,
        swings=labelled,
        events=events,
        sweeps=sweeps,
        equal_levels=equal_levels(labelled, tolerance=tolerance),
    )


def resample(bars: list[Bar], timeframe: str) -> list[Bar]:
    """Aggregate M15 bars into ``timeframe`` (H2..H12 supported) clock-aligned."""
    if timeframe not in _TIMEFRAME_MINUTES:
        raise ValueError(f"unknown timeframe {timeframe!r}")
    from xauusd.research import aggregate_bars

    return aggregate_bars(bars, timeframe, _TIMEFRAME_MINUTES[timeframe])


def structure_by_timeframe(
    bars: list[Bar], timeframes: list[str], *, left: int = 2, right: int = 2
) -> dict[str, StructureResult]:
    """Multi-timeframe structure analysis (higher-timeframe trend transitions)."""
    out: dict[str, StructureResult] = {}
    for tf in timeframes:
        series = bars if tf == "M15" else resample(bars, tf)
        out[tf] = analyse_structure(series, left=left, right=right)
    return out