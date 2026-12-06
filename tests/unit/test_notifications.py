"""Notifications tests (directive section 25).

Requirements: notifications never block the trading engine, failures are
contained, secrets are redacted, external channels are disabled unless
explicitly configured, and delivery is observable through counters.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from xauusd.notifications import (
    DesktopNotifier,
    Notification,
    NotificationKind,
    NotificationQueue,
    TelegramNotifier,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def note(**over) -> Notification:
    base = dict(
        kind=NotificationKind.TRADE_EXECUTED, severity="info",
        title="BUY 0.10 XAUUSD filled", body="ticket 123", created_at=NOW,
    )
    base.update(over)
    return Notification(**base)


class RecordingNotifier:
    def __init__(self, name: str = "rec", *, enabled: bool = True, fail: bool = False) -> None:
        self.name = name
        self.enabled = enabled
        self.fail = fail
        self.sent: list[Notification] = []

    def send(self, n: Notification) -> None:
        if self.fail:
            raise RuntimeError("channel down")
        self.sent.append(n)


# ------------------------------------------------------------------ model


def test_notification_rejects_unknown_kind():
    with pytest.raises(ValidationError):
        Notification(kind="not_a_kind", severity="info", title="t", body="b", created_at=NOW)


def test_notification_rejects_naive_timestamp():
    with pytest.raises(ValidationError):
        Notification(kind=NotificationKind.RISK_VIOLATION, severity="warning", title="t", body="b",
                     created_at=datetime(2026, 12, 6, 12, 0))


def test_secrets_are_redacted_on_enqueue():
    q = NotificationQueue(notifiers=[RecordingNotifier()], maxsize=10)
    q.enqueue(note(title="login", body="password=hunter2", payload={"api_token": "tok", "note": "ok"}))
    q.drain()
    delivered = q.notifiers[0].sent[0]
    assert "hunter2" not in delivered.body
    assert delivered.payload["api_token"] == "***"
    assert delivered.payload["note"] == "ok"


# ------------------------------------------------------------------ non-blocking behaviour


def test_enqueue_never_blocks_when_full():
    rec = RecordingNotifier()
    q = NotificationQueue(notifiers=[rec], maxsize=2, autostart=False)
    assert q.enqueue(note()) is True
    assert q.enqueue(note()) is True
    assert q.enqueue(note()) is False  # dropped, never blocks the trading loop
    assert q.stats()["dropped"] == 1


def test_enqueue_never_raises_on_bad_notifier():
    rec = RecordingNotifier(fail=True)
    q = NotificationQueue(notifiers=[rec], maxsize=2)
    assert q.enqueue(note()) is True
    q.drain()  # failure is contained
    assert q.stats()["failed"] >= 1


def test_drain_delivers_to_enabled_only():
    on = RecordingNotifier("on")
    off = RecordingNotifier("off", enabled=False)
    q = NotificationQueue(notifiers=[on, off], maxsize=5)
    q.enqueue(note())
    q.drain()
    assert len(on.sent) == 1
    assert off.sent == []


def test_worker_thread_start_stop():
    rec = RecordingNotifier()
    q = NotificationQueue(notifiers=[rec], maxsize=5)
    q.start()
    try:
        q.enqueue(note())
        assert q.wait_idle(timeout=5.0)
        assert len(rec.sent) == 1
    finally:
        q.stop()


def test_stats_shape():
    q = NotificationQueue(notifiers=[RecordingNotifier()], maxsize=5)
    q.enqueue(note())
    q.drain()
    s = q.stats()
    for key in ("enqueued", "delivered", "dropped", "failed"):
        assert key in s


# ------------------------------------------------------------------ channel adapters


def test_desktop_notifier_writes_file(tmp_path):
    path = tmp_path / "desk.log"
    n = DesktopNotifier(path=path)
    assert n.enabled is True
    n.send(note())
    assert "BUY 0.10 XAUUSD filled" in path.read_text(encoding="utf-8")


def test_telegram_disabled_without_configuration():
    assert TelegramNotifier(http_post=None).enabled is False
    sent: list = []
    enabled = TelegramNotifier(http_post=lambda *a: sent.append(a), bot_token="t", chat_id="c")
    assert enabled.enabled is True
    enabled.send(note())
    assert sent, "configured telegram posts through the injected transport"