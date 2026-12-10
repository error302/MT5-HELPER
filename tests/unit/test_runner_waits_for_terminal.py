"""The runner must WAIT while MT5 is closed, not exit.

The owner's requirement: "the bot should resume its activities only when I
reopen the mt5". Combined with the attach-only feed, that only works if a closed
terminal makes the runner idle rather than quit - a runner that exits would stop
working every time the operator closed MT5 and would need to be re-launched by
hand.

The module is loaded from ``scripts/run_demo.py`` by path, so the behaviour is
tested against the real shipped script rather than a copy.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from xauusd.data.mt5_feed import (
    AccountMismatchError,
    AuthorizationFailedError,
    TerminalDisconnectedError,
)

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "run_demo.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("run_demo_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def event(self, kind, payload):
        self.events.append((kind, payload))


class FakeFeed:
    """Raises ``not_running`` times, then connects."""

    def __init__(self, not_running: int) -> None:
        self.not_running = not_running
        self.attempts = 0

    def connect(self) -> None:
        self.attempts += 1
        if self.attempts <= self.not_running:
            raise TerminalDisconnectedError(
                "MT5 terminal is not running (attach-only: the feed never launches it). "
                "The bot will resume when you open the terminal."
            )


def test_closed_terminal_is_waited_on_not_fatal():
    runner = _load_runner()
    feed = FakeFeed(not_running=3)
    sleeps: list[float] = []

    runner.time = type("T", (), {"sleep": staticmethod(lambda s: sleeps.append(s))})()

    runner.connect_when_terminal_available(feed, FakeJournal(), poll_seconds=20.0)

    assert feed.attempts == 4, "it must keep connecting until the terminal is open"
    assert sleeps == [20.0, 20.0, 20.0]
    assert feed.attempts - 1 == len(sleeps), "one wait per closed-terminal attempt"


def test_waiting_is_journaled_once():
    runner = _load_runner()
    journal = FakeJournal()
    feed = FakeFeed(not_running=2)
    runner.time = type("T", (), {"sleep": staticmethod(lambda _s: None)})()

    runner.connect_when_terminal_available(feed, journal, poll_seconds=0.0)

    waiting = [e for e in journal.events if e[0] == "waiting_for_terminal"]
    assert len(waiting) == 1, "the reason is recorded once, not spammed every poll"
    assert "attach-only" in waiting[0][1]["reason"]


def test_other_terminal_errors_are_raised_immediately():
    """Authorization and identity refusals need operator action, not a poll loop."""
    runner = _load_runner()

    class Refusing(FakeFeed):
        def connect(self) -> None:
            self.attempts += 1
            raise TerminalDisconnectedError("terminal initialize failed after 3 attempts")

    feed = Refusing(not_running=0)
    with pytest.raises(TerminalDisconnectedError, match="initialize failed"):
        runner.connect_when_terminal_available(feed, FakeJournal(), poll_seconds=0.0)
    assert feed.attempts == 1, "a real terminal fault must not be retried forever"