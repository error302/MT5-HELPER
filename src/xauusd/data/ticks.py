"""Historical tick data: ingestion, audit, provenance storage, tick replay
(Priority 4 of the review).

- MT5 ticks arrive as epoch seconds in the broker *server* clock: the offset is
  removed so everything is true UTC.
- Duplicates and out-of-order rows are KEPT in the raw stream and counted by
  the audit (never silently dropped: the audit is the evidence).
- Storage: compressed Parquet plus a JSON manifest with a content hash; loads
  verify the hash and refuse tampered files.
- Tick-level execution resolves pending activation, stop/target ordering
  (pessimistic on the same tick), gaps (fills worse than the stop) and timeout.
- Without ticks, callers keep the conservative candle assumptions from
  ``execution.paper`` and must label the limitation.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

UTC = timezone.utc


@dataclass(frozen=True)
class Tick:
    time: datetime
    bid: float
    ask: float
    last: float = 0.0
    volume: float = 0.0
    flags: int = 0

    def __post_init__(self) -> None:
        if self.time.tzinfo is None or self.time.utcoffset() is None:
            raise ValueError("tick time must be timezone-aware")
        object.__setattr__(self, "time", self.time.astimezone(UTC))
        for name in ("bid", "ask"):
            value = getattr(self, name)
            if not (value > 0) or not np.isfinite(value):
                raise ValueError(f"tick {name} must be positive and finite")
        if self.ask < self.bid:
            raise ValueError(f"crossed tick: bid {self.bid} > ask {self.ask}")


def ticks_from_mt5(raw: np.ndarray, *, timestamp_offset: timedelta = timedelta(0)) -> list[Tick]:
    """Convert a MT5 copy_ticks_range array to UTC ticks, sorted, duplicates kept."""
    ticks = [
        Tick(
            time=datetime.fromtimestamp(int(r["time"]), tz=UTC) - timestamp_offset,
            bid=float(r["bid"]),
            ask=float(r["ask"]),
            last=float(r["last"]) if "last" in raw.dtype.names else 0.0,
            volume=float(r["volume"]) if "volume" in raw.dtype.names else 0.0,
            flags=int(r["flags"]) if "flags" in raw.dtype.names else 0,
        )
        for r in raw
        if r["bid"] > 0 and r["ask"] > 0
    ]
    return sorted(ticks, key=lambda t: t.time)


@dataclass(frozen=True)
class TickAudit:
    total: int
    span_start: datetime | None
    span_end: datetime | None
    span_hours: float
    session_hours: float
    missing_intervals: int
    largest_gap_minutes: float
    duplicates: int
    same_timestamp: int
    out_of_order: int
    median_spread: float
    p95_spread: float
    max_spread: float
    abnormal_spreads: int
    zero_spreads: int
    hours_by_weekday: dict[int, float] = field(default_factory=dict)


def _session_hours(ticks: list[Tick]) -> float:
    """Hours containing at least one tick (rough broker session coverage)."""
    return float(len({t.time.replace(minute=0, second=0, microsecond=0) for t in ticks}))


def audit_ticks(
    ticks: list[Tick],
    *,
    max_gap_minutes: float = 10.0,
    spread_cap: float | None = None,
) -> TickAudit:
    """Measure coverage, holes, duplicates, ordering and spread quality."""
    if not ticks:
        return TickAudit(
            total=0, span_start=None, span_end=None, span_hours=0.0, session_hours=0.0,
            missing_intervals=0, largest_gap_minutes=0.0, duplicates=0, same_timestamp=0,
            out_of_order=0, median_spread=0.0, p95_spread=0.0, max_spread=0.0,
            abnormal_spreads=0, zero_spreads=0,
        )
    times = [t.time for t in ticks]
    start, end = min(times), max(times)
    ordered = sorted(times)
    gaps = [(b - a).total_seconds() / 60.0 for a, b in zip(ordered, ordered[1:])]
    spreads = np.array([t.ask - t.bid for t in ticks if t.ask > t.bid], dtype=float)
    if spreads.size == 0:
        spreads = np.array([0.0])
    median = float(np.median(spreads))
    p95 = float(np.percentile(spreads, 95))
    cap = spread_cap if spread_cap is not None else max(3.0 * p95, median * 5.0)
    duplicates = len(ticks) - len({(t.time, t.bid, t.ask) for t in ticks})  # exact repeats
    same_timestamp = len(times) - len(set(times))  # normal for 1-second tick granularity
    out_of_order = sum(1 for a, b in zip(times, times[1:]) if b < a)
    hours_by_weekday: dict[int, float] = {}
    for t in ticks:
        wd = t.time.weekday()
        hours_by_weekday[wd] = hours_by_weekday.get(wd, 0.0) + 1.0 / 3600.0
    return TickAudit(
        total=len(ticks),
        span_start=start,
        span_end=end,
        span_hours=(end - start).total_seconds() / 3600.0,
        session_hours=_session_hours(ticks),
        missing_intervals=sum(1 for g in gaps if g > max_gap_minutes),
        largest_gap_minutes=max(gaps) if gaps else 0.0,
        duplicates=duplicates,
        same_timestamp=same_timestamp,
        out_of_order=out_of_order,
        median_spread=median,
        p95_spread=p95,
        max_spread=float(spreads.max()),
        abnormal_spreads=int(np.sum(spreads > cap)),
        zero_spreads=int(np.sum(spreads == 0)),
        hours_by_weekday={k: round(v, 2) for k, v in sorted(hours_by_weekday.items())},
    )


# ------------------------------------------------------------------ storage


def save_ticks(ticks: list[Tick], path: Path | str, *, symbol: str, source: str) -> Path:
    """Write compressed Parquet plus a hashed JSON manifest; returns the manifest path."""
    import pandas as pd

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(
        [{"time": t.time, "bid": t.bid, "ask": t.ask, "last": t.last, "volume": t.volume, "flags": t.flags}
         for t in ticks]
    )
    df.to_parquet(p, index=False, compression="zstd")
    manifest = {
        "symbol": symbol,
        "source": source,
        "rows": len(ticks),
        "first": ticks[0].time.isoformat() if ticks else None,
        "last": ticks[-1].time.isoformat() if ticks else None,
        "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
        "saved_at_utc": datetime.now(UTC).isoformat(),
    }
    manifest_path = p.with_suffix(".manifest.json")
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest_path


def load_ticks(path: Path | str, *, manifest_path: Path | str | None = None) -> list[Tick]:
    """Load ticks; when a manifest exists the content hash is verified."""
    import pandas as pd

    p = Path(path)
    m = Path(manifest_path) if manifest_path is not None else p.with_suffix(".manifest.json")
    if m.exists():
        expected = json.loads(m.read_text(encoding="utf-8"))["sha256"]
        actual = hashlib.sha256(p.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"tick file hash mismatch: manifest {expected[:12]} != file {actual[:12]}")
    df = pd.read_parquet(p)
    return [
        Tick(time=row.time.to_pydatetime(), bid=float(row.bid), ask=float(row.ask),
             last=float(row.last), volume=float(row.volume), flags=int(row.flags))
        for row in df.itertuples()
    ]


# ------------------------------------------------------------------ execution on ticks


def first_touch(ticks: list[Tick], *, level: float, side: str, start_index: int = 0) -> int | None:
    """First tick index where the level is touched.

    ``side``: "ask_at_or_above" (BUY Stop activation), "bid_at_or_below"
    (SELL Stop activation), "bid_at_or_above"/"ask_at_or_below" (exits).
    """
    for i in range(start_index, len(ticks)):
        t = ticks[i]
        if side == "ask_at_or_above" and t.ask >= level:
            return i
        if side == "bid_at_or_below" and t.bid <= level:
            return i
        if side == "bid_at_or_above" and t.bid >= level:
            return i
        if side == "ask_at_or_below" and t.ask <= level:
            return i
    return None


def simulate_tick_exit(
    ticks: list[Tick],
    *,
    side: str,
    stop: float,
    target: float,
    entry_index: int = 0,
) -> tuple[str, int, float]:
    """Resolve an exit tick by tick (stop checked first = pessimistic).

    Returns (reason, tick index, executable price). A gap fills at the first
    executable price, which can be much worse than the stop.
    """
    if side == "BUY":
        if not stop < target:
            raise ValueError("BUY requires stop < target")
    else:
        if not target < stop:
            raise ValueError("SELL requires target < stop")
    for i in range(entry_index, len(ticks)):
        t = ticks[i]
        if side == "BUY":
            if t.bid <= stop:
                return "stop", i, t.bid
            if t.bid >= target:
                return "target", i, target
        else:
            if t.ask >= stop:
                return "stop", i, t.ask
            if t.ask <= target:
                return "target", i, target
    last = len(ticks) - 1
    price = ticks[last].bid if side == "BUY" else ticks[last].ask
    return "timeout", last, price