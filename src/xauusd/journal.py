"""Persistent, append-only audit journal (master directive sections 23-24).

SQLite-backed record of every decision, order intent/event, risk block, fill,
stop change, prediction and owner action. Records are immutable: there is no
update or delete path. Secret-bearing fields are redacted before storage, so
credentials can never be written to the journal or its exports.

Single-writer assumption: one Journal instance per process, guarded by a lock.
"""

from __future__ import annotations

import csv
import json
import sqlite3
import threading
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

from xauusd.domain import Decision, ensure_utc

UTC = timezone.utc

VALID_KINDS = frozenset(
    {
        "decision",
        "order_intent",
        "order_event",
        "risk_block",
        "fill",
        "stop_change",
        "owner_action",
        "prediction",
        "source_health",
        "session",
    }
)

_SECRET_MARKERS = ("password", "secret", "token", "credential", "api_key", "apikey", "private_key")
_REDACTED = "***"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS journal (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    symbol      TEXT,
    decision_id TEXT,
    created_at  TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    payload     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_kind ON journal(kind);
CREATE INDEX IF NOT EXISTS idx_journal_symbol ON journal(symbol);
CREATE INDEX IF NOT EXISTS idx_journal_created ON journal(created_at);
CREATE INDEX IF NOT EXISTS idx_journal_decision ON journal(decision_id);
"""


class JournalError(Exception):
    """Raised for invalid journal records or forbidden mutations."""


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in _SECRET_MARKERS)


def redact(value: Any) -> Any:
    """Recursively replace secret-bearing values with ``***``."""
    if isinstance(value, dict):
        return {
            k: (_REDACTED if _is_secret_key(str(k)) else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def _json_default(obj: Any) -> str:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"payload value of type {type(obj).__name__} is not JSON-serializable")


def _iso(value: datetime) -> str:
    normalized = ensure_utc(value, "timestamp")
    assert normalized is not None
    return normalized.isoformat()


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


class Journal:
    """Append-only SQLite audit journal."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------ lifecycle

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> "Journal":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise JournalError("journal is closed")
        return self._conn

    # ------------------------------------------------------------ append

    def append(
        self,
        *,
        kind: str,
        payload: dict[str, Any],
        created_at: datetime,
        symbol: str | None = None,
        decision_id: str | None = None,
    ) -> int:
        if kind not in VALID_KINDS:
            raise JournalError(f"unknown journal kind {kind!r}; allowed: {sorted(VALID_KINDS)}")
        if not isinstance(payload, dict):
            raise JournalError("payload must be a dict")
        try:
            created_iso = _iso(created_at)
        except ValueError as exc:
            raise JournalError(str(exc)) from exc
        recorded_iso = datetime.now(UTC).isoformat()
        safe_payload = redact(payload)
        try:
            payload_text = json.dumps(safe_payload, default=_json_default, sort_keys=True)
        except TypeError as exc:
            raise JournalError(f"payload is not JSON-serializable: {exc}") from exc
        with self._lock:
            conn = self._require_conn()
            cur = conn.execute(
                "INSERT INTO journal (kind, symbol, decision_id, created_at, recorded_at, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (kind, symbol, decision_id, created_iso, recorded_iso, payload_text),
            )
            conn.commit()
            return int(cur.lastrowid)

    def append_decision(self, decision: Decision) -> int:
        """Record a Decision (redacted, JSON-safe) under kind ``decision``."""
        payload = decision.model_dump(mode="json")
        return self.append(
            kind="decision",
            payload=payload,
            symbol=decision.symbol,
            decision_id=decision.decision_id,
            created_at=decision.created_at,
        )

    # ------------------------------------------------------------ forbidden mutations

    def update(self, entry_id: int, **_: Any) -> None:
        raise JournalError("journal records are immutable: updates are forbidden")

    def delete(self, entry_id: int) -> None:
        raise JournalError("journal records are immutable: deletes are forbidden")

    # ------------------------------------------------------------ queries

    def query(
        self,
        *,
        kind: str | None = None,
        kinds: Iterable[str] | None = None,
        symbol: str | None = None,
        decision_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
        newest_first: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if kinds is not None:
            kinds_list = list(kinds)
            if not kinds_list:
                return []
            clauses.append(f"kind IN ({','.join('?' for _ in kinds_list)})")
            params.extend(kinds_list)
        if symbol is not None:
            clauses.append("symbol = ?")
            params.append(symbol)
        if decision_id is not None:
            clauses.append("decision_id = ?")
            params.append(decision_id)
        if start is not None:
            clauses.append("created_at >= ?")
            params.append(_iso(start))
        if end is not None:
            clauses.append("created_at <= ?")
            params.append(_iso(end))

        sql = "SELECT * FROM journal"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id DESC" if newest_first else " ORDER BY created_at ASC, id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_dict(r) for r in rows]

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "kind": row["kind"],
            "symbol": row["symbol"],
            "decision_id": row["decision_id"],
            "created_at": _parse_iso(row["created_at"]),
            "recorded_at": _parse_iso(row["recorded_at"]),
            "payload": json.loads(row["payload"]),
        }

    def count(self, *, kind: str | None = None) -> int:
        with self._lock:
            conn = self._require_conn()
            if kind is None:
                row = conn.execute("SELECT COUNT(*) AS n FROM journal").fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS n FROM journal WHERE kind = ?", (kind,)).fetchone()
        return int(row["n"])

    def latest(self, *, kind: str) -> dict[str, Any] | None:
        rows = self.query(kind=kind, limit=1, newest_first=True)
        return rows[0] if rows else None

    # ------------------------------------------------------------ export

    def export_csv(self, path: Path | str) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        rows = self.query()
        with out.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=["id", "kind", "symbol", "decision_id", "created_at", "recorded_at", "payload"],
            )
            writer.writeheader()
            for r in rows:
                writer.writerow(
                    {
                        "id": r["id"],
                        "kind": r["kind"],
                        "symbol": r["symbol"] or "",
                        "decision_id": r["decision_id"] or "",
                        "created_at": r["created_at"].isoformat(),
                        "recorded_at": r["recorded_at"].isoformat(),
                        "payload": json.dumps(r["payload"], sort_keys=True),
                    }
                )
        return out