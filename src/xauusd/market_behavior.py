"""Historical market behavior research (ChatGPT directive P4).

Objective statistical studies over closed bars. Every study reports its
sample size and warnings, and ``summarize_study`` marks the output as
exploratory: nothing here is an established predictive edge, and patterns are
only worth trading if they survive transaction costs and validation.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc
MIN_SAMPLE = 30


@dataclass(frozen=True)
class StudyResult:
    name: str
    stats: dict[str, Any]
    buckets: list[dict[str, Any]]
    warnings: list[str]
    sample_size: int


def _returns(bars: list) -> list[float]:
    out: list[float] = []
    for prev, cur in zip(bars, bars[1:]):
        if prev.close > 0:
            out.append((cur.close - prev.close) / prev.close)
    return out


def classify_session(at: datetime) -> str:
    """UTC session buckets (Tokyo/London/NY rough map)."""
    hour = at.astimezone(UTC).hour
    if hour < 7:
        return "asia"
    if hour < 13:
        return "london"
    if hour < 21:
        return "newyork"
    return "late"


def session_returns(bars: list) -> StudyResult:
    """Bar returns bucketed by session, plus day-of-week breakdown."""
    if len(bars) < 2:
        return StudyResult("session_returns", {}, [], ["insufficient sample: need >= 2 bars"], len(bars))
    rets = _returns(bars)
    sessions: dict[str, list[float]] = {}
    by_dow: dict[int, list[float]] = {}
    for bar, ret in zip(bars[1:], rets):
        sessions.setdefault(classify_session(bar.time), []).append(ret)
        by_dow.setdefault(bar.time.weekday(), []).append(ret)
    buckets = [
        {"session": name, "n": len(values), "mean_return": sum(values) / len(values)}
        for name, values in sorted(sessions.items())
    ]
    dow_names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    buckets.extend(
        {"dow": dow_names[d], "n": len(values), "mean_return": sum(values) / len(values)}
        for d, values in sorted(by_dow.items())
    )
    warnings: list[str] = []
    if len(rets) < MIN_SAMPLE:
        warnings.append(f"sample {len(rets)} below {MIN_SAMPLE}; treat as exploratory")
    return StudyResult(
        "session_returns", {"bars": len(bars)}, buckets, warnings, len(rets)
    )


def volatility_clustering(bars: list, *, window: int = 20) -> StudyResult:
    """Lag-1 autocorrelation of absolute bar returns within ``window``."""
    rets = _returns(bars)
    if len(rets) < window + 2:
        return StudyResult(
            "volatility_clustering", {"autocorr": None}, [], ["insufficient sample for clustering"], len(rets)
        )
    abs_rets = [abs(r) for r in rets]
    mean = sum(abs_rets) / len(abs_rets)
    variance = sum((v - mean) ** 2 for v in abs_rets) / len(abs_rets)
    denom = variance * (len(abs_rets) - 1)
    autocorr = (
        sum((abs_rets[i] - mean) * (abs_rets[i - 1] - mean) for i in range(1, len(abs_rets))) / denom
        if denom > 0
        else None
    )
    return StudyResult(
        "volatility_clustering",
        {"autocorr": autocorr, "mean_abs_return": mean, "variance": variance, "window": window},
        [],
        [],
        len(rets),
    )


def _breakouts(prices: list[float], lookback: int) -> list[int]:
    """Indices of upward breakouts (close above the prior ``lookback`` high)."""
    events: list[int] = []
    for i in range(lookback, len(prices)):
        window = prices[i - lookback : i]
        if prices[i] > max(window):
            events.append(i)
    return events


def breakout_continuation(bars: list, *, lookback: int = 20, horizon: int = 4) -> StudyResult:
    """Forward return after a breakout (positive continuation vs reversion)."""
    prices = [b.close for b in bars]
    events = _breakouts(prices, lookback)
    usable = [i for i in events if i + horizon < len(prices)]
    forward = [
        (prices[i + horizon] - prices[i]) / prices[i] if prices[i] > 0 else 0.0 for i in usable
    ]
    rate = (sum(1 for f in forward if f > 0) / len(forward)) if forward else 0.0
    warnings = ["insufficient breakout events"] if len(usable) < MIN_SAMPLE else []
    return StudyResult(
        "breakout_continuation",
        {
            "continuation_rate": rate,
            "mean_forward_return": (sum(forward) / len(forward)) if forward else 0.0,
            "events": len(usable),
            "lookback": lookback,
            "horizon": horizon,
        },
        [],
        warnings,
        len(usable),
    )


def false_breakout_rate(bars: list, *, lookback: int = 20, horizon: int = 4) -> StudyResult:
    """Share of breakouts that give back more than half the forward move."""
    prices = [b.close for b in bars]
    events = _breakouts(prices, lookback)
    usable = [i for i in events if i + horizon < len(prices)]
    false_count = 0
    for i in usable:
        base = prices[i]
        future = prices[i + 1 : i + 1 + horizon]
        if not future:
            continue
        peak = max(future)
        close_out = future[-1]
        if peak > base and (close_out - base) < 0.5 * (peak - base):
            false_count += 1
    rate = (false_count / len(usable)) if usable else 0.0
    warnings = ["insufficient breakout events"] if len(usable) < MIN_SAMPLE else []
    return StudyResult(
        "false_breakout_rate",
        {"false_breakout_rate": rate, "events": len(usable), "lookback": lookback, "horizon": horizon},
        [],
        warnings,
        len(usable),
    )


def retracement_depths(bars: list, *, swing_window: int = 10) -> StudyResult:
    """Depth of pullbacks between successive swing extremes (median / p90)."""
    highs: list[tuple[int, float]] = []
    lows: list[tuple[int, float]] = []
    i = swing_window
    while i < len(bars) - swing_window:
        window = bars[i - swing_window : i + swing_window + 1]
        if bars[i].high == max(b.high for b in window):
            highs.append((i, bars[i].high))
        if bars[i].low == min(b.low for b in window):
            lows.append((i, bars[i].low))
        i += 1
    depths: list[float] = []
    for (hc, hp), (lc, lp) in zip(highs, lows):
        if lp <= 0 or hp <= 0:
            continue
        depths.append((hp - lp) / hp)
    if not depths:
        return StudyResult("retracement_depths", {}, [], ["insufficient swings"], 0)
    depths.sort()
    median = depths[len(depths) // 2]
    p90 = depths[int(0.9 * len(depths))]
    return StudyResult(
        "retracement_depths",
        {"median_depth_pct": median, "p90_depth_pct": p90, "swings": len(depths)},
        [],
        [],
        len(depths),
    )


def session_drift_stability(bars: list, session: str = "asia") -> StudyResult:
    """Falsification test for a session-drift claim.

    A session effect must survive three checks that a trend artifact fails:
    (1) it persists across sub-periods rather than concentrating in one,
    (2) it survives pairing against the same day's other sessions, and
    (3) it is large enough relative to round-trip spread cost to matter.
    A large drift shared by only one trending year is trend, not timing.
    """
    if len(bars) < 3:
        return StudyResult("session_drift_stability", {}, [], ["insufficient sample"], len(bars))
    rets = _returns(bars)
    in_session: list[float] = []
    out_session: list[float] = []
    by_year: dict[int, list[float]] = {}
    day_in: dict[object, list[float]] = {}
    day_out: dict[object, list[float]] = {}
    for bar, ret in zip(bars[1:], rets):
        if classify_session(bar.time) == session:
            in_session.append(ret)
            by_year.setdefault(bar.time.year, []).append(ret)
            day_in.setdefault(bar.time.date(), []).append(ret)
        else:
            out_session.append(ret)
            day_out.setdefault(bar.time.date(), []).append(ret)

    stats: dict[str, Any] = {
        "session": session,
        "in_session_bars": len(in_session),
        "out_session_bars": len(out_session),
        "in_session_mean_bp": (sum(in_session) / len(in_session)) * 1e4 if in_session else None,
        "out_session_mean_bp": (sum(out_session) / len(out_session)) * 1e4 if out_session else None,
        "years": {
            str(y): {"n": len(v), "mean_bp": (sum(v) / len(v)) * 1e4, "t": _t_stat(v)}
            for y, v in sorted(by_year.items())
        },
    }
    shared = sorted(set(day_in) & set(day_out))
    if shared:
        diffs = [
            (sum(day_in[d]) / len(day_in[d])) - (sum(day_out[d]) / len(day_out[d]))
            for d in shared
        ]
        stats["paired_days"] = len(shared)
        stats["paired_mean_diff_bp"] = (sum(diffs) / len(diffs)) * 1e4
        stats["paired_t"] = _t_stat(diffs)

    warnings: list[str] = []
    years = stats.get("years", {})
    if years:
        positive = sum(1 for y in years.values() if y["mean_bp"] > 0)
        if positive < len(years):
            warnings.append(
                f"drift not positive in every year ({positive}/{len(years)}): unstable across regimes"
            )
    if stats.get("paired_t") is not None and stats["paired_t"] < 2.0:
        warnings.append("paired day test not significant: effect may be the whole day's trend, not the session")
    warnings.append("cost-adjusted verdict requires round-trip spread comparison; raw drift is not an edge")
    return StudyResult("session_drift_stability", stats, [], warnings, len(in_session))


def _t_stat(values: list[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    variance = sum((v - mean) ** 2 for v in values) / (n - 1)
    return mean / math.sqrt(variance / n) if variance > 0 else 0.0


def summarize_study(result: StudyResult) -> dict[str, Any]:
    """Attach the exploratory warning to any study before presentation."""
    return {
        "name": result.name,
        "sample_size": result.sample_size,
        "stats": result.stats,
        "buckets": result.buckets,
        "warnings": result.warnings,
        "exploratory": True,  # never presented as a demonstrated edge
    }


def write_behaviour_report(results: list[StudyResult], path: Path | str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "label": "historical exploratory research (not a demonstrated edge)",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "studies": [summarize_study(r) for r in results],
    }
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p