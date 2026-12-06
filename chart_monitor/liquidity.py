"""Causal, read-only liquidity sweep research rules for XAUUSD."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
from zoneinfo import ZoneInfo

from xauusd.domain import Bar, MarketSnapshot, Side
from xauusd.features import wilder_atr

PROFILE = "ict-sweep-r0"
NY = ZoneInfo("America/New_York")
M5 = timedelta(minutes=5)
M15 = timedelta(minutes=15)
SWEEP_MAX_BARS = 12
SHIFT_MAX_BARS = 6
MIN_NET_RR = 1.5


@dataclass(frozen=True)
class Level:
    name: str
    price: float
    high: bool


@dataclass(frozen=True)
class Cue:
    side: Side
    session: str
    level: Level
    sweep: Bar
    stop: float
    levels: tuple[Level, ...]
    shift: Bar | None
    swing: float | None
    gap: tuple[float, float] | None
    gap_close: datetime | None

    @property
    def key(self) -> str:
        return f"{PROFILE}:{self.sweep.symbol}:{self.sweep.time.isoformat()}:{self.side.value}"


@dataclass(frozen=True)
class Plan:
    cue_key: str
    variant: str
    side: Side
    signal_close: datetime
    entry: float
    stop: float
    target: float
    target_name: str
    net_rr: float
    session: str
    sweep_level: Level
    swing: float | None
    gap: tuple[float, float] | None


def session_name(at: datetime) -> str:
    hour = at.astimezone(NY).hour
    if hour >= 19:
        return "Asia"
    if 2 <= hour < 5:
        return "London"
    if 7 <= hour < 10:
        return "New York"
    return "Other"


def closed_bars(rows: list[Bar], at: datetime, interval: timedelta) -> list[Bar]:
    return [bar for bar in rows if bar.closed and bar.time + interval <= at]


def reference_levels(m15: list[Bar], at: datetime) -> tuple[Level, ...]:
    """Use the last covered NY trading day and the last completed Asian range."""
    days = defaultdict(list)
    asian = defaultdict(list)
    current_day = (at.astimezone(NY) + timedelta(hours=6)).date()
    for bar in closed_bars(m15, at, M15):
        local = bar.time.astimezone(NY)
        trading_day = (local + timedelta(hours=6)).date()
        if trading_day < current_day and (local.hour < 17 or local.hour >= 18):
            days[trading_day].append(bar)
        if local.hour >= 19:
            asian[trading_day].append(bar)

    levels = []
    covered = [key for key, bars in days.items() if len(bars) >= 80]
    if covered:
        previous = days[max(covered)]
        levels.extend((Level("Prior day high", max(b.high for b in previous), True),
                       Level("Prior day low", min(b.low for b in previous), False)))
    completed_asia = [
        key for key, bars in asian.items()
        if len(bars) == 20 and all(b.time - a.time == M15 for a, b in zip(bars, bars[1:]))
    ]
    if completed_asia:
        previous = asian[max(completed_asia)]
        # An evening sweep uses today's developing range only after it has closed.
        if at - (previous[-1].time + M15) <= timedelta(hours=24):
            levels.extend((Level("Asia high", max(b.high for b in previous), True),
                           Level("Asia low", min(b.low for b in previous), False)))
    return tuple(levels)


def _confirmed_swing(bars: list[Bar], sweep_index: int, buy: bool) -> float | None:
    for i in range(sweep_index - 2, max(0, sweep_index - 13), -1):
        left, center, right = bars[i - 1:i + 2]
        if buy and center.high > max(left.high, right.high):
            return center.high
        if not buy and center.low < min(left.low, right.low):
            return center.low
    return None


def scan(snapshot: MarketSnapshot, now: datetime) -> tuple[str, list[Cue], list[Bar]]:
    m5 = closed_bars(snapshot.bars.get("M5", []), now, M5)
    m15 = closed_bars(snapshot.bars.get("M15", []), now, M15)
    if len(m5) < 30 or now - (m5[-1].time + M5) >= M5:
        return "Waiting for fresh M5 candles", [], m5
    if not m15 or now - (m15[-1].time + M15) >= M15:
        return "Waiting for fresh M15 candles", [], m5
    if (any(b.time <= a.time for a, b in zip(m15, m15[1:]))
            or any(b.time - a.time != M5 for a, b in zip(m5[-30:], m5[-29:]))):
        return "Waiting for continuous M5 history", [], m5
    if not reference_levels(m15, m5[-1].time):
        return "Waiting for completed reference ranges", [], m5

    atr = wilder_atr(m5)
    cues = []
    tick = float(snapshot.symbol_spec.tick_size)
    for index in range(len(m5) - SWEEP_MAX_BARS, len(m5)):
        sweep = m5[index]
        prior = m5[index - 1]
        levels = reference_levels(m15, sweep.time)
        swept_lows = [level for level in levels if not level.high
                      and sweep.low < level.price < sweep.close and prior.close >= level.price]
        swept_highs = [level for level in levels if level.high
                       and sweep.high > level.price > sweep.close and prior.close <= level.price]
        if swept_lows and swept_highs:
            continue
        for side, breached in ((Side.BUY, swept_lows), (Side.SELL, swept_highs)):
            buy = side is Side.BUY
            if not breached:
                continue
            level = (min if buy else max)(breached, key=lambda item: item.price)
            stop = sweep.low - tick if buy else sweep.high + tick
            swing = _confirmed_swing(m5, index, buy)
            shift = None
            gap = gap_close = None
            for j in range(index + 1, min(len(m5), index + SHIFT_MAX_BARS + 1)):
                bar = m5[j]
                if (bar.low <= stop if buy else bar.high >= stop):
                    break
                body = bar.close - bar.open if buy else bar.open - bar.close
                if swing is None or body < atr[j - 1] or not (bar.close > swing if buy else bar.close < swing):
                    continue
                shift = bar
                if j + 1 < len(m5):
                    first, third = m5[j - 1], m5[j + 1]
                    low, high = (first.high, third.low) if buy else (third.high, first.low)
                    if high - low >= tick and (third.low > stop if buy else third.high < stop):
                        gap, gap_close = (low, high), third.time + M5
                break
            cues.append(Cue(side, session_name(sweep.time), level, sweep, stop, levels,
                            shift, swing, gap, gap_close))
    return ("Watching prior-day / Asia levels" if not cues else "Sweep observed"), cues, m5


def plan(cue: Cue, snapshot: MarketSnapshot, variant: str) -> Plan | None:
    buy = cue.side is Side.BUY
    tick = float(snapshot.symbol_spec.tick_size)
    if variant == "confirmation" and cue.shift is not None:
        entry = snapshot.quote.ask if buy else snapshot.quote.bid
        signal_close = cue.shift.time + M5
    elif variant == "fvg" and cue.gap is not None and cue.gap_close is not None:
        entry = round(round(sum(cue.gap) / (2 * tick)) * tick, snapshot.symbol_spec.digits)
        signal_close = cue.gap_close
        if (entry >= snapshot.quote.ask if buy else entry <= snapshot.quote.bid):
            return None  # The limit is already marketable at observation time.
    else:
        return None
    stop = round(cue.stop, snapshot.symbol_spec.digits)
    risk = entry - stop if buy else stop - entry
    if risk <= 0 or (snapshot.quote.bid <= stop if buy else snapshot.quote.ask >= stop):
        return None
    targets = [level for level in cue.levels if level.high == buy and
               (level.price > entry if buy else level.price < entry)]
    if not targets:
        return None
    target = min(targets, key=lambda level: abs(level.price - entry))
    target_price = target.price - tick if buy else target.price + tick
    target_price = round(target_price, snapshot.symbol_spec.digits)
    # Account-independent price equivalent of the existing demo reserve.
    reserve = tick * (10 + 10 / float(snapshot.symbol_spec.tick_value))
    net_rr = (abs(target_price - entry) - reserve) / (risk + reserve)
    if not math.isfinite(net_rr) or net_rr < MIN_NET_RR:
        return None
    return Plan(cue.key, variant, cue.side, signal_close, entry, stop, target_price,
                target.name, net_rr, cue.session, cue.level, cue.swing, cue.gap)
