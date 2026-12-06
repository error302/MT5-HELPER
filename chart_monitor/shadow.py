"""Prospective, bar-based paper outcomes for the liquidity setup variants."""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import sqlite3

from chart_monitor.liquidity import M5, Plan
from xauusd.domain import Bar, MarketSnapshot, Side

LIMIT_EXPIRY = timedelta(minutes=30)
MAX_HOLD = timedelta(hours=4)


def replay(record: dict, bars: list[Bar], now: datetime) -> dict | None:
    """Replay only after observation, with a pessimistic same-bar policy."""
    observed = datetime.fromisoformat(record["observed_at"])
    start = datetime.fromtimestamp(math.ceil(observed.timestamp() / 300) * 300, observed.tzinfo)
    limit = record["variant"] == "fvg"
    expiry = start + (LIMIT_EXPIRY if limit else M5)
    buy = record["side"] == Side.BUY.value
    entry, stop, target = record["entry"], record["stop"], record["target"]
    spread, reserve = record["spread"], record["reserve"]
    filled_at = None
    fill = entry
    expected = start
    for bar in bars:
        if bar.time < start or not bar.closed or bar.time + M5 > now:
            continue
        if filled_at is None and expected >= expiry:
            return {"outcome": "unfilled", "time": expiry.isoformat()}
        if bar.time != expected:
            return {"outcome": "data_gap", "time": expected.isoformat()}
        expected += M5
        enter_offset = spread if buy else 0.0
        exit_offset = 0.0 if buy else spread
        exit_open, exit_high, exit_low, exit_close = (
            price + exit_offset for price in (bar.open, bar.high, bar.low, bar.close)
        )
        hit_stop = exit_low <= stop if buy else exit_high >= stop
        hit_target = exit_high >= target if buy else exit_low <= target
        intrabar_fill = False
        if filled_at is None:
            if not (stop < exit_open < target if buy else target < exit_open < stop):
                return {"outcome": "invalidated", "time": bar.time.isoformat()}
            if limit:
                limit_hit = bar.low + enter_offset <= entry if buy else bar.high >= entry
                if not limit_hit:
                    if hit_target or hit_stop:
                        return {"outcome": "invalidated", "time": expected.isoformat()}
                    continue
                at_open = bar.open + enter_offset <= entry if buy else bar.open >= entry
                intrabar_fill = not at_open
            else:
                fill = bar.open + enter_offset
                if not (stop < fill < target if buy else target < fill < stop):
                    return {"outcome": "invalidated", "time": bar.time.isoformat()}
            filled_at = bar.time
        if hit_stop:
            exit_price = min(exit_open, stop) if buy else max(exit_open, stop)
            outcome = "stop"
        elif hit_target and not intrabar_fill:
            exit_price, outcome = target, "target"
        elif expected >= filled_at + MAX_HOLD:
            exit_price, outcome = exit_close, "time"
        else:
            continue
        change = exit_price - fill if buy else fill - exit_price
        return {"outcome": outcome, "time": expected.isoformat(), "entry": fill, "exit": exit_price,
                "net_r": (change - reserve) / (abs(fill - stop) + reserve)}
    if filled_at is None and expected >= expiry:
        return {"outcome": "unfilled", "time": expiry.isoformat()}
    if now >= expected + 3 * M5:
        return {"outcome": "data_gap", "time": expected.isoformat()}
    return None


def update_journal(path: Path, plans: list[Plan], snapshot: MarketSnapshot,
                   bars: list[Bar], entry_gate: str) -> dict:
    """Record each observed setup and variant once, and settle completed outcomes."""
    now = snapshot.snapshot_at
    tick = float(snapshot.symbol_spec.tick_size)
    reserve = tick * (10 + 10 / float(snapshot.symbol_spec.tick_value))
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS setups (
            cue TEXT NOT NULL, variant TEXT NOT NULL, record TEXT NOT NULL, result TEXT,
            PRIMARY KEY (cue, variant)
        )""")
        for plan in plans:
            if not timedelta(0) <= now - plan.signal_close < M5:
                continue
            record = {
                **asdict(plan), "side": plan.side.value, "signal_close": plan.signal_close.isoformat(),
                "observed_at": now.isoformat(), "entry_gate": entry_gate,
                "spread": snapshot.quote.ask - snapshot.quote.bid, "reserve": reserve,
            }
            db.execute("INSERT OR IGNORE INTO setups (cue, variant, record) VALUES (?, ?, ?)",
                       (plan.cue_key, plan.variant, json.dumps(record)))
        pending = db.execute("SELECT cue, variant, record FROM setups WHERE result IS NULL").fetchall()
        for cue, variant, row in pending:
            result = replay(json.loads(row), bars, now)
            if result is not None:
                db.execute("UPDATE setups SET result=? WHERE cue=? AND variant=?",
                           (json.dumps(result), cue, variant))
        return {
            variant: {"observed": count, "pending": count - settled, "resolved": settled}
            for variant, count, settled in
            db.execute("SELECT variant, COUNT(*), COUNT(result) FROM setups GROUP BY variant")
        }
