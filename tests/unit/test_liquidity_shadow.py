from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import runpy
from pathlib import Path
import sqlite3

from chart_monitor.ict_preview import enrich
from chart_monitor.liquidity import M5, M15, plan, reference_levels, scan, session_name
from chart_monitor.preview import unavailable
from chart_monitor.shadow import replay, update_journal
from xauusd.domain import Bar, Side

BASE = datetime(2026, 11, 10, tzinfo=timezone.utc)
SNAPSHOT = runpy.run_path(str(Path(__file__).with_name("test_setup_preview.py")))["snapshot"]


def bar(at, timeframe, open_=100, high=100.8, low=99.4, close=100):
    return Bar(symbol="XAUUSD", timeframe=timeframe, time=at, open=open_, high=high,
               low=low, close=close, tick_volume=100)


def fixture():
    asia = [bar(BASE + i * M15, "M15", 95, 101, 86, 95) for i in range(20)]
    recent = [bar(BASE + timedelta(hours=13, minutes=30) + i * M15, "M15") for i in range(2)]
    start = BASE + timedelta(hours=11, minutes=30)
    candles = [bar(start + i * M5, "M5") for i in range(26)]
    candles[24] = bar(start + 24 * M5, "M5", 100, 100.2, 98.5, 99.7)
    candles[25] = bar(start + 25 * M5, "M5", 99.7, 100.4, 99.2, 100)
    candles += [
        bar(start + 26 * M5, "M5", 100, 102, 99.6, 100.2),
        bar(start + 27 * M5, "M5", 100.2, 100.3, 96, 96.5),
        bar(start + 28 * M5, "M5", 96.5, 97.3, 95, 96),
    ]
    candles = [bar(start - 2 * M5, "M5"), bar(start - M5, "M5"), *candles]
    now = candles[-1].time + M5 + timedelta(seconds=2)
    snap = SNAPSHOT()
    quote = snap.quote.model_copy(update={"bid": 96, "ask": 96.1, "time": now, "received_at": now})
    spec = snap.symbol_spec.model_copy(update={"tick_value": Decimal("1")})
    return snap.model_copy(update={"bars": {"M5": candles, "M15": asia + recent},
                                   "snapshot_at": now, "quote": quote, "symbol_spec": spec})


def test_only_completed_asia_range_is_visible_and_windows_follow_dst():
    snap = fixture()
    asia = snap.bars["M15"][:20]
    assert reference_levels(asia, BASE + timedelta(hours=4, minutes=59)) == ()
    assert {level.name: level.price for level in reference_levels(asia, BASE + timedelta(hours=5))} == {
        "Asia high": 101, "Asia low": 86,
    }
    assert session_name(BASE + timedelta(hours=7)) == "London"
    assert session_name(BASE.replace(month=7) + timedelta(hours=6)) == "London"


def test_sweep_shift_and_fvg_need_their_respective_closed_candles():
    snap = fixture()
    candles = snap.bars["M5"]
    _, cues, _ = scan(snap, candles[-2].time + M5)
    assert cues[-1].side is Side.SELL
    assert cues[-1].shift == candles[-2]
    assert cues[-1].gap is None
    _, cues, _ = scan(snap, snap.snapshot_at)
    cue = cues[-1]
    assert cue.level.name == "Asia high"
    assert cue.swing == 98.5
    assert cue.gap == (97.3, 99.6)
    candidate = plan(cue, snap, "fvg")
    assert candidate.target < candidate.entry < candidate.stop
    assert candidate.target_name == "Asia low"


def test_cues_render_shadow_limit_and_news_gate_hides_prices(tmp_path):
    snap = fixture()
    journal = tmp_path / "shadow.sqlite3"
    preview = unavailable("Awaiting breakout", now=snap.snapshot_at, status="WAIT")
    enrich(preview, snap, journal)
    assert preview["status"] == "ICT_WATCH"
    assert preview["side"] == "SELL_LIMIT"
    assert preview["execution_allowed"] is False
    assert preview["ict_gap_low"] < preview["entry"] < preview["ict_gap_high"]
    blocked = unavailable("News", now=snap.snapshot_at, status="BLOCKED")
    enrich(blocked, snap, journal)
    assert blocked["status"] == "BLOCKED"
    assert "swept" in blocked["ict_status"]
    assert blocked["entry"] == 0
    with sqlite3.connect(journal) as db:
        assert db.execute("SELECT COUNT(*) FROM setups").fetchone()[0] == 1


def test_paper_outcomes_require_observed_fill_and_choose_stop_on_ambiguity(tmp_path):
    snap = fixture()
    _, cues, _ = scan(snap, snap.snapshot_at)
    candidate = plan(cues[-1], snap, "fvg")
    path = tmp_path / "shadow.sqlite3"
    summary = update_journal(path, [candidate], snap, snap.bars["M5"], "clear")
    assert summary["fvg"]["pending"] == 1
    with sqlite3.connect(path) as db:
        record = json.loads(db.execute("SELECT record FROM setups").fetchone()[0])
    start = BASE + timedelta(hours=14)
    ambiguous = bar(start, "M5", 96, 103, 85, 96)
    assert replay(record, [ambiguous], start) is None
    outcome = replay(record, [ambiguous], start + M5)
    assert outcome["outcome"] == "stop"
    assert outcome["net_r"] < 0
    no_fill = [bar(start + i * M5, "M5", 96, 97, 95, 96) for i in range(6)]
    assert replay(record, no_fill, start + 6 * M5)["outcome"] == "unfilled"
    assert replay(record, no_fill[1:], start + 6 * M5)["outcome"] == "data_gap"
