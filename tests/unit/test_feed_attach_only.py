"""Attach-only terminal policy: closing MT5 must keep it closed.

MT5 kept relaunching itself after the owner closed it because the feed called
``mt5.initialize(path=...)`` on every connect attempt, and the MetaTrader5
package LAUNCHES the terminal when it is not already running. The feed's own
contract says it attaches to an already-running terminal and never starts one.

These tests pin the corrected behaviour: with ``attach_only`` (the default) the
feed asks whether the terminal is running BEFORE initializing, and when it is
not it waits instead of launching. ``initialize`` must not even be called.
"""

from __future__ import annotations

import pytest

from xauusd.data.mt5_feed import (
    Mt5Feed,
    TerminalDisconnectedError,
)
from xauusd.domain import AccountMode

from tests.unit.test_feed_reconnect import FakeAccountInfo, FakeTerminalInfo, FakeMt5


class RecordingMt5(FakeMt5):
    """FakeMt5 that records whether initialize was ever reached."""

    def __init__(self, script) -> None:
        super().__init__(script)
        self.initialize_calls = 0

    def initialize(self, **kwargs):
        self.initialize_calls += 1
        return super().initialize(**kwargs)

    def account_info(self):
        step = self._step()
        return FakeAccountInfo(**step.get("account", {}))


def _feed(mt5, *, terminal_running: bool, attach_only: bool = True):
    return Mt5Feed(
        expected_login=12345678,
        expected_mode=AccountMode.DEMO,
        mt5_module=mt5,
        attach_only=attach_only,
        terminal_process_fn=lambda: terminal_running,
        max_connect_attempts=2,
        backoff_seconds=0.0,
        sleep_fn=lambda _s: None,
    )


GOOD_SCRIPT = [{
    "ok": True, "connected": True,
    "account": {"login": 12345678, "trade_mode": 0},
    "error": (0, "ok"),
}]


def test_closed_terminal_is_never_launched():
    """The regression the owner reported: closed MT5 must stay closed."""
    mt5 = RecordingMt5(GOOD_SCRIPT)
    feed = _feed(mt5, terminal_running=False)

    with pytest.raises(TerminalDisconnectedError, match="not running"):
        feed.connect()

    assert mt5.initialize_calls == 0, (
        "initialize(path=...) launches the terminal; it must not be reached at all"
    )
    assert feed.is_connected() is False


def test_open_terminal_connects_normally():
    """Attach-only must not break the normal path."""
    mt5 = RecordingMt5(GOOD_SCRIPT)
    feed = _feed(mt5, terminal_running=True)

    feed.connect()

    assert mt5.initialize_calls == 1
    assert feed.is_connected() is True


def test_attach_only_can_be_disabled_for_callers_that_may_launch():
    """The old behaviour stays available, but only by explicitly opting out."""
    mt5 = RecordingMt5(GOOD_SCRIPT)
    feed = _feed(mt5, terminal_running=False, attach_only=False)

    feed.connect()

    assert mt5.initialize_calls == 1, "opt-out callers keep the launch behaviour"


def test_waiting_reason_is_actionable():
    """The operator must be able to tell what to do from the message alone."""
    mt5 = RecordingMt5(GOOD_SCRIPT)
    feed = _feed(mt5, terminal_running=False)

    with pytest.raises(TerminalDisconnectedError) as exc:
        feed.connect()
    message = str(exc.value)
    assert "attach-only" in message
    assert "open the terminal" in message


def test_from_config_defaults_to_attach_only():
    """Config default must be attach-only, not launch-on-demand."""
    from xauusd.config import Config

    assert Config().mt5_attach_only is True