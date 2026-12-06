"""Extended runner exit-comparison tests (ChatGPT directive P6).

Compares identical entries under different exit policies: fixed 2R/3R/5R/10R,
ATR trailing, structural trailing, partial-with-runner, reversal exits. The
measurable question is whether letting winners run improves net expectancy
after costs, not whether individual trades look better.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from pathlib import Path

from xauusd.exit_comparison import (
    ExitPolicy,
    ExitStudy,
    compare_exit_policies,
    replay_exit_policy,
    write_exit_comparison,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)


def bar(i: int, close: float, high: float | None = None, low: float | None = None) -> "object":
    from xauusd.domain import Bar

    return Bar(
        symbol="XAUUSD",
        timeframe="M15",
        time=T0 + timedelta(minutes=15 * i),
        open=close,
        high=high if high is not None else close + 0.5,
        low=low if low is not None else close - 0.5,
        close=close,
        tick_volume=100,
        closed=True,
    )


def rising_bars(n: int = 60) -> list:
    """Series rising 1.0 per bar: a trend every exit policy gets to experience."""
    return [bar(i, 2000.0 + i) for i in range(n)]


ENTRY = 2000.0
STOP = 1990.0
ATR = 1.0


def fixed_policy(r: float) -> ExitPolicy:
    return ExitPolicy(name=f"fixed_{r}R", kind="fixed", params={"r_multiple": r})


def trailing_policy(kind: str, **params) -> ExitPolicy:
    return ExitPolicy(name=f"{kind}_trail", kind=kind, params=params)


# ------------------------------------------------------------------ mechanical exits


def test_fixed_r_exit_takes_profit():
    bars = rising_bars()
    study = replay_exit_policy(bars, fixed_policy(3.0), entry=ENTRY, stop=STOP, atr=ATR)
    assert study.exits
    r = study.exits[0].r_multiple
    assert r == pytest.approx(3.0, abs=0.25), f"fixed exit near 3R, got {r}"


def test_fixed_10r_captures_more_than_2r_in_a_trend():
    bars = rising_bars()
    short = replay_exit_policy(bars, fixed_policy(2.0), entry=ENTRY, stop=STOP, atr=ATR)
    long = replay_exit_policy(bars, fixed_policy(10.0), entry=ENTRY, stop=STOP, atr=ATR)
    assert long.exits[0].r_multiple > short.exits[0].r_multiple


def test_stop_always_hits_first_in_falling_series():
    falling = [bar(i, 2000.0 - i) for i in range(30)]
    study = replay_exit_policy(falling, fixed_policy(5.0), entry=ENTRY, stop=STOP, atr=ATR)
    assert study.exits
    assert study.exits[0].reason == "stop"
    assert study.exits[0].r_multiple <= 0


def test_reversal_exit_detects_opposing_move():
    up = [bar(i, 2000.0 + i) for i in range(10)]
    crash = [bar(10 + i, 2010.0 - 5 * i) for i in range(10)]
    study = replay_exit_policy(up + crash, trailing_policy("reversal"), entry=ENTRY, stop=STOP, atr=ATR)
    reasons = [e.reason for e in study.exits]
    assert reasons, "a crash after gains must exit somewhere"
    assert "reversal" in reasons or "stop" in reasons, f"got {reasons}"


def test_atr_trail_follows_the_move_up():
    bars = rising_bars()
    study = replay_exit_policy(bars, trailing_policy("atr", atr_multiple=1.5), entry=ENTRY, stop=STOP, atr=ATR)
    assert study.exits
    assert study.exits[0].r_multiple > 1.0, "ATR trail should let the trend run"


# ------------------------------------------------------------------ comparison


def test_comparison_reports_all_policies():
    results = [
        replay_exit_policy(rising_bars(), fixed_policy(2.0), entry=ENTRY, stop=STOP, atr=ATR),
        replay_exit_policy(rising_bars(), fixed_policy(10.0), entry=ENTRY, stop=STOP, atr=ATR),
    ]
    comparison = compare_exit_policies(results)
    assert len(comparison.policies) == 2
    assert all(p.policy.name in comparison.summary for p in results)
    best = comparison.best_expectancy_policy
    assert best in comparison.summary


def test_comparison_is_not_a_promotion():
    results = [replay_exit_policy(rising_bars(), fixed_policy(10.0), entry=ENTRY, stop=STOP, atr=ATR)]
    comparison = compare_exit_policies(results)
    assert comparison.exploratory is True
    assert comparison.promotion is None


def test_costs_are_charged():
    study = replay_exit_policy(
        rising_bars(), fixed_policy(3.0), entry=ENTRY, stop=STOP, atr=ATR,
        commission_per_lot=10.0, spread=0.40, contract_value=100.0,
    )
    assert study.costs_total > 0
    assert study.exits[0].r_multiple < 3.0 + 1e-9


def test_write_comparison(tmp_path):
    results = [replay_exit_policy(rising_bars(), fixed_policy(2.0), entry=ENTRY, stop=STOP, atr=ATR)]
    path = write_exit_comparison(compare_exit_policies(results), tmp_path / "exits.json")
    import json

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    assert payload["label"].lower().count("exploratory")
    assert payload["policies"]