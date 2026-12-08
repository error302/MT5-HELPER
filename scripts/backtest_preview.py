"""Backtest the chart_monitor preview rules over real MT5 history.

Replays the exact watch/scenario geometry from chart_monitor/preview.py
(5-bar range breakout, 0.1 ATR trigger offset, 0.2 ATR stop buffer,
2R target, 0.8-3 ATR bounds, obstacle awareness) bar by bar on closed
M15 candles, and measures for each hypothetical setup whether the 2R
target, the stop, or the 16-bar timeout came first.

Conservative conventions:
- stop and target touched in the same bar count as STOP (worst case);
- entry fills only if a later bar's extreme crosses the trigger level;
- timeout resolves at the close of the 16th bar after the signal bar.

Output: var/preview/evidence.json with overall and per-basis stats.
This is measurement of a displayed hypothesis, not an approval to trade.
"""
from __future__ import annotations

import json
import math
import sys

import numpy as np
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import MetaTrader5 as mt5

from xauusd.features import EMA20_PERIOD, MIN_H1_CLOSED, MIN_M15_CLOSED, ema, h1_regime, wilder_atr

UTC = timezone.utc
STOP_LOOKBACK = 5
TIMEOUT_BARS = 16
HISTORY_DAYS = 45


def load(symbol="XAUUSD"):
    from xauusd.data.terminal import discover_terminal_path

    if not mt5.initialize(path=discover_terminal_path(), timeout=10000):
        raise SystemExit(f"mt5 init failed: {mt5.last_error()}")
    end = datetime.now(UTC)
    start = end - timedelta(days=HISTORY_DAYS)
    m15 = mt5.copy_rates_range(symbol, mt5.TIMEFRAME_M15, start, end)
    h1 = mt5.copy_rates_range(symbol, mt5.TIMEFRAME_H1, start - timedelta(days=2), end)
    mt5.shutdown()
    if m15 is None or h1 is None or len(m15) < MIN_M15_CLOSED + TIMEOUT_BARS:
        raise SystemExit("insufficient history")
    m15 = sorted(m15, key=lambda r: r["time"])
    h1 = sorted(h1, key=lambda r: r["time"])
    return m15, h1


def regime_at(h1_rows, h1_ema20, h1_ema50, upto_open):
    """Regime as of the last H1 bar fully closed before upto_open."""
    idx = [i for i, r in enumerate(h1_rows) if (r["time"] + 3600) <= upto_open]
    if not idx:
        return "neutral"
    i = idx[-1]
    if i < MIN_H1_CLOSED - 1:
        return "neutral"
    e20, e50 = h1_ema20[i], h1_ema50[i]
    close = h1_rows[i]["close"]
    e50_back = h1_ema50[i - 3]
    if e20 > e50 and close > e50 and e50 > e50_back:
        return "bull"
    if e20 < e50 and close < e50 and e50 < e50_back:
        return "bear"
    return "neutral"


def prior_day_levels(h1_rows, upto_open):
    ref_date = datetime.fromtimestamp(upto_open, tz=UTC).date()
    days = defaultdict(list)
    for r in h1_rows:
        t = datetime.fromtimestamp(r["time"], tz=UTC)
        if ref_date - timedelta(days=4) <= t.date() < ref_date and (r["time"] + 3600) <= upto_open:
            days[t.date()].append(r)
    if not days:
        return None, None
    latest = max(days)
    rows = days[latest]
    return max(r["high"] for r in rows), min(r["low"] for r in rows)


def run():
    m15_rows, h1_rows = load()
    m15_ema20 = ema(np.array([r["close"] for r in m15_rows]), EMA20_PERIOD)
    atr = wilder_atr(
        [type("B", (), {"high": r["high"], "low": r["low"], "close": r["close"]})() for r in m15_rows]
    )
    h1_ema20 = ema(np.array([r["close"] for r in h1_rows]), EMA20_PERIOD)
    h1_ema50 = ema(np.array([r["close"] for r in h1_rows]), 50)

    results = []
    n = len(m15_rows)
    for i in range(MIN_M15_CLOSED, n - TIMEOUT_BARS):
        bar = m15_rows[i]
        open_next = m15_rows[i + 1]["time"]
        regime = regime_at(h1_rows, h1_ema20, h1_ema50, open_next)
        a = atr[i]
        if not math.isfinite(a) or a <= 0:
            continue
        window = m15_rows[i - STOP_LOOKBACK + 1 : i + 1]
        high = max(r["high"] for r in window)
        low = min(r["low"] for r in window)
        # direction: aligned with regime; neutral regime uses M15 EMA slope like preview 'early'
        if regime == "neutral":
            e_now, e_back = m15_ema20[i], m15_ema20[i - 3]
            if bar["close"] > e_now > e_back:
                buy = True
            elif bar["close"] < e_now < e_back:
                buy = False
            else:
                continue
        else:
            buy = regime == "bull"
        entry = high + 0.1 * a if buy else low - 0.1 * a
        stop = low - 0.2 * a if buy else high + 0.2 * a
        distance = abs(entry - stop)
        if not 0.8 * a <= distance <= 3.0 * a:
            continue
        target = entry + 2 * distance if buy else entry - 2 * distance
        pd_high, pd_low = prior_day_levels(h1_rows, open_next)
        obstacles = [pd_high if buy else pd_low]
        in_path = any(o is not None and (entry < o < target if buy else target < o < entry) for o in obstacles)
        basis = "early" if regime == "neutral" else ("aligned" if not in_path else "obstacle")
        # simulate forward
        outcome, bars_used = None, None
        filled = False
        for j in range(i + 1, i + 1 + TIMEOUT_BARS):
            b = m15_rows[j]
            if not filled:
                if (buy and b["high"] >= entry) or (not buy and b["low"] <= entry):
                    filled = True
                    bars_used = j - i
                else:
                    continue
            if buy:
                hit_stop = b["low"] <= stop
                hit_target = b["high"] >= target
            else:
                hit_stop = b["high"] >= stop
                hit_target = b["low"] <= target
            if hit_stop:  # worst case: stop wins ties
                outcome = "stop"
                break
            if hit_target:
                outcome = "target"
                break
        if not filled:
            outcome = "no_fill"
            bars_used = None
        elif outcome is None:
            outcome = "timeout"
            bars_used = TIMEOUT_BARS
        results.append(
            {"time": datetime.fromtimestamp(bar["time"], tz=UTC).isoformat(), "basis": basis,
             "buy": buy, "outcome": outcome, "bars_to_fill": bars_used, "atr": round(a, 2)}
        )

    def summarize(rows):
        fills = [r for r in rows if r["outcome"] in ("target", "stop", "timeout")]
        wins = [r for r in fills if r["outcome"] == "target"]
        stops = [r for r in fills if r["outcome"] == "stop"]
        timeouts = [r for r in fills if r["outcome"] == "timeout"]
        n = len(fills)
        # timeout credited at 1R (price mid-way) would be generous; count as loss-half is arbitrary,
        # so report raw counts and expectancy assuming timeout closes at 0R.
        win_rate = len(wins) / n if n else None
        expectancy_r = (len(wins) * 2.0 - len(stops) * 1.0) / n if n else None
        return {
            "signals": len(rows), "fills": n,
            "targets": len(wins), "stops": len(stops), "timeouts": len(timeouts),
            "win_rate": round(win_rate, 4) if win_rate is not None else None,
            "expectancy_R_per_trade": round(expectancy_r, 4) if n else None,
        }

    overall = summarize(results)
    by_basis = {b: summarize([r for r in results if r["basis"] == b])
                for b in sorted({r["basis"] for r in results})}
    evidence = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "history_days": HISTORY_DAYS,
        "rules": "preview.py watch geometry: 5-bar breakout, 0.1 ATR trigger, 0.2 ATR stop buffer, 2R target, 16-bar timeout, stop-wins-ties",
        "overall": overall,
        "by_basis": by_basis,
        "sample_note": "timeout counted at 0R (conservative); fills require trigger touch after signal bar",
    }
    out = Path("var/preview/evidence.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(evidence, indent=2))
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    run()
