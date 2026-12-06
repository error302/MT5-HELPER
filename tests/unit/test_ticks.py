"""Priority 4 tests: tick ingestion, audit, storage and tick-level execution.

Covers: UTC normalization with broker server-time offset, duplicate and
ordering detection, missing intervals, abnormal spreads, provenance-hashed
Parquet storage, and tick-level resolution of pending activation, stop/target
ordering, partial closures and gaps.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from xauusd.data.ticks import (
    Tick,
    audit_ticks,
    first_touch,
    load_ticks,
    save_ticks,
    simulate_tick_exit,
    ticks_from_mt5,
)

UTC = timezone.utc
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def tick(seconds: int, bid: float = 4000.0, ask: float | None = None, **over) -> Tick:
    base = dict(
        time=T0 + timedelta(seconds=seconds),
        bid=bid,
        ask=ask if ask is not None else bid + 0.4,
    )
    base.update(over)
    return Tick(**base)


def raw_array(rows: list[tuple[int, float, float]]) -> np.ndarray:
    return np.array(
        [(t, bid, ask, 0.0, 0.0, 0) for (t, bid, ask) in rows],
        dtype=[("time", "<i8"), ("bid", "<f8"), ("ask", "<f8"), ("last", "<f8"),
               ("volume", "<f8"), ("flags", "<i4")],
    )


# ------------------------------------------------------------------ tick model


def test_tick_rejects_naive_time():
    with pytest.raises(ValueError):
        Tick(time=datetime(2026, 12, 1, 10, 0), bid=4000.0, ask=4000.4)


def test_tick_rejects_crossed_or_nonpositive():
    with pytest.raises(ValueError):
        Tick(time=T0, bid=4000.5, ask=4000.4)
    with pytest.raises(ValueError):
        Tick(time=T0, bid=0.0, ask=4000.4)


def test_tick_normalizes_to_utc():
    t = Tick(time=datetime(2026, 12, 1, 13, 0, tzinfo=timezone(timedelta(hours=3))), bid=4000.0, ask=4000.4)
    assert t.time == T0 and t.time.tzinfo is UTC


# ------------------------------------------------------------------ mt5 conversion


def test_ticks_from_mt5_applies_server_offset_and_sorts():
    epoch = int(T0.timestamp())
    # server clock is 2 hours AHEAD, so a server stamp of T0+2h is really T0
    raw = raw_array([(epoch + 7202, 4000.2, 4000.6), (epoch + 7200, 4000.0, 4000.4), (epoch + 7201, 4000.1, 4000.5)])
    ticks = ticks_from_mt5(raw, timestamp_offset=timedelta(hours=2))
    assert [t.bid for t in ticks] == [4000.0, 4000.1, 4000.2], "sorted chronologically"
    assert ticks[0].time == T0, "offset removed so times are true UTC"


def test_ticks_from_mt5_keeps_duplicates_for_audit():
    epoch = int(T0.timestamp())
    raw = raw_array([(epoch, 4000.0, 4000.4), (epoch, 4000.0, 4000.4)])
    ticks = ticks_from_mt5(raw)
    assert len(ticks) == 2
    assert audit_ticks(ticks).duplicates == 1


# ------------------------------------------------------------------ audit


def test_audit_counts_duplicates_and_ordering():
    ticks = [tick(0), tick(5), tick(5), tick(3)]  # duplicate + out of order
    a = audit_ticks(ticks)
    assert a.total == 4
    assert a.duplicates == 1
    assert a.out_of_order == 1


def test_audit_missing_intervals():
    ticks = [tick(0), tick(60), tick(60 + 3600), tick(60 + 3600 + 30)]
    a = audit_ticks(ticks, max_gap_minutes=10)
    assert a.missing_intervals == 1  # the 1-hour hole
    assert a.largest_gap_minutes == pytest.approx(60.0)


def test_audit_spreads():
    ticks = [tick(i, bid=4000.0, ask=4000.0 + (20.0 if i == 10 else 0.4)) for i in range(20)]
    a = audit_ticks(ticks, spread_cap=1.0)
    assert a.abnormal_spreads == 1
    assert a.max_spread == pytest.approx(20.0)
    assert a.median_spread == pytest.approx(0.4)


def test_audit_span_and_coverage():
    ticks = [tick(0), tick(3600)]
    a = audit_ticks(ticks)
    assert a.span_start == T0
    assert a.span_hours == pytest.approx(1.0)
    assert a.session_hours > 0


# ------------------------------------------------------------------ storage


def test_save_load_roundtrip_and_manifest(tmp_path):
    ticks = [tick(0), tick(1), tick(2)]
    manifest = save_ticks(ticks, tmp_path / "t.parquet", symbol="XAUUSD", source="test")
    import json
    from pathlib import Path

    data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    assert data["rows"] == 3
    assert data["symbol"] == "XAUUSD"
    loaded = load_ticks(tmp_path / "t.parquet")
    assert [t.bid for t in loaded] == [t.bid for t in ticks]


def test_load_detects_tampering(tmp_path):
    manifest = save_ticks([tick(0)], tmp_path / "t.parquet", symbol="XAUUSD", source="test")
    (tmp_path / "t.parquet").write_bytes((tmp_path / "t.parquet").read_bytes() + b"x")
    with pytest.raises(ValueError, match="hash"):
        load_ticks(tmp_path / "t.parquet", manifest_path=manifest)


# ------------------------------------------------------------------ execution on ticks


def test_first_touch_buy_stop_activates_on_ask():
    ticks = [tick(0), tick(1, bid=4004.0, ask=4004.4), tick(2)]
    assert first_touch(ticks, level=4004.2, side="ask_at_or_above") == 1
    assert first_touch(ticks, level=3990.0, side="bid_at_or_below") is None


def test_simulate_tick_exit_target_first():
    ticks = [tick(0), tick(1, bid=4010.0, ask=4010.4), tick(2, bid=3980.0, ask=3980.4)]
    reason, idx, price = simulate_tick_exit(ticks, side="BUY", stop=3990.0, target=4009.5, entry_index=0)
    assert reason == "target" and idx == 1
    assert price == pytest.approx(4009.5)


def test_simulate_tick_exit_stop_first():
    ticks = [tick(0), tick(1, bid=3990.0, ask=3990.4), tick(2, bid=4010.0, ask=4010.4)]
    reason, idx, price = simulate_tick_exit(ticks, side="BUY", stop=3990.0, target=4009.5, entry_index=0)
    assert reason == "stop" and idx == 1
    assert price == pytest.approx(3990.0)


def test_simulate_tick_exit_same_tick_is_pessimistic():
    ticks = [tick(0), tick(1, bid=3990.0, ask=4010.4)]  # both levels inside one tick
    reason, _, _ = simulate_tick_exit(ticks, side="BUY", stop=3990.0, target=4009.5, entry_index=0)
    assert reason == "stop"


def test_simulate_tick_exit_gap_fills_worse():
    ticks = [tick(0), tick(1, bid=3970.0, ask=3970.4)]  # gapped far below the stop
    reason, _, price = simulate_tick_exit(ticks, side="BUY", stop=3990.0, target=4009.5, entry_index=0)
    assert reason == "stop"
    assert price == pytest.approx(3970.0)  # worse than the stop price


def test_simulate_tick_exit_sell_side():
    ticks = [tick(0), tick(1, bid=4012.0, ask=4012.4)]
    reason, _, price = simulate_tick_exit(ticks, side="SELL", stop=4012.0, target=3980.0, entry_index=0)
    assert reason == "stop" and price == pytest.approx(4012.4)  # ask for SELL stop


def test_simulate_tick_exit_timeout():
    ticks = [tick(i) for i in range(5)]
    reason, idx, _ = simulate_tick_exit(ticks, side="BUY", stop=3990.0, target=4010.0, entry_index=0)
    assert reason == "timeout" and idx == 4