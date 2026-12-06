"""Notifications (master directive section 25).

Non-blocking by construction: the trading engine only calls ``enqueue``, which
never blocks and never raises - a bounded queue drops (and counts) overflow.
Delivery happens on a worker thread; channel failures are contained and
counted, never propagated.

External channels (Telegram, email) are DISABLED unless explicitly configured,
and every payload is redacted before it leaves the process. Nothing here sends
anything without an injected transport.
"""

from __future__ import annotations

import queue
import threading
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

from pydantic import Field, ValidationInfo, field_validator

from xauusd.domain import StrictModel, ensure_utc
from xauusd.journal import redact


class NotificationKind(str, Enum):
    TRADE_EXECUTED = "trade_executed"
    POSITION_CLOSED = "position_closed"
    STOP_HIT = "stop_hit"
    TARGET_HIT = "target_hit"
    RISK_VIOLATION = "risk_violation"
    CONNECTION_LOST = "connection_lost"
    STRATEGY_SUSPENDED = "strategy_suspended"
    EMERGENCY_STOP = "emergency_stop"
    UPCOMING_EVENT = "upcoming_event"
    ABNORMAL_MARKET = "abnormal_market"
    RECONCILIATION = "reconciliation"


class Notification(StrictModel):
    kind: NotificationKind
    severity: Literal["info", "warning", "critical"]
    title: str = Field(min_length=1)
    body: str = ""
    created_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("created_at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "created_at")


class Notifier(Protocol):
    name: str
    enabled: bool

    def send(self, n: Notification) -> None: ...


# ------------------------------------------------------------------ adapters


class DesktopNotifier:
    """Local desktop channel: appends to a log file (no external dependency)."""

    name = "desktop"
    enabled = True

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def send(self, n: Notification) -> None:
        line = f"{n.created_at.isoformat()} [{n.severity}] {n.kind.value}: {n.title} {n.body}\n"
        with self._lock:
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line)


class TelegramNotifier:
    """Telegram channel; disabled unless a bot token, chat id AND transport exist."""

    name = "telegram"

    def __init__(
        self,
        http_post: Callable[[str, dict], Any] | None = None,
        *,
        bot_token: str | None = None,
        chat_id: str | None = None,
    ) -> None:
        self._http_post = http_post
        self._token = bot_token
        self._chat_id = chat_id
        self.enabled = bool(http_post and bot_token and chat_id)

    def send(self, n: Notification) -> None:
        if not self.enabled:
            raise RuntimeError("telegram notifier is not configured")
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        self._http_post(url, {"chat_id": self._chat_id, "text": f"[{n.severity}] {n.title}\n{n.body}"})


class EmailNotifier:
    """Email channel; disabled unless a sender transport is injected."""

    name = "email"

    def __init__(self, send: Callable[[str, str], None] | None = None, *, to: str | None = None) -> None:
        self._send = send
        self._to = to
        self.enabled = bool(send and to)

    def send(self, n: Notification) -> None:
        if not self.enabled:
            raise RuntimeError("email notifier is not configured")
        assert self._send is not None and self._to is not None
        self._send(self._to, f"[{n.severity}] {n.title}\n{n.body}")


# ------------------------------------------------------------------ queue


class NotificationQueue:
    """Bounded, non-blocking queue with a contained worker thread."""

    def __init__(self, *, notifiers: list[Notifier], maxsize: int = 200, autostart: bool = True) -> None:
        self.notifiers = notifiers
        self._q: queue.Queue[Notification] = queue.Queue(maxsize=maxsize)
        self._lock = threading.Lock()
        self._counts = {"enqueued": 0, "delivered": 0, "dropped": 0, "failed": 0}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        if autostart:
            self.start()

    # ------------------------------------------------------------ public

    def enqueue(self, n: Notification) -> bool:
        """Never blocks, never raises. Returns False when dropped."""
        safe = n.model_copy(
            update={
                "title": _redact_text(n.title),
                "body": _redact_text(n.body),
                "payload": redact(n.payload),
            }
        )
        with self._lock:
            try:
                self._q.put_nowait(safe)
                self._counts["enqueued"] += 1
                self._idle.clear()
                return True
            except queue.Full:
                self._counts["dropped"] += 1
                return False

    def drain(self) -> None:
        """Deliver everything currently queued (used by tests and shutdown)."""
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            self._deliver(item)
        self._idle.set()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="notifications", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def wait_idle(self, timeout: float = 5.0) -> bool:
        return self._idle.wait(timeout=timeout)

    # ------------------------------------------------------------ worker

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.1)
            except queue.Empty:
                continue
            self._deliver(item)
            if self._q.empty():
                self._idle.set()

    def _deliver(self, n: Notification) -> None:
        delivered = 0
        failed = 0
        for notifier in self.notifiers:
            if not notifier.enabled:
                continue
            try:
                notifier.send(n)
                delivered += 1
            except Exception:
                failed += 1
        with self._lock:
            self._counts["delivered"] += delivered
            self._counts["failed"] += failed


_SECRET_MARKERS = ("password", "secret", "token", "credential", "api_key", "apikey", "private_key")


def _redact_text(text: str) -> str:
    """Redact ``key=value`` patterns for secret-looking keys in free text."""
    import re

    for marker in _SECRET_MARKERS:
        text = re.sub(
            rf"(?i)(\b{marker}\w*\s*[=:]\s*)(\S+)",
            r"\1***",
            text,
        )
    return text