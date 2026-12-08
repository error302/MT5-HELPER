"""Bounded, minimum-volume demo execution and a durable broker journal.

Real accounts are unconditionally refused. An unknown send/close result is
a reconciliation problem, never an instruction to repeat an order.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
import json
import math
from pathlib import Path
import sqlite3
import sys

from xauusd.decision import decide
from xauusd.domain import AccountMode, Action
from xauusd.risk import RiskState

UTC = timezone.utc


def session_blocker(now):
    """Conservative demo schedule, using New York DST rules, not PC time.

    No new entries 16:30-18:05 on weekdays, or Fri 16:00-Sun 18:05.
    This is a documented safety buffer; fresh broker quotes are also required.
    """
    from zoneinfo import ZoneInfo
    local = now.astimezone(ZoneInfo("America/New_York"))
    minute = local.hour*60+local.minute
    if local.weekday()==5 or (local.weekday()==4 and minute>=960) or (local.weekday()==6 and minute<1085):
        return "WEEKLY_SESSION_BUFFER"
    if local.weekday()<5 and 990 <= minute < 1085:
        return "DAILY_SESSION_BUFFER"
    return None


class Journal:
    """One writer per directory, with durable intent-before-send transactions."""
    def __init__(self, directory: Path, *, expected_login: int):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = (self.directory / "executor.lock").open("a+b")
        self._lock.seek(0, 2)
        if self._lock.tell() == 0:
            self._lock.write(b"0"); self._lock.flush()
        self._lock.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(self._lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lock.close()
            raise RuntimeError("another executor owns the demo journal") from None
        self.db = sqlite3.connect(self.directory / "journal.sqlite3", timeout=3)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS intents(key TEXT PRIMARY KEY, magic INTEGER UNIQUE NOT NULL,
                status TEXT NOT NULL, created TEXT NOT NULL, volume REAL NOT NULL, risk REAL NOT NULL,
                order_ticket INTEGER, deal_ticket INTEGER, decision TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS deals(ticket INTEGER PRIMARY KEY, payload TEXT NOT NULL);
        """)
        if "budget" not in {r[1] for r in self.db.execute("PRAGMA table_info(intents)")}:
            self.db.execute("ALTER TABLE intents ADD COLUMN budget REAL")
        old = self.get_meta("account")
        if old is not None and int(old) != expected_login:
            self.close()
            raise RuntimeError("demo journal belongs to another account")
        self.set_meta("account", expected_login)

    def close(self):
        self.db.close()
        self._lock.close()

    def get_meta(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def set_meta(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value)))

    def event(self, kind, payload):
        with self.db:
            self.db.execute("INSERT INTO events(at,kind,payload) VALUES (?,?,?)",
                            (datetime.now(UTC).isoformat(), kind, json.dumps(payload, default=str)))

    def intents(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM intents ORDER BY created")]

    def claim(self, decision, *, volume, risk, budget=None):
        key = decision.candidate.candidate_id
        with self.db:
            if self.db.execute("SELECT 1 FROM intents WHERE key=?", (key,)).fetchone():
                return None
            magic = self.db.execute("SELECT COALESCE(MAX(magic),552700000)+1 FROM intents").fetchone()[0]
            self.db.execute("INSERT INTO intents(key,magic,status,created,volume,risk,decision,budget) VALUES (?,?,?,?,?,?,?,?)",
                            (key, magic, "SUBMITTING", decision.created_at.isoformat(), volume, risk, decision.model_dump_json(), budget))
        return magic

    def update(self, key, status, *, order=None, deal=None):
        with self.db:
            self.db.execute("UPDATE intents SET status=?,order_ticket=COALESCE(?,order_ticket),deal_ticket=COALESCE(?,deal_ticket) WHERE key=?",
                            (status, order, deal, key))

    def record_deals(self, deals):
        magics = {r["magic"] for r in self.intents()}
        known_positions = set()
        existing = [json.loads(r[0]) for r in self.db.execute("SELECT payload FROM deals")]
        for d in [*existing, *[_deal_dict(x) for x in deals]]:
            if d.get("magic") in magics and d.get("entry") == 0:
                known_positions.add(d["position_id"])
        with self.db:
            for item in deals:
                d = _deal_dict(item)
                if d["magic"] in magics or d["position_id"] in known_positions:
                    self.db.execute("INSERT OR REPLACE INTO deals VALUES (?,?)", (d["ticket"], json.dumps(d)))


def _deal_dict(d):
    return {k: getattr(d, k, 0) for k in ("ticket", "position_id", "magic", "symbol", "entry", "volume", "profit", "commission", "swap", "fee", "time")}


def _net(d):
    return sum(float(getattr(d, k, 0) or 0) for k in ("profit", "commission", "swap", "fee"))


class DemoExecutor:
    def __init__(self, broker, journal: Journal, *, expected_login: int, config,
                 snapshot_fn, decide_fn=decide, now_fn=lambda: datetime.now(UTC)):
        self.broker, self.journal = broker, journal
        self.login, self.config = expected_login, config
        self.snapshot_fn, self.decide_fn, self.now_fn = snapshot_fn, decide_fn, now_fn

    def _scope(self, snapshot, *, execute):
        a, t = self.broker.account_info(), self.broker.terminal_info()
        # Demo is decided by the account's trade_mode (0 = demo) plus the exact
        # login the journal is bound to. A server-name string adds no safety and
        # cannot be relied on: brokers name demo servers "...-Real" and rename
        # them freely, which silently blocked every cycle here.
        if (self.config.mode is not AccountMode.DEMO or snapshot.account.mode is not AccountMode.DEMO
            or snapshot.account.login != self.login or a is None or a.login != self.login
            or a.trade_mode != 0):
            return "DEMO_ACCOUNT_SCOPE"
        if t is None or not t.connected:
            return "TERMINAL_DISCONNECTED"
        now = self.now_fn()
        if any(not timedelta(seconds=-2) <= now-at <= timedelta(seconds=5)
               for at in (snapshot.quote.time,snapshot.quote.received_at,snapshot.account.snapshot_at)):
            return "STALE_OR_FUTURE_SNAPSHOT"
        symbol = self.config.symbol_map["XAUUSD"]
        if snapshot.symbol != symbol or snapshot.quote.symbol != symbol or snapshot.symbol_spec.symbol != symbol:
            return "SYMBOL_MISMATCH"
        if snapshot.account.currency != "USD":
            return "UNVERIFIED_COST_CURRENCY"
        if execute and (not a.trade_allowed or not a.trade_expert or not t.trade_allowed or t.tradeapi_disabled):
            return "DEMO_TRADING_PERMISSION"
        return None

    def _result(self, status, **values):
        result = {"status": status, "account_mode": "demo", **values}
        self.journal.event("cycle", result)
        return result

    def _history(self, now):
        offset = timedelta(minutes=self.config.broker_timestamp_offset_minutes)
        return self.broker.history_deals_get(now-timedelta(hours=24)+offset, now+offset+timedelta(minutes=5))

    def _state(self, snapshot, deals, now):
        peak = max(float(self.journal.get_meta("high_water_equity") or 0), snapshot.account.equity)
        self.journal.set_meta("high_water_equity", peak)
        self.journal.record_deals(deals)
        # Negative cash movements or an unexplained deposit require review;
        # never let a deposit silently erase a drawdown halt.
        for d in deals:
            if getattr(d, "type", 0) not in (0, 1) and _net(d) != 0:
                raise RuntimeError("account cash flow requires manual risk review")
        realized = sum(max(0, -_net(d)) for d in deals)
        closed = sorted((d for d in deals if getattr(d, "entry", -1) == 1), key=lambda d: d.time)
        consecutive = 0
        for d in reversed(closed):
            if _net(d) < 0: consecutive += 1
            else: break
        return RiskState(broker_day="conservative-rolling-24h", realized_loss=realized,
                         high_water_equity=peak, fills_today=sum(getattr(d,"entry",-1)==0 for d in deals),
                         consecutive_losses=consecutive)

    def _reconcile(self, positions, deals, snapshot):
        for row in self.journal.intents():
            if row["status"] in {"REJECTED", "CLOSED", "CLOSED_RISK"}:
                continue
            owned = [p for p in positions if p.magic == row["magic"] and p.symbol == self.config.symbol_map["XAUUSD"]]
            matches = [d for d in deals if d.magic == row["magic"] and d.symbol == self.config.symbol_map["XAUUSD"]]
            if owned:
                if row["status"] == "CLOSING":
                    return "UNRESOLVED_CLOSE"
                if row["budget"] is None:
                    return "LEGACY_INTENT_BUDGET_UNVERIFIED"
                for p in owned:
                    loss = self.broker.order_calc_profit(p.type,p.symbol,p.volume,p.price_open,p.sl) if p.sl>0 else None
                    costs = 10*p.volume+float(snapshot.symbol_spec.tick_value)*p.volume*10
                    geometry = p.sl < p.price_open < p.tp if p.type==0 else p.tp < p.price_open < p.sl
                    if not geometry or loss is None or not math.isfinite(loss) or max(0,-loss)+costs > row["budget"]:
                        return {"position":p,"key":row["key"]}
                self.journal.update(row["key"], "PARTIAL" if row["status"] == "PARTIAL" else "FILLED")
            elif matches:
                incoming = sum(d.volume for d in matches if d.entry == 0)
                outgoing = sum(d.volume for d in deals if d.entry == 1 and any(d.position_id == m.position_id for m in matches))
                if incoming > 0 and outgoing >= incoming - 1e-8:
                    self.journal.update(row["key"], "CLOSED")
                else:
                    return "UNRESOLVED_BROKER_STATE"
            else:
                return "UNRESOLVED_BROKER_STATE"
        return None

    def _filling(self, symbol):
        info = self.broker.symbol_info(symbol)
        mask = int(getattr(info, "filling_mode", 0)) if info else 0
        if mask & 1: return 0  # FOK
        if mask & 2: return 1  # IOC; partial fills are journalled, never retried
        raise RuntimeError("no supported protective-entry filling policy")

    def _close(self, position, snapshot, key, reason):
        if self._scope(snapshot, execute=True):
            return self._result("BLOCKED", blocker="EXIT_PERMISSION", protective_stop_preserved=True)
        self.journal.update(key, "CLOSING")
        request = {"action": 1, "position": position.ticket, "symbol": position.symbol,
                   "volume": position.volume, "type": 1 if position.type == 0 else 0,
                   "price": snapshot.quote.bid if position.type == 0 else snapshot.quote.ask,
                   "deviation": 10, "magic": position.magic, "comment": "xau-demo-exit",
                   "type_time": 0, "type_filling": self._filling(position.symbol)}
        self.journal.event("close_attempt", {"ticket": position.ticket, "reason": reason})
        try:
            result = self.broker.order_send(request)
        except Exception:
            result = None
        remaining = self.broker.positions_get()
        if result is None or remaining is None or any(p.ticket == position.ticket for p in remaining):
            return self._result("UNKNOWN", blocker="CLOSE_REQUIRES_RECONCILIATION", protective_stop_preserved=True)
        status = "CLOSED_RISK" if reason == "fill_exceeds_budget" else "CLOSED"
        self.journal.update(key, status)
        return self._result(status, reason=reason)

    def cycle(self, *, execute: bool = False, allow_entries: bool = True, force_exit: bool = False):
        now = self.now_fn()
        snapshot = self.snapshot_fn()
        blocker = self._scope(snapshot, execute=execute)
        if blocker: return self._result("BLOCKED", blocker=blocker)
        positions, orders, deals = self.broker.positions_get(), self.broker.orders_get(), self._history(now)
        if positions is None or orders is None or deals is None:
            return self._result("BLOCKED", blocker="BROKER_STATE_UNAVAILABLE")
        state = self._state(snapshot, deals, now)
        blocker = self._reconcile(positions, deals, snapshot)
        if isinstance(blocker,dict):
            if execute:
                return self._close(blocker["position"],snapshot,blocker["key"],"fill_exceeds_budget")
            return self._result("BLOCKED",blocker="RECONCILED_FILL_EXCEEDS_BUDGET")
        if blocker: return self._result("BLOCKED", blocker=blocker)
        for p in positions:
            row = next((r for r in self.journal.intents() if r["magic"] == p.magic and p.symbol == self.config.symbol_map["XAUUSD"]), None)
            if row and execute:
                opened = datetime.fromisoformat(row["created"])
                from zoneinfo import ZoneInfo
                local = now.astimezone(ZoneInfo("America/New_York"))
                rollover = local.replace(hour=17, minute=0, second=0, microsecond=0)
                if force_exit or now-opened >= timedelta(hours=4) or timedelta(0) <= rollover-local <= timedelta(minutes=15):
                    return self._close(p, snapshot, row["key"], "time_or_rollover_exit")
        if positions or orders:
            return self._result("WAIT", reason="existing exposure; no new entries")
        if not allow_entries or session_blocker(now):
            return self._result("BLOCKED", blocker=session_blocker(now) or "SESSION_ENTRY_CUTOFF")
        if (self.journal.directory / "PAUSE").exists():
            return self._result("BLOCKED", blocker="ENTRIES_PAUSED")
        decision = self.decide_fn(snapshot, self.config, now=now, risk_state=state)
        if decision.action not in {Action.BUY, Action.SELL}:
            return self._result(decision.action.value, decision=decision.model_dump(mode="json"))
        if not execute:
            return self._result("OBSERVING", decision=decision.model_dump(mode="json"))
        candidate = decision.candidate
        if candidate is None or candidate.expiry <= now or decision.created_at < now-timedelta(seconds=5):
            return self._result("BLOCKED", blocker="DECISION_EXPIRED")
        fresh = self.snapshot_fn()
        if self._scope(fresh, execute=True):
            return self._result("BLOCKED", blocker="DEMO_ACCOUNT_SCOPE")
        second = self.decide_fn(fresh, self.config, now=self.now_fn(), risk_state=state)
        if (second.action != decision.action or second.candidate is None
            or second.candidate.candidate_id != candidate.candidate_id
            or abs(second.candidate.entry-candidate.entry) > 0.25*candidate.atr):
            return self._result("BLOCKED", blocker="DECISION_CHANGED")
        candidate, snapshot = second.candidate, fresh
        spec = snapshot.symbol_spec
        volume = float(spec.volume_min)
        if second.lots is None or spec.volume_min > second.lots:
            return self._result("BLOCKED", blocker="MIN_LOT_EXCEEDS_BUDGET")
        action = 0 if second.action is Action.BUY else 1
        step = spec.tick_size
        stop = float((Decimal(str(candidate.stop))/step).to_integral_value(rounding=ROUND_FLOOR if action==0 else ROUND_CEILING)*step)
        target = float((Decimal(str(candidate.target))/step).to_integral_value(rounding=ROUND_FLOOR if action==0 else ROUND_CEILING)*step)
        entry = candidate.entry
        loss = self.broker.order_calc_profit(action, candidate.symbol, volume, entry, stop)
        margin = self.broker.order_calc_margin(action, candidate.symbol, volume, entry)
        # Conservative demo cost reserve: $10/lot round-trip commission in
        # account currency plus ten adverse ticks. These are assumptions,
        # retained in the journal and compared with actual broker charges.
        costs = 10*volume + float(spec.tick_value)*volume*10
        budget = min(snapshot.account.equity*self.config.risk.planned_risk_per_trade,
                     max(0, snapshot.account.equity*self.config.risk.broker_day_loss_halt-state.realized_loss),
                     float(self.config.risk.cash_ceiling_usd))
        if loss is None or margin is None or not all(math.isfinite(x) for x in (loss, margin)):
            return self._result("BLOCKED", blocker="BROKER_CALCULATION_UNAVAILABLE")
        risk = max(0, -loss)+costs
        if risk > budget or margin > snapshot.account.margin_free*self.config.risk.free_margin_reserve:
            return self._result("BLOCKED", blocker="BROKER_MIN_LOT_BUDGET", planned_risk=risk, budget=budget)
        if not (stop < snapshot.quote.bid < target if action == 0 else target < snapshot.quote.ask < stop):
            return self._result("BLOCKED", blocker="STOP_GEOMETRY")
        magic = self.journal.claim(second, volume=volume, risk=risk, budget=budget)
        if magic is None:
            return self._result("BLOCKED", blocker="SIGNAL_ALREADY_ATTEMPTED")
        request = {"action": 1, "symbol": candidate.symbol, "volume": volume, "type": action,
                   "price": entry, "sl": stop, "tp": target, "deviation": 10, "magic": magic,
                   "comment": "xau-demo-r1", "type_time": 0, "type_filling": self._filling(candidate.symbol)}
        check = self.broker.order_check(request)
        if check is None or check.retcode != 0:
            self.journal.update(candidate.candidate_id, "REJECTED")
            return self._result("REJECTED", blocker="ORDER_CHECK_FAILED", retcode=getattr(check,"retcode",None))
        final_snapshot = self.snapshot_fn()
        final_price = final_snapshot.quote.ask if action==0 else final_snapshot.quote.bid
        final_loss = self.broker.order_calc_profit(action, candidate.symbol, volume, final_price, stop)
        changed_bars = any(
            snapshot.bars.get(tf) and final_snapshot.bars.get(tf)
            and snapshot.bars[tf][-1].time != final_snapshot.bars[tf][-1].time
            for tf in ("M15", "H1")
        )
        if (self._scope(final_snapshot, execute=True) or (self.journal.directory/"PAUSE").exists()
            or self.broker.positions_get() != () or self.broker.orders_get() != ()
            or candidate.expiry <= self.now_fn() or session_blocker(self.now_fn()) or changed_bars
            or final_snapshot.account.equity != snapshot.account.equity
            or final_snapshot.account.balance != snapshot.account.balance
            or abs(final_price-entry) > float(spec.tick_size)*10
            or final_loss is None or not math.isfinite(final_loss) or max(0,-final_loss)+costs > budget):
            self.journal.update(candidate.candidate_id, "REJECTED")
            return self._result("BLOCKED", blocker="BROKER_STATE_CHANGED")
        if final_price != entry:
            request["price"] = final_price
            checked = self.broker.order_check(request)
            if checked is None or checked.retcode != 0 or self._scope(final_snapshot, execute=True):
                self.journal.update(candidate.candidate_id, "REJECTED")
                return self._result("REJECTED", blocker="REFRESHED_ORDER_CHECK_FAILED")
        self.journal.event("send_attempt", {"request": request, "cash_budget": budget, "planned_risk": risk, "cost_reserve": costs})
        try:
            result = self.broker.order_send(request)
        except Exception:
            result = None
        if result is None or result.retcode in {10008,10012}:
            self.journal.update(candidate.candidate_id, "UNKNOWN")
            return self._result("UNKNOWN", blocker="SEND_REQUIRES_RECONCILIATION")
        if result.retcode not in {10009,10010}:
            self.journal.update(candidate.candidate_id, "REJECTED")
            return self._result("REJECTED", retcode=result.retcode)
        status = "PARTIAL" if result.retcode == 10010 else "FILLED"
        self.journal.update(candidate.candidate_id, status, order=result.order, deal=result.deal)
        actual = self.broker.positions_get()
        owned = [p for p in (actual or ()) if p.magic == magic and p.symbol == candidate.symbol]
        if actual is None or not owned:
            return self._result("UNKNOWN", blocker="FILL_PROTECTION_NOT_CONFIRMED")
        for p in owned:
            if p.sl <= 0 or p.tp <= 0:
                return self._close(p, self.snapshot_fn(), candidate.candidate_id, "fill_exceeds_budget")
            actual_loss = self.broker.order_calc_profit(action,p.symbol,p.volume,p.price_open,p.sl)
            if actual_loss is None or max(0,-actual_loss)+costs > budget:
                return self._close(p, self.snapshot_fn(), candidate.candidate_id, "fill_exceeds_budget")
        return self._result(status, order_ticket=result.order, deal_ticket=result.deal, planned_risk=risk, cash_budget=budget)


def read_results(directory: Path):
    path = Path(directory) / "journal.sqlite3"
    if not path.exists():
        return {"ok": True, "label": "PROSPECTIVE DEMO", "closed_trades": 0,
                "detail": "No prospective demo trades recorded. No demonstrated edge."}
    with sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=3) as db:
        deals = [json.loads(r[0]) for r in db.execute("SELECT payload FROM deals")]
        first = db.execute("SELECT MIN(at) FROM events").fetchone()[0]
        cycles = db.execute("SELECT COUNT(*) FROM events WHERE kind='cycle'").fetchone()[0]
    grouped = {}
    for d in deals:
        g = grouped.setdefault(d["position_id"], {"in":0,"out":0,"net":0})
        if d["entry"] == 0: g["in"] += d["volume"]
        if d["entry"] == 1: g["out"] += d["volume"]
        g["net"] += sum(d[k] for k in ("profit","commission","swap","fee"))
    closed = [g["net"] for g in grouped.values() if g["in"] > 0 and g["out"] >= g["in"]-1e-8]
    latest_path = Path(directory) / "latest.json"
    latest = json.loads(latest_path.read_text(encoding="utf-8")) if latest_path.exists() else None
    return {"ok": True, "label": "PROSPECTIVE DEMO — broker deals only", "started_at_utc":first,
            "observation_cycles":cycles, "closed_trades":len(closed), "net_after_costs":sum(closed),
            "wins":sum(x>0 for x in closed), "losses":sum(x<0 for x in closed),
            "runner_status": {k:v for k,v in latest.items() if k!="results"} if latest else None,
            "detail":"No consistency claim. Review at least 8 weeks AND 100 filled demo trades, plus the research gates."}
