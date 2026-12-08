"""Multi-strategy research laboratory (Priority 5 of the review).

Every strategy is an independently versioned, causal candidate generator with:

- explicit rules (code) and versioned parameters (frozen pydantic models),
- declared permitted market regimes and invalidation criteria,
- independent tests and performance evidence (via the shared replay harness),
- no promotion based on an already-examined holdout.

The lab plugs each generator into the SAME data gates and risk engine as the
frozen baseline (``build_lab_decide``) - there is no parallel safety path.

``ExperimentLog`` records every attempted configuration (including losers) and
``selection_bias_haircut`` quantifies how much of the best result is expected
from multiple testing alone.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from xauusd.config import Config
from xauusd.decision import data_blockers
from xauusd.domain import (
    Action,
    Bar,
    Candidate,
    Decision,
    MarketSnapshot,
    Side,
    ensure_utc,
)
from xauusd.features import build_features
from xauusd.ict import analyse_ict, fair_value_gaps, order_blocks
from xauusd.market_structure import StructureKind, analyse_structure
from xauusd.risk import evaluate
from xauusd.strategy import candidate_identity, generate_candidate

UTC = timezone.utc
M15_MINUTES = 15


# ------------------------------------------------------------------ params


class LabParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rr: float = Field(default=2.0, ge=1.0, le=10.0)
    buffer_atr: float = Field(default=0.1, ge=0.0, le=1.0)
    max_stop_atr: float = Field(default=4.0, gt=0.0, le=10.0)
    min_stop_atr: float = Field(default=0.8, ge=0.0, le=3.0)

    def params_hash(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode("utf-8")).hexdigest()[:16]


class BreakoutRetestParams(LabParams):
    retest_bars: int = Field(default=8, ge=1, le=50)


class SweepMssParams(LabParams):
    max_bars_after_event: int = Field(default=3, ge=1, le=20)


class ObFvgParams(LabParams):
    require_fvg_confluence: bool = True
    max_ob_age_bars: int = Field(default=30, ge=1, le=200)


class SessionBreakoutParams(LabParams):
    asia_start_utc: int = Field(default=0, ge=0, le=23)
    asia_end_utc: int = Field(default=6, ge=1, le=24)
    max_bars_after_asia: int = Field(default=20, ge=1, le=100)


class RangeRevParams(LabParams):
    lookback: int = Field(default=30, ge=10, le=200)
    max_range_atr: float = Field(default=1.5, gt=0)  # consolidation only
    edge_fraction: float = Field(default=0.05, gt=0, lt=0.5)
    # Mean-reversion stops are intentionally tight (just beyond the range edge),
    # so the general 0.8 ATR floor does not apply here.
    min_stop_atr: float = Field(default=0.1, ge=0.0, le=3.0)


class TrendPullbackParams(LabParams):
    """Higher-frequency pullback: touch then reclaim, over a window.

    The frozen baseline requires the touch AND the prior-bar breakout inside one
    M15 bar, which is why it fires ~2 times a month. Here the pullback and the
    reclaim are allowed to happen on different bars inside ``reclaim_bars``,
    which is the same setup described the way a trader actually watches it.
    """

    reclaim_bars: int = Field(default=6, ge=2, le=20)
    touch_atr: float = Field(default=0.10, ge=0.0, le=0.5)
    session_start_utc: int = Field(default=6, ge=0, le=23)
    session_end_utc: int = Field(default=20, ge=1, le=24)
    obstacle_atr: float = Field(default=0.6, ge=0.0, le=3.0)


class MomentumBreakoutParams(LabParams):
    """Range breakout with an ATR body filter, session-restricted."""

    lookback: int = Field(default=12, ge=4, le=60)
    body_atr: float = Field(default=0.30, ge=0.0, le=2.0)
    session_start_utc: int = Field(default=6, ge=0, le=23)
    session_end_utc: int = Field(default=20, ge=1, le=24)


# ------------------------------------------------------------------ registry


@dataclass(frozen=True)
class StrategySpec:
    name: str
    version: str
    params: LabParams
    regimes: tuple[str, ...]
    invalidation: tuple[str, ...]


Generator = Callable[[MarketSnapshot, dict, LabParams], Candidate | None]


class StrategyRegistry:
    def __init__(self) -> None:
        self._items: dict[str, tuple[StrategySpec, Generator]] = {}

    def register(self, spec: StrategySpec, fn: Generator) -> None:
        if spec.name in self._items:
            raise ValueError(f"strategy {spec.name!r} already registered")
        self._items[spec.name] = (spec, fn)

    def get(self, name: str) -> tuple[StrategySpec, Generator]:
        if name not in self._items:
            raise ValueError(f"unknown strategy {name!r}; available: {sorted(self._items)}")
        return self._items[name]

    def all(self) -> list[StrategySpec]:
        return [self._items[name][0] for name in sorted(self._items)]


# ------------------------------------------------------------------ helpers


def _m15(snapshot: MarketSnapshot) -> list[Bar]:
    return [b for b in snapshot.bars.get("M15", []) if b.closed]


def _atr(features: dict) -> float:
    return float(features["m15"]["last_atr"])


def _expiry(signal_time: datetime) -> datetime:
    return signal_time + timedelta(minutes=M15_MINUTES * 2)


def _make_candidate(
    *,
    snapshot: MarketSnapshot,
    side: Side,
    stop: float,
    params: LabParams,
    version: str,
    note: str,
    signal_time: datetime,
    atr: float,
) -> Candidate | None:
    """Shared construction: entry from quote, rr target, 0.8-3.0 ATR stop bound."""
    quote = snapshot.quote
    entry = quote.ask if side is Side.BUY else quote.bid
    distance = abs(entry - stop)
    if atr <= 0 or distance <= 0:
        return None
    if distance > params.max_stop_atr * atr:
        return None
    if not (params.min_stop_atr * atr <= distance <= 3.0 * atr):
        return None
    target = entry + params.rr * distance if side is Side.BUY else entry - params.rr * distance
    try:
        return Candidate(
            candidate_id=candidate_identity(version, snapshot.symbol, side, signal_time),
            symbol=snapshot.symbol,
            side=side,
            entry=entry,
            reference_bid=quote.bid,
            reference_ask=quote.ask,
            stop=stop,
            target=target,
            atr=atr,
            expiry=_expiry(signal_time),
            created_at=snapshot.snapshot_at,
            strategy_version=version,
            trigger_note=note,
            signal_bar_time=signal_time,
        )
    except ValueError:
        return None  # invalid geometry is never forced into a model


# ------------------------------------------------------------------ baseline


def ema_pullback_baseline(snapshot: MarketSnapshot, features: dict, params: LabParams) -> Candidate | None:
    """The frozen baseline, registered unchanged for side-by-side comparison."""
    return generate_candidate(snapshot, features)


# ------------------------------------------------------------------ breakout + retest


def breakout_retest(snapshot: MarketSnapshot, features: dict, params: LabParams) -> Candidate | None:
    """Buy/Sell Stop style breakout followed by a retest of the broken level.

    Causal rule: a BOS/CHoCH break of a confirmed swing must have occurred within
    the last ``retest_bars``; the latest closed bar must touch the level and close
    back on the breakout side.
    """
    if not isinstance(params, BreakoutRetestParams):
        raise TypeError("breakout_retest requires BreakoutRetestParams")
    bars = _m15(snapshot)
    if len(bars) < 30:
        return None
    structure = analyse_structure(bars, left=2, right=2)
    last = bars[-1]
    recent = [e for e in structure.events if e.broken_at <= _close_time(bars, last)]
    if not recent:
        return None
    event = recent[-1]
    bars_since = sum(1 for b in bars if b.time >= event.broken_at)
    if bars_since > params.retest_bars:
        return None
    atr = _atr(features)
    level = event.level
    if event.direction == "bullish":
        if not (last.low <= level < last.close):
            return None
        stop = min(b.low for b in bars[-3:]) - params.buffer_atr * atr
        return _make_candidate(
            snapshot=snapshot, side=Side.BUY, stop=stop, params=params,
            version="breakout-retest-v1",
            note=f"retest of broken H1-swing level {level:.2f} after bullish BOS; close {last.close:.2f}",
            signal_time=last.time, atr=atr,
        )
    if event.direction == "bearish":
        if not (last.high >= level > last.close):
            return None
        stop = max(b.high for b in bars[-3:]) + params.buffer_atr * atr
        return _make_candidate(
            snapshot=snapshot, side=Side.SELL, stop=stop, params=params,
            version="breakout-retest-v1",
            note=f"retest of broken swing level {level:.2f} after bearish BOS; close {last.close:.2f}",
            signal_time=last.time, atr=atr,
        )
    return None


def _close_time(bars: list[Bar], b: Bar) -> datetime:
    return b.time + timedelta(minutes=M15_MINUTES)


# ------------------------------------------------------------------ sweep + MSS


def sweep_mss(snapshot: MarketSnapshot, features: dict, params: LabParams) -> Candidate | None:
    """Liquidity sweep followed by MSS (liquidity-trap candidate).

    Stop sits beyond the swept level (the true invalidation of the trap).
    """
    if not isinstance(params, SweepMssParams):
        raise TypeError("sweep_mss requires SweepMssParams")
    bars = _m15(snapshot)
    if len(bars) < 30:
        return None
    ict = analyse_ict(bars)
    if not ict.combos:
        return None
    combo = ict.combos[-1]
    bars_after = sum(1 for b in bars if b.time > combo.event.broken_at)
    if bars_after > params.max_bars_after_event:
        return None
    atr = _atr(features)
    if combo.event.direction == "bearish":
        stop = combo.sweep.level + params.buffer_atr * atr
        return _make_candidate(
            snapshot=snapshot, side=Side.SELL, stop=stop, params=params,
            version="sweep-mss-v1",
            note=f"buy-side sweep of {combo.sweep.level:.2f} then bearish MSS",
            signal_time=bars[-1].time, atr=atr,
        )
    stop = combo.sweep.level - params.buffer_atr * atr
    return _make_candidate(
        snapshot=snapshot, side=Side.BUY, stop=stop, params=params,
        version="sweep-mss-v1",
        note=f"sell-side sweep of {combo.sweep.level:.2f} then bullish MSS",
        signal_time=bars[-1].time, atr=atr,
    )


# ------------------------------------------------------------------ OB + FVG


def ob_fvg(snapshot: MarketSnapshot, features: dict, params: LabParams) -> Candidate | None:
    """Retracement into a mitigated order block with optional FVG confluence."""
    if not isinstance(params, ObFvgParams):
        raise TypeError("ob_fvg requires ObFvgParams")
    bars = _m15(snapshot)
    if len(bars) < 30:
        return None
    structure = analyse_structure(bars, left=2, right=2)
    obs = order_blocks(bars, structure)
    if not obs:
        return None
    fvgs = fair_value_gaps(bars)
    atr = _atr(features)
    last = bars[-1]
    for ob in reversed(obs):
        if ob.status != "mitigated":
            continue
        if len(bars) - ob.origin_index > params.max_ob_age_bars:
            return None
        if params.require_fvg_confluence and not any(
            f.status != "inverse" and f.bottom <= ob.top and f.top >= ob.bottom for f in fvgs
        ):
            continue
        if ob.side == "bullish":
            stop = ob.bottom - params.buffer_atr * atr
            return _make_candidate(
                snapshot=snapshot, side=Side.BUY, stop=stop, params=params,
                version="ob-fvg-v1",
                note=f"retrace into bullish OB [{ob.bottom:.2f},{ob.top:.2f}] with FVG confluence",
                signal_time=last.time, atr=atr,
            )
        stop = ob.top + params.buffer_atr * atr
        return _make_candidate(
            snapshot=snapshot, side=Side.SELL, stop=stop, params=params,
            version="ob-fvg-v1",
            note=f"retrace into bearish OB [{ob.bottom:.2f},{ob.top:.2f}] with FVG confluence",
            signal_time=last.time, atr=atr,
        )
    return None


# ------------------------------------------------------------------ session breakout


def session_breakout(snapshot: MarketSnapshot, features: dict, params: LabParams) -> Candidate | None:
    """Asian-range breakout with retest during the following session.

    Causal rule: the Asian range is built only from M15 bars inside
    [asia_start_utc, asia_end_utc) of the signal bar's day; a breakout requires a
    close beyond the range and a retest (the bar's low/high back at the edge).
    """
    if not isinstance(params, SessionBreakoutParams):
        raise TypeError("session_breakout requires SessionBreakoutParams")
    bars = _m15(snapshot)
    if len(bars) < 30:
        return None
    last = bars[-1]
    day = last.time.date()
    asia = [
        b for b in bars
        if b.time.date() == day and params.asia_start_utc <= b.time.hour < params.asia_end_utc
    ]
    if len(asia) < 8:
        return None
    hi = max(b.high for b in asia)
    lo = min(b.low for b in asia)
    after = [b for b in bars if b.time > asia[-1].time]
    if not after or len(after) > params.max_bars_after_asia:
        return None
    atr = _atr(features)
    if last.close > hi and last.low <= hi:
        return _make_candidate(
            snapshot=snapshot, side=Side.BUY, stop=lo - params.buffer_atr * atr, params=params,
            version="session-breakout-v1",
            note=f"London/NY breakout of Asian range {lo:.2f}-{hi:.2f} with retest",
            signal_time=last.time, atr=atr,
        )
    if last.close < lo and last.high >= lo:
        return _make_candidate(
            snapshot=snapshot, side=Side.SELL, stop=hi + params.buffer_atr * atr, params=params,
            version="session-breakout-v1",
            note=f"breakdown of Asian range {lo:.2f}-{hi:.2f} with retest",
            signal_time=last.time, atr=atr,
        )
    return None


# ------------------------------------------------------------------ range mean reversion


def range_mean_reversion(snapshot: MarketSnapshot, features: dict, params: LabParams) -> Candidate | None:
    """Fade the edge of a validated consolidation, never a strong trend.

    Causal rule: over the last ``lookback`` closed bars the whole range must be
    <= ``max_range_atr`` x ATR (otherwise the market is trending and the
    strategy is suspended). Entry only when the latest bar touches an edge and
    closes back inside.
    """
    if not isinstance(params, RangeRevParams):
        raise TypeError("range_mean_reversion requires RangeRevParams")
    bars = _m15(snapshot)
    if len(bars) < params.lookback + 15:
        return None
    recent = bars[-params.lookback:]
    hi = max(b.high for b in recent)
    lo = min(b.low for b in recent)
    atr = _atr(features)
    if atr <= 0 or (hi - lo) > params.max_range_atr * atr:
        return None  # trending or too volatile: stay out
    last = bars[-1]
    edge = params.edge_fraction * (hi - lo)
    if last.low <= lo + edge and last.close > lo:
        return _make_candidate(
            snapshot=snapshot, side=Side.BUY, stop=lo - params.buffer_atr * atr, params=params,
            version="range-reversion-v1",
            note=f"fade lower edge {lo:.2f} of range {lo:.2f}-{hi:.2f}, close {last.close:.2f}",
            signal_time=last.time, atr=atr,
        )
    if last.high >= hi - edge and last.close < hi:
        return _make_candidate(
            snapshot=snapshot, side=Side.SELL, stop=hi + params.buffer_atr * atr, params=params,
            version="range-reversion-v1",
            note=f"fade upper edge {hi:.2f} of range {lo:.2f}-{hi:.2f}, close {last.close:.2f}",
            signal_time=last.time, atr=atr,
        )
    return None


# ------------------------------------------------------------------ trend pullback r2


def _in_session(last: Bar, start_hour: int, end_hour: int) -> bool:
    """London/NY liquidity window; never hold a fresh breakout into the Friday close."""
    if not (start_hour <= last.time.hour < end_hour):
        return False
    if last.time.weekday() == 4 and last.time.hour >= 19:
        return False
    return True


def _h1_bias(features: dict) -> str | None:
    """Directional H1 bias from price vs EMA50 and the EMA50 slope.

    Deliberately laxer than the frozen ``h1_regime``: it does not also demand
    EMA20 > EMA50, which lags badly right after a turn and used to reject 15% of
    all bars as "neutral". Price side plus slope is the same trend idea without
    waiting for the averages to finish crossing.
    """
    h1 = features["h1"]
    bars = h1["bars"]
    e50 = h1["ema50"]
    if len(bars) < 4:
        return None
    close = float(bars[-1].close)
    current = float(e50[-1])
    slope = current - float(e50[-4])
    if close > current and slope > 0:
        return "bull"
    if close < current and slope < 0:
        return "bear"
    return None


def _immediate_obstacle(
    side: Side, entry: float, atr: float, levels: list[float | None], band_atr: float
) -> float | None:
    """A level is only a problem when it sits immediately in front of the entry.

    The baseline rejected a candidate if ANY prior-day extreme or H1 pivot sat
    between entry and a 2R target, which is most of the time. Requiring clear
    room for only the first ``band_atr`` of travel keeps the useful part of the
    rule (do not buy into the wall in front of you) without vetoing the trade.
    """
    for level in levels:
        if level is None:
            continue
        if side is Side.BUY and entry < level <= entry + band_atr * atr:
            return level
        if side is Side.SELL and entry - band_atr * atr <= level < entry:
            return level
    return None


def trend_pullback_r2(snapshot: MarketSnapshot, features: dict, params: LabParams) -> Candidate | None:
    """H1 trend + M15 pullback into EMA20 + reclaim within a short window."""
    if not isinstance(params, TrendPullbackParams):
        raise TypeError("trend_pullback_r2 requires TrendPullbackParams")
    m15 = features["m15"]
    bars = m15["bars"]
    ema20 = m15["ema20"]
    if len(bars) < 40:
        return None
    last = bars[-1]
    if not _in_session(last, params.session_start_utc, params.session_end_utc):
        return None
    atr = _atr(features)
    e20 = float(ema20[-1])
    if atr <= 0 or e20 <= 0:
        return None
    bias = _h1_bias(features)
    if bias is None:
        return None

    window = bars[-params.reclaim_bars - 1 : -1]
    ema_window = ema20[-params.reclaim_bars - 1 : -1]
    if len(window) != len(ema_window):
        return None

    if bias == "bull":
        touched = any(b.low <= float(e) + params.touch_atr * atr for b, e in zip(window, ema_window))
        if not touched:
            return None
        if not (last.close > e20 and last.close > last.open and last.close > window[-1].close):
            return None
        side = Side.BUY
        stop = min(b.low for b in bars[-3:]) - params.buffer_atr * atr
        levels = [features["prior_day"]["high"]] + [
            p.price for p in features["h1_pivots"] if p.kind == "high"
        ]
    else:
        touched = any(b.high >= float(e) - params.touch_atr * atr for b, e in zip(window, ema_window))
        if not touched:
            return None
        if not (last.close < e20 and last.close < last.open and last.close < window[-1].close):
            return None
        side = Side.SELL
        stop = max(b.high for b in bars[-3:]) + params.buffer_atr * atr
        levels = [features["prior_day"]["low"]] + [
            p.price for p in features["h1_pivots"] if p.kind == "low"
        ]

    entry = snapshot.quote.ask if side is Side.BUY else snapshot.quote.bid
    if _immediate_obstacle(side, entry, atr, levels, params.obstacle_atr) is not None:
        return None
    return _make_candidate(
        snapshot=snapshot, side=side, stop=stop, params=params,
        version="trend-pullback-r2",
        note=(
            f"H1 {bias} bias; M15 pulled into EMA20 ({e20:.2f}) within "
            f"{params.reclaim_bars} bars and reclaimed it; close {last.close:.2f}"
        ),
        signal_time=last.time, atr=atr,
    )


def momentum_breakout_r2(snapshot: MarketSnapshot, features: dict, params: LabParams) -> Candidate | None:
    """Break of the recent M15 range with a real body, in the H1 direction."""
    if not isinstance(params, MomentumBreakoutParams):
        raise TypeError("momentum_breakout_r2 requires MomentumBreakoutParams")
    bars = _m15(snapshot)
    if len(bars) < 40:
        return None
    last = bars[-1]
    if not _in_session(last, params.session_start_utc, params.session_end_utc):
        return None
    atr = _atr(features)
    if atr <= 0:
        return None
    prior = bars[-params.lookback - 1 : -1]
    if len(prior) < params.lookback:
        return None
    hi = max(b.high for b in prior)
    lo = min(b.low for b in prior)
    body = last.close - last.open
    bias = _h1_bias(features)

    if last.close > hi and body > params.body_atr * atr and bias != "bear":
        side = Side.BUY
        stop = min(b.low for b in bars[-4:]) - params.buffer_atr * atr
        note = f"close {last.close:.2f} broke {params.lookback}-bar high {hi:.2f} with body {body:.2f}"
    elif last.close < lo and -body > params.body_atr * atr and bias != "bull":
        side = Side.SELL
        stop = max(b.high for b in bars[-4:]) + params.buffer_atr * atr
        note = f"close {last.close:.2f} broke {params.lookback}-bar low {lo:.2f} with body {body:.2f}"
    else:
        return None
    return _make_candidate(
        snapshot=snapshot, side=side, stop=stop, params=params,
        version="momentum-breakout-r2", note=note,
        signal_time=last.time, atr=atr,
    )


# ------------------------------------------------------------------ registry factory


def default_registry() -> StrategyRegistry:
    reg = StrategyRegistry()
    reg.register(
        StrategySpec(
            name="ema-pullback-r1", version="r1", params=LabParams(),
            regimes=("bull", "bear"),
            invalidation=("H1 regime flips", "stop beyond 3 ATR", "candidate expiry"),
        ),
        ema_pullback_baseline,
    )
    reg.register(
        StrategySpec(
            name="breakout-retest", version="v1", params=BreakoutRetestParams(),
            regimes=("trend_up", "trend_down"),
            invalidation=("close back through the broken level", "retest window expires"),
        ),
        breakout_retest,
    )
    reg.register(
        StrategySpec(
            name="sweep-mss", version="v1", params=SweepMssParams(),
            regimes=("any",),
            invalidation=("price reclaims the swept level", "MSS bar high/low taken out"),
        ),
        sweep_mss,
    )
    reg.register(
        StrategySpec(
            name="ob-fvg", version="v1", params=ObFvgParams(),
            regimes=("trend_up", "trend_down"),
            invalidation=("OB violated (breaker)", "FVG inverted", "zone age exceeded"),
        ),
        ob_fvg,
    )
    reg.register(
        StrategySpec(
            name="session-breakout", version="v1", params=SessionBreakoutParams(),
            regimes=("any",),
            invalidation=("close back inside the Asian range", "session window expires"),
        ),
        session_breakout,
    )
    reg.register(
        StrategySpec(
            name="range-reversion", version="v1",
            params=RangeRevParams(rr=1.0, min_stop_atr=0.1),
            regimes=("range",),
            invalidation=("range expands beyond max_range_atr", "edge closes through"),
        ),
        range_mean_reversion,
    )
    reg.register(
        StrategySpec(
            name="trend-pullback-r2", version="r2",
            params=TrendPullbackParams(rr=1.6, buffer_atr=0.25, max_stop_atr=2.5, min_stop_atr=0.6),
            regimes=("bull", "bear"),
            invalidation=("H1 EMA50 slope flips", "close back through EMA20", "candidate expiry"),
        ),
        trend_pullback_r2,
    )
    reg.register(
        StrategySpec(
            name="momentum-breakout-r2", version="r2",
            params=MomentumBreakoutParams(rr=1.5, buffer_atr=0.20, max_stop_atr=2.5, min_stop_atr=0.6),
            regimes=("any",),
            invalidation=("close back inside the broken range", "candidate expiry"),
        ),
        momentum_breakout_r2,
    )
    return reg


# ------------------------------------------------------------------ unified decide


def _blocked(snapshot: MarketSnapshot, config: Config, blockers: list[str], now: datetime) -> Decision:
    return Decision(
        created_at=now,
        symbol=snapshot.symbol,
        action=Action.NO_TRADE,
        mode=snapshot.account.mode,
        candidate=None,
        lots=None,
        cash_risk=None,
        risk_pct_equity=None,
        reasons=[f"required input gate failed: {'; '.join(blockers)}"],
        blockers=[blockers[0].split(":")[0]],
        strategy_version=config.strategy_version,
        dataset_version=snapshot.dataset_version,
        config_version=config.config_version,
        quote_bid=snapshot.quote.bid,
        quote_ask=snapshot.quote.ask,
        quote_time=snapshot.quote.time,
        position_ticket=None,
    )


def build_lab_decide(
    name: str,
    registry: StrategyRegistry,
    config: Config,
    *,
    risk_state: Any | None = None,
    conversion_rate: Decimal | None = None,
) -> Callable[[MarketSnapshot], Decision]:
    """Decision function for one lab strategy using the SHARED safety pipeline."""
    spec, fn = registry.get(name)

    def _decide(snapshot: MarketSnapshot) -> Decision:
        now = snapshot.snapshot_at
        blockers = data_blockers(snapshot, now=now)
        if blockers:
            return _blocked(snapshot, config, blockers, now)
        features = build_features(snapshot)
        candidate = fn(snapshot, features, spec.params)
        return evaluate(
            snapshot, candidate, config, now=now, risk_state=risk_state,
            conversion_rate=conversion_rate,
        )

    return _decide


# ------------------------------------------------------------------ experiment log


class ExperimentRecord(BaseModel):
    """One attempted strategy configuration - kept even when it lost."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy: str
    version: str
    params_hash: str
    dataset_version: str
    trades: int = Field(ge=0)
    net: float = Field(allow_inf_nan=False)
    profit_factor: float | None = None
    expectancy: float = Field(allow_inf_nan=False)
    max_drawdown: float = Field(ge=0, allow_inf_nan=False)
    tested_at: datetime

    @field_validator("tested_at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "tested_at")


class ExperimentLog:
    """Append-only JSON log of every configuration tried (selection-bias evidence)."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        if self._path.exists():
            self._records = [
                ExperimentRecord.model_validate(r)
                for r in json.loads(self._path.read_text(encoding="utf-8"))
            ]
        else:
            self._records = []

    def record(self, record: ExperimentRecord) -> None:
        self._records.append(record)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps([r.model_dump(mode="json") for r in self._records], indent=2),
            encoding="utf-8",
        )

    def all(self) -> list[ExperimentRecord]:
        return list(self._records)


def selection_bias_haircut(*, best_net: float, spread_estimate: float, n_trials: int) -> float:
    """Expected-best-by-chance-adjusted net for the best of ``n_trials`` attempts.

    With N independent attempts, the maximum of N standard normal draws has an
    expectation of roughly sqrt(2 ln N). We subtract that many standard errors
    (``spread_estimate``) from the best observed result to approximate how much
    of it could be pure selection bias. Returns a conservative lower estimate.
    """
    if n_trials < 1:
        raise ValueError("n_trials must be >= 1")
    if spread_estimate < 0:
        raise ValueError("spread_estimate must be >= 0")
    expected_max_z = math.sqrt(2.0 * math.log(n_trials)) if n_trials > 1 else 0.0
    return best_net - spread_estimate * expected_max_z