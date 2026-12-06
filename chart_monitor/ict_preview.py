"""Attach liquidity cues and shadow results to the existing chart packet."""
from __future__ import annotations

from pathlib import Path

from chart_monitor.liquidity import M5, PROFILE, plan, scan
from chart_monitor.shadow import LIMIT_EXPIRY, update_journal
from xauusd.domain import MarketSnapshot, Side


def enrich(preview: dict, snapshot: MarketSnapshot, journal: Path) -> None:
    now = snapshot.snapshot_at
    status, cues, bars = scan(snapshot, now)
    preview["ict_status"] = status
    if not bars or now - (bars[-1].time + M5) >= M5:
        return
    if snapshot.account.currency != "USD":
        preview["ict_status"] = "Shadow cost model requires a USD account"
        return
    plans = [candidate for cue in cues for variant in ("confirmation", "fvg")
             if (candidate := plan(cue, snapshot, variant)) is not None]
    gated = preview["status"] in {"BLOCKED", "IN_POSITION", "UNAVAILABLE"}
    entry_gate = preview["reason"] if gated else "clear at observation"
    preview["ict_shadow"] = update_journal(journal, plans, snapshot, bars, entry_gate)
    if not cues:
        return

    cue = cues[-1]
    stage = "FVG" if cue.gap is not None else "M5 shift" if cue.shift else "sweep only"
    preview["ict_status"] = f"{cue.session} | {cue.level.name} swept | {stage}"
    if gated:
        return
    preview["ict_level"] = cue.level.price
    if cue.shift is not None:
        preview["ict_swing"] = cue.swing
    if cue.gap is None or cue.gap_close is None:
        return
    expiry = cue.gap_close + LIMIT_EXPIRY
    pending = next((candidate for candidate in plans
                    if candidate.cue_key == cue.key and candidate.variant == "fvg"), None)
    if pending is None or now >= expiry:
        return
    buy = cue.side is Side.BUY
    spread = snapshot.quote.ask - snapshot.quote.bid
    # Once the proposed entry or the original target was reached, don't redraw
    # it as a fresh retracement. The journal remains responsible for outcomes.
    if any(
        (bar.low + spread <= pending.entry or bar.high >= pending.target) if buy
        else (bar.high >= pending.entry or bar.low + spread <= pending.target)
        for bar in bars if bar.time >= cue.gap_close
    ):
        return
    if (snapshot.quote.bid >= pending.target if buy else snapshot.quote.ask <= pending.target):
        return
    preview.update(
        status="ICT_WATCH", profile=PROFILE, side="BUY_LIMIT" if buy else "SELL_LIMIT",
        entry=pending.entry, stop=pending.stop, target=pending.target, expires_at=expiry.timestamp(),
        reason=f"FVG midpoint | {pending.net_rr:.2f}R est. | {pending.target_name}",
        ict_gap_low=cue.gap[0], ict_gap_high=cue.gap[1],
    )
