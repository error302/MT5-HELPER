"""ICT / Smart-Money research modules (Phase 12).

Objectively defined, non-repainting patterns built ON TOP of the existing
market-structure engine (``market_structure``) - no duplicate analysis:

- fair value gaps (3-bar imbalance), with mitigation and inverse-FVG states
- order blocks (last opposing candle before a structure break) that flip to
  breaker blocks when violated
- dealing range with premium / discount / optimal-trade-entry (OTE) zones
- ICT kill zones (Asia / London / New York) in America/New_York, DST-aware
- sweep + MSS combinations (inducement / liquidity trap candidates)

These are HYPOTHESES. Nothing here claims a statistical advantage; each must
be validated out-of-sample before it can influence a decision.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from xauusd.domain import Bar
from xauusd.market_structure import LiquiditySweep, StructureEvent, StructureResult, analyse_structure

UTC = timezone.utc
NY = ZoneInfo("America/New_York")


# ------------------------------------------------------------------ zone model


@dataclass(frozen=True)
class Zone:
    kind: str            # "fvg" | "ob"
    side: str            # "bullish" | "bearish"
    top: float
    bottom: float
    created_at: datetime
    confirmed_at: datetime
    origin_index: int
    status: str = "active"  # active | mitigated | breaker | inverse

    @property
    def mid(self) -> float:
        return (self.top + self.bottom) / 2.0


@dataclass(frozen=True)
class DealingRange:
    high: float
    low: float
    equilibrium: float
    premium_from: float
    discount_to: float
    ote_buy_low: float
    ote_buy_high: float
    ote_sell_low: float
    ote_sell_high: float

    def zone_of(self, *, price: float) -> str:
        if abs(price - self.equilibrium) < 1e-9:
            return "equilibrium"
        return "premium" if price > self.equilibrium else "discount"


@dataclass(frozen=True)
class Combo:
    sweep: LiquiditySweep
    event: StructureEvent


@dataclass(frozen=True)
class IctResult:
    bars: list[Bar]
    structure: StructureResult
    zones: list[Zone] = field(default_factory=list)
    dealing: DealingRange | None = None
    combos: list[Combo] = field(default_factory=list)


def _step(bars: list[Bar]) -> timedelta:
    """Median positive bar spacing for the series.

    PERFORMANCE: this is O(n log n). Callers that iterate over bars must
    resolve the step ONCE and pass it down (see ``_close_time``); calling this
    per bar index is O(n^2 log n) and makes the engine unusable on real
    history (100k bars never finish).
    """
    if len(bars) < 2:
        return timedelta(minutes=15)
    deltas = sorted(b.time - a.time for a, b in zip(bars, bars[1:]) if b.time > a.time)
    return deltas[len(deltas) // 2] if deltas else timedelta(minutes=15)


def _close_time(bars: list[Bar], index: int, step: timedelta | None = None) -> datetime:
    if step is None:
        step = _step(bars)
    return bars[index].time + step


# ------------------------------------------------------------------ fair value gaps


def _suffix_min(values: list[float]) -> list[float]:
    """suffix[k] = min(values[k:]); the last element is the identity (+inf).

    Equivalent to scanning forward from ``k`` for the minimum, but computed in
    one pass so each zone lookup is O(1) instead of O(n).
    """
    inf = float("inf")
    suffix = [inf] * (len(values) + 1)
    for i in range(len(values) - 1, -1, -1):
        suffix[i] = values[i] if values[i] < suffix[i + 1] else suffix[i + 1]
    return suffix


def _suffix_max(values: list[float]) -> list[float]:
    """suffix[k] = max(values[k:]); the last element is the identity (-inf)."""
    neg_inf = float("-inf")
    suffix = [neg_inf] * (len(values) + 1)
    for i in range(len(values) - 1, -1, -1):
        suffix[i] = values[i] if values[i] > suffix[i + 1] else suffix[i + 1]
    return suffix


def fair_value_gaps(bars: list[Bar]) -> list[Zone]:
    """3-bar imbalances, confirmed only when the third bar closes.

    Bullish FVG: low[i] > high[i-2] -> zone [high[i-2], low[i]].
    Bearish FVG: high[i] < low[i-2] -> zone [high[i], low[i-2]].
    Status: ``mitigated`` when later price trades back into the zone,
    ``inverse`` when a later close goes fully through the far edge.

    The original per-zone forward scan is O(n) per zone (O(n^2) overall) and
    never finished on real history. The status of every zone reduces to two
    range reductions over the bars after it, so it is computed here from
    suffix min/max arrays: same result, one O(n) pass.

    Equivalence: the forward loop breaks on the first ``inverse`` and otherwise
    keeps the last ``mitigated`` it saw, so its final value is ``inverse`` if
    ANY later close clears the far edge, else ``mitigated`` if ANY later bar
    touches the near edge, else ``active``.
    """
    step = _step(bars)
    closes = [b.close for b in bars]
    lows = [b.low for b in bars]
    highs = [b.high for b in bars]
    min_close, min_low = _suffix_min(closes), _suffix_min(lows)
    max_close, max_high = _suffix_max(closes), _suffix_max(highs)

    zones: list[Zone] = []
    for i in range(2, len(bars)):
        a, c = bars[i - 2], bars[i]
        confirmed = bars[i].time + step
        if c.low > a.high:
            zones.append(Zone("fvg", "bullish", c.low, a.high, a.time, confirmed, i - 2))
        elif c.high < a.low:
            zones.append(Zone("fvg", "bearish", a.low, c.high, a.time, confirmed, i - 2))

    updated: list[Zone] = []
    for z in zones:
        start = z.origin_index + 3
        if z.side == "bullish":
            inverse = start < len(bars) and min_close[start] < z.bottom
            mitigated = start < len(bars) and min_low[start] <= z.top
        else:
            inverse = start < len(bars) and max_close[start] > z.top
            mitigated = start < len(bars) and max_high[start] >= z.bottom
        status = "inverse" if inverse else ("mitigated" if mitigated else "active")
        updated.append(Zone(**{**z.__dict__, "status": status}))
    return updated


# ------------------------------------------------------------------ order blocks


def _close_time_index(bars: list[Bar], step: timedelta) -> dict[datetime, int]:
    """Map each bar's CLOSE time to its index (first bar wins on duplicates).

    Built once per ``order_blocks`` call. The previous per-event linear scan
    made this O(n^2 log n): every iteration recomputed the median bar spacing.
    """
    index: dict[datetime, int] = {}
    for i in range(len(bars) - 1, -1, -1):
        index[bars[i].time + step] = i  # reverse fill keeps the FIRST index
    return index


def _bar_index_at_close(bars: list[Bar], closed_at: datetime) -> int | None:
    step = _step(bars)
    return _close_time_index(bars, step).get(closed_at)


def order_blocks(bars: list[Bar], structure: StructureResult) -> list[Zone]:
    """Last opposing candle before a structure break (BOS/CHoCH/MSS).

    A bullish break takes the last bearish candle; a bearish break the last
    bullish one. A zone that price closes fully through flips into a breaker
    block of the opposite side. Confirmed only at the break bar's close.
    """
    step = _step(bars)
    close_index = _close_time_index(bars, step)
    zones: list[Zone] = []
    for event in structure.events:
        j = close_index.get(event.broken_at)
        if j is None or j < 1:
            continue
        opposing_is_bearish = event.direction == "bullish"
        origin: int | None = None
        for k in range(j - 1, max(-1, j - 40), -1):
            b = bars[k]
            bearish = b.close < b.open
            if bearish == opposing_is_bearish:
                origin = k
                break
        if origin is None:
            continue
        ob = bars[origin]
        zones.append(
            Zone("ob", event.direction, ob.high, ob.low, ob.time, event.broken_at, origin)
        )

    out: list[Zone] = []
    for z in zones:
        status, side = "active", z.side
        escaped = False  # price must leave the zone before a return counts as mitigation
        for b in bars[z.origin_index + 1 :]:
            if z.side == "bullish":
                if b.close < z.bottom:
                    status, side = "breaker", "bearish"
                    break
                if escaped and b.low <= z.top:
                    status = "mitigated"
                if b.close > z.top:
                    escaped = True
            else:
                if b.close > z.top:
                    status, side = "breaker", "bullish"
                    break
                if escaped and b.high >= z.bottom:
                    status = "mitigated"
                if b.close < z.bottom:
                    escaped = True
        out.append(Zone(**{**z.__dict__, "status": status, "side": side}))
    return out


# ------------------------------------------------------------------ dealing range


def dealing_range(bars: list[Bar], structure: StructureResult) -> DealingRange | None:
    """Premium/discount/OTE from the last confirmed swing high and low."""
    highs = [s for s in structure.swings if s.kind == "high"]
    lows = [s for s in structure.swings if s.kind == "low"]
    if not highs or not lows:
        return None
    high = max(highs, key=lambda s: s.index).price
    low = max(lows, key=lambda s: s.index).price
    if high <= low:
        return None
    rng = high - low
    eq = (high + low) / 2.0
    return DealingRange(
        high=high,
        low=low,
        equilibrium=eq,
        premium_from=eq,
        discount_to=eq,
        ote_buy_low=high - 0.79 * rng,
        ote_buy_high=high - 0.62 * rng,
        ote_sell_low=low + 0.62 * rng,
        ote_sell_high=low + 0.79 * rng,
    )


# ------------------------------------------------------------------ kill zones


def kill_zone(at: datetime) -> str | None:
    """ICT kill zones in New York local time (DST-aware).

    Asia 20:00-00:00, London 02:00-05:00, New York 07:00-10:00.
    """
    hour = at.astimezone(NY).hour
    if hour >= 20:
        return "asia"
    if 2 <= hour < 5:
        return "london"
    if 7 <= hour < 10:
        return "newyork"
    return None


# ------------------------------------------------------------------ sweep + MSS combos


def sweep_mss_combos(structure: StructureResult, *, within_bars: int = 10) -> list[Combo]:
    """Pair a liquidity sweep with a later MSS in the opposite direction.

    A buy-side sweep (high taken) followed by a bearish MSS, or a sell-side
    sweep followed by a bullish MSS, is the classic liquidity-trap candidate.
    """
    step = _step(structure.bars)
    combos: list[Combo] = []
    for event in structure.events:
        if event.kind.value != "MSS":
            continue
        expected_sweep = "buy_side" if event.direction == "bearish" else "sell_side"
        window_start = event.broken_at - step * within_bars
        candidates = [
            s
            for s in structure.sweeps
            if s.side == expected_sweep and window_start <= s.time < event.broken_at
        ]
        if candidates:
            combos.append(Combo(sweep=max(candidates, key=lambda s: s.time), event=event))
    return combos


# ------------------------------------------------------------------ aggregate


def analyse_ict(bars: list[Bar], *, left: int = 2, right: int = 2) -> IctResult:
    """Run the structure engine once and derive every ICT artifact from it."""
    structure = analyse_structure(bars, left=left, right=right)
    return IctResult(
        bars=bars,
        structure=structure,
        zones=fair_value_gaps(bars) + order_blocks(bars, structure),
        dealing=dealing_range(bars, structure),
        combos=sweep_mss_combos(structure),
    )