"""Runaway invalidation for resting pending orders (audit patch #3).

A resting pending order is a hypothesis with a shelf life. If price moves
decisively away from the entry without triggering it, the setup the order was
written for no longer exists and the order must be cancelled rather than left
hoping for a retracement that may never come.

This was never committed in the audited code, which is why order #644128937
could rest indefinitely.

The threshold is in ATR units from the entry price, so it scales with
volatility. A stop entry rests *through* the market, so price running away
means it collapsed (for a buy stop) or spiked (for a sell stop). A limit entry
rests on a pullback, so price running away means it rallied past (buy limit)
or sold off past (sell limit).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from xauusd.demo import DemoExecutor
from xauusd.domain import Quote
from xauusd.sniper import SniperFactors  # noqa: F401

UTC = timezone.utc
BASE = datetime(2026, 12, 8, 18, 0, tzinfo=UTC)


def decision(entry_type, side, entry, stop, target, atr=10.0, *, age_minutes=5,
             expiry_minutes=60):
    import json

    now = BASE + timedelta(minutes=age_minutes)
    return json.dumps({
        "candidate": {
            "side": side, "entry": entry, "stop": stop, "target": target,
            "atr": atr, "entry_type": entry_type,
            "expiry": (now + timedelta(minutes=expiry_minutes)).isoformat(),
        }
    })


def _snapshot(bid, ask, now=None):
    from types import SimpleNamespace as N

    at = now or BASE + timedelta(minutes=5)
    return N(
        quote=Quote(symbol="XAUUSD", bid=bid, ask=ask, time=at, received_at=at),
        bars={"M15": []},
    )


def _executor():
    from types import SimpleNamespace as N

    class _NoBroker:
        def account_info(self):
            return N(login=26950661, trade_mode=0)

        def terminal_info(self):
            return N(connected=True)

        def positions_get(self):
            return ()

        def orders_get(self):
            return ()

    return DemoExecutor(_NoBroker(), None, expected_login=26950661,
                        config=N(operating_mode="DEMO_RESEARCH"), snapshot_fn=None, now_fn=lambda: BASE)


BUY_STOP = dict(entry_type="STOP", side="BUY", entry=3771.84, stop=3757.36,
               target=3794.52, atr=8.37)
BUY_LIMIT = dict(entry_type="LIMIT", side="BUY", entry=3764.0, stop=3757.36,
                target=3794.52, atr=8.37)
SELL_LIMIT = dict(entry_type="LIMIT", side="SELL", entry=3775.0, stop=3782.5,
                 target=3757.0, atr=8.37)
SELL_STOP = dict(entry_type="STOP", side="SELL", entry=3766.0, stop=3774.0,
                target=3749.0, atr=8.37)


@pytest.mark.parametrize(
    "spec,bid,ask,runaway",
    [
        # A buy stop is missed when price COLLAPSES far below the entry.
        (BUY_STOP, 3761.0, 3761.6, True),
        # A buy stop still alive when price is near the entry.
        (BUY_STOP, 3771.0, 3771.6, False),
        # A buy limit is missed when price RALLIES far above the entry.
        (BUY_LIMIT, 3772.0, 3772.6, True),
        (BUY_LIMIT, 3762.0, 3762.6, False),
        # A sell limit is missed when price SELLS OFF far below the entry.
        (SELL_LIMIT, 3767.0, 3767.6, True),
        (SELL_LIMIT, 3775.5, 3776.1, False),
        # A sell stop is missed when price SPIKES far above the entry.
        (SELL_STOP, 3776.0, 3776.6, True),
        (SELL_STOP, 3766.5, 3767.1, False),
    ],
)
def test_runaway_detection_is_direction_and_type_aware(spec, bid, ask, runaway):
    executor = _executor()
    row = {"decision": decision(**spec)}
    snapshot = _snapshot(bid, ask)
    assert executor._pending_runaway(row, snapshot) is runaway


def test_threshold_scales_with_atr():
    """A wider-volatility entry tolerates a bigger runaway before cancellation."""
    executor = _executor()
    row_tight_atr = {"decision": decision(**{**BUY_STOP, "atr": 5.0})}
    row_wide_atr = {"decision": decision(**{**BUY_STOP, "atr": 20.0})}
    snapshot = _snapshot(3766.0, 3766.6)  # 5.84 below the buy-stop entry

    assert executor._pending_runaway(row_tight_atr, snapshot) is True
    assert executor._pending_runaway(row_wide_atr, snapshot) is False


def test_invalid_or_missing_candidate_is_not_runaway():
    """A malformed row must never be treated as a cancellation trigger."""
    executor = _executor()
    snapshot = _snapshot(3700.0, 3700.6)
    assert executor._pending_runaway({"decision": "not json"}, snapshot) is False
    assert executor._pending_runaway({"decision": "{}"}, snapshot) is False
    assert executor._pending_runaway({}, snapshot) is False


def test_market_entry_is_never_runaway():
    """Market orders have no resting level, so the check cannot apply."""
    executor = _executor()
    row = {"decision": decision(**{**BUY_STOP, "entry_type": "MARKET"})}
    assert executor._pending_runaway(row, _snapshot(3700.0, 3700.6)) is False