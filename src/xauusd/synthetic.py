"""Deterministic synthetic market data for self-tests and demonstrations.

Clearly SYNTHETIC: it is generated for exercising the replay/paper engine, not
for any market inference. Reports built from it are labelled ``synthetic`` and
must never be presented as historical or live evidence (PLAN.md section 1).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from xauusd.domain import Bar

UTC = timezone.utc
T0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)  # a Monday


def _m15(t: datetime, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(symbol="XAUUSD", timeframe="M15", time=t, open=o, high=h, low=l, close=c,
               tick_volume=100, closed=True)


def synthetic_bull_with_signal(n_pre: int = 260, n_post: int = 30) -> list[Bar]:
    """A volatile uptrend ending in an M15 EMA20 pullback trigger.

    M15 bars carry a wide range so M15 ATR is realistic (~10), letting the
    spread cap and stop-distance gates pass, with a clean 2R target hit.
    """
    bars: list[Bar] = []
    price = 2000.0
    for i in range(n_pre):
        c = price
        bars.append(_m15(T0 + timedelta(minutes=15 * i), c - 0.5, c + 5.0, c - 5.0, c))
        price += 0.5
    prev_close = price - 0.5
    signal_close = prev_close + 5.5
    bars.append(_m15(
        T0 + timedelta(minutes=15 * n_pre),
        prev_close, signal_close + 0.5, prev_close - 7.5, signal_close,
    ))
    entry_open = signal_close
    bars.append(_m15(
        T0 + timedelta(minutes=15 * (n_pre + 1)),
        entry_open, entry_open + 40.0, entry_open - 1.0, entry_open + 35.0,
    ))
    price = entry_open + 35.0
    for j in range(2, n_post):
        c = price + 0.2 * j
        bars.append(_m15(
            T0 + timedelta(minutes=15 * (n_pre + j)), c - 0.5, c + 5.0, c - 5.0, c,
        ))
    return bars
