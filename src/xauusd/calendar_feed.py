"""Public weekly schedule for demo event gating, with explicit provenance.

This is a third-party schedule, not a complete news/shock feed or evidence
of historical point-in-time coverage. Failures and old weeks block entries.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from xauusd.domain import MarketEvent, Importance, SourceHealth, SourceStatus

URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
UTC = timezone.utc
NY = ZoneInfo("America/New_York")


def _week(value: datetime):
    local = value.astimezone(NY).date()
    return local - timedelta(days=(local.weekday()+1) % 7)


def parse_calendar(rows: list, *, now: datetime) -> list[MarketEvent]:
    if not isinstance(rows, list) or not rows:
        raise ValueError("empty or invalid calendar does not prove coverage")
    dates = []
    events = []
    for row in rows:
        at = datetime.fromisoformat(row["date"])
        if at.tzinfo is None:
            raise ValueError("calendar time must have an offset")
        dates.append(at)
        if row.get("country") != "USD" or row.get("impact") != "High":
            continue
        title = str(row["title"]).strip()
        if not title:
            raise ValueError("calendar event has no title")
        identity = hashlib.sha256(f"{title}|{at.isoformat()}".encode()).hexdigest()[:24]
        events.append(MarketEvent(event_id=identity, title=title, importance=Importance.HIGH,
                                  scheduled_utc=at, source=URL))
    if any(_week(at) != _week(now) for at in dates):
        raise ValueError("calendar does not describe the current week")
    if not events:
        raise ValueError("no high-impact USD schedule; coverage cannot be established")
    return sorted(events, key=lambda e: e.scheduled_utc)


def fetch_calendar(cache_dir: Path, *, now: datetime | None = None, fetch=None):
    now = now or datetime.now(UTC)
    path = Path(cache_dir) / "weekly.json"
    retry_path = path.parent / "retry.json"
    lock_path = path.parent / "fetch.lock"
    locked = False
    attempted = False

    def cached_result():
        cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        if cached:
            fetched = datetime.fromisoformat(cached["fetched_at"])
            if fetched.tzinfo and timedelta(0) <= now-fetched < timedelta(minutes=4):
                events = parse_calendar(cached["rows"], now=now)
                return SourceHealth(name="calendar", status=SourceStatus.OK, last_success_utc=fetched,
                                    detail=f"Demo public weekly schedule; sha256={cached['sha256']}"), events
        if retry_path.exists():
            retry = json.loads(retry_path.read_text(encoding="utf-8"))
            until = datetime.fromisoformat(retry["retry_at"])
            if until > now:
                return SourceHealth(name="calendar", status=SourceStatus.ERROR,
                                    detail=f"Calendar retry after {until.isoformat()}: {retry['reason']}"), []
        return None

    try:
        result = cached_result()
        if result is not None:
            return result
        path.parent.mkdir(parents=True, exist_ok=True)
        # Share a short fetch lease across the executor, observer and MCP.
        # A crashed collector cannot leave a permanent lock. The network
        # timeout is ten seconds; the lease is deliberately longer.
        if lock_path.exists():
            at = datetime.fromisoformat(json.loads(lock_path.read_text())["at"])
            if now-at > timedelta(minutes=1):
                lock_path.unlink(missing_ok=True)
        try:
            with lock_path.open("x", encoding="utf-8") as lock:
                locked = True
                lock.write(json.dumps({"at":now.isoformat()}))
        except FileExistsError:
            return SourceHealth(name="calendar", status=SourceStatus.ERROR,
                                detail="Calendar refresh in progress; entries withheld"), []
        result = cached_result()
        if result is not None:
            return result
        if fetch is None:
            import httpx
            def fetch(url):
                response = httpx.get(url, timeout=10, follow_redirects=False)
                response.raise_for_status()
                return response.json()
        attempted = True
        rows = fetch(URL)
        events = parse_calendar(rows, now=now)
        digest = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
        record = {"source": URL, "fetched_at": now.isoformat(), "sha256": digest, "rows": rows}
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(record, indent=2), encoding="utf-8")
        temporary.replace(path)
        retry_path.unlink(missing_ok=True)
        return SourceHealth(name="calendar", status=SourceStatus.OK, last_success_utc=now,
                            detail=f"Demo public weekly schedule; sha256={digest}"), events
    except Exception as exc:
        detail = type(exc).__name__
        if attempted:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            if status is not None:
                detail += f" HTTP {status}"
            until = now + timedelta(minutes=15 if status == 429 else 5)
            retry_after = response.headers.get("Retry-After") if response is not None else None
            if retry_after:
                try:
                    requested = now + timedelta(seconds=float(retry_after))
                except (ValueError, OverflowError):
                    try:
                        requested = parsedate_to_datetime(retry_after)
                        if requested.tzinfo is None:
                            requested = requested.replace(tzinfo=UTC)
                    except (ValueError, TypeError, OverflowError):
                        requested = now
                until = max(until, requested)
            detail += f"; retry after {until.isoformat()}"
            try:
                temporary = retry_path.with_suffix(f".{os.getpid()}.tmp")
                temporary.write_text(json.dumps({"retry_at":until.isoformat(), "reason":detail}),encoding="utf-8")
                temporary.replace(retry_path)
            except OSError:
                pass  # Unwritable cache still blocks; no success is invented.
        return SourceHealth(name="calendar", status=SourceStatus.ERROR,
                            detail=f"Calendar coverage unavailable: {detail}"), []
    finally:
        if locked:
            lock_path.unlink(missing_ok=True)
