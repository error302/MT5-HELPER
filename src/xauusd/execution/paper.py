"""Realistic paper / replay execution (PLAN.md Task 6, section 8).

Deterministic fills from OHLC bars plus an explicit spread. No broker calls,
no network, no wall clock: a replay is a pure function of its bars and inputs,
so results are independently reproducible.

Fill conventions
----------------
- BUY enters at the ask and exits at the bid; SELL enters at the bid and exits
  at the ask. The stored bars are treated as the *bid* series; ask = bid + spread.
- Stop and target are evaluated on the executable exit side (bid for BUY, ask
  for SELL), never on an unreachable mid price.
- Ambiguous bars - both the stop and the target inside one bar's range - resolve
  pessimistically: the stop is assumed hit first.
- A gap through the stop fills at the bar open, which is worse than the stop, so
  a gap can exceed the planned stop loss. Targets fill at the target price and
  never better.
- A fill never precedes decision availability: entry uses the first bar that
  opens at or after the decision time; if none opens before expiry the trade
  expires unfilled.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from xauusd.domain import Bar, Side

M15_MINUTES = 15


@dataclass(frozen=True)
class TradeFill:
    kind: str      # "entry" | "exit"
    reason: str    # "open" | "stop" | "gap" | "target" | "time"
    price: float
    time: datetime
    volume: Decimal


@dataclass(frozen=True)
class PaperTrade:
    side: Side
    lots: Decimal
    entry: TradeFill
    exit: TradeFill | None
    gross_pnl: float
    commission: float
    swap: float
    net_pnl: float
    bars_held: int
    expired_unfilled: bool = False


def contract_value_per_price_unit(tick_size: Decimal, tick_value: Decimal) -> Decimal:
    """Deposit-currency value of one price unit for one lot.

    For XAUUSD (tick 0.01, value 1.0): 1.0 / 0.01 = 100 per price unit.
    """
    if tick_size <= 0:
        return Decimal("0")
    return tick_value / tick_size


def _entry_bar_index(bars: list[Bar], decision_time: datetime) -> int | None:
    """First bar that opens at or after decision availability (no premature fill)."""
    index = bisect_left(bars, decision_time, key=lambda bar: bar.time)
    return index if index < len(bars) else None


def simulate_trade(
    *,
    side: Side,
    lots: Decimal,
    entry_price: float,
    stop: float,
    target: float,
    decision_time: datetime,
    bars: list[Bar],
    spread: float,
    tick_size: Decimal = Decimal("0.01"),
    tick_value: Decimal = Decimal("1.0"),
    commission_per_lot: Decimal = Decimal("0"),
    swap_per_lot_per_bar: Decimal = Decimal("0"),
    max_bars: int = 16,
    expiry: datetime | None = None,
) -> PaperTrade:
    """Simulate one trade from the next executable bar after ``decision_time``.

    ``entry_price`` is the decision's reference executable price. The *actual*
    fill uses the next bar's open adjusted by the spread (ask for BUY, bid for
    SELL), so replay never fills at a stale decision price.
    """
    cvu = contract_value_per_price_unit(tick_size, tick_value)
    idx = _entry_bar_index(bars, decision_time)
    if idx is None:
        return PaperTrade(
            side=side, lots=lots, entry=TradeFill("entry", "open", entry_price, decision_time, lots),
            exit=None, gross_pnl=0.0, commission=0.0, swap=0.0, net_pnl=0.0,
            bars_held=0, expired_unfilled=True,
        )

    entry_bar = bars[idx]
    if expiry is not None and entry_bar.time > expiry:
        return PaperTrade(
            side=side, lots=lots, entry=TradeFill("entry", "open", entry_price, decision_time, lots),
            exit=None, gross_pnl=0.0, commission=0.0, swap=0.0, net_pnl=0.0,
            bars_held=0, expired_unfilled=True,
        )

    if side is Side.BUY:
        fill_price = entry_bar.open + spread  # ask
    else:
        fill_price = entry_bar.open            # bid
    entry_fill = TradeFill("entry", "open", fill_price, entry_bar.time, lots)

    bars_held = 0
    exit_fill: TradeFill | None = None

    last = min(idx + max_bars, len(bars))  # exclusive
    for j in range(idx, last):
        b = bars[j]
        bars_held = j - idx + 1
        if side is Side.BUY:
            bid_open, bid_high, bid_low = b.open, b.high, b.low
            stop_hit = bid_low <= stop
            target_hit = bid_high >= target
            if stop_hit:  # ambiguous -> stop first
                px = min(bid_open, stop)  # gap down fills at open (worse)
                reason = "gap" if bid_open < stop else "stop"
                exit_fill = TradeFill("exit", reason, px, b.time, lots)
                break
            if target_hit:
                exit_fill = TradeFill("exit", "target", target, b.time, lots)
                break
        else:
            ask_open, ask_high, ask_low = b.open + spread, b.high + spread, b.low + spread
            stop_hit = ask_high >= stop
            target_hit = ask_low <= target
            if stop_hit:
                px = max(ask_open, stop)  # gap up fills at open (worse)
                reason = "gap" if ask_open > stop else "stop"
                exit_fill = TradeFill("exit", reason, px, b.time, lots)
                break
            if target_hit:
                exit_fill = TradeFill("exit", "target", target, b.time, lots)
                break

    if exit_fill is None:
        # time exit: next executable quote after max_bars, else last held close
        nxt = idx + max_bars
        if nxt < len(bars):
            b = bars[nxt]
            px = (b.open + spread) if side is Side.BUY else b.open
            exit_fill = TradeFill("exit", "time", px, b.time, lots)
        else:
            b = bars[last - 1]
            px = (b.close + spread) if side is Side.BUY else b.close
            exit_fill = TradeFill("exit", "time", px, b.time, lots)
            bars_held = last - idx

    # PnL: entry/exit already in executable terms.
    if side is Side.BUY:
        gross = float((Decimal(str(exit_fill.price)) - Decimal(str(entry_fill.price))) * cvu * lots)
    else:
        gross = float((Decimal(str(entry_fill.price)) - Decimal(str(exit_fill.price))) * cvu * lots)

    commission = float(commission_per_lot * lots * Decimal("2"))  # both sides
    swap = float(swap_per_lot_per_bar * lots * Decimal(bars_held))
    net = gross - commission - swap

    return PaperTrade(
        side=side,
        lots=lots,
        entry=entry_fill,
        exit=exit_fill,
        gross_pnl=gross,
        commission=commission,
        swap=swap,
        net_pnl=net,
        bars_held=bars_held,
        expired_unfilled=False,
    )
