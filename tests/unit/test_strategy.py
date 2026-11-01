"""Task 4 tests: features and strategy (PLAN.md section 5, frozen rules).

Behavioral coverage: synthetic BUY and mirrored SELL, unfinished bars ignored,
insufficient warmup rejected, stop-distance bounds, prior-day/pivot obstacle
blocking with delayed pivot confirmation, candidate expiry, deterministic
output, H4 context displayed but never used as a filter, and no network calls.
"""

from __future__ import annotations

import socket
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from xauusd.domain import AccountMode, AccountSnapshot, Bar, MarketSnapshot, Quote, SymbolSpec

UTC = timezone.utc

CANONICAL = "XAUUSD"


def dt(y: int, m: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=UTC)


# ---------------------------------------------------------------- builders


def make_quote(**over) -> Quote:
    base = dict(
        symbol=CANONICAL,
        bid=2001.10,
        ask=2001.30,
        time=dt(2026, 10, 31, 12, 0),
        received_at=dt(2026, 10, 31, 12, 0),
    )
    base.update(over)
    return Quote(**base)


def make_spec(**over) -> SymbolSpec:
    base = dict(
        symbol=CANONICAL,
        description="Gold vs US Dollar",
        currency_profit="USD",
        digits=2,
        point=Decimal("0.01"),
        tick_size=Decimal("0.01"),
        tick_value=Decimal("0.01"),
        volume_step=Decimal("0.01"),
        volume_min=Decimal("0.01"),
        volume_max=Decimal("100"),
        stops_level_points=0,
        freeze_level_points=0,
        trade_allowed=True,
        discovered_at=dt(2026, 10, 31, 9, 0),
    )
    base.update(over)
    return SymbolSpec(**base)


def make_account(**over) -> AccountSnapshot:
    base = dict(
        login=5058203698,
        server="MetaQuotes-Demo",
        company="MetaQuotes",
        currency="USD",
        mode=AccountMode.DEMO,
        balance=100.0,
        equity=100.0,
        margin=0.0,
        margin_free=100.0,
        margin_level=None,
        leverage=100,
        open_positions=0,
        pending_orders=0,
        server_time_utc=None,
        snapshot_at=dt(2026, 10, 31, 12, 0),
    )
    base.update(over)
    return AccountSnapshot(**base)


def bar(tf: str, time: datetime, o: float, h: float, l: float, c: float, *, closed: bool = True) -> Bar:
    return Bar(
        symbol=CANONICAL,
        timeframe=tf,
        time=time,
        open=round(o, 4),
        high=round(h, 4),
        low=round(l, 4),
        close=round(c, 4),
        tick_volume=100,
        closed=closed,
    )


def h1_uptrend(spike: dict[int, float] | None = None, extra_bar: bool = False) -> list[Bar]:
    """60 closed H1 bars ending 2026-10-31 12:00. Days: 29th (1998s),
    30th (1999s), 31st (2000->2001). Monotonic enough to avoid pivots."""
    spike = spike or {}
    bars = []
    t0 = dt(2026, 10, 29, 0, 0)
    for i in range(60):
        if i < 24:
            c = 1998.0 + i * 0.01
        elif i < 48:
            c = 1999.0 + (i - 24) * 0.01
        else:
            c = 2000.0 + (i - 48) * (1.0 / 12)
        c = spike.get(i, c)
        bars.append(bar("H1", t0 + timedelta(hours=i), c - 0.03, c + 0.05, c - 0.07, c))
    if extra_bar:
        bars.append(bar("H1", t0 + timedelta(hours=60), 2000.87, 2001.0, 2000.8, 2000.9))
    return bars


def h1_downtrend() -> list[Bar]:
    bars = []
    t0 = dt(2026, 10, 29, 0, 0)
    for i in range(60):
        if i < 24:
            c = 2002.0 - i * 0.01
        elif i < 48:
            c = 2001.0 - (i - 24) * 0.01
        else:
            c = 2000.0 - (i - 48) * (1.0 / 12)
        bars.append(bar("H1", t0 + timedelta(hours=i), c + 0.03, c + 0.07, c - 0.05, c))
    return bars


def m15_flat_with_signal(signal: dict[str, float]) -> list[Bar]:
    """25 flat M15 bars (range 1.0, close 2000.00) then the signal bar.

    Flat series pins M15 EMA20 at ~2000.00 and ATR14 at ~1.0, so trigger
    geometry is easy to reason about. Signal bar closes 12:00.
    """
    bars = []
    t0 = dt(2026, 10, 31, 5, 30)
    for i in range(25):
        bars.append(bar("M15", t0 + timedelta(minutes=15 * i), 2000.00, 2000.50, 1999.50, 2000.00))
    t_sig = t0 + timedelta(minutes=15 * 25)  # 11:45, closes at 12:00
    bars.append(
        bar(
            "M15",
            t_sig,
            signal["open"],
            signal["high"],
            signal["low"],
            signal["close"],
        )
    )
    return bars


BUY_SIGNAL = dict(open=2000.00, high=2001.50, low=1999.99, close=2001.20)
SELL_SIGNAL = dict(open=2000.00, high=2000.01, low=1998.50, close=1998.80)


def make_snapshot(
    *,
    m15: list[Bar],
    h1: list[Bar],
    h4: list[Bar] | None = None,
    bid: float = 2001.10,
    ask: float = 2001.30,
    snapshot_at: datetime | None = None,
) -> MarketSnapshot:
    bars = {"M15": m15, "H1": h1}
    if h4 is not None:
        bars["H4"] = h4
    return MarketSnapshot(
        symbol=CANONICAL,
        quote=make_quote(bid=bid, ask=ask),
        bars=bars,
        symbol_spec=make_spec(),
        account=make_account(),
        source_health=[],
        events=[],
        dataset_version="ds-test",
        snapshot_at=snapshot_at or datetime(2026, 10, 31, 12, 0, 5, tzinfo=UTC),
    )


# ---------------------------------------------------------------- imports under test

from xauusd.features import InsufficientDataError, build_features, confirmed_h1_pivots, prior_day_levels  # noqa: E402
from xauusd.strategy import STRATEGY_VERSION, generate_candidate, stop_distance_ok  # noqa: E402


def buy_snapshot(**over) -> MarketSnapshot:
    return make_snapshot(m15=m15_flat_with_signal(BUY_SIGNAL), h1=h1_uptrend(), **over)


def sell_snapshot(**over) -> MarketSnapshot:
    return make_snapshot(
        m15=m15_flat_with_signal(SELL_SIGNAL),
        h1=h1_downtrend(),
        bid=1998.70,
        ask=1998.90,
        **over,
    )


# ---------------------------------------------------------------- BUY / SELL


def test_buy_setup_generates_candidate():
    snap = buy_snapshot()
    features = build_features(snap)
    candidate = generate_candidate(snap, features)
    assert candidate is not None
    assert candidate.side.value == "BUY"
    assert candidate.entry == pytest.approx(2001.30)  # next executable ask, not bar close
    assert candidate.reference_ask == pytest.approx(2001.30)
    assert candidate.reference_bid == pytest.approx(2001.10)
    assert candidate.stop < candidate.entry < candidate.target
    # stop = min(low of last 5 closed M15 bars) - 0.2 * ATR
    assert candidate.stop == pytest.approx(1999.50 - 0.2 * features["m15"]["last_atr"], abs=1e-6)
    assert candidate.target == pytest.approx(candidate.entry + 2.0 * (candidate.entry - candidate.stop), abs=1e-6)
    assert candidate.strategy_version == STRATEGY_VERSION == "ema-pullback-r1"
    assert "EMA20" in candidate.trigger_note
    assert candidate.signal_bar_time == dt(2026, 10, 31, 11, 45)


def test_sell_mirror_generates_candidate():
    snap = sell_snapshot()
    features = build_features(snap)
    candidate = generate_candidate(snap, features)
    assert candidate is not None
    assert candidate.side.value == "SELL"
    assert candidate.entry == pytest.approx(1998.70)  # next executable bid
    assert candidate.target < candidate.entry < candidate.stop
    assert candidate.stop == pytest.approx(2000.50 + 0.2 * features["m15"]["last_atr"], abs=1e-6)
    assert candidate.target == pytest.approx(candidate.entry - 2.0 * (candidate.stop - candidate.entry), abs=1e-6)


def test_regime_gate_blocks_buy_in_bear_h1():
    snap = make_snapshot(m15=m15_flat_with_signal(BUY_SIGNAL), h1=h1_downtrend())
    features = build_features(snap)
    assert features["h1"]["regime"] == "bear"
    assert generate_candidate(snap, features) is None


def test_regime_gate_blocks_sell_in_bull_h1():
    snap = make_snapshot(
        m15=m15_flat_with_signal(SELL_SIGNAL),
        h1=h1_uptrend(),
        bid=1998.70,
        ask=1998.90,
    )
    features = build_features(snap)
    assert generate_candidate(snap, features) is None


# ---------------------------------------------------------------- trigger conditions


def test_trigger_requires_ema20_touch():
    # Low stays above EMA20 (~2000.11) while all other trigger conditions
    # hold -> the touch condition alone must reject.
    sig = dict(open=2000.60, high=2001.50, low=2000.55, close=2001.20)
    snap = buy_snapshot_with_signal(sig)
    features = build_features(snap)
    assert sig["low"] > features["m15"]["last_ema20"]
    assert generate_candidate(snap, features) is None


def buy_snapshot_with_signal(sig: dict[str, float]) -> MarketSnapshot:
    return make_snapshot(m15=m15_flat_with_signal(sig), h1=h1_uptrend())


def test_trigger_requires_close_above_ema20():
    # Declining M15 tail keeps EMA20 above recent closes: bar pops above the
    # prior high but finishes below its EMA20 -> trigger must fail.
    bars = []
    t0 = dt(2026, 10, 31, 5, 30)
    for i in range(25):
        c = 2000.30 - i * 0.02
        bars.append(bar("M15", t0 + timedelta(minutes=15 * i), c + 0.03, c + 0.05, c - 0.05, c))
    t_sig = t0 + timedelta(minutes=15 * 25)
    bars.append(bar("M15", t_sig, 1999.90, 1999.92, 1999.87, 1999.90))  # close > prev high 1999.89? -> see below
    snap = make_snapshot(m15=bars, h1=h1_uptrend())
    features = build_features(snap)
    e20 = features["m15"]["ema20"][-1]
    last = bars[-1]
    assert last.low <= e20 and last.close > bars[-2].high
    assert last.close < e20, "fixture must isolate the close-above-EMA condition"
    assert generate_candidate(snap, features) is None


def test_trigger_requires_close_above_prior_high():
    sig = dict(BUY_SIGNAL)
    sig["close"] = 2000.30  # below prior high 2000.50
    snap = buy_snapshot_with_signal(sig)
    features = build_features(snap)
    assert generate_candidate(snap, features) is None


# ---------------------------------------------------------------- unfinished bars


def test_unfinished_bars_are_ignored():
    baseline = build_features(buy_snapshot())
    base_cand = generate_candidate(buy_snapshot(), baseline)

    m15 = m15_flat_with_signal(BUY_SIGNAL) + [
        bar("M15", dt(2026, 10, 31, 12, 0), 5000.0, 5001.0, 1000.0, 4000.0, closed=False)
    ]
    h1 = h1_uptrend() + [bar("H1", dt(2026, 10, 31, 12, 0), 5000.0, 5001.0, 1000.0, 4000.0, closed=False)]
    snap = make_snapshot(m15=m15, h1=h1)
    features = build_features(snap)
    candidate = generate_candidate(snap, features)

    assert candidate is not None
    assert candidate.stop == base_cand.stop
    assert candidate.target == base_cand.target
    assert candidate.entry == base_cand.entry
    assert features["h1"]["regime"] == baseline["h1"]["regime"]


# ---------------------------------------------------------------- warmup


def test_insufficient_m15_warmup_rejected():
    m15 = m15_flat_with_signal(BUY_SIGNAL)[:10]
    snap = make_snapshot(m15=m15, h1=h1_uptrend())
    with pytest.raises(InsufficientDataError):
        build_features(snap)


def test_insufficient_h1_warmup_rejected():
    snap = make_snapshot(m15=m15_flat_with_signal(BUY_SIGNAL), h1=h1_uptrend()[:30])
    with pytest.raises(InsufficientDataError):
        build_features(snap)


# ---------------------------------------------------------------- stop distance bounds


def test_stop_distance_ok_bounds():
    assert stop_distance_ok(0.79, 1.0) is False
    assert stop_distance_ok(0.80, 1.0) is True
    assert stop_distance_ok(3.0, 1.0) is True
    assert stop_distance_ok(3.01, 1.0) is False


def test_extreme_spike_rejected_by_max_stop_distance():
    # Gap-up spike bar still 'triggers' (low touched EMA, close above prior
    # high) but its structural stop is far beyond 3 ATR -> candidate rejected.
    bars = []
    t0 = dt(2026, 10, 31, 5, 30)
    for i in range(25):
        bars.append(bar("M15", t0 + timedelta(minutes=15 * i), 2000.00, 2000.05, 1999.95, 2000.00))
    t_sig = t0 + timedelta(minutes=15 * 25)
    bars.append(bar("M15", t_sig, 2009.00, 2010.10, 1999.99, 2010.05))
    snap = make_snapshot(m15=bars, h1=h1_uptrend(), bid=2010.00, ask=2010.20)
    features = build_features(snap)
    assert features["m15"]["last_atr"] > 0
    assert generate_candidate(snap, features) is None


# ---------------------------------------------------------------- obstacles


def test_prior_day_high_blocks_buy_target():
    # Day-2 (Oct 30) spike to 2002.5: prior-day high sits between the BUY
    # entry (~2001.3) and target (~2005.3) -> blocked.
    h1 = h1_uptrend(spike={30: 2002.5})
    snap = make_snapshot(m15=m15_flat_with_signal(BUY_SIGNAL), h1=h1)
    features = build_features(snap)
    levels = features["prior_day"]
    assert levels["date"] == "2026-10-30"
    assert levels["high"] == pytest.approx(2002.55)  # spike close 2002.5 + 0.05 wick
    assert generate_candidate(snap, features) is None


def test_confirmed_h1_pivot_blocks_buy_target():
    # Spike to 2003.15 (close 2003.1 + wick) at index 58 with TWO closed
    # right-side bars (59, 60) confirms an H1 pivot high between entry and
    # target -> blocked.
    h1 = h1_uptrend(spike={58: 2003.1}, extra_bar=True)
    snap = make_snapshot(m15=m15_flat_with_signal(BUY_SIGNAL), h1=h1)
    features = build_features(snap)
    pivots = features["h1_pivots"]
    assert any(p.price == pytest.approx(2003.15) for p in pivots)
    assert generate_candidate(snap, features) is None


def test_unconfirmed_pivot_does_not_block_until_second_right_bar_closes():
    # Spike at index 58 with only ONE right-side bar: not yet a confirmed
    # pivot -> candidate allowed. Appending the second right bar confirms it.
    h1 = h1_uptrend(spike={58: 2003.1})
    snap = make_snapshot(m15=m15_flat_with_signal(BUY_SIGNAL), h1=h1)
    features = build_features(snap)
    assert not any(p.price == pytest.approx(2003.15) for p in features["h1_pivots"])
    assert generate_candidate(snap, features) is not None

    h1_confirmed = h1_uptrend(spike={58: 2003.1}, extra_bar=True)
    snap2 = make_snapshot(m15=m15_flat_with_signal(BUY_SIGNAL), h1=h1_confirmed)
    features2 = build_features(snap2)
    assert any(p.price == pytest.approx(2003.15) for p in features2["h1_pivots"])
    assert generate_candidate(snap2, features2) is None


def test_prior_day_unknown_when_no_recent_bars():
    # H1 bars end 2026-10-31; signal 'day' is 2026-11-05 -> no bar data for
    # the immediately preceding days -> prior-day levels unknown (None).
    levels = prior_day_levels(h1_uptrend(), reference_date=datetime(2026, 11, 5, tzinfo=UTC).date())
    assert levels == {"high": None, "low": None, "date": None}


# ---------------------------------------------------------------- expiry / determinism / purity


def test_candidate_expires_one_m15_bar_after_signal_close():
    snap = buy_snapshot()
    candidate = generate_candidate(snap, build_features(snap))
    assert candidate is not None
    assert candidate.expiry == dt(2026, 10, 31, 12, 15)  # signal 11:45 closes 12:00 + one bar
    assert candidate.created_at == snap.snapshot_at


def test_identical_snapshots_yield_identical_candidates():
    snap1 = buy_snapshot()
    snap2 = buy_snapshot()
    c1 = generate_candidate(snap1, build_features(snap1))
    c2 = generate_candidate(snap2, build_features(snap2))
    assert c1 is not None and c2 is not None
    assert c1 == c2, "candidate ids are content-derived and all fields deterministic"
    assert c1.model_dump() == c2.model_dump()


def test_strategy_makes_no_network_calls(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("network attempted by features/strategy")

    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    snap = buy_snapshot()
    candidate = generate_candidate(snap, build_features(snap))
    assert candidate is not None


# ---------------------------------------------------------------- H4 context


def h4_downtrend() -> list[Bar]:
    bars = []
    t0 = dt(2026, 10, 22, 0, 0)
    for i in range(55):
        c = 2010.0 - i * 0.2
        bars.append(bar("H4", t0 + timedelta(hours=4 * i), c + 0.05, c + 0.1, c - 0.1, c))
    return bars


def test_h4_context_displayed_but_never_filters():
    snap = make_snapshot(
        m15=m15_flat_with_signal(BUY_SIGNAL),
        h1=h1_uptrend(),
        h4=h4_downtrend(),
    )
    features = build_features(snap)
    assert features["h4_context"]["available"] is True
    assert features["h4_context"]["relation"] == "bearish"
    candidate = generate_candidate(snap, features)
    assert candidate is not None, "H4 is display-only context in the frozen baseline"


def test_h4_context_unavailable_is_labelled():
    snap = buy_snapshot()
    features = build_features(snap)
    assert features["h4_context"]["available"] is False


# ---------------------------------------------------------------- symbol hygiene


def test_mismatched_bar_symbol_rejected():
    bars = [b.model_copy(update={"symbol": "OTHER"}) for b in m15_flat_with_signal(BUY_SIGNAL)]
    snap = make_snapshot(m15=bars, h1=h1_uptrend())
    with pytest.raises(ValueError):
        build_features(snap)


def test_pivot_helper_two_bars_each_side():
    bars = []
    t0 = dt(2026, 10, 31, 0, 0)
    closes = [2000.0, 2001.0, 2003.0, 2001.5, 2001.0, 2001.2, 2001.1]
    for i, c in enumerate(closes):
        bars.append(bar("H1", t0 + timedelta(hours=i), c - 0.05, c + 0.05, c - 0.1, c))
    pivots = confirmed_h1_pivots(bars)
    highs = [p for p in pivots if p.kind == "high"]
    lows = [p for p in pivots if p.kind == "low"]
    assert len(highs) == 1 and len(lows) == 1, "fixture contains exactly one local extreme of each kind"
    assert highs[0].price == pytest.approx(2003.05)
    assert highs[0].confirmed_at == dt(2026, 10, 31, 5, 0)  # close of 2nd right-side bar (index 4)
