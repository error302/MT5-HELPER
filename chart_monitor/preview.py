"""Experimental, non-executable breakout scenarios and watch levels.

This is a displayed hypothesis, not the EMA bot's entry algorithm, a
calibrated forecast, a broker order, or an approval to trade any volume.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import csv
import json
import math
import os
from pathlib import Path

from xauusd.decision import data_blockers
from xauusd.domain import AccountMode, Importance
from xauusd.features import build_features
from xauusd.risk import event_blockers, spread_ok
from xauusd.demo import session_blocker

PROFILE = "trend-breakout-watch-r1"
UTC = timezone.utc


def account_journal_dir(root: Path, login: int) -> Path:
    """Per-account demo journal directory (mirrors scripts/run_demo.py).

    Journals are bound to one account identity forever; switching the
    configured demo account must never mix evidence into the previous
    account's journal. The directory tag is a short hash, not the login.
    """
    import hashlib

    tag = hashlib.sha256(str(int(login)).encode()).hexdigest()[:12]
    return Path(root) / "var" / "demo" / f"account_{tag}"
FIELDS = ("format", "symbol", "account_login", "server", "updated_at", "expires_at",
          "status", "side", "entry", "stop", "target", "quote_time", "bid", "ask",
          "reason", "engine_status", "profile", "regime", "move_m15", "range_low",
          "range_high", "sizing", "ict_status", "ict_level", "ict_swing",
          "ict_gap_low", "ict_gap_high")


def unavailable(reason: str, *, now: datetime, status="UNAVAILABLE") -> dict:
    return {"format":"3", "symbol":"XAUUSD", "account_login":0, "server":"MetaQuotes-Demo",
            "updated_at":now.timestamp(), "expires_at":(now+timedelta(seconds=35)).timestamp(),
            "status":status, "side":"", "entry":0, "stop":0, "target":0,
            "quote_time":0, "bid":0, "ask":0, "reason":reason,
            "engine_status":"unavailable", "profile":PROFILE, "regime":"", "move_m15":"",
            "range_low":"", "range_high":"", "sizing":"", "execution_allowed":False}


def make_preview(snapshot, config, *, now: datetime) -> dict:
    out=unavailable("No valid watch setup", now=now, status="WAIT")
    out.update(account_login=snapshot.account.login, symbol=snapshot.symbol,
               server=snapshot.account.server, quote_time=snapshot.quote.time.timestamp(),
               bid=snapshot.quote.bid, ask=snapshot.quote.ask)
    def stop(reason, status="WAIT"):
        return {**out,"status":status,"reason":reason}
    if snapshot.account.mode is not AccountMode.DEMO:
        # Demo safety rests on account trade_mode + login identity, not on a
        # server-name string: this broker's demo server is named "...-Real".
        return stop("Preview is restricted to the configured demo account", "BLOCKED")
    blockers=data_blockers(snapshot,now=now)
    if blockers:
        return stop("; ".join(blockers),"BLOCKED")
    if snapshot.account.open_positions:
        return stop("Position open: use MT5 broker entry / SL / TP lines", "IN_POSITION")
    if snapshot.account.pending_orders:
        return stop("Existing pending orders: no additional watch levels", "BLOCKED")
    if session_blocker(now):
        return stop("Conservative session / rollover buffer", "BLOCKED")
    events=[{"time":e.scheduled_utc,"title":e.title} for e in snapshot.events
            if e.currency=="USD" and e.importance is Importance.HIGH]
    fomc=[{"time":e.scheduled_utc,"title":e.title,
           "conference_time":e.scheduled_utc+timedelta(minutes=90)}
          for e in snapshot.events if "FOMC" in e.title.upper()]
    if event_blockers(now,high_impact_events=events,fomc_events=fomc):
        return stop("Scheduled news buffer: watch levels hidden", "BLOCKED")
    for tf,minutes in (("M15",15),("H1",60)):
        rows=[b for b in snapshot.bars.get(tf,[]) if b.closed]
        if any(b.time+timedelta(minutes=minutes)>now for b in rows):
            return stop("Future or unfinished candle marked closed", "BLOCKED")
        if any(a.time>=b.time for a,b in zip(rows,rows[1:])):
            return stop("Candle timestamps are not strictly chronological", "BLOCKED")
        if rows and now-(rows[-1].time+timedelta(minutes=minutes))>=timedelta(minutes=minutes):
            return stop(tf+" closed-candle feed is stale", "BLOCKED")
    try:
        features=build_features(snapshot)
    except ValueError:
        return stop("Insufficient or invalid closed-candle history", "BLOCKED")
    trend=features["h1"]["regime"]
    bars=features["m15"]["bars"]
    high=max(b.high for b in bars[-5:])
    low=min(b.low for b in bars[-5:])
    out.update(regime=trend, move_m15=bars[-1].close-bars[-2].close,
               range_low=low, range_high=high)
    early = trend == "neutral"
    if early:
        ema = features["m15"]["ema20"]
        if bars[-1].close > ema[-1] > ema[-4]:
            buy = True
        elif bars[-1].close < ema[-1] < ema[-4]:
            buy = False
        else:
            return stop("H1 is neutral and M15 direction is mixed")
    else:
        buy = trend == "bull"
    atr=float(features["m15"]["last_atr"])
    if not math.isfinite(atr) or atr<=0:
        return stop("ATR unavailable", "BLOCKED")
    if not spread_ok(snapshot.quote.bid,snapshot.quote.ask,atr):
        return stop("Spread exceeds the 0.10 ATR watch filter", "BLOCKED")
    expiry=bars[-1].time+timedelta(minutes=30)
    if expiry<=now:
        return stop("Last closed M15 candle is too old", "BLOCKED")
    spec=snapshot.symbol_spec
    step=spec.tick_size
    def rounded(value, up):
        return float((Decimal(str(value))/step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)*step)
    entry=rounded(high+0.1*atr if buy else low-0.1*atr,buy)
    protective=rounded(low-0.2*atr if buy else high+0.2*atr,not buy)
    # The range this watch was measured on is dead once price trades through the
    # protective stop before the trigger: the drawn stop/2R no longer describe
    # the structure, so cancel instead of leaving a breached scenario on screen.
    breached = (snapshot.quote.ask<=protective) if buy else (snapshot.quote.bid>=protective)
    if breached:
        return stop("Stop level was passed before the trigger: setup invalid; await a fresh setup")
    minimum=float(spec.point)*max(spec.stops_level_points,spec.freeze_level_points)
    if (buy and entry<=snapshot.quote.ask+minimum) or (not buy and entry>=snapshot.quote.bid-minimum):
        return stop("Watch trigger already reached or inside broker distance: wait; do not chase")
    distance=abs(entry-protective)
    if not 0.8*atr-1e-6<=distance<=3*atr+1e-6:
        return stop("Five-candle range is outside 0.8-3 ATR stop bounds")
    target=rounded(entry+2*distance if buy else entry-2*distance,buy)
    obstacles=[features["prior_day"]["high" if buy else "low"]]
    obstacles += [p.price for p in features["h1_pivots"] if p.kind==("high" if buy else "low")]
    in_path = [level for level in obstacles if level is not None and
               (entry < level < target if buy else target < level < entry)]
    basis = "M15 bias with neutral H1" if early else "H1-aligned M15 breakout"
    reason = basis
    if in_path:
        nearest = min(in_path, key=lambda level: abs(level-entry))
        reason = f"{basis} | H1 obstacle {nearest:.{spec.digits}f}"
    out = {**out,"status":"SCENARIO" if early or in_path else "WATCH",
            "side":"BUY_STOP" if buy else "SELL_STOP",
            "entry":entry,"stop":protective,"target":target,"expires_at":expiry.timestamp(),
            "reason":reason,"atr":atr,"basis":basis,
            "execution_allowed":False}
    # Attach measured historical performance of this exact watch geometry
    # (45-day MT5 replay, stop-wins-ties). Evidence beats "uncalibrated".
    evidence_path = Path(__file__).resolve().parents[1] / "var" / "preview" / "evidence.json"
    try:
        evidence = json.loads(evidence_path.read_text())
        key = "early" if early else ("obstacle" if in_path else "aligned")
        stats = evidence.get("by_basis", {}).get(key) or evidence.get("overall") or {}
        generated = datetime.fromisoformat(evidence["generated_at_utc"])
        age_days = (now - generated).total_seconds() / 86400.0
        if stats.get("fills") and age_days <= 8:
            wr = stats["win_rate"]
            exp = stats["expectancy_R_per_trade"]
            out["evidence_basis"] = key
            out["evidence_win_rate"] = wr
            out["evidence_expectancy_R"] = exp
            out["evidence_fills"] = stats["fills"]
            out["evidence_generated_at"] = evidence.get("generated_at_utc", "")
            out["reason"] = (f"{reason} | measured 45d: {wr*100:.1f}% hit 2R, "
                             f"expectancy {exp:+.2f}R over {stats['fills']} fills")
        else:
            out["evidence_basis"] = "stale" if stats.get("fills") else "unavailable"
            out["reason"] = f"{reason} | evidence stale ({age_days:.0f}d old): run scripts/backtest_preview.py"
    except (OSError, ValueError, KeyError):
        out["evidence_basis"] = "unavailable"
    return out


def watch_sizing(snapshot, config, stop_pnl: float | None) -> str:
    """Describe the minimum lot against the demo per-trade cap, before other gates."""
    if snapshot.account.currency != "USD" or stop_pnl is None or not math.isfinite(stop_pnl):
        return "Lot estimate unavailable"
    volume = snapshot.symbol_spec.volume_min
    costs = 10 * volume * (1 + snapshot.symbol_spec.tick_value)
    risk = Decimal(str(max(0, -stop_pnl))) + costs
    cap = min(snapshot.account.equity * config.risk.planned_risk_per_trade, 5.0)
    estimate = f"{volume:f} lots | est. risk ${risk:.2f} | cap ${cap:.2f}"
    return f"No lot fits: min {estimate}" if risk > Decimal(str(cap)) else f"Preview: {estimate}"


def write_packet(payload: dict, path: Path):
    """One bounded ASCII record; atomic replacement prevents partial reads."""
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix(f".{os.getpid()}.tmp")
    def clean(value):
        return str(value).replace(";",",").replace("\n"," ").replace("\r"," ").encode("ascii","replace").decode()[:220]
    with temporary.open("w",encoding="ascii",newline="") as handle:
        csv.writer(handle,delimiter=";",lineterminator="\n").writerow(clean(payload.get(key,"")) for key in FIELDS)
    temporary.replace(path)
