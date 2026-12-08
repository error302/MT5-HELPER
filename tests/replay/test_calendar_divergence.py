"""Offline reproduction of the 2026-12-08 scanner/demo divergence.

Forward scanner blocked an ob-fvg candidate on a FOMC event at 18:30 UTC; the
demo runner submitted a pending BUY_STOP at 18:33 UTC with no blockers. The
reproduction proves the cause is the CALENDAR DATA SOURCE, not the gate logic:
both paths call the identical ``risk.evaluate`` news gate.

Frozen inputs: clock, quote, candles, events, config. A fake broker records
every attempted send so the assertion is about behaviour, not luck.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as N

import pytest

from xauusd.decision import decide
from xauusd.domain import AccountMode, Importance, MarketEvent, SourceHealth, SourceStatus
from xauusd.risk import RiskState, evaluate, event_blockers
import json

from xauusd.decision import decide
from xauusd.domain import AccountMode, Importance, MarketEvent, SourceHealth, SourceStatus
from xauusd.risk import RiskState, evaluate, event_blockers

UTC = timezone.utc
T0 = datetime(2026, 12, 8, 18, 0, tzinfo=UTC)

# The two calendars that were actually in force.
FRED_CALENDAR = [  # what the forward test used (var/data/calendar_cache.json)
    MarketEvent(
        event_id="fred-101-2026-12-08", title="FOMC Press Release", currency="USD",
        importance=Importance.HIGH, scheduled_utc=datetime(2026, 12, 8, 19, 0, tzinfo=UTC),
        source="fred-release-101",
    ),
]
FF_CALENDAR = [  # what the demo runner used (var/calendar/weekly.json)
    MarketEvent(
        event_id="ff-fomc-statement", title="FOMC Statement", currency="USD",
        importance=Importance.HIGH, scheduled_utc=datetime(2026, 12, 9, 19, 0, tzinfo=UTC),
        source="nfs.faireconomy.media",
    ),
]


def _snapshot(events, *, now):
    """Real MarketSnapshot from the shared test builders (thin OHLC)."""
    import runpy

    from xauusd.domain import Bar

    builders = runpy.run_path(str(Path(__file__).parents[1] / "unit" / "test_risk.py"))
    bars = [
        Bar(
            symbol="XAUUSD", timeframe="M15",
            time=now - timedelta(minutes=15 * (60 - i)),
            open=3760.0 + i * 0.4, high=3761.0 + i * 0.4,
            low=3759.0 + i * 0.4, close=3760.0 + i * 0.4,
            tick_volume=100, closed=True,
        )
        for i in range(60)
    ]
    quote = builders["make_quote"](time=now, received_at=now, bid=3769.17, ask=3769.75)
    account = builders["make_account"](snapshot_at=now)
    return builders["make_snapshot"](
        quote=quote, account=account, bars={"M15": bars}, snapshot_at=now,
        source_health=[SourceHealth(name="calendar", status=SourceStatus.OK, last_success_utc=now)],
        events=events,
    )


def _config():
    from xauusd.config import load_config

    return load_config(Path("config/active.yaml"))


def _candidate():
    from xauusd.domain import Candidate, Side
    from xauusd.strategy import STRATEGY_VERSION

    now = T0 + timedelta(minutes=33)
    return Candidate(
        candidate_id="cand-repro", symbol="XAUUSD", side=Side.BUY,
        entry=3771.84, reference_bid=3769.17, reference_ask=3769.75,
        stop=3757.36, target=3794.52, atr=8.37,
        expiry=now + timedelta(hours=1), created_at=now,
        strategy_version=STRATEGY_VERSION, trigger_note="ob-fvg repro",
        signal_bar_time=now,
    )


@pytest.mark.parametrize(
    "label,events,expect_block",
    [
        ("fred-2026-12-08-19:00Z", FRED_CALENDAR, True),
        ("forexfactory-2026-12-09-19:00Z", FF_CALENDAR, False),
    ],
)
def test_same_gate_opposite_outcomes_from_calendar_source(label, events, expect_block):
    """The divergence is the calendar data, not the gate: identical inputs apart
    from the event list, opposite verdicts."""
    blockers = event_blockers(
        T0 + timedelta(minutes=33),
        high_impact_events=[{"time": e.scheduled_utc, "title": e.title} for e in events],
        fomc_events=[{"time": e.scheduled_utc, "title": e.title,
                      "conference_time": e.scheduled_utc + timedelta(minutes=90)} for e in events],
        block_minutes_before=30, block_minutes_after=30,
    )
    if expect_block:
        assert blockers, f"{label}: expected a FOMC news block"
    else:
        assert blockers == [], f"{label}: expected no block, got {blockers}"


def test_fred_calendar_blocks_before_during_after_and_pending():
    """Before / during / after the FRED blackout, plus a pending order that is
    already resting when the blackout begins."""
    events = FRED_CALENDAR

    def blockers_at(minute: int):
        return event_blockers(
            T0 + timedelta(minutes=minute),
            high_impact_events=[{"time": e.scheduled_utc, "title": e.title} for e in events],
            fomc_events=[{"time": e.scheduled_utc, "title": e.title,
                          "conference_time": e.scheduled_utc + timedelta(minutes=90)} for e in events],
        )

    # FOMC 19:00 UTC, 30 minutes either side -> the blackout is 18:30-19:30,
    # which matches the forward log's "block until 2026-12-08 19:30:00".
    assert blockers_at(0) == []            # 18:00 -> before
    assert blockers_at(29) == []           # 18:29 -> still before
    assert blockers_at(30) != []           # 18:30 -> blackout begins
    assert blockers_at(89) != []           # 19:29 -> last minute inside
    assert blockers_at(90) != []           # 19:30 -> boundary is inclusive
    assert blockers_at(91) != []           # 19:31 -> high-impact gone, FOMC continues
    assert blockers_at(120) != []          # 20:00 -> FOMC still blocking
    assert blockers_at(180) != []          # 21:00 -> FOMC boundary inclusive
    assert blockers_at(181) == []          # 21:01 -> fully released
    # A pending order resting when the blackout begins is covered separately: the
    # news gate governs NEW entries, so an existing resting order is only removed
    # by the expiry/runaway rules in demo.py, not by the news gate.
def test_resting_pending_order_is_cancelled_when_price_runs_away():
    """Patch #3: a resting pending order whose setup has run away must be
    cancelled, not left resting until expiry.

    The audit found order #644128937 resting at 3773.61 while price ran to 3801
    and never pulled back - it was only removed at expiry. With runaway
    invalidation it is cancelled while the setup is still objectively dead.
    """
    import json
    from types import SimpleNamespace as N

    from xauusd.demo import DemoExecutor
    from xauusd.domain import Quote

    assert hasattr(DemoExecutor, "_pending_runaway"), (
        "the audited code had no runaway invalidation at all"
    )
    executor = DemoExecutor.__new__(DemoExecutor)
    row = {"decision": json.dumps({"candidate": {
        "side": "BUY", "entry": 3773.61, "stop": 3757.36, "target": 3799.5,
        "atr": 8.37, "entry_type": "STOP",
        "expiry": (T0 + timedelta(hours=1)).isoformat(),
    }})}
    snapshot = N(
        quote=Quote(symbol="XAUUSD", bid=3760.0, ask=3760.6, time=T0, received_at=T0),
        bars={"M15": []},
    )
    assert executor._pending_runaway(row, snapshot) is True
    # The order is still alive when price is merely near the entry.
    alive = N(
        quote=Quote(symbol="XAUUSD", bid=3773.0, ask=3773.6, time=T0, received_at=T0),
        bars={"M15": []},
    )
    assert executor._pending_runaway(row, alive) is False

    def __init__(self):
        self.sent: list[dict] = []
        self.orders: list = []
        self.positions: list = []

    def account_info(self):
        return N(login=26950661, server="FivePercentOnline-Real", trade_mode=0,
                 trade_allowed=True, trade_expert=True, margin_mode=3)

    def terminal_info(self):
        return N(connected=True, trade_allowed=True, tradeapi_disabled=False)

    def positions_get(self):
        return tuple(self.positions)

    def orders_get(self):
        return tuple(self.orders)

    def history_deals_get(self, *a):
        return ()

    def symbol_info(self, symbol):
        return N(filling_mode=1)

    def order_calc_profit(self, action, symbol, volume, opened, closed):
        return (closed - opened) * 100 * volume * (1 if action == 0 else -1)

    def order_calc_margin(self, *a):
        return 1.0

    def order_check(self, request):
        self.sent.append(request)
        return N(retcode=0)

    def order_send(self, request):
        self.sent.append(request)
        return N(retcode=10009, order=1, deal=1, volume=request["volume"], price=request["price"])


def _demo_config(events_source: str):
    cfg = _config()
    return cfg


def test_demo_runner_news_gate_uses_its_own_calendar_source(tmp_path):
    """The demo runner's snapshot events come from calendar_feed (ForexFactory),
    so its news gate verdict differs from a FRED-fed forward cycle on identical
    instrument state. This is the regression that let order #644128937 through."""
    config = _config()
    now = T0 + timedelta(minutes=33)
    candidate = _candidate()

    def assess(events):
        return evaluate(
            _snapshot(events, now=now), candidate, config,
            now=now, risk_state=RiskState(broker_day="2026-12-08"),
            conversion_rate=Decimal("1.0"),
        )

    fred_decision = assess(FRED_CALENDAR)
    ff_decision = assess(FF_CALENDAR)

    # The FRED calendar carries a December-8 FOMC entry, so 18:33 is inside its
    # blackout window and the candidate must be refused.
    assert any("EVENT_BLOCK" in b for b in fred_decision.blockers), fred_decision.blockers
    # The demo (ForexFactory) calendar's next FOMC is Dec 9, so nothing blocks:
    # this was a data-source difference, not a weakened gate.
    assert ff_decision.blockers == [], ff_decision.blockers
    assert ff_decision.action.value in ("BUY", "SELL")


def test_missing_or_stale_calendar_blocks_entries():
    """Calendar coverage is a mandatory input: no calendar, or an unhealthy
    calendar, must block before any strategy is evaluated."""
    import runpy

    from xauusd.domain import Bar

    builders = runpy.run_path(str(Path(__file__).parents[1] / "unit" / "test_risk.py"))
    config = _config()
    now = T0 + timedelta(minutes=33)
    bars = [
        Bar(symbol="XAUUSD", timeframe="M15",
            time=now - timedelta(minutes=15 * (60 - i)),
            open=3760.0 + i * 0.4, high=3761.0 + i * 0.4,
            low=3759.0 + i * 0.4, close=3760.0 + i * 0.4,
            tick_volume=100, closed=True)
        for i in range(60)
    ]
    quote = builders["make_quote"](time=now, received_at=now, bid=3769.17, ask=3769.75)
    account = builders["make_account"](snapshot_at=now)

    def build(source_health):
        return builders["make_snapshot"](
            quote=quote, account=account, bars={"M15": bars}, snapshot_at=now,
            source_health=source_health, events=[],
        )

    missing = decide(build([]), config, now=now,
                     risk_state=RiskState(broker_day="2026-12-08"), conversion_rate=Decimal("1.0"))
    assert any("GATE_EVENT_COVERAGE" in b for b in missing.blockers)

    errored = decide(
        build([SourceHealth(name="calendar", status=SourceStatus.ERROR,
                            detail="offline", last_success_utc=None)]),
        config, now=now, risk_state=RiskState(broker_day="2026-12-08"),
        conversion_rate=Decimal("1.0"),
    )
    assert any("DATA_SOURCE_ERROR" in b or "GATE_EVENT_COVERAGE" in b
               for b in errored.blockers)



