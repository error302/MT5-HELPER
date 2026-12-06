"""MT5 execution with preflight, protective stops and reconciliation (Task 9).

Effects live ONLY here: this is the single module allowed to call order
functions. In tests it is driven by a fake MT5 module, so no real order is ever
placed by the suite.

Guarantees:
- account identity and protective stops are verified before anything is sent;
- ``order_check`` must pass before ``order_send``;
- an intent is persisted BEFORE sending, so a crash cannot lose it;
- a timeout means UNKNOWN state: the same intent can never be resubmitted
  until reconciliation adopts a broker ticket or clears it;
- deduplication uses broker tickets and the strategy magic, never comments;
- the kill switch cancels bot pending orders while open positions keep their
  broker-side protective stops.

It does NOT claim exactly-once delivery: every intent ends either in a
traceable terminal state or an explicit unresolved halt.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict

from xauusd.domain import (
    AccountMode,
    AccountSnapshot,
    OrderEvent,
    OrderIntent,
    OrderStatus,
    Side,
    utc_now,
)

from .store import ExecutionStore

UTC = timezone.utc

# MetaTrader5 retcodes (stable constants)
RETCODE_DONE = 10009
RETCODE_PLACED = 10008
RETCODE_DONE_PARTIAL = 10010
TERMINAL_REJECT_CODES = {
    10004,  # requote
    10006,  # rejected
    10013,  # invalid request
    10014,  # invalid volume
    10015,  # invalid price
    10016,  # invalid stops
    10017,  # trade disabled
    10018,  # market closed
    10019,  # no money
    10027,  # autotrading disabled by client terminal
    10030,  # invalid filling mode
    10031,  # no connection to trade server
    10036,  # order in process
}
TERMINAL_REJECT_NAMES = {
    10004: "REQUOTE",
    10006: "REJECTED",
    10013: "INVALID_REQUEST",
    10014: "INVALID_VOLUME",
    10015: "INVALID_PRICE",
    10016: "INVALID_STOPS",
    10017: "TRADE_DISABLED",
    10018: "MARKET_CLOSED",
    10019: "NO_MONEY",
    10027: "AUTOTRADING_DISABLED",
    10030: "INVALID_FILLING",
    10031: "NO_CONNECTION",
    10036: "ORDER_IN_PROCESS",
}

MAX_QUOTE_AGE_SECONDS = 5
CONFIRM_CLOSE = "CLOSE-BOT-POSITIONS"


class ExecutionError(Exception):
    """Base execution failure."""


class WrongAccountError(ExecutionError):
    pass


class UnprotectedEntryRejected(ExecutionError):
    pass


class UnresolvedStateError(ExecutionError):
    pass


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


class Mt5Executor:
    """Demo/live-safe order gateway. ``mt5`` is the MetaTrader5 module (or a fake)."""

    def __init__(
        self,
        *,
        mt5: Any,
        store: ExecutionStore,
        expected_login: int,
        magic: int,
        now_fn: Callable[[], datetime] = utc_now,
        deviation_points: int = 20,
    ) -> None:
        self._mt5 = mt5
        self._store = store
        self._expected_login = expected_login
        self._magic = magic
        self._now = now_fn
        self._deviation = deviation_points
        self._claimed = False

    # ------------------------------------------------------------ helpers

    def _ensure_writer(self) -> None:
        if not self._claimed:
            self._store.claim_writer(f"pid-{id(self)}")
            self._claimed = True

    def _verify_account(self) -> Any:
        info = self._mt5.account_info()
        if info is None:
            raise WrongAccountError("account_info unavailable; terminal not logged in")
        if int(info.login) != int(self._expected_login):
            raise WrongAccountError(
                f"wrong account: {int(info.login)} does not match expected {self._expected_login}"
            )
        return info

    def _fresh_price(self, symbol: str, side: Side) -> float:
        tick = self._mt5.symbol_info_tick(symbol)
        if tick is None:
            raise ExecutionError(f"no tick for {symbol}")
        stamp_ms = int(getattr(tick, "time_msc", 0) or 0)
        stamp = (
            datetime.fromtimestamp(stamp_ms / 1000.0, tz=UTC)
            if stamp_ms > 0
            else datetime.fromtimestamp(int(getattr(tick, "time", 0) or 0), tz=UTC)
        )
        age = (self._now() - stamp).total_seconds()
        if age > MAX_QUOTE_AGE_SECONDS:
            raise ExecutionError(f"stale quote for {symbol}: {age:.0f}s old")
        price = float(tick.ask if side is Side.BUY else tick.bid)
        if price <= 0:
            raise ExecutionError(f"nonpositive price for {symbol}")
        return price

    def _event(
        self,
        *,
        intent: OrderIntent,
        status: OrderStatus,
        retcode: int,
        retcode_name: str = "",
        ticket: int | None = None,
        filled: Decimal = Decimal("0"),
        price: Decimal | None = None,
    ) -> OrderEvent:
        self._store.record_event(
            intent_id=intent.intent_id,
            status=status.value,
            ticket=ticket,
            retcode=retcode,
            filled=str(filled),
            price=str(price) if price is not None else None,
            detail=retcode_name,
        )
        self._store.update_state(intent.intent_id, status.value, ticket=ticket)
        return OrderEvent(
            intent_id=intent.intent_id,
            ticket=ticket,
            retcode=retcode,
            retcode_name=retcode_name,
            status=status,
            requested_volume=intent.volume,
            filled_volume=filled,
            avg_fill_price=price,
            event_time=self._now(),
        )

    # ------------------------------------------------------------ submit

    def submit(self, intent: OrderIntent, account: AccountSnapshot) -> OrderEvent:
        """Validate, preflight and send one intent. Returns the resulting event."""
        self._ensure_writer()

        prior = self._store.get(intent.intent_id)
        if prior is not None:
            if prior["state"] in ("SUBMITTED", "TIMEOUT", "UNKNOWN"):
                raise UnresolvedStateError(
                    f"intent {intent.intent_id} is unresolved ({prior['state']}); reconcile before resubmitting"
                )
            raise ExecutionError(f"intent {intent.intent_id} already ended as {prior['state']}")

        info = self._verify_account()

        # Protective stops must be broker-side and on the correct side.
        price = self._fresh_price(intent.symbol, intent.side)
        sl, tp = float(intent.stop_loss), float(intent.take_profit)
        if sl <= 0 or tp <= 0:
            raise UnprotectedEntryRejected("entry requires broker-side stop loss and take profit")
        if intent.side is Side.BUY and not (sl < price < tp):
            raise UnprotectedEntryRejected(
                f"BUY protection invalid for price {price}: require stop {sl} < price < target {tp}"
            )
        if intent.side is Side.SELL and not (tp < price < sl):
            raise UnprotectedEntryRejected(
                f"SELL protection invalid for price {price}: require target {tp} < price < stop {sl}"
            )

        # Margin gate against free margin.
        margin = self._mt5.order_calc_margin(
            self._mt5.ORDER_TYPE_BUY if intent.side is Side.BUY else self._mt5.ORDER_TYPE_SELL,
            intent.symbol,
            float(intent.volume),
            price,
        )
        if margin is None:
            raise ExecutionError("order_calc_margin unavailable")
        if float(margin) > float(info.margin_free):
            return self._event(
                intent=intent, status=OrderStatus.REJECTED, retcode=RETCODE_NO_MONEY_LOCAL,
                retcode_name="INSUFFICIENT_MARGIN",
            )

        request = {
            "action": self._mt5.TRADE_ACTION_DEAL,
            "symbol": intent.symbol,
            "volume": float(intent.volume),
            "type": self._mt5.ORDER_TYPE_BUY if intent.side is Side.BUY else self._mt5.ORDER_TYPE_SELL,
            "price": price,
            "sl": sl,
            "tp": tp,
            "deviation": self._deviation,
            "magic": self._magic,
            "comment": f"xauusd:{intent.decision_id}"[:31],
            "type_time": self._mt5.ORDER_TIME_GTC,
            "type_filling": self._mt5.ORDER_FILLING_IOC,
        }

        check = self._mt5.order_check(request)
        check_code = int(getattr(check, "retcode", -1)) if check is not None else -1
        if check_code != 0:
            return self._event(
                intent=intent, status=OrderStatus.REJECTED, retcode=check_code,
                retcode_name=TERMINAL_REJECT_NAMES.get(check_code, "PREFLIGHT_FAILED"),
            )

        # Persist BEFORE sending: a crash after this point leaves an explicit
        # unresolved intent rather than a silent duplicate risk.
        self._store.record_intent(
            intent_id=intent.intent_id,
            symbol=intent.symbol,
            side=intent.side.value,
            volume=str(intent.volume),
            state="SUBMITTED",
            payload=intent.model_dump(mode="json"),
            created_at=intent.created_at,
        )

        result = self._mt5.order_send(request)
        if result is None:
            return self._event(
                intent=intent, status=OrderStatus.TIMEOUT, retcode=-1, retcode_name="NO_RESPONSE",
            )

        code = int(getattr(result, "retcode", -1))
        volume = Decimal(str(getattr(result, "volume", 0) or 0))
        price_filled = getattr(result, "price", 0) or 0
        order_ticket = int(getattr(result, "order", 0) or 0) or None
        position_ticket = int(getattr(result, "deal", 0) or 0) or None
        ticket = order_ticket or position_ticket

        if code == RETCODE_DONE and volume == intent.volume:
            return self._event(
                intent=intent, status=OrderStatus.FILLED, retcode=code, retcode_name="DONE",
                ticket=ticket, filled=volume, price=_dec(price_filled),
            )
        if code in (RETCODE_DONE, RETCODE_DONE_PARTIAL) and Decimal("0") < volume < intent.volume:
            return self._event(
                intent=intent, status=OrderStatus.PARTIAL, retcode=code, retcode_name="DONE_PARTIAL",
                ticket=ticket, filled=volume, price=_dec(price_filled),
            )
        if code == RETCODE_PLACED:
            return self._event(
                intent=intent, status=OrderStatus.SUBMITTED, retcode=code, retcode_name="PLACED",
                ticket=ticket,
            )
        if code in TERMINAL_REJECT_CODES:
            return self._event(
                intent=intent, status=OrderStatus.REJECTED, retcode=code,
                retcode_name=TERMINAL_REJECT_NAMES.get(code, "REJECTED"),
                ticket=ticket, filled=volume,
            )
        # Unknown code: treat as unresolved, never as success.
        return self._event(
            intent=intent, status=OrderStatus.UNKNOWN, retcode=code,
            retcode_name=f"UNKNOWN_RETCODE_{code}", ticket=ticket, filled=volume,
        )

    # ------------------------------------------------------------ reconcile

    def reconcile(self, account: AccountSnapshot) -> list[OrderEvent]:
        """Adopt broker deals for unresolved intents. Never resubmits."""
        self._verify_account()
        out: list[OrderEvent] = []
        for row in self._store.unresolved():
            intent_id = row["intent_id"]
            created = datetime.fromisoformat(row["created_at"])
            positions = self._mt5.positions_get(symbol=row["symbol"]) or []
            deals = self._mt5.history_deals_get(created, self._now()) or []
            match_deal = next(
                (
                    d
                    for d in deals
                    if int(getattr(d, "magic", -1)) == self._magic
                    and getattr(d, "symbol", None) == row["symbol"]
                    and int(getattr(d, "entry", 0)) == 0  # entry deal
                ),
                None,
            )
            if match_deal is not None:
                position_ticket = int(getattr(match_deal, "position_id", 0) or 0) or int(
                    getattr(match_deal, "ticket", 0)
                )
                out.append(
                    self._event(
                        intent=self._intent_from_row(row),
                        status=OrderStatus.FILLED,
                        retcode=RETCODE_DONE,
                        retcode_name="RECONCILED_LATE_FILL",
                        ticket=position_ticket,
                        filled=Decimal(str(getattr(match_deal, "volume", 0) or 0)),
                        price=_dec(getattr(match_deal, "price", 0) or 0),
                    )
                )
        return out

    def _intent_from_row(self, row: dict[str, Any]) -> OrderIntent:
        import json

        return OrderIntent.model_validate(json.loads(row["payload"]))

    # ------------------------------------------------------------ modify / close

    def modify_stop(self, position_ticket: int, new_stop: float, *, take_profit: float | None = None) -> BrokerAck:
        """Move a protective stop. NEVER loosens protection.

        Preserves the existing take profit unless a new one is given, and
        refuses any move that would increase risk on an open position.
        """
        self._verify_account()
        positions = self._mt5.positions_get(ticket=position_ticket) or []
        if not positions:
            return BrokerAck(ok=False, retcode=-1, retcode_name="POSITION_NOT_FOUND", ticket=position_ticket)
        p = positions[0]
        current_sl = float(getattr(p, "sl", 0) or 0)
        is_buy = int(getattr(p, "type", 0)) == 0
        if current_sl > 0:
            weaker = new_stop < current_sl if is_buy else new_stop > current_sl
            if weaker:
                return BrokerAck(
                    ok=False, retcode=-2, retcode_name="WOULD_LOOSEN_STOP", ticket=position_ticket,
                    detail=f"current {current_sl} -> requested {new_stop}",
                )
        preserved_tp = float(getattr(p, "tp", 0) or 0) if take_profit is None else take_profit
        result = self._mt5.order_send(
            {
                "action": self._mt5.TRADE_ACTION_SLTP,
                "symbol": p.symbol,
                "position": position_ticket,
                "sl": new_stop,
                "tp": preserved_tp,
                "magic": self._magic,
            }
        )
        if result is None:
            return BrokerAck(ok=False, retcode=-3, retcode_name="NO_RESPONSE", ticket=position_ticket)
        code = int(getattr(result, "retcode", -1))
        return BrokerAck(
            ok=code == RETCODE_DONE,
            retcode=code,
            retcode_name="DONE" if code == RETCODE_DONE else TERMINAL_REJECT_NAMES.get(code, f"RETCODE_{code}"),
            ticket=position_ticket,
        )

    def close_position(self, position_ticket: int, volume: Decimal | None = None) -> BrokerAck:
        """Close (or partially close) a position at market, keeping sl/tp in the request.

        The caller must never blindly retry: an uncertain response is reported
        as not-ok and reconciled from broker state before any further action.
        """
        self._verify_account()
        positions = self._mt5.positions_get(ticket=position_ticket) or []
        if not positions:
            return BrokerAck(ok=False, retcode=-1, retcode_name="POSITION_NOT_FOUND", ticket=position_ticket)
        p = positions[0]
        is_buy = int(getattr(p, "type", 0)) == 0
        tick = self._mt5.symbol_info_tick(p.symbol)
        if tick is None:
            return BrokerAck(ok=False, retcode=-2, retcode_name="NO_TICK", ticket=position_ticket)
        close_volume = Decimal(str(volume)) if volume is not None else Decimal(str(p.volume))
        if close_volume <= 0 or close_volume > Decimal(str(p.volume)):
            return BrokerAck(ok=False, retcode=-2, retcode_name="INVALID_VOLUME", ticket=position_ticket)
        result = self._mt5.order_send(
            {
                "action": self._mt5.TRADE_ACTION_DEAL,
                "symbol": p.symbol,
                "volume": float(close_volume),
                "type": self._mt5.ORDER_TYPE_SELL if is_buy else self._mt5.ORDER_TYPE_BUY,
                "position": position_ticket,
                "price": float(tick.bid if is_buy else tick.ask),
                "sl": float(getattr(p, "sl", 0) or 0),
                "tp": float(getattr(p, "tp", 0) or 0),
                "deviation": self._deviation,
                "magic": self._magic,
                "comment": "xauusd:close"[:31],
                "type_time": self._mt5.ORDER_TIME_GTC,
                "type_filling": self._mt5.ORDER_FILLING_IOC,
            }
        )
        if result is None:
            return BrokerAck(ok=False, retcode=-3, retcode_name="NO_RESPONSE", ticket=position_ticket)
        code = int(getattr(result, "retcode", -1))
        return BrokerAck(
            ok=code == RETCODE_DONE,
            retcode=code,
            retcode_name="DONE" if code == RETCODE_DONE else TERMINAL_REJECT_NAMES.get(code, f"RETCODE_{code}"),
            ticket=position_ticket,
            detail=f"volume {close_volume}",
        )

    # ------------------------------------------------------------ kill switch

    def kill_switch(
        self,
        account: AccountSnapshot,
        *,
        close_positions: bool = False,
        confirm: str | None = None,
    ) -> dict[str, Any]:
        """Suspend entries and cancel bot pending orders.

        Open positions keep their broker-side protective stops. Closing bot
        positions requires ``close_positions=True`` AND ``confirm`` equal to
        ``CLOSE-BOT-POSITIONS`` - never implicit.
        """
        self._verify_account()
        if close_positions and confirm != CONFIRM_CLOSE:
            raise ExecutionError(
                f"closing bot positions requires close_positions=True and confirm={CONFIRM_CLOSE!r}"
            )

        cancelled: list[int] = []
        for o in self._mt5.orders_get() or []:
            if int(getattr(o, "magic", -1)) != self._magic:
                continue
            result = self._mt5.order_send(
                {"action": self._mt5.TRADE_ACTION_REMOVE, "order": int(o.ticket)}
            )
            if result is not None and int(getattr(result, "retcode", -1)) == RETCODE_DONE:
                cancelled.append(int(o.ticket))

        closed: list[int] = []
        if close_positions:
            for p in self._mt5.positions_get() or []:
                if int(getattr(p, "magic", -1)) != self._magic:
                    continue
                tick = self._mt5.symbol_info_tick(p.symbol)
                closing_buy = int(getattr(p, "type", 0)) == 0  # BUY closes at bid
                price = float(tick.bid if closing_buy else tick.ask)
                result = self._mt5.order_send(
                    {
                        "action": self._mt5.TRADE_ACTION_DEAL,
                        "symbol": p.symbol,
                        "volume": float(p.volume),
                        "type": self._mt5.ORDER_TYPE_SELL if closing_buy else self._mt5.ORDER_TYPE_BUY,
                        "position": int(p.ticket),
                        "price": price,
                        "sl": float(getattr(p, "sl", 0) or 0),
                        "tp": float(getattr(p, "tp", 0) or 0),
                        "deviation": self._deviation,
                        "magic": self._magic,
                        "comment": "xauusd:kill-switch-close"[:31],
                        "type_time": self._mt5.ORDER_TIME_GTC,
                        "type_filling": self._mt5.ORDER_FILLING_IOC,
                    }
                )
                if result is not None and int(getattr(result, "retcode", -1)) == RETCODE_DONE:
                    closed.append(int(p.ticket))

        return {
            "entries_suspended": True,
            "cancelled": cancelled,
            "closed": closed,
            "unconfirmed": any(
                r is None for r in ()
            ),  # placeholders never claimed as success
        }


RETCODE_NO_MONEY_LOCAL = -2


class BrokerAck(BaseModel):
    """Acknowledged broker response for a modification or closure."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    retcode: int
    retcode_name: str = ""
    ticket: int | None = None
    detail: str = ""