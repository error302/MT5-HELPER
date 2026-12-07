"""Bounded reconnection, authorization detection and account identity.

The terminal intermittently reports MT5 error -6 (authorization refused).
Before this, a single retry with no backoff and no identity re-validation was
the whole recovery strategy, and an authorization failure looked identical to a
generic outage in the logs.
"""

from __future__ import annotations

import pytest

from xauusd.data.mt5_feed import (
    AccountMismatchError,
    AuthorizationFailedError,
    Mt5Feed,
    TerminalDisconnectedError,
    _is_authorization_error,
)
from xauusd.domain import AccountMode

LOGIN = 12345678
DEMO_MODE = 0   # MT5 ACCOUNT_TRADE_MODE_DEMO
LIVE_MODE = 2   # MT5 ACCOUNT_TRADE_MODE_REAL


class FakeTerminalInfo:
    def __init__(self, connected: bool = True) -> None:
        self.connected = connected


class FakeAccountInfo:
    def __init__(self, login: int = LOGIN, trade_mode: int = DEMO_MODE) -> None:
        self.login = login
        self.trade_mode = trade_mode


class FakeMt5:
    """Scriptable terminal stub: each step says what the next call returns."""

    def __init__(self, script) -> None:
        self._script = list(script)
        self._calls = 0
        self.shutdown_calls = 0

    def _step(self, index: int = 0) -> dict:
        i = min(self._calls - 1 + index, len(self._script) - 1)
        return self._script[i]

    def initialize(self, **kwargs):
        self._calls += 1
        return bool(self._step().get("ok", True))

    def last_error(self):
        return self._step().get("error", (0, "ok"))

    def terminal_info(self):
        step = self._step()
        if step.get("connected") is False:
            return FakeTerminalInfo(connected=False)
        if step.get("no_terminal"):
            return None
        return FakeTerminalInfo()

    def account_info(self):
        return FakeAccountInfo(**self._step().get("account", {}))

    def shutdown(self):
        self.shutdown_calls += 1


def _feed(fake) -> Mt5Feed:
    return Mt5Feed(
        mt5_module=fake,
        expected_login=LOGIN,
        expected_mode=AccountMode.DEMO,
        backoff_seconds=0.0,
        sleep_fn=lambda s: None,
    )


def test_authorization_error_is_recognised():
    assert _is_authorization_error((-6, "Authorization failed"))
    assert _is_authorization_error("(-6, 'Authorization failed')")
    assert not _is_authorization_error((-1, "no connection"))


def test_authorization_failure_is_not_retried_and_is_distinguished():
    """A -6 means the owner is logged out; hammering it does not help and the
    operator must be told the difference from a generic outage."""
    fake = FakeMt5([{"ok": False, "error": (-6, "Authorization failed")}] * 3)
    f = _feed(fake)
    with pytest.raises(AuthorizationFailedError) as exc:
        f.connect()
    assert fake._calls == 1, "authorization failure must not be retried"
    assert "authorization" in str(exc.value).lower()


def test_transient_failure_retries_with_backoff_and_succeeds():
    fake = FakeMt5([{"ok": False}, {"ok": False}, {"ok": True}])
    f = _feed(fake)
    f.connect()
    assert f.is_connected()
    assert fake._calls == 3


def test_retry_budget_is_bounded():
    fake = FakeMt5([{"ok": False, "error": (-1, "no connection")}] * 10)
    f = _feed(fake)
    f._max_connect_attempts = 3
    with pytest.raises(TerminalDisconnectedError) as exc:
        f.connect()
    assert fake._calls == 3, "retries must stop at the configured budget"
    assert "3 attempts" in str(exc.value)


def test_backoff_is_exponential():
    slept: list[float] = []
    fake = FakeMt5([{"ok": False}] * 5)
    f = Mt5Feed(
        mt5_module=fake, expected_login=LOGIN, expected_mode=AccountMode.DEMO,
        max_connect_attempts=4, backoff_seconds=1.0,
        sleep_fn=slept.append,
    )
    with pytest.raises(TerminalDisconnectedError):
        f.connect()
    assert slept == [1.0, 2.0, 4.0], f"expected exponential backoff, got {slept}"


def test_account_identity_is_revalidated_on_connect():
    fake = FakeMt5([{"ok": True, "account": {"login": LOGIN, "trade_mode": DEMO_MODE}}])
    f = _feed(fake)
    f.connect()
    assert f.is_connected()


def test_unexpected_account_blocks_the_connection():
    muscle = FakeMt5([{"ok": True, "account": {"login": 999, "trade_mode": DEMO_MODE}}])
    f = _feed(muscle)
    with pytest.raises(AccountMismatchError):
        f.connect()
    assert not f.is_connected()
    assert muscle.shutdown_calls == 1, "an unverified account must be torn down"


def test_real_account_blocks_a_demo_expectation():
    muscle = FakeMt5([{"ok": True, "account": {"login": LOGIN, "trade_mode": LIVE_MODE}}])
    f = _feed(muscle)
    with pytest.raises(AccountMismatchError):
        f.connect()
    assert not f.is_connected()


def test_identity_is_rechecked_after_a_reconnect():
    """The terminal can swap accounts underneath a running process."""
    muscle = FakeMt5([{"ok": True, "account": {"login": LOGIN, "trade_mode": DEMO_MODE}}])
    f = _feed(muscle)
    f.connect()
    muscle._script = [{"ok": True, "account": {"login": 999, "trade_mode": DEMO_MODE}}]
    muscle._calls = 0
    f._connected = False
    with pytest.raises(AccountMismatchError):
        f.connect()
