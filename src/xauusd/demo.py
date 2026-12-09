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
from xauusd.domain import AccountMode, Action, EntryType
from xauusd.promotion import StrategyNotPromotedError, require_promotion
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
        operating = str(getattr(self.config, "operating_mode", "RESEARCH"))
        activated = bool(getattr(self.config, "demo_research_owner_activated", False))
        result = {
            "status": status,
            "account_mode": "demo",
            "operating_mode": operating,
            # Exploratory demo trading is a separate evidence stream from formal
            # prospective validation; results are never merged or relabelled.
            "evidence_stream": "EXPLORATORY_DEMO" if operating == "DEMO_RESEARCH" and activated else "RESEARCH",
            **values,
        }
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

    def _candidate_expiry(self, row):
        try:
            payload = json.loads(row["decision"])
            cand = payload.get("candidate") or {}
            raw = cand.get("expiry")
            return datetime.fromisoformat(raw) if raw else None
        except Exception:
            return None

    def _reconcile(self, positions, deals, snapshot, orders=()):
        orders = tuple(orders or ())
        for row in self.journal.intents():
            if row["status"] in {"REJECTED", "CLOSED", "CLOSED_RISK", "CANCELLED", "EXPIRED"}:
                continue
            owned = [p for p in positions if p.magic == row["magic"] and p.symbol == self.config.symbol_map["XAUUSD"]]
            pending = [o for o in orders if getattr(o, "magic", None) == row["magic"] and getattr(o, "symbol", None) == self.config.symbol_map["XAUUSD"]]
            matches = [d for d in deals if d.magic == row["magic"] and d.symbol == self.config.symbol_map["XAUUSD"]]
            if pending and not owned:
                # Runaway invalidation: the setup this order was written for no
                # longer exists if price has moved decisively away without
                # triggering it. Cancel rather than rest until expiry hoping for
                # a retracement that may never come.
                if self._pending_runaway(row, snapshot):
                    return {"cancel_order": pending[0], "key": row["key"],
                            "reason": "runaway_invalidation",
                            "blocker": "PENDING_RUNAWAY"}
                expiry = self._candidate_expiry(row)
                if expiry is not None and snapshot.snapshot_at >= expiry:
                    return {"cancel_order": pending[0], "key": row["key"],
                            "reason": "expired_pending",
                            "blocker": "PENDING_EXPIRED"}
                # A resting native pending order: healthy, but it is working
                # exposure - no new entries until it fills, expires or is cancelled.
                if row["status"] != "PENDING_ACTIVE":
                    self.journal.update(row["key"], "PENDING_ACTIVE", order=getattr(pending[0], "ticket", None))
                continue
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
                if row["status"] in {"PENDING_ACTIVE", "PENDING_SUBMITTING", "VIRTUAL_PENDING", "VIRTUAL_TRIGGERED"}:
                    expiry = self._candidate_expiry(row)
                    if expiry is not None and snapshot.snapshot_at >= expiry:
                        self.journal.update(row["key"], "EXPIRED")
                        continue
                    if row["status"] == "VIRTUAL_PENDING":
                        continue
                return "UNRESOLVED_BROKER_STATE"
        return None

    def _cancel_order(self, order, snapshot, key, reason="operator_cancel"):
        """Cancel one resting pending order and verify it is gone."""
        if self._scope(snapshot, execute=True):
            return self._result("BLOCKED", blocker="EXIT_PERMISSION", protective_stop_preserved=True)
        request = {"action": 8, "order": order.ticket, "symbol": order.symbol, "magic": order.magic}
        self.journal.event("cancel_attempt", {"ticket": order.ticket, "reason": reason})
        try:
            result = self.broker.order_send(request)
        except Exception:
            result = None
        remaining = self.broker.orders_get()
        if result is None or remaining is None or any(getattr(o, "ticket", None) == order.ticket for o in remaining):
            return self._result("UNKNOWN", blocker="CANCEL_REQUIRES_RECONCILIATION", protective_stop_preserved=True)
        self.journal.update(key, "CANCELLED")
        return self._result("CANCELLED", reason=reason, ticket=order.ticket)

    def cancel_pending(self, key: str):
        """Operator cancellation for one journalled pending intent."""
        snapshot = self.snapshot_fn()
        orders = self.broker.orders_get()
        if orders is None:
            return self._result("BLOCKED", blocker="BROKER_STATE_UNAVAILABLE")
        row = next((r for r in self.journal.intents() if r["key"] == key), None)
        if row is None:
            return self._result("BLOCKED", blocker="UNKNOWN_INTENT")
        order = next((o for o in orders if getattr(o, "magic", None) == row["magic"]), None)
        if order is None:
            if row["status"] in {"VIRTUAL_PENDING", "VIRTUAL_TRIGGERED"}:
                self.journal.update(key, "CANCELLED")
                return self._result("CANCELLED", reason="virtual_cancel", ticket=row["order_ticket"])
            return self._result("BLOCKED", blocker="PENDING_ORDER_NOT_FOUND")
        return self._cancel_order(order, snapshot, key)

    def _filling(self, symbol):
        info = self.broker.symbol_info(symbol)
        mask = int(getattr(info, "filling_mode", 0)) if info else 0
        if mask & 1: return 0  # FOK
        if mask & 2: return 1  # IOC; partial fills are journalled, never retried
        raise RuntimeError("no supported protective-entry filling policy")

    @staticmethod
    def _snapshot_atr(snapshot) -> float:
        bars = list(snapshot.bars.get("M15", []))
        if len(bars) < 2:
            return 0.0
        ranges = [
            max(bars[i].high, bars[i - 1].close) - min(bars[i].low, bars[i - 1].close)
            for i in range(max(1, len(bars) - 14), len(bars))
        ]
        return sum(ranges) / len(ranges) if ranges else 0.0

    def _modify_stop(self, position, snapshot, key, new_stop):
        if self._scope(snapshot, execute=True):
            return self._result("BLOCKED", blocker="EXIT_PERMISSION", protective_stop_preserved=True)
        request = {"action": 6, "position": position.ticket, "symbol": position.symbol,
                   "sl": float(new_stop), "tp": float(position.tp), "magic": position.magic}
        self.journal.event("modify_attempt", {"ticket": position.ticket, "new_stop": float(new_stop)})
        try:
            result = self.broker.order_send(request)
        except Exception:
            result = None
        if result is None or getattr(result, "retcode", None) not in {10009, 10010}:
            return self._result("UNKNOWN", blocker="MODIFY_REQUIRES_RECONCILIATION", protective_stop_preserved=True)
        return self._result("MODIFIED", ticket=position.ticket, new_stop=float(new_stop))

    def _manage_sniper_position(self, position, snapshot, row):
        """Evaluate the exit policy for one bot-managed position.

        Returns a result dict when an action was taken (close/modify/partial),
        or None when the correct action is to hold. Broker-side SL/TP always
        remain in force independently of this evaluation.
        """
        from xauusd.exits import ExitConfig, ExitAction, PositionExitState, evaluate_exit
        from xauusd.domain import ensure_utc

        try:
            payload = json.loads(row["decision"])
            cand = payload.get("candidate") or {}
        except Exception:
            cand = {}
        side = "BUY" if position.type == 0 else "SELL"
        entry = float(position.price_open)
        initial_stop = float(cand.get("stop") or position.sl)
        target = float(position.tp or cand.get("target") or entry)
        try:
            opened_at = datetime.fromtimestamp(int(position.time), tz=UTC)
        except Exception:
            opened_at = snapshot.snapshot_at
        cvu = float(snapshot.symbol_spec.tick_value / snapshot.symbol_spec.tick_size) if snapshot.symbol_spec.tick_size else 100.0
        meta_key = f"exit_state:{position.ticket}"
        stored = self.journal.get_meta(meta_key)
        if stored:
            try:
                state = PositionExitState.model_validate(stored)
            except Exception:
                state = None
        else:
            state = None
        if state is None:
            state = PositionExitState(
                ticket=int(position.ticket), side=side, entry=entry,
                initial_stop=initial_stop, stop=float(position.sl or initial_stop),
                target=target, lots=Decimal(str(position.volume)),
                initial_risk=abs(entry - initial_stop) * cvu * float(position.volume),
                opened_at=opened_at,
            )
        price = float(snapshot.quote.bid if side == "BUY" else snapshot.quote.ask)
        state = state.update(price=price, cvu=cvu)
        self.journal.set_meta(meta_key, state.model_dump(mode="json"))
        atr = self._snapshot_atr(snapshot)
        decision = evaluate_exit(
            state, price=price, cvu=cvu,
            config=ExitConfig(partial_targets=[]),
            atr=atr if atr > 0 else abs(entry - initial_stop),
            now=snapshot.snapshot_at,
            cost_price_units=float(snapshot.quote.ask - snapshot.quote.bid),
        )
        self.journal.event("exit_evaluation", {"ticket": position.ticket, "action": decision.action.value, "reasons": decision.reasons})
        if decision.action in (ExitAction.CLOSE_POSITION, ExitAction.CLOSE_TRADING_BASKET, ExitAction.EMERGENCY_EXIT):
            return self._close(position, snapshot, row["key"], "exit_policy")
        if decision.action is ExitAction.MOVE_STOP_LOSS and decision.new_stop:
            return self._modify_stop(position, snapshot, row["key"], decision.new_stop)
        return None

    def _pending_runaway(self, row, snapshot) -> bool:
        """True when price has run decisively away from a resting pending order.

        A resting pending order is a hypothesis with a shelf life. If price has
        moved decisively away from the entry without triggering it, the setup the
        order was written for no longer exists, and leaving it resting hopes for
        a retracement the chart may never give. That is exactly how order
        #644128937 sat on 2026-12-08: price ran to 3801 and never pulled back to
        the resting buy stop, which was only removed at expiry.

        Direction matters by entry type:
        - a STOP entry rests *through* the market, so price running away means it
          collapsed (buy stop) or spiked (sell stop) past the entry;
        - a LIMIT entry rests for a pullback, so price running away means it
          rallied past (buy limit) or sold off past (sell limit) the entry.

        The threshold is in ATR units so it scales with volatility, and a
        malformed row is never treated as a cancellation trigger.
        """
        try:
            cand = json.loads(row["decision"]).get("candidate") or {}
        except Exception:
            return False

        side = str(cand.get("side") or "").upper()
        entry = float(cand.get("entry") or 0.0)
        atr = float(cand.get("atr") or 0.0)
        etype = str(cand.get("entry_type") or "")
        if entry <= 0 or side not in ("BUY", "SELL"):
            return False
        if etype not in ("LIMIT", "STOP"):
            return False  # a market order has no resting level to run away from
        if atr <= 0:
            atr = max(self._snapshot_atr(snapshot), entry * 0.002)

        bid = float(snapshot.quote.bid)
        ask = float(snapshot.quote.ask)
        if etype == "LIMIT":
            # A buy limit wants price to fall to it; a sell limit wants a rise.
            move = (bid - entry) if side == "BUY" else (entry - ask)
        else:
            # A buy stop wants price to rise to it; a sell stop wants a fall.
            move = (entry - bid) if side == "BUY" else (ask - entry)
        return move > 0.75 * atr

    def _promotion_gate(self, candidate) -> "str | None":
        """Fail closed unless the strategy has ELIGIBLE promotion evidence.

        This gate was defined in ``promotion.py`` but never called from the
        cycle loop, which is how ``--execute-demo`` came to accept a strategy
        whose own replay reports REJECTED. The journal even recorded
        ``eligibility_state: SHADOW_ELIGIBLE`` on a session that executed.

        Demo experimentation is not a licence to trade on an unmeasured edge:
        ANALYSIS says a signal exists, PROMOTION says it has been validated, and
        those are different questions.
        """
        from xauusd.promotion import require_promotion

        cfg = self.config
        if getattr(cfg, "operating_mode", "RESEARCH") != "DEMO_RESEARCH":
            # Outside DEMO_RESEARCH the existing mode gate already decides.
            return None
        try:
            require_promotion(cfg)
        except StrategyNotPromotedError as exc:
            return str(exc)
        return None

    def _demo_research_blocker(self, candidate):
        """Experimental-demo eligibility for one candidate (DEMO_RESEARCH only)."""
        cfg = self.config
        if getattr(cfg, "operating_mode", "RESEARCH") != "DEMO_RESEARCH":
            return None
        if not getattr(cfg, "demo_research_owner_activated", False):
            return "DEMO_RESEARCH_NOT_ACTIVATED"
        if not candidate.stop or candidate.stop == candidate.entry:
            return "NO_PROTECTIVE_STOP"
        allowed = list(getattr(cfg, "experimental_strategies", []) or [])
        version = str(candidate.strategy_version)
        def _matches(name: str) -> bool:
            return version == name or version.startswith(name + "-") or name.startswith(version)
        if allowed and not any(_matches(name) for name in allowed):
            # The frozen baseline is always permitted when it is the configured
            # single strategy, even if the experimental list is empty.
            if not _matches(str(cfg.strategy_version)):
                return "STRATEGY_NOT_ENABLED_FOR_DEMO_RESEARCH"
        if candidate.entry_type is not EntryType.MARKET:
            if not getattr(cfg, "allow_pending_orders", False) and not getattr(cfg, "allow_virtual_pending_orders", False):
                return "PENDING_DISABLED"
        return None

    def _virtual_triggered(self, row, snapshot) -> bool:
        try:
            cand = (json.loads(row["decision"]).get("candidate") or {})
        except Exception:
            return False
        side = cand.get("side")
        entry = float(cand.get("entry") or 0.0)
        etype = str(cand.get("entry_type") or "")
        if entry <= 0:
            return False
        if etype == "LIMIT":
            return snapshot.quote.bid <= entry if side == "BUY" else snapshot.quote.ask >= entry
        if etype == "STOP":
            return snapshot.quote.ask >= entry if side == "BUY" else snapshot.quote.bid <= entry
        return False

    def _pyramiding_allows(self, positions, snapshot, decision, state):
        """Gate an additional entry through the pyramiding engine (never avg-down)."""
        from xauusd.pyramiding import (
            Campaign, ExpansionContext, PositionEntry, PyramidingConfig, PyramidingMode, evaluate_expansion,
        )

        account_info = self.broker.account_info()
        # On a netting account the broker collapses same-symbol entries into one
        # position, so independent campaign entries cannot be represented safely.
        if account_info is not None and int(getattr(account_info, "margin_mode", 3) or 3) == 2:
            return False, ["NETTING_ACCOUNT: pyramiding requires a hedging account or increase-only handling"]
        candidate = decision.candidate
        if candidate is None:
            return False, ["no candidate"]
        entries = []
        for p in positions:
            row = next((r for r in self.journal.intents() if r["magic"] == p.magic), None)
            try:
                opened_at = datetime.fromtimestamp(int(p.time), tz=UTC)
            except Exception:
                opened_at = snapshot.snapshot_at
            loss = self.broker.order_calc_profit(p.type, p.symbol, p.volume, p.price_open, p.sl) if p.sl else None
            risk_amount = max(0.0, -loss) if loss is not None else abs(float(p.price_open) - float(p.sl)) * 100.0 * float(p.volume)
            entries.append(PositionEntry(
                ticket=int(p.ticket), side="BUY" if p.type == 0 else "SELL",
                entry=float(p.price_open), stop=float(p.sl), lots=float(p.volume),
                risk_amount=risk_amount, opened_at=opened_at,
                signal_id=row["key"] if row else str(p.ticket),
                strategy=(candidate.strategy_version if row is None else str((json.loads(row["decision"]).get("candidate") or {}).get("strategy_version") or candidate.strategy_version)),
            ))
        if len({e.side for e in entries}) != 1:
            return False, ["campaign positions are not all the same side; hedging is prohibited"]
        side = entries[0].side
        if candidate.side.value != side:
            return False, ["candidate side differs from the open campaign side"]
        cvu = float(snapshot.symbol_spec.tick_value / snapshot.symbol_spec.tick_size) if snapshot.symbol_spec.tick_size else 100.0
        initial_risk = sum(e.risk_amount for e in entries)
        campaign = Campaign(
            campaign_id=f"campaign-{side}", symbol=snapshot.symbol, side=side,
            positions=entries, contract_value_per_unit=cvu, initial_risk=initial_risk,
        )
        price = float(snapshot.quote.ask if side == "BUY" else snapshot.quote.bid)
        margin_required = self.broker.order_calc_margin(
            0 if side == "BUY" else 1, snapshot.symbol, float(snapshot.symbol_spec.volume_min), candidate.entry
        ) or 0.0
        last_opened = max(e.opened_at for e in entries)
        fresh = candidate.signal_bar_time is not None and candidate.signal_bar_time > last_opened
        blockers = " ".join(decision.blockers).upper()
        ctx = ExpansionContext(
            price=price, equity=float(snapshot.account.equity),
            free_margin=float(snapshot.account.margin_free), margin_required=float(margin_required),
            fresh_confirmation=fresh,
            regime_ok="EVENT_BLOCK" not in blockers,
            spread_ok="SPREAD" not in blockers,
            event_ok="EVENT_BLOCK" not in blockers,
            entries_for_signal=0, side=side,
        )
        outcome = evaluate_expansion(
            campaign, ctx, PyramidingConfig(enabled=True, mode=PyramidingMode.STANDARD)
        )
        if not outcome.allowed:
            return False, outcome.reasons
        # Aggregate open-risk cap on top of the campaign gate.
        new_risk = float(decision.cash_risk or 0.0)
        if initial_risk + new_risk > float(snapshot.account.equity) * float(self.config.risk.aggregate_open_risk):
            return False, ["aggregate open risk would exceed the configured cap"]
        return True, outcome.reasons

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
        blocker = self._reconcile(positions, deals, snapshot, orders)
        if isinstance(blocker,dict) and "cancel_order" in blocker:
            reason = blocker.get("reason", "expired_pending")
            if execute:
                return self._cancel_order(blocker["cancel_order"], snapshot, blocker["key"], reason)
            return self._result("BLOCKED", blocker=blocker.get("blocker", "PENDING_EXPIRED"))
        if isinstance(blocker,dict):
            if execute:
                return self._close(blocker["position"],snapshot,blocker["key"],"fill_exceeds_budget")
            return self._result("BLOCKED",blocker="RECONCILED_FILL_EXCEEDS_BUDGET")
        if blocker: return self._result("BLOCKED", blocker=blocker)
        # Virtual pending triggers are surfaced for operator confirmation; they
        # never convert to a market order automatically.
        for row in self.journal.intents():
            if row["status"] == "VIRTUAL_PENDING" and self._virtual_triggered(row, snapshot):
                self.journal.update(row["key"], "VIRTUAL_TRIGGERED")
                self.journal.event("virtual_triggered", {"key": row["key"]})
                return self._result("VIRTUAL_TRIGGERED", key=row["key"], reason="virtual pending level reached; manual confirmation required")
        expansion_approved = False
        for p in positions:
            row = next((r for r in self.journal.intents() if r["magic"] == p.magic and p.symbol == self.config.symbol_map["XAUUSD"]), None)
            if row and execute:
                if getattr(self.config, "allow_sniper_runners", False):
                    managed = self._manage_sniper_position(p, snapshot, row)
                    if managed:
                        return managed
                    continue
                opened = datetime.fromisoformat(row["created"])
                from zoneinfo import ZoneInfo
                local = now.astimezone(ZoneInfo("America/New_York"))
                rollover = local.replace(hour=17, minute=0, second=0, microsecond=0)
                if force_exit or now-opened >= timedelta(hours=4) or timedelta(0) <= rollover-local <= timedelta(minutes=15):
                    return self._close(p, snapshot, row["key"], "time_or_rollover_exit")
        if orders:
            return self._result("WAIT", reason="pending order active; no new entries")
        if positions and not getattr(self.config, "allow_pyramiding", False):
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
        # Promotion gate: analysis says a signal exists, promotion says it has
        # been validated. This was defined in promotion.py but never called,
        # which is how a REJECTED strategy came to execute.
        promotion_blocker = self._promotion_gate(candidate)
        if promotion_blocker:
            return self._result("BLOCKED", blocker=promotion_blocker)
        research_blocker = self._demo_research_blocker(candidate)
        if research_blocker:
            return self._result("BLOCKED", blocker=research_blocker)
        if positions:
            allowed, reasons = self._pyramiding_allows(positions, snapshot, decision, state)
            if not allowed:
                return self._result("BLOCKED", blocker="PYRAMIDING_DENIED", reasons=reasons)
            expansion_approved = True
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
        if candidate.entry_type is not EntryType.MARKET:
            entry = float((Decimal(str(candidate.entry))/step).to_integral_value(rounding=ROUND_FLOOR if action==0 else ROUND_CEILING)*step)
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
        if candidate.entry_type is EntryType.MARKET:
            geometry_ok = stop < snapshot.quote.bid < target if action == 0 else target < snapshot.quote.ask < stop
        else:
            geometry_ok = stop < entry < target if action == 0 else target < entry < stop
        if not geometry_ok:
            return self._result("BLOCKED", blocker="STOP_GEOMETRY")
        magic = self.journal.claim(second, volume=volume, risk=risk, budget=budget)
        if magic is None:
            return self._result("BLOCKED", blocker="SIGNAL_ALREADY_ATTEMPTED")
        if candidate.entry_type is not EntryType.MARKET:
            if not getattr(self.config, "allow_pending_orders", False):
                self.journal.update(candidate.candidate_id, "VIRTUAL_PENDING")
                return self._result("VIRTUAL_PENDING", candidate_id=candidate.candidate_id, planned_risk=risk, cash_budget=budget)
            pending_types = {
                (True, EntryType.LIMIT): 2, (False, EntryType.LIMIT): 3,
                (True, EntryType.STOP): 4, (False, EntryType.STOP): 5,
            }
            order_type = pending_types[(action == 0, candidate.entry_type)]
            # MT5 interprets the expiration epoch in broker server time, not
            # UTC (verified live: retcode 10022 "Invalid expiration" for a UTC
            # epoch one hour ahead, accepted at +3h). Shift by the configured
            # broker clock offset so the intended UTC expiry is what lands.
            expiration_epoch = int(candidate.expiry.timestamp()) + int(
                self.config.broker_timestamp_offset_minutes * 60
            )
            request = {"action": 5, "symbol": candidate.symbol, "volume": volume, "type": order_type,
                       "price": entry, "sl": stop, "tp": target, "magic": magic,
                       "comment": "xau-demo-pending", "type_time": 2,
                       "expiration": expiration_epoch}
            check = self.broker.order_check(request)
            if check is None or check.retcode != 0:
                self.journal.update(candidate.candidate_id, "REJECTED")
                return self._result("REJECTED", blocker="ORDER_CHECK_FAILED", retcode=getattr(check,"retcode",None))
            final_snapshot = self.snapshot_fn()
            changed_bars = any(
                snapshot.bars.get(tf) and final_snapshot.bars.get(tf)
                and snapshot.bars[tf][-1].time != final_snapshot.bars[tf][-1].time
                for tf in ("M15", "H1")
            )
            if (self._scope(final_snapshot, execute=True) or (self.journal.directory/"PAUSE").exists()
                or (not expansion_approved and self.broker.positions_get() != ()) or self.broker.orders_get() != ()
                or candidate.expiry <= self.now_fn() or session_blocker(self.now_fn()) or changed_bars
                or final_snapshot.account.equity != snapshot.account.equity
                or final_snapshot.account.balance != snapshot.account.balance):
                self.journal.update(candidate.candidate_id, "REJECTED")
                return self._result("BLOCKED", blocker="BROKER_STATE_CHANGED")
            self.journal.event("send_attempt", {"request": request, "cash_budget": budget, "planned_risk": risk, "cost_reserve": costs, "kind": "pending"})
            try:
                result = self.broker.order_send(request)
            except Exception:
                result = None
            if result is None or result.retcode in {10008, 10012}:
                self.journal.update(candidate.candidate_id, "UNKNOWN")
                return self._result("UNKNOWN", blocker="SEND_REQUIRES_RECONCILIATION")
            if result.retcode not in {10009, 10010}:
                self.journal.update(candidate.candidate_id, "REJECTED")
                return self._result("REJECTED", retcode=result.retcode)
            resting = self.broker.orders_get()
            owned_orders = [o for o in (resting or ()) if getattr(o, "magic", None) == magic]
            actual = self.broker.positions_get()
            owned = [p for p in (actual or ()) if p.magic == magic and p.symbol == candidate.symbol]
            if owned:
                status = "PARTIAL" if result.retcode == 10010 else "FILLED"
                self.journal.update(candidate.candidate_id, status, order=result.order, deal=getattr(result, "deal", 0))
                for p in owned:
                    if p.sl <= 0 or p.tp <= 0:
                        return self._close(p, self.snapshot_fn(), candidate.candidate_id, "fill_exceeds_budget")
                    actual_loss = self.broker.order_calc_profit(action, p.symbol, p.volume, p.price_open, p.sl)
                    if actual_loss is None or max(0, -actual_loss) + costs > budget:
                        return self._close(p, self.snapshot_fn(), candidate.candidate_id, "fill_exceeds_budget")
                return self._result(status, order_ticket=result.order, deal_ticket=getattr(result, "deal", 0), planned_risk=risk, cash_budget=budget)
            if owned_orders:
                self.journal.update(candidate.candidate_id, "PENDING_ACTIVE", order=getattr(result, "order", owned_orders[0].ticket))
                return self._result("PENDING_ACTIVE", order_ticket=getattr(result, "order", owned_orders[0].ticket), planned_risk=risk, cash_budget=budget)
            self.journal.update(candidate.candidate_id, "UNKNOWN")
            return self._result("UNKNOWN", blocker="PENDING_NOT_CONFIRMED")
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
            or (not expansion_approved and self.broker.positions_get() != ()) or self.broker.orders_get() != ()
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
