"""Persistent execution state: intents, events, single-writer guard.

SQLite so an uncertain order state survives crashes and restarts: a TIMEOUT
intent stays unresolved until reconciliation adopts or clears it, and it can
never be silently resubmitted.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS execution_intents (
    intent_id  TEXT PRIMARY KEY,
    symbol     TEXT NOT NULL,
    side       TEXT NOT NULL,
    volume     TEXT NOT NULL,
    state      TEXT NOT NULL,
    ticket     INTEGER,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id  TEXT NOT NULL,
    status     TEXT NOT NULL,
    ticket     INTEGER,
    retcode    INTEGER NOT NULL,
    filled     TEXT NOT NULL,
    price      TEXT,
    created_at TEXT NOT NULL,
    detail     TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_intent ON execution_events(intent_id);
CREATE TABLE IF NOT EXISTS execution_writer (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    owner      TEXT NOT NULL,
    claimed_at TEXT NOT NULL
);
"""


class ExecutionStore:
    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # WAL + busy timeout: safe for two processes opening the same file
        # (the single-writer guard is enforced in the table, not by locking).
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None  # type: ignore[assignment]

    # ------------------------------------------------------------ writer guard

    def claim_writer(self, owner: str) -> None:
        from xauusd.execution.mt5 import ExecutionError

        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO execution_writer (id, owner, claimed_at) VALUES (1, ?, ?)",
                    (owner, datetime.now(UTC).isoformat()),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                self._conn.rollback()  # release the write lock before raising
                row = self._conn.execute("SELECT owner FROM execution_writer WHERE id = 1").fetchone()
                raise ExecutionError(f"another execution writer is active: {row['owner'] if row else '?'}") from exc

    def release_writer(self, owner: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM execution_writer WHERE id = 1 AND owner = ?", (owner,))
            self._conn.commit()

    # ------------------------------------------------------------ intents

    def record_intent(self, *, intent_id: str, symbol: str, side: str, volume: str,
                      state: str, payload: dict[str, Any], created_at: datetime) -> None:
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._conn.execute(
                "INSERT INTO execution_intents (intent_id, symbol, side, volume, state, payload, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (intent_id, symbol, side, volume, state, json.dumps(payload, default=str), created_at.isoformat(), now),
            )
            self._conn.commit()

    def update_state(self, intent_id: str, state: str, *, ticket: int | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE execution_intents SET state = ?, ticket = COALESCE(?, ticket), updated_at = ? WHERE intent_id = ?",
                (state, ticket, datetime.now(UTC).isoformat(), intent_id),
            )
            self._conn.commit()

    def get(self, intent_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM execution_intents WHERE intent_id = ?", (intent_id,)).fetchone()
        return dict(row) if row else None

    def unresolved(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM execution_intents WHERE state IN ('SUBMITTED', 'TIMEOUT', 'UNKNOWN') ORDER BY created_at"
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ events

    def record_event(self, *, intent_id: str, status: str, ticket: int | None, retcode: int,
                     filled: str, price: str | None, detail: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO execution_events (intent_id, status, ticket, retcode, filled, price, created_at, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (intent_id, status, ticket, retcode, filled, price, datetime.now(UTC).isoformat(), detail),
            )
            self._conn.commit()

    def events(self, intent_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM execution_events WHERE intent_id = ? ORDER BY id", (intent_id,)
            ).fetchall()
        return [dict(r) for r in rows]