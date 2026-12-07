"""The broker clock offset must reach the feed from config.

Measured on 2026-12-06: this broker's tick clock runs exactly +120 minutes
against UTC. Without the offset every quote is rejected as "in the future" and
the system blocks itself permanently - which is what happened to the forward
test: it logged only stale/market-closed lines and never a real cycle, because
``Mt5Feed(...)`` was constructed directly and left the offset at zero.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from xauusd.data.mt5_feed import Mt5Feed
from xauusd.domain import Quote
from xauusd.config import load_config

UTC = timezone.utc
TICK_EPOCH = 1_796_607_292  # 2026-12-07T01:34:52Z on the broker clock


class FakeTick:
    bid = 3801.96
    ask = 3802.61
    last = 0.0
    volume = 0
    volume_real = 0.0
    time = TICK_EPOCH
    time_msc = TICK_EPOCH * 1000


class FakeTerminalInfo:
    connected = True


class _FakeAccount:
    login = 12345678
    trade_mode = 0  # DEMO


class FakeMt5:
    terminal_connected = True

    @staticmethod
    def initialize(*a, **k):
        return True

    @staticmethod
    def login(*a, **k):
        return True

    @staticmethod
    def account_info():
        return None

    @staticmethod
    def shutdown():
        return None

    @staticmethod
    def terminal_info():
        return FakeTerminalInfo()

    @staticmethod
    def account_info():
        return _FakeAccount()

    @staticmethod
    def last_error():
        return (0, "ok")

    @staticmethod
    def symbol_info_tick(symbol):
        return FakeTick()


def _config_with_offset(minutes: int):
    cfg = load_config()
    return cfg.model_copy(update={"broker_timestamp_offset_minutes": minutes}) if hasattr(cfg, "model_copy") else cfg


def test_from_config_reads_the_measured_clock_offset():
    feed = Mt5Feed.from_config(load_config(), expected_mode=None)
    expected = load_config().broker_timestamp_offset_minutes
    assert feed._timestamp_offset == timedelta(minutes=expected), (
        "from_config must carry the configured broker clock offset"
    )


def test_offset_of_zero_reports_a_future_tick():
    """The failure mode this bug produced: a +120 min broker clock with a zero
    offset raises 'tick is in the future' instead of returning a usable quote."""
    feed = Mt5Feed(mt5_module=FakeMt5, timestamp_offset_minutes=0)
    feed.connect()
    now = datetime.fromtimestamp(TICK_EPOCH, tz=UTC) - timedelta(minutes=120)
    with pytest.raises(Exception, match="future"):
        feed.get_quote("XAUUSD", now=now)
    feed.disconnect()


def test_configured_offset_accepts_the_same_tick():
    """With the measured offset the exact same tick becomes a usable quote."""
    feed = Mt5Feed(mt5_module=FakeMt5, timestamp_offset_minutes=120)
    feed.connect()
    now = datetime.fromtimestamp(TICK_EPOCH, tz=UTC) - timedelta(minutes=120)
    q = feed.get_quote("XAUUSD", now=now)
    assert isinstance(q, Quote)
    assert q.bid == FakeTick.bid
    assert q.time == now, "the quote time must be the corrected broker time"
    feed.disconnect()


def test_every_entry_point_wires_the_offset_from_config():
    """Guard against a direct Mt5Feed(...) construction dropping the offset.

    Any script that talks to the terminal must derive the offset from config.
    """
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    offenders: list[str] = []
    for path in sorted(list((root / "scripts").glob("*.py")) + list((root / "src").rglob("*.py"))):
        if path.name == "mt5_feed.py":
            continue  # the implementation, not an entry point
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in re.finditer(r"Mt5Feed\(", text):
            start, end = match.start(), match.end()
            # look at the constructor call's own argument list only
            depth = 1
            i = end
            while i < len(text) and depth:
                if text[i] == "(":
                    depth += 1
                elif text[i] == ")":
                    depth -= 1
                i += 1
            call = text[start:i]
            if "Mt5Feed.from_config" in call:
                continue
            if "timestamp_offset_minutes" not in call:
                # from_config's own construction is the legitimate exception
                preceding = text[max(0, start - 400):start]
                if "class Mt5Feed" in preceding or "from_config" in preceding:
                    continue
                line = text[:start].count("\n") + 1
                offenders.append(f"{path.name}:{line}")
    assert not offenders, (
        "these construct the feed without the broker clock offset:\n  " + "\n  ".join(offenders)
    )