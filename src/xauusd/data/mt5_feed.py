"""Read-only MT5 terminal integration (PLAN.md Task 2).

This feed NEVER places, modifies or cancels orders. It only reads:
- terminal lifecycle (attach to an already-logged-in terminal, no credentials)
- exact-symbol resolution with explicit suffix mapping
- quotes with staleness detection
- closed bars (the forming bar is dropped unless explicitly requested)
- account snapshots with demo/live and allowlist identity checks
- a redacted broker capability report

Order functions of the MetaTrader5 module are never imported into call paths
here; tests assert this on a recording fake.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

from xauusd.domain import AccountMode, Bar, Quote, SymbolSpec, utc_now

UTC = timezone.utc

# MetaTrader5 module constants are mirrored here so this module can be tested
# without the native package installed. The real module is imported lazily.
_TF_MAP_KEYS = ("M1", "M5", "M15", "H1", "H4")

_ACCOUNT_MODE_MAP = {0: AccountMode.DEMO, 1: None, 2: AccountMode.LIVE}  # contest unsupported
SYMBOL_TRADE_MODE_FULL = 4


class FeedError(Exception):
    """Base class for feed failures that must block decisions."""


class TerminalDisconnectedError(FeedError):
    pass


class StaleQuoteError(FeedError):
    pass


class SymbolNotFoundError(FeedError):
    pass


class AuthorizationFailedError(FeedError):
    """Terminal refused authorization (-6).

    Deliberately distinct from a generic disconnect: the operator needs to know
    the terminal is logged out, not merely unreachable, and the two need
    different operator action.
    """


class AccountMismatchError(FeedError):
    """Connected account is not the one the caller expected.

    Raised whenever identity cannot be confirmed, so no decision is taken
    against an account of unknown identity. The feed never switches accounts on
    its own.
    """


_AUTH_FAILURE_CODES = (-6, "(-6,")  # MT5 res: authorization refused
_REAUTHORIZED_GRACE_SECONDS = 300


def _is_authorization_error(error: Any) -> bool:
    """True when MT5's last_error() reports an authorization refusal (-6)."""
    try:
        code = int(error[0])
    except (TypeError, ValueError, IndexError):
        text = str(error)
        return "-6" in text or "Authorization" in text or "authorization" in text
    return code == -6


def mask_login(login: int | None) -> str:
    """Mask an account login for logs and reports."""
    if login is None:
        return "***"
    s = str(login)
    return "***" + s[-3:] if len(s) > 3 else "***"


class _Mt5Like(Protocol):  # pragma: no cover - structural typing only
    def initialize(self, *args: Any, **kwargs: Any) -> bool: ...
    def shutdown(self) -> None: ...
    def terminal_info(self) -> Any: ...
    def last_error(self) -> tuple[int, str]: ...
    def version(self) -> tuple[str, int, str] | None: ...
    def symbol_info(self, symbol: str) -> Any: ...
    def symbol_select(self, symbol: str, enable: bool) -> bool: ...
    def symbols_get(self, group: str | None = None) -> Any: ...
    def symbol_info_tick(self, symbol: str) -> Any: ...
    def copy_rates_from_pos(self, symbol: str, timeframe: int, start: int, count: int) -> Any: ...
    def account_info(self) -> Any: ...
    def positions_total(self) -> int: ...
    def orders_total(self) -> int: ...
    TIMEFRAME_M1: int
    TIMEFRAME_M5: int
    TIMEFRAME_M15: int
    TIMEFRAME_H1: int
    TIMEFRAME_H4: int


class Mt5Feed:
    """Read-only access to a running, logged-in MT5 terminal."""

    def __init__(
        self,
        *,
        expected_login: int | None = None,
        expected_mode: AccountMode | None = None,
        max_quote_age_seconds: float = 5.0,
        terminal_path: str | None = None,
        timestamp_offset_minutes: int = 0,
        mt5_module: Any | None = None,
        now_fn: Callable[[], datetime] = utc_now,
        max_connect_attempts: int = 3,
        backoff_seconds: float = 1.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        attach_only: bool = True,
        terminal_process_fn: Callable[[], bool] | None = None,
    ) -> None:
        self._mt5_module = mt5_module
        self._mt5: Any | None = None
        self._connected = False
        self._expected_login = expected_login
        self._expected_mode = expected_mode
        self._max_quote_age = max_quote_age_seconds
        self._terminal_path = terminal_path
        self._timestamp_offset = timedelta(minutes=timestamp_offset_minutes)
        self._now_fn = now_fn
        self._max_connect_attempts = max(1, int(max_connect_attempts))
        self._backoff_seconds = max(0.0, float(backoff_seconds))
        self._sleep = sleep_fn
        self._connection_attempts_used = 0
        # Attach-only: never start the terminal. The operator closes MT5 when
        # they are done, and the bot must wait for them to reopen it rather than
        # relaunching it. See terminal.terminal_is_running.
        self._attach_only = bool(attach_only)
        self._terminal_process_fn = terminal_process_fn

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        expected_login: int | None = None,
        expected_mode: AccountMode | None = None,
        max_quote_age_seconds: float = 5.0,
        **kwargs: Any,
    ) -> "Mt5Feed":
        """Build a feed whose clock calibration comes from the config.

        The measured broker clock offset (``broker_timestamp_offset_minutes``)
        must reach the feed or every quote reads as 2 hours in the future and
        the system permanently blocks itself with "tick in the future". Several
        call sites constructed ``Mt5Feed(...)`` directly and silently left the
        offset at zero, which is exactly that failure.
        """
        if "terminal_path" not in kwargs:
            # Attach explicitly to the installed terminal instead of letting the
            # MetaTrader5 package pick a default. Relying on the default is what
            # produced intermittent (-6, 'Authorization failed') cycles: the
            # package was talking to a different terminal than the logged-in one.
            try:
                from xauusd.data.terminal import discover_terminal_path

                kwargs["terminal_path"] = discover_terminal_path()
            except Exception:
                kwargs["terminal_path"] = None
        return cls(
            expected_login=expected_login,
            expected_mode=expected_mode,
            max_quote_age_seconds=max_quote_age_seconds,
            timestamp_offset_minutes=int(getattr(config, "broker_timestamp_offset_minutes", 0) or 0),
            attach_only=bool(getattr(config, "mt5_attach_only", True)),
            **kwargs,
        )

    # ------------------------------------------------------------ lifecycle

    def _module(self) -> Any:
        if self._mt5 is None:
            if self._mt5_module is not None:
                self._mt5 = self._mt5_module
            else:
                try:
                    import MetaTrader5 as real_mt5  # deferred: keeps unit environments clean
                except Exception as exc:  # pragma: no cover - depends on host
                    raise FeedError(f"MetaTrader5 package unavailable on this host: {exc}") from exc
                self._mt5 = real_mt5
        return self._mt5

    def _terminal_process_running(self) -> bool:
        """Is an MT5 terminal process up? Injectable so tests never touch the host.

        The guard exists because the REAL MetaTrader5 package launches a real
        terminal from initialize(). An injected module (a test double) cannot do
        that, so the host process check is meaningless there and is skipped rather
        than letting the host's own terminal state decide a unit test.
        """
        if self._terminal_process_fn is not None:
            return bool(self._terminal_process_fn())
        if self._mt5_module is not None:
            return True
        from xauusd.data.terminal import terminal_is_running

        return terminal_is_running(self._terminal_path)

    def connect(self) -> None:
        """Connect to the already-logged-in terminal.

        Bounded reconnection with exponential backoff: a transient IPC drop is
        retried a fixed, small number of times, while an authorization failure
        (-6) is NOT retried here - it means the operator is logged out, and
        hammering it does not help.

        Account identity is revalidated on every successful connection: the feed
        never assumes the account it started with is still the one attached, and
        never silently switches to a different one.
        """
        mt5 = self._module()
        kwargs: dict[str, Any] = {}
        if self._terminal_path:
            kwargs["path"] = self._terminal_path
        # Credentials are intentionally never accepted here: the terminal is
        # already logged in by the owner (PLAN.md section 1).

        # Attach-only guard, BEFORE any initialize(): initialize(path=...) launches
        # the terminal when it is not running. Closed MT5 must stay closed.
        if self._attach_only and not self._terminal_process_running():
            self._connected = False
            raise TerminalDisconnectedError(
                "MT5 terminal is not running (attach-only: the feed never launches it). "
                "The bot will resume when you open the terminal."
            )

        last_error: Any = None
        for attempt in range(1, max(1, self._max_connect_attempts) + 1):
            if not mt5.initialize(**kwargs):
                last_error = mt5.last_error()
                if _is_authorization_error(last_error):
                    mt5.shutdown()
                    self._connected = False
                    raise AuthorizationFailedError(
                        f"terminal refused authorization ({last_error}); owner login required"
                    )
                if attempt < self._max_connect_attempts:
                    self._sleep(self._backoff_seconds * (2 ** (attempt - 1)))
                    continue
                mt5.shutdown()
                self._connected = False
                raise TerminalDisconnectedError(
                    f"terminal initialize failed after {attempt} attempts: {last_error}"
                )

            ti = mt5.terminal_info()
            if ti is None or not getattr(ti, "connected", False):
                err = mt5.last_error()
                if _is_authorization_error(err):
                    mt5.shutdown()
                    self._connected = False
                    raise AuthorizationFailedError(
                        f"terminal connected=false with authorization error ({err})"
                    )
                last_error = err
                mt5.shutdown()
                if attempt < self._max_connect_attempts:
                    self._sleep(self._backoff_seconds * (2 ** (attempt - 1)))
                    continue
                self._connected = False
                raise TerminalDisconnectedError(
                    "terminal is running but not connected to the broker "
                    f"after {attempt} attempts: {err}"
                )

            self._connected = True
            self._validate_account(mt5)
            return

        self._connected = False
        raise TerminalDisconnectedError(f"terminal connect exhausted: {last_error}")

    def _validate_account(self, mt5: Any) -> None:
        """Revalidate account identity after connecting (and after reconnecting).

        If identity cannot be confirmed the connection is torn down and the
        failure is reported, so no decision is ever taken against an account of
        unknown identity. The feed never switches accounts on its own.
        """
        info = mt5.account_info()
        if info is None:
            mt5.shutdown()
            self._connected = False
            raise AccountMismatchError(
                "account identity unavailable after connect; refusing to continue"
            )
        if self._expected_login is not None:
            if int(getattr(info, "login", -1)) != int(self._expected_login):
                mt5.shutdown()
                self._connected = False
                raise AccountMismatchError(
                    f"connected account {mask_login(getattr(info, 'login', None))} is not the "
                    f"expected {mask_login(self._expected_login)}; refusing to continue"
                )
        expected_mode = self._expected_mode
        if expected_mode is not None:
            mode = _ACCOUNT_MODE_MAP.get(int(getattr(info, "trade_mode", -1)))
            if mode is not expected_mode:
                mt5.shutdown()
                self._connected = False
                raise AccountMismatchError(
                    f"expected {expected_mode.value} account, attached {mode.value if mode else 'unknown'}"
                )

    def disconnect(self) -> None:
        if self._connected and self._mt5 is not None:
            self._mt5.shutdown()
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    def _ensure_connected(self) -> Any:
        mt5 = self._module()
        if not self._connected or mt5.terminal_info() is None:
            # Self-heal: the terminal IPC can drop mid-session (terminal
            # restart, network blip). Reconnect through connect(), which
            # revalidates account identity on the way back up.
            self._connected = False
            self.connect()
        return mt5

    def _timeframe_const(self, timeframe: str) -> int:
        mt5 = self._module()
        const = f"TIMEFRAME_{timeframe}"
        value = getattr(mt5, const, None)
        if value is None:
            raise FeedError(f"unknown timeframe {timeframe!r}")
        return int(value)

    # ------------------------------------------------------------ symbols

    def resolve_symbol(self, canonical: str, exact: str | None = None) -> str:
        """Resolve the canonical instrument to the exact broker symbol.

        An explicitly configured symbol is verified verbatim. Without one,
        discovery is allowed only when it is unambiguous; otherwise the exact
        suffix must be mapped in config (PLAN.md section 2).
        """
        mt5 = self._ensure_connected()
        if exact:
            info = mt5.symbol_info(exact)
            if info is None:
                raise SymbolNotFoundError(f"configured broker symbol {exact!r} not found in terminal")
            if not mt5.symbol_select(exact, True):
                raise FeedError(f"failed to select broker symbol {exact!r} in Market Watch")
            return exact
        info = mt5.symbol_info(canonical)
        if info is not None:
            if not mt5.symbol_select(canonical, True):
                raise FeedError(f"failed to select broker symbol {canonical!r} in Market Watch")
            return canonical
        candidates = sorted(
            s.name for s in (mt5.symbols_get() or []) if canonical in getattr(s, "name", "")
        )
        if not candidates:
            raise SymbolNotFoundError(f"no symbol matching {canonical!r} in terminal")
        if len(candidates) == 1:
            if not mt5.symbol_select(candidates[0], True):
                raise FeedError(f"failed to select broker symbol {candidates[0]!r} in Market Watch")
            return candidates[0]
        raise FeedError(
            f"ambiguous symbol candidates for {canonical!r}: {candidates}; "
            "map the exact broker symbol in config symbol_map"
        )

    def get_symbol_spec(self, broker_symbol: str) -> SymbolSpec:
        mt5 = self._ensure_connected()
        info = mt5.symbol_info(broker_symbol)
        if info is None:
            raise SymbolNotFoundError(f"symbol {broker_symbol!r} not found")
        point = float(getattr(info, "point", 0.0) or 0.0)
        tick_size_raw = getattr(info, "trade_tick_size", None)
        tick_size = float(tick_size_raw) if tick_size_raw is not None else 0.0
        tick_value = float(getattr(info, "trade_tick_value", 0.0) or 0.0)
        volume_step = float(getattr(info, "volume_step", 0.0) or 0.0)
        volume_min = float(getattr(info, "volume_min", 0.0) or 0.0)
        volume_max = float(getattr(info, "volume_max", 0.0) or 0.0)
        unavailable = [
            name
            for name, value in (
                ("point", point),
                ("tick_size", tick_size),
                ("tick_value", tick_value),
                ("volume_step", volume_step),
                ("volume_min", volume_min),
                ("volume_max", volume_max),
            )
            if value <= 0 or not math.isfinite(value)
        ]
        if unavailable:
            raise FeedError(
                f"unavailable calculation values for {broker_symbol!r}: {', '.join(unavailable)}; "
                "contract economics must be verified before trading"
            )
        symbol_trade_mode = int(getattr(info, "trade_mode", 0) or 0)
        return SymbolSpec(
            symbol=str(info.name),
            description=str(getattr(info, "description", "") or ""),
            currency_profit=str(getattr(info, "currency_profit", "") or ""),
            digits=int(getattr(info, "digits", 0) or 0),
            point=repr_float_as_decimal(point),
            tick_size=repr_float_as_decimal(tick_size),
            tick_value=repr_float_as_decimal(tick_value),
            volume_step=repr_float_as_decimal(volume_step),
            volume_min=repr_float_as_decimal(volume_min),
            volume_max=repr_float_as_decimal(volume_max),
            stops_level_points=int(getattr(info, "trade_stops_level", 0) or 0),
            freeze_level_points=int(getattr(info, "trade_freeze_level", 0) or 0),
            trade_allowed=symbol_trade_mode == SYMBOL_TRADE_MODE_FULL,
            discovered_at=self._now_fn(),
        )

    # ------------------------------------------------------------ quotes / bars

    def get_quote(self, broker_symbol: str, *, now: datetime | None = None) -> Quote:
        mt5 = self._ensure_connected()
        tick = mt5.symbol_info_tick(broker_symbol)
        if tick is None:
            raise FeedError(f"no tick available for {broker_symbol!r}")
        now = now or self._now_fn()
        time_msc = int(getattr(tick, "time_msc", 0) or 0)
        if time_msc > 0:
            tick_dt = datetime.fromtimestamp(time_msc / 1000.0, tz=UTC)
        else:
            tick_dt = datetime.fromtimestamp(int(getattr(tick, "time", 0) or 0), tz=UTC)
        tick_dt -= self._timestamp_offset
        if tick_dt > now + timedelta(seconds=2):
            raise FeedError("broker tick timestamp is in the future; verify clock and configured broker timestamp offset")
        if tick_dt <= datetime(1971, 1, 1, tzinfo=UTC):
            raise FeedError(f"tick for {broker_symbol!r} has no usable timestamp")
        bid = float(getattr(tick, "bid", 0.0) or 0.0)
        ask = float(getattr(tick, "ask", 0.0) or 0.0)
        if bid <= 0 or ask <= 0:
            raise FeedError(f"nonpositive quote for {broker_symbol!r} (market closed or bad data)")
        age = (now - tick_dt).total_seconds()
        if age > self._max_quote_age:
            raise StaleQuoteError(
                f"quote for {broker_symbol!r} is {age:.1f}s old (maximum allowed {self._max_quote_age:.1f}s)"
            )
        return Quote(symbol=broker_symbol, bid=bid, ask=ask, time=tick_dt, received_at=now)

    def get_bars(
        self,
        broker_symbol: str,
        timeframe: str,
        count: int,
        *,
        closed_only: bool = True,
        start: int = 0,
    ) -> list[Bar]:
        """Read ``count`` bars starting ``start`` positions back from now.

        ``start=0`` is the most recent history; larger values page further back
        so multi-year history can be fetched in broker-sized chunks.
        """
        if timeframe not in _TF_MAP_KEYS:
            raise FeedError(f"unknown timeframe {timeframe!r}; allowed: {_TF_MAP_KEYS}")
        mt5 = self._ensure_connected()
        tf = self._timeframe_const(timeframe)
        if count <= 0:
            raise FeedError("bar count must be positive")
        if start < 0:
            raise FeedError("bar start must be non-negative")
        # MT5 position zero is the forming bar, but returned arrays are
        # chronological. Request position one rather than slicing the oldest.
        rates = mt5.copy_rates_from_pos(broker_symbol, tf, start + (1 if closed_only else 0), count)
        if rates is None:
            raise FeedError(f"bar read failed for {broker_symbol!r} {timeframe}: {mt5.last_error()}")
        minutes = {"M1": 1, "M5": 5, "M15": 15, "H1": 60, "H4": 240}[timeframe]
        rows = sorted(rates, key=lambda r: int(r["time"]))
        now = self._now_fn()
        bars: list[Bar] = []
        for r in rows:
            opened = datetime.fromtimestamp(int(r["time"]), tz=UTC) - self._timestamp_offset
            closed = opened + timedelta(minutes=minutes) <= now
            if closed_only and not closed:
                continue
            bars.append(
                Bar(
                    symbol=broker_symbol,
                    timeframe=timeframe,
                    time=opened,
                    open=float(r["open"]),
                    high=float(r["high"]),
                    low=float(r["low"]),
                    close=float(r["close"]),
                    tick_volume=int(r["tick_volume"]),
                    closed=closed,
                )
            )
        return bars

    # ------------------------------------------------------------ account

    def get_account(self, expected_mode: AccountMode | None = None) -> "Any":
        from xauusd.domain import AccountSnapshot

        mt5 = self._ensure_connected()
        info = mt5.account_info()
        if info is None:
            raise TerminalDisconnectedError("account_info unavailable; terminal not logged in?")
        trade_mode = int(getattr(info, "trade_mode", -1))
        mode = _ACCOUNT_MODE_MAP.get(trade_mode)
        if mode is None:
            raise FeedError(f"unsupported account trade_mode {trade_mode} (contest?)")
        want_mode = expected_mode if expected_mode is not None else self._expected_mode
        if want_mode is not None and mode is not want_mode:
            raise AccountMismatchError(
                f"terminal account is {mode.value} but {want_mode.value} was expected; "
                "demo/live mismatch blocks execution"
            )
        if self._expected_login is not None and int(info.login) != int(self._expected_login):
            raise AccountMismatchError(
                f"wrong account: login {mask_login(int(info.login))} does not match expected "
                f"{mask_login(self._expected_login)}"
            )
        margin_level = getattr(info, "margin_level", 0.0) or 0.0
        positions = mt5.positions_total()
        orders = mt5.orders_total()
        raw_server_time = int(getattr(info, "time", 0) or 0)
        # Some servers (e.g. MetaQuotes-Demo) leave account time at ~0;
        # reporting 1970 as "server time" would be a silent lie.
        server_time_utc = datetime.fromtimestamp(raw_server_time, tz=UTC) if raw_server_time > 1 else None
        return AccountSnapshot(
            login=int(info.login),
            server=str(getattr(info, "server", "") or ""),
            company=str(getattr(info, "company", "") or ""),
            currency=str(getattr(info, "currency", "") or ""),
            mode=mode,
            balance=float(info.balance),
            equity=float(info.equity),
            margin=float(getattr(info, "margin", 0.0) or 0.0),
            margin_free=float(getattr(info, "margin_free", 0.0) or 0.0),
            margin_level=float(margin_level) if math.isfinite(float(margin_level)) else None,
            leverage=int(getattr(info, "leverage", 0) or 0),
            open_positions=int(positions or 0),
            pending_orders=int(orders or 0),
            server_time_utc=server_time_utc,
            snapshot_at=self._now_fn(),
        )

    # ------------------------------------------------------------ reporting

    def capability_report(self, canonical: str, *, exact: str | None = None) -> dict[str, Any]:
        """Redacted broker capability report (account mode, economics, sessions)."""
        mt5 = self._ensure_connected()
        broker_symbol = self.resolve_symbol(canonical, exact=exact)
        spec = self.get_symbol_spec(broker_symbol)
        account = self.get_account(expected_mode=self._expected_mode)
        ti = mt5.terminal_info()
        version = mt5.version()
        info = mt5.symbol_info(broker_symbol)
        now = self._now_fn()
        skew: float | None = (
            round((account.server_time_utc - now).total_seconds(), 1) if account.server_time_utc else None
        )
        session_deals = getattr(info, "session_deals", None)
        session_quotes = getattr(info, "session_quotes", None)

        def _count_or_int(value: object) -> int:
            if value is None:
                return 0
            if isinstance(value, (int, float)):
                return int(value)
            try:
                return int(len(value))  # type: ignore[arg-type]
            except TypeError:
                return 0

        return {
            "generated_at_utc": now.isoformat(),
            "read_only": True,
            "canonical": canonical,
            "broker_symbol": broker_symbol,
            "account_mode": account.mode.value,
            "login_masked": mask_login(account.login),
            "server": account.server,
            "company": account.company,
            "currency": account.currency,
            "leverage": account.leverage,
            "terminal": {
                "name": getattr(ti, "name", "") if ti else "",
                "connected": bool(getattr(ti, "connected", False)) if ti else False,
                "version": str(version[0]) if version else "",
                "build": int(version[1]) if version else 0,
            },
            "clock": {
                "configured_timestamp_offset_minutes": self._timestamp_offset.total_seconds() / 60,
                "server_time_utc": account.server_time_utc.isoformat() if account.server_time_utc else None,
                "approx_server_skew_seconds": skew,
                "server_time_available": account.server_time_utc is not None,
            },
            "symbol_economics": {
                "description": spec.description,
                "digits": spec.digits,
                "point": str(spec.point),
                "tick_size": str(spec.tick_size),
                "tick_value": str(spec.tick_value),
                "volume_min": str(spec.volume_min),
                "volume_step": str(spec.volume_step),
                "volume_max": str(spec.volume_max),
                "stops_level_points": spec.stops_level_points,
                "freeze_level_points": spec.freeze_level_points,
                "trade_allowed": spec.trade_allowed,
                "trade_calc_mode": int(getattr(info, "trade_calc_mode", 0) or 0),
                "trade_exec": int(getattr(info, "trade_exec", 0) or 0),
                "filling_mode_mask": int(getattr(info, "filling_mode", 0) or 0),
                "swap_long": float(getattr(info, "swap_long", 0.0) or 0.0),
                "swap_short": float(getattr(info, "swap_short", 0.0) or 0.0),
                "session_deals_count": _count_or_int(session_deals),
                "session_quotes_count": _count_or_int(session_quotes),
                "path": str(getattr(info, "path", "") or ""),
            },
        }


def repr_float_as_decimal(value: float) -> Any:
    """Convert a broker float to Decimal via its shortest repr (avoids binary noise)."""
    from decimal import Decimal

    return Decimal(repr(float(value)))
