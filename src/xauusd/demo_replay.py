"""Demonstration mode: replay the unified runtime over historical bars.

Drives ``TradingRuntime`` bar by bar with a paper broker that simulates
broker-side stops/targets pessimistically, and produces an inspectable
timeline (JSON) plus a self-contained HTML view.

It is HISTORICAL SIMULATION, never live data: the report is labelled as such,
no future bar is ever visible to the decision at bar ``i``, and no real order
is placed. This is the same pipeline the live system uses, only with a paper
broker instead of MT5.
"""

from __future__ import annotations

import html
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from xauusd.config import Config
from xauusd.domain import (
    AccountMode,
    AccountSnapshot,
    Bar,
    OrderEvent,
    OrderIntent,
    OrderStatus,
)
from xauusd.execution.mt5 import BrokerAck
from xauusd.journal import Journal
from xauusd.research import snapshot_at_index
from xauusd.runtime import PositionView, RuntimeConfig, TradingRuntime

UTC = timezone.utc
M15 = timedelta(minutes=15)


class PaperBroker:
    """In-memory broker port: fills immediately, resolves stops/targets on bars."""

    def __init__(self, *, spread: float) -> None:
        self._spread = spread
        self.positions: dict[int, PositionView] = {}
        self.closed: list[dict] = []
        self._next = 1000

    def submit(self, intent: OrderIntent, account: AccountSnapshot) -> OrderEvent:
        self._next += 1
        ticket = self._next
        entry = float(intent.reference_price or intent.price or 0)
        pos = PositionView(
            ticket=ticket,
            symbol=intent.symbol,
            side=intent.side.value,
            entry=entry,
            stop=float(intent.stop_loss),
            target=float(intent.take_profit),
            lots=intent.volume,
            magic=intent.magic,
            opened_at=intent.created_at,
        )
        self.positions[ticket] = pos
        return OrderEvent(
            intent_id=intent.intent_id, ticket=ticket, retcode=10009, retcode_name="DONE",
            status=OrderStatus.FILLED, requested_volume=intent.volume,
            filled_volume=intent.volume, avg_fill_price=Decimal(str(entry)),
            event_time=intent.created_at,
        )

    def modify_stop(self, ticket: int, new_stop: float, *, take_profit: float | None = None) -> BrokerAck:
        p = self.positions.get(ticket)
        if p is None:
            return BrokerAck(ok=False, retcode=-1, retcode_name="POSITION_NOT_FOUND", ticket=ticket)
        weaker = new_stop < p.stop if p.side == "BUY" else new_stop > p.stop
        if weaker:
            return BrokerAck(ok=False, retcode=-2, retcode_name="WOULD_LOOSEN_STOP", ticket=ticket)
        self.positions[ticket] = p.model_copy(
            update={"stop": new_stop, "target": take_profit if take_profit is not None else p.target}
        )
        return BrokerAck(ok=True, retcode=10009, retcode_name="DONE", ticket=ticket)

    def close_position(self, ticket: int, volume: Decimal | None = None) -> BrokerAck:
        p = self.positions.pop(ticket, None)
        if p is None:
            return BrokerAck(ok=False, retcode=-1, retcode_name="POSITION_NOT_FOUND", ticket=ticket)
        self.closed.append({"ticket": ticket, "volume": str(volume or p.lots), "entry": p.entry, "stop": p.stop})
        return BrokerAck(ok=True, retcode=10009, retcode_name="DONE", ticket=ticket)

    def on_bar(self, bar: Bar) -> list[str]:
        """Resolve broker-side stops/targets pessimistically (stop first)."""
        notes: list[str] = []
        for ticket, p in list(self.positions.items()):
            if p.side == "BUY":
                if bar.low <= p.stop:
                    self.closed.append({"ticket": ticket, "reason": "stop", "price": p.stop})
                    del self.positions[ticket]
                    notes.append(f"ticket {ticket} stopped at {p.stop}")
                elif bar.high >= p.target:
                    self.closed.append({"ticket": ticket, "reason": "target", "price": p.target})
                    del self.positions[ticket]
                    notes.append(f"ticket {ticket} target at {p.target}")
            else:
                if bar.high + self._spread >= p.stop:
                    self.closed.append({"ticket": ticket, "reason": "stop", "price": p.stop})
                    del self.positions[ticket]
                    notes.append(f"ticket {ticket} stopped at {p.stop}")
                elif bar.low + self._spread <= p.target:
                    self.closed.append({"ticket": ticket, "reason": "target", "price": p.target})
                    del self.positions[ticket]
                    notes.append(f"ticket {ticket} target at {p.target}")
        return notes


@dataclass(frozen=True)
class DemoResult:
    label: str
    steps: list[dict] = field(default_factory=list)
    closed: list[dict] = field(default_factory=list)
    bars: int = 0


def run_replay_demo(
    *,
    m15: list[Bar],
    config: Config,
    symbol_spec,
    journal_path: Path | str,
    start_index: int = 0,
    limit: int | None = None,
    spread: float = 0.40,
    starting_equity: float = 10000.0,
) -> DemoResult:
    """Replay the runtime over ``m15[start:start+limit]`` with a paper broker."""
    end = len(m15) if limit is None else min(len(m15), start_index + limit)
    broker = PaperBroker(spread=spread)
    journal = Journal(journal_path)
    clock = {"now": m15[start_index].time if start_index < len(m15) else datetime.now(UTC)}

    def account() -> AccountSnapshot:
        return AccountSnapshot(
            login=1, server="replay", company="HISTORICAL SIMULATION", currency="USD",
            mode=AccountMode.DEMO, balance=starting_equity, equity=starting_equity,
            margin=0.0, margin_free=starting_equity, margin_level=None, leverage=100,
            open_positions=len(broker.positions), pending_orders=0,
            server_time_utc=clock["now"], snapshot_at=clock["now"],
        )

    runtime = TradingRuntime(
        config=config,
        journal=journal,
        broker=broker,
        positions_source=lambda: list(broker.positions.values()),
        runtime_config=RuntimeConfig(magic=0, submit_orders=True, manage_positions=True),
        now_fn=lambda: clock["now"],
    )

    steps: list[dict] = []
    try:
        for i in range(start_index, end):
            bar = m15[i]
            broker.on_bar(bar)
            clock["now"] = bar.time + M15
            snap = snapshot_at_index(
                m15=m15, index=i, spread=spread, account=account(),
                symbol_spec=symbol_spec, dataset_version="replay-demo",
                events=[],
            )
            step = runtime.on_snapshot(snap)
            steps.append(
                {
                    "at": step.at.isoformat(),
                    "price": bar.close,
                    "action": step.action,
                    "submitted": step.submitted,
                    "exit_action": step.exit_action,
                    "exit_ticket": step.exit_ticket,
                    "blockers": step.blockers,
                    "notes": step.notes,
                    "open_positions": len(broker.positions),
                }
            )
    finally:
        journal.close()

    return DemoResult(
        label="HISTORICAL SIMULATION (not live data, no real orders)",
        steps=steps,
        closed=broker.closed,
        bars=end - start_index,
    )


def write_demo_html(result: DemoResult, path: Path | str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for s in result.steps:
        if s["action"] in ("NO_TRADE", "WAIT") and not s["exit_action"]:
            continue  # keep the timeline readable: show decisions that acted
        rows.append(
            "<tr><td>{at}</td><td>{price:.2f}</td><td>{action}</td><td>{sub}</td>"
            "<td>{exit}</td><td>{pos}</td></tr>".format(
                at=html.escape(s["at"][:16].replace("T", " ")),
                price=s["price"],
                action=html.escape(s["action"]),
                sub="yes" if s["submitted"] else "",
                exit=html.escape(s["exit_action"] or ""),
                pos=s["open_positions"],
            )
        )
    trades = "".join(
        "<li>{}</li>".format(html.escape(json.dumps(t))) for t in result.closed
    ) or "<li>none</li>"
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>replay demo</title>
<style>
 body {{ background:#0d1117; color:#c9d1d9; font:13px/1.5 Consolas,monospace; padding:24px; }}
 table {{ border-collapse:collapse; width:100%; max-width:900px; }}
 th,td {{ text-align:left; padding:4px 10px; border-bottom:1px solid #21262d; }}
 th {{ color:#8b949e; text-transform:uppercase; font-size:11px; letter-spacing:.06em; }}
 .label {{ color:#d29922; font-weight:600; }}
</style></head><body>
<h2>xauusd-assistant &middot; replay demonstration</h2>
<p class="label">{html.escape(result.label)}</p>
<p>{result.bars} bars replayed</p>
<table><thead><tr><th>time (UTC)</th><th>price</th><th>decision</th><th>submitted</th><th>exit</th><th>open</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
<h3>Broker-side resolutions</h3><ul>{trades}</ul>
</body></html>"""
    p.write_text(page, encoding="utf-8")
    return p