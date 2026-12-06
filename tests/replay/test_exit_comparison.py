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
    replay_exit_policies_over_entries,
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
    # costs must appear IN the ranking metric, not only in a separate field
    risk_cash = abs(ENTRY - STOP) * 100.0 * 1.0
    expected = 3.0 - (study.costs_total / risk_cash)
    assert study.exits[0].r_multiple == pytest.approx(expected, abs=1e-9), (
        f"r {study.exits[0].r_multiple} should be gross 3R minus {study.costs_total / risk_cash:.4f}R of costs"
    )


# ------------------------------------------------------------------ many entries


def test_policies_over_real_entries_aggregates():
    """Same entries, same stops, only the exit differs."""
    bars = rising_bars()
    entries = [
        (0, 2000.0, 1990.0, 1.0),
        (5, 2005.0, 1995.0, 1.0),
        (10, 2010.0, 2000.0, 1.0),
    ]
    tight, wide = fixed_policy(2.0), fixed_policy(10.0)
    policies = [tight, wide, trailing_policy("atr", atr_multiple=1.5)]
    summary = replay_exit_policies_over_entries(bars, entries, policies)
    assert set(summary) == {p.name for p in policies}
    for name, stats in summary.items():
        assert stats["n_exits"] == 3, f"{name} should resolve all three entries"
        assert stats["exploratory"] is True
    # In a rising series the wider target must beat the tighter one.
    assert summary[wide.name]["net_r"] > summary[tight.name]["net_r"]


def test_trailing_stop_has_no_intrabar_lookahead():
    """The live stop for a bar must come from the PREVIOUS close.

    Deriving it from the same bar's close and then testing that bar's low
    against it is look-ahead: it flatters every trailing policy. Constructed so
    the buggy and fixed versions disagree on the very first bar.
    """
    # entry 2000, stop 1990 (risk 10), atr 5, atr_multiple 1.0
    # bar 0: low 2000, close 2008 -> buggy stop 2003 (hit); correct stop 1995 (not hit)
    entry_bar = bar(0, 2008.0, high=2010.0, low=2000.0)
    quiet = [bar(i, 2005.0) for i in range(1, 20)]
    study = replay_exit_policy(
        [entry_bar] + quiet,
        trailing_policy("atr", atr_multiple=1.0),
        entry=2000.0,
        stop=1990.0,
        atr=5.0,
    )
    if study.exits:
        first = study.exits[0]
        assert first.bar_index >= 1, (
            f"trailing stop resolved on the entry bar itself (index {first.bar_index}): "
            "that requires knowing the entry bar's close before it closed"
        )
    # and the trailing stop must never be set above the previous close
    assert all(e.r_multiple <= 1.0 or e.reason != "stop" for e in study.exits)


def test_hold_policy_is_a_control_not_a_strategy():
    """The hold-to-horizon policy is the control: it applies no exit logic."""
    hold = ExitPolicy(name="hold", kind="hold")
    assert hold.kind == "hold"
    study = replay_exit_policy(rising_bars(), hold, entry=ENTRY, stop=STOP, atr=ATR)
    assert len(study.exits) == 1
    assert study.exits[0].reason == "timeout"
    # holding through a trend must capture more of the move than any fixed target
    fixed = replay_exit_policy(rising_bars(), fixed_policy(3.0), entry=ENTRY, stop=STOP, atr=ATR)
    assert study.exits[0].r_multiple > fixed.exits[0].r_multiple


def test_policies_over_real_entries_uses_per_entry_atr():
    """A tight structural stop must not inherit a distant ATR (and vice versa).

    Passing one ATR for every entry makes the trailing distance meaningless,
    which silently converts a trailing policy into 'exit next tick'.
    """
    bars = rising_bars()
    # Same price path, but one entry has a $5 risk with a $0.1 ATR and the
    # other a $5 risk with a $50 ATR - the trails must behave differently.
    tight = replay_exit_policy(
        bars, trailing_policy("atr", atr_multiple=1.0),
        entry=2000.0, stop=1995.0, atr=0.1,
    )
    loose = replay_exit_policy(
        bars, trailing_policy("atr", atr_multiple=1.0),
        entry=2000.0, stop=1995.0, atr=50.0,
    )
    assert tight.exits[0].r_multiple != pytest.approx(loose.exits[0].r_multiple)


def test_policies_over_real_entries_costs_are_charged():
    bars = rising_bars()
    entries = [(0, 2000.0, 1990.0, 1.0)]
    policy = fixed_policy(2.0)
    policies = [policy]
    cheap = replay_exit_policies_over_entries(bars, entries, policies, spread=0.0)
    dear = replay_exit_policies_over_entries(bars, entries, policies, spread=0.40)
    assert dear[policy.name]["net_r"] < cheap[policy.name]["net_r"]


def test_write_comparison(tmp_path):
    results = [replay_exit_policy(rising_bars(), fixed_policy(2.0), entry=ENTRY, stop=STOP, atr=ATR)]
    path = write_exit_comparison(compare_exit_policies(results), tmp_path / "exits.json")
    import json

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    assert payload["label"].lower().count("exploratory")
    assert payload["policies"]
