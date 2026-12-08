"""Pending-order entry simulation: limit and stop entries, honestly modelled.

A market entry pays the ask the instant a signal fires. A **limit** entry only
fills if price comes back to a better level, and a **stop** entry only fills if
price actually breaks through. Both are a different economic proposition from
chasing the signal, and neither had been tested here - so "no edge" was really
"no edge at market".

Fill model (deliberately pessimistic where the bar is ambiguous):

- BUY LIMIT fills when the bar's LOW reaches the limit; the fill is the limit
  price (never better than the limit).
- SELL LIMIT fills when the bar's HIGH reaches it.
- BUY STOP fills when the bar's HIGH reaches the stop-entry; SELL STOP when the
  bar's LOW reaches it.
- If the level is not reached before the expiry the order is cancelled, so a
  candidate that never triggers is recorded as unfilled, not as a trade.
- Costs are charged on the same basis as a market entry, so the comparison is
  like-for-like.

The research question is whether a better fill price and fewer, more selective
fills beat a larger number of worse fills. That is measurable, not a matter of
opinion.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from xauusd.domain import EntryType, Side
from xauusd.execution.paper import simulate_trade

UTC = timezone.utc


@dataclass(frozen=True)
class PendingOutcome:
    entry_type: EntryType
    filled: bool
    entry_price: float
    net_pnl: float
    r_multiple: float
    bars_to_fill: int
    bars_held: int
    exit_reason: str | None


def _pending_fill_price(
    *,
    side: Side,
    entry_type: EntryType,
    level: float,
    bar: Any,
    spread: float,
) -> float:
    """Executable price for a triggered pending order on its trigger bar.

    Bars are the bid series. A stop order resting at ``level`` cannot fill at
    the bar open merely because the bar later trades through the level: it fills
    at the level (plus spread on BUY), unless the bar already opened through it.
    A limit order can receive price improvement on a gap through its level.
    """
    if entry_type is EntryType.LIMIT:
        if side is Side.BUY:
            return min(bar.open + spread, level + spread)
        return max(bar.open, level)
    if entry_type is EntryType.STOP:
        if side is Side.BUY:
            return max(bar.open + spread, level + spread)
        return min(bar.open, level)
    raise ValueError("market entries do not use a pending trigger price")


def _resolve_pending_exit(
    *,
    side: Side,
    fill_price: float,
    stop: float,
    target: float,
    bars: list,
    fill_index: int,
    spread: float,
    lots: float,
    max_bars: int,
    commission_per_lot: float,
) -> tuple[float, float, int, str]:
    """Resolve stop/target/time exit after a pending fill.

    Mirrors ``paper.simulate_trade``'s executable-side conventions, including
    pessimistic stop-first handling when both levels occur in one bar.
    """
    last = min(fill_index + max_bars, len(bars))
    exit_price: float | None = None
    reason = "time"
    bars_held = 0

    for j in range(fill_index, last):
        bar = bars[j]
        bars_held = j - fill_index + 1
        if side is Side.BUY:
            if bar.low <= stop:
                exit_price = min(bar.open, stop)
                reason = "gap" if bar.open < stop else "stop"
                break
            if bar.high >= target:
                exit_price = target
                reason = "target"
                break
        else:
            ask_open = bar.open + spread
            if bar.high + spread >= stop:
                exit_price = max(ask_open, stop)
                reason = "gap" if ask_open > stop else "stop"
                break
            if bar.low + spread <= target:
                exit_price = target
                reason = "target"
                break

    if exit_price is None:
        next_index = fill_index + max_bars
        if next_index < len(bars):
            nxt = bars[next_index]
            exit_price = nxt.open + spread if side is Side.BUY else nxt.open
        else:
            last_bar = bars[last - 1]
            exit_price = last_bar.close + spread if side is Side.BUY else last_bar.close
            bars_held = last - fill_index

    gross = (exit_price - fill_price) * 100.0 * lots
    if side is Side.SELL:
        gross = -gross
    net = gross - commission_per_lot * lots * 2.0
    risk = abs(fill_price - stop) * 100.0 * lots
    r_multiple = net / risk if risk > 0 else 0.0
    return net, r_multiple, bars_held, reason


def simulate_pending(
    *,
    side: Side,
    entry_type: EntryType,
    entry_level: float,
    stop: float,
    target: float,
    decision_time: datetime,
    expiry: datetime,
    bars: list,
    spread: float,
    lots: float = 0.01,
    max_bars: int = 16,
    commission_per_lot: float = 10.0,
) -> PendingOutcome:
    """Place a pending order at ``entry_level`` and resolve it causally.

    ``entry_level`` is the limit/stop price the order rests at. Stop and target
    are applied from the actual fill, so the risk geometry is identical to a
    market entry and only the fill differs.
    """
    unfilled = PendingOutcome(
        entry_type=entry_type, filled=False, entry_price=entry_level,
        net_pnl=0.0, r_multiple=0.0, bars_to_fill=-1, bars_held=0, exit_reason=None,
    )

    idx = bisect_left(bars, decision_time, key=lambda bar: bar.time)
    if idx >= len(bars):
        return unfilled

    for j in range(idx, len(bars)):
        bar = bars[j]
        if bar.time > expiry:
            return unfilled
        if entry_type is EntryType.LIMIT:
            hit = bar.low <= entry_level if side is Side.BUY else bar.high >= entry_level
        elif entry_type is EntryType.STOP:
            hit = bar.high >= entry_level if side is Side.BUY else bar.low <= entry_level
        else:  # MARKET behaves as the existing market fill model
            hit = True
        if not hit:
            continue

        if entry_type is EntryType.MARKET:
            trade = simulate_trade(
                side=side,
                lots=Decimal(str(lots)),
                entry_price=entry_level,
                stop=stop,
                target=target,
                decision_time=bar.time,
                bars=bars,
                spread=spread,
                commission_per_lot=Decimal(str(commission_per_lot)),
                max_bars=max_bars,
                expiry=None,
            )
            if trade.exit is None:
                return unfilled
            risk = abs(trade.entry.price - stop) * 100.0 * lots
            return PendingOutcome(
                entry_type=entry_type,
                filled=True,
                entry_price=trade.entry.price,
                net_pnl=trade.net_pnl,
                r_multiple=(trade.net_pnl / risk) if risk > 0 else 0.0,
                bars_to_fill=j - idx,
                bars_held=trade.bars_held,
                exit_reason=trade.exit.reason,
            )

        fill_price = _pending_fill_price(
            side=side, entry_type=entry_type, level=entry_level, bar=bar, spread=spread
        )
        net_pnl, r_multiple, bars_held, exit_reason = _resolve_pending_exit(
            side=side,
            fill_price=fill_price,
            stop=stop,
            target=target,
            bars=bars,
            fill_index=j,
            spread=spread,
            lots=lots,
            max_bars=max_bars,
            commission_per_lot=commission_per_lot,
        )
        return PendingOutcome(
            entry_type=entry_type,
            filled=True,
            entry_price=fill_price,
            net_pnl=net_pnl,
            r_multiple=r_multiple,
            bars_to_fill=j - idx,
            bars_held=bars_held,
            exit_reason=exit_reason,
        )

    return unfilled


def summarize_pending(outcomes: list[PendingOutcome]) -> dict[str, Any]:
    """Fill rate, expectancy and median R for one entry style."""
    filled = [o for o in outcomes if o.filled]
    rs = sorted(o.r_multiple for o in filled)
    nets = [o.net_pnl for o in filled]
    return {
        "candidates": len(outcomes),
        "filled": len(filled),
        "fill_rate": round(len(filled) / len(outcomes), 4) if outcomes else None,
        "net": round(sum(nets), 2),
        "expectancy": round(sum(nets) / len(filled), 3) if filled else None,
        "median_r": round(rs[len(rs) // 2], 3) if rs else None,
        "win_rate": round(sum(1 for x in nets if x > 0) / len(nets), 3) if filled else None,
    }


def compare_entry_styles(
    *,
    candidates: list[dict],
    bars: list,
    spread: float = 0.40,
    max_bars: int = 16,
) -> dict[str, dict[str, Any]]:
    """Score identical candidates under market / limit / stop entries.

    ``candidates`` is a list of dicts with ``side``, ``entry``, ``stop``,
    ``target``, ``time`` and (for pending styles) the level to rest the order at.
    The comparison holds every other variable fixed so the entry style is the
    only thing that changes.
    """
    results: dict[str, list[PendingOutcome]] = {"market": [], "limit": [], "stop": []}
    for c in candidates:
        side = Side.BUY if str(c["side"]).upper() == "BUY" else Side.SELL
        when = c["time"]
        expiry = c.get("expiry", when)
        stop, target = c["stop"], c["target"]
        entry = c["entry"]
        for style, etype in (("market", EntryType.MARKET), ("limit", EntryType.LIMIT), ("stop", EntryType.STOP)):
            level = entry if style == "market" else c.get(f"{style}_level", entry)
            results[style].append(
                simulate_pending(
                    side=side, entry_type=etype, entry_level=level, stop=stop,
                    target=target, decision_time=when, expiry=expiry, bars=bars,
                    spread=spread, max_bars=max_bars,
                )
            )
    return {style: summarize_pending(rows) for style, rows in results.items()}