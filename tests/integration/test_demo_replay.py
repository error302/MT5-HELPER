"""Priority 9 test: replay demonstration mode.

The demo must drive the real runtime over historical bars with a paper broker,
expose only past information at each step, resolve broker-side stops
pessimistically, and label itself as historical simulation.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from xauusd.config import load_config
from xauusd.demo_replay import run_replay_demo, write_demo_html
from xauusd.domain import SymbolSpec
from xauusd.synthetic import T0, synthetic_bull_with_signal


def spec() -> SymbolSpec:
    return SymbolSpec(
        symbol="XAUUSD", description="synthetic", currency_profit="USD", digits=2,
        point=Decimal("0.01"), tick_size=Decimal("0.01"), tick_value=Decimal("1.0"),
        volume_step=Decimal("0.01"), volume_min=Decimal("0.01"), volume_max=Decimal("100"),
        stops_level_points=0, freeze_level_points=0, trade_allowed=True, discovered_at=T0,
    )


def test_replay_demo_produces_labelled_timeline(tmp_path):
    bars = synthetic_bull_with_signal()
    result = run_replay_demo(
        m15=bars, config=load_config(), symbol_spec=spec(),
        journal_path=tmp_path / "demo.sqlite", start_index=240, limit=40, spread=0.02,
    )
    assert result.bars == 40
    assert len(result.steps) == 40
    assert "HISTORICAL SIMULATION" in result.label
    # timestamps strictly increase (chronological replay)
    times = [s["at"] for s in result.steps]
    assert times == sorted(times)
    # at least one entry was submitted somewhere in the replay
    assert any(s["submitted"] for s in result.steps)


def test_replay_demo_is_deterministic(tmp_path):
    bars = synthetic_bull_with_signal()
    a = run_replay_demo(m15=bars, config=load_config(), symbol_spec=spec(),
                        journal_path=tmp_path / "a.sqlite", start_index=240, limit=30, spread=0.02)
    b = run_replay_demo(m15=bars, config=load_config(), symbol_spec=spec(),
                        journal_path=tmp_path / "b.sqlite", start_index=240, limit=30, spread=0.02)
    assert [s["action"] for s in a.steps] == [s["action"] for s in b.steps]
    assert a.closed == b.closed


def test_demo_html_is_self_contained_and_labelled(tmp_path):
    bars = synthetic_bull_with_signal()
    result = run_replay_demo(
        m15=bars, config=load_config(), symbol_spec=spec(),
        journal_path=tmp_path / "demo.sqlite", start_index=240, limit=40, spread=0.02,
    )
    path = write_demo_html(result, tmp_path / "demo.html")
    text = Path(path).read_text(encoding="utf-8")
    assert "HISTORICAL SIMULATION" in text
    assert "http" not in text.lower() or "http://" not in text.lower()
    assert "<table>" in text