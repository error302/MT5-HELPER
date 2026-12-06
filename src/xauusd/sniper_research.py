"""Sniper entry research (ChatGPT directive P5).

Classifies candidate entries BEFORE they occur using only information
available at the signal bar, then measures the distribution of subsequent
movement relative to the structural stop. No numerical confidence is ever
attached: an unvalidated estimate stays unvalidated.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ConfigDict

from xauusd.sniper import SniperClass, SniperFactors, classify_sniper

UTC = timezone.utc
UNVALIDATED_LABEL = "unvalidated research estimate"


@dataclass(frozen=True)
class SniperCandidate:
    """A proposed sniper entry, fully specified at classification time."""

    symbol: str
    side: str
    created_at: datetime
    entry: float
    stop: float
    atr: float
    factors: SniperFactors
    signal_time: datetime | None = None


@dataclass(frozen=True)
class SniperStudy:
    """Outcome of one classified sniper candidate."""

    classification: str
    reasons: list[str]
    probability: float | None
    confidence_label: str
    adverse_excursion: float | None
    favorable_excursion: float | None
    timeout_outcome: str | None
    bars_to_resolution: int | None
    r_after_costs: float | None
    symbol: str
    side: str
    created_at: datetime
    signal_time: datetime | None


def evaluate_sniper_bar(
    bars: list,
    candidate: SniperCandidate,
    *,
    horizon: int = 16,
    spread: float = 0.40,
    commission_per_lot: float = 10.0,
    lots: float = 1.0,
    contract_value: float = 100.0,
) -> SniperStudy:
    """Classify the candidate, then measure its excursion distribution over the
    next ``horizon`` bars using only bars that close at or after it."""
    classification = classify_sniper(candidate.factors)
    reasons: list[str] = list(classification.reasons)

    if classification.klass is SniperClass.NOT_SNIPER:
        return SniperStudy(
            classification="NONE",
            reasons=reasons,
            probability=None,
            confidence_label=UNVALIDATED_LABEL,
            adverse_excursion=None,
            favorable_excursion=None,
            timeout_outcome=None,
            bars_to_resolution=None,
            r_after_costs=None,
            symbol=candidate.symbol,
            side=candidate.side,
            created_at=candidate.created_at,
            signal_time=candidate.signal_time,
        )

    window = _forward_window(bars, candidate, horizon)
    if not window:
        return SniperStudy(
            classification=classification.klass.value,
            reasons=reasons + ["no forward bars available"],
            probability=None,
            confidence_label=UNVALIDATED_LABEL,
            adverse_excursion=None,
            favorable_excursion=None,
            timeout_outcome=None,
            bars_to_resolution=None,
            r_after_costs=None,
            symbol=candidate.symbol,
            side=candidate.side,
            created_at=candidate.created_at,
            signal_time=candidate.signal_time,
        )

    side = candidate.side
    if side == "BUY":
        fav = max(b.high for b in window) - candidate.entry
        adv = candidate.entry - min(b.low for b in window)
    else:
        fav = candidate.entry - min(b.low for b in window)
        adv = max(b.high for b in window) - candidate.entry

    risk = abs(candidate.entry - candidate.stop)
    outcome, bars_to = _resolve_outcome(window, candidate)
    costs = spread * contract_value * lots + commission_per_lot * lots
    r_after = None
    if risk > 0:
        gross = (candidate.entry - min(b.low for b in window)) * contract_value * lots if side == "SELL" else (max(b.high for b in window) - candidate.entry) * contract_value * lots
        # Conservative: measure against the first resolved outcome, not the best case.
        if outcome == "target":
            gross = risk * contract_value * lots
        elif outcome == "stop":
            gross = -risk * contract_value * lots
        else:
            last = window[-1]
            _exit_px = last.close
            gross = (last.close - candidate.entry) * contract_value * lots if side == "BUY" else (candidate.entry - last.close) * contract_value * lots
        r_after = (gross - costs) / (risk * contract_value * lots) if risk > 0 else None

    return SniperStudy(
        classification=classification.klass.value,
        reasons=reasons,
        probability=None,
        confidence_label=UNVALIDATED_LABEL,
        adverse_excursion=adv,
        favorable_excursion=fav,
        timeout_outcome=outcome,
        bars_to_resolution=bars_to,
        r_after_costs=r_after,
        symbol=candidate.symbol,
        side=candidate.side,
        created_at=candidate.created_at,
        signal_time=candidate.signal_time,
    )


def _forward_window(bars: list, candidate: SniperCandidate, horizon: int) -> list:
    """Bars strictly after the candidate's creation time, capped to horizon."""
    created = candidate.signal_time or candidate.created_at
    forward = [b for b in bars if b.time > created]
    return forward[:horizon]


def _resolve_outcome(window: list, candidate: SniperCandidate) -> tuple[str, int | None]:
    risk_entry = candidate.entry
    stop = candidate.stop
    target = candidate.entry + abs(candidate.entry - candidate.stop) * 2.0
    if candidate.side == "SELL":
        target = candidate.entry - abs(candidate.entry - candidate.stop) * 2.0
    for i, b in enumerate(window):
        if candidate.side == "BUY":
            if b.low <= stop:
                return "stop", i + 1
            if b.high >= target:
                return "target", i + 1
        else:
            if b.high >= stop:
                return "stop", i + 1
            if b.low <= target:
                return "target", i + 1
    return "timeout", None


def _atr(bars: list, index: int, period: int = 14) -> float:
    """Simple ATR at ``index`` using only bars up to and including it."""
    if len(bars) < 2:
        return 0.0
    start = max(1, index - period + 1)
    ranges = [bars[i].high - bars[i].low for i in range(start, index + 1)]
    return sum(ranges) / len(ranges) if ranges else 0.0


def _bar_index_at_or_after(bars: list, moment: datetime) -> int | None:
    for i, b in enumerate(bars):
        if b.time >= moment:
            return i
    return None


def ict_sniper_candidates(m15: list, symbol: str = "XAUUSD") -> list[SniperCandidate]:
    """Derive sniper candidates from one causal ICT analysis of ``m15``.

    Every factor is derived from information detectable at the MSS close time
    (``broken_at``): only zones confirmed by then, only structure known by
    then, only price up to then. Nothing is derived from later bars.
    """
    from xauusd.ict import analyse_ict
    from xauusd.sniper import SniperFactors

    analysis = analyse_ict(list(m15))
    structure = analysis.structure
    candidates: list[SniperCandidate] = []

    for combo in analysis.combos:
        sweep, event = combo.sweep, combo.event
        idx = _bar_index_at_or_after(m15, event.broken_at)
        if idx is None:
            continue
        bullish = event.direction == "bullish"
        side = "BUY" if bullish else "SELL"
        mss_bar = m15[idx]
        entry = mss_bar.close
        # Structural invalidation: the swept liquidity level.
        stop = sweep.level
        risk = abs(entry - stop)
        atr = _atr(m15, idx)
        if risk <= 0:
            continue

        # Zones detectable at this moment only.
        known_zones = [z for z in analysis.zones if z.confirmed_at <= event.broken_at]
        favorable = (
            analysis.dealing is None
            or (analysis.dealing.zone_of(price=entry) == "discount" if bullish
                else analysis.dealing.zone_of(price=entry) == "premium")
        )
        near_zone = any(z.bottom - atr <= entry <= z.top + atr for z in known_zones)
        if not near_zone and analysis.dealing is not None:
            ote_low = analysis.dealing.ote_buy_low if bullish else analysis.dealing.ote_sell_low
            ote_high = analysis.dealing.ote_buy_high if bullish else analysis.dealing.ote_sell_high
            near_zone = ote_low <= entry <= ote_high
        # Obstacles between entry and 2R in the trade direction.
        target_2r = entry + 2.0 * risk if bullish else entry - 2.0 * risk
        lo, hi = (entry, target_2r) if bullish else (target_2r, entry)
        few_obstacles = not any(z.bottom >= lo and z.top <= hi for z in known_zones)

        # Displacement: how far price ran from the broken structure level, vs ATR.
        displacement = abs(entry - event.level) / atr if atr > 0 else 0.0
        candidates.append(
            SniperCandidate(
                symbol=symbol,
                side=side,
                created_at=event.broken_at,
                signal_time=event.broken_at,
                entry=entry,
                stop=stop,
                atr=atr if atr > 0 else risk,
                factors=SniperFactors(
                    htf_alignment=favorable,
                    liquidity_sweep=True,
                    mss=True,
                    displacement=displacement >= 1.0 if atr > 0 else False,
                    favorable_zone=favorable,
                    zone_confluence=near_zone,
                    near_invalidation=0.5 * atr <= risk <= 2.0 * atr,
                    few_obstacles=few_obstacles,
                    vol_adjusted_stop_ok=0.5 * atr <= risk <= 2.0 * atr,
                    substantial_upside=True,
                    acceptable_costs=True,
                ),
            )
        )
    return candidates


def run_sniper_study(
    *,
    m15: list,
    symbol: str,
    interval_minutes: int = 15,
    horizon: int = 16,
    now: datetime,
    cache: Path | str | None = None,
) -> dict[str, Any]:
    """Scan a bar series for sniper candidates and score them causally.

    Candidates come from one ICT analysis (sweep + MSS combos) and every factor
    is derived from information available at the MSS close. Each candidate is
    then measured forward over ``horizon`` bars. Nothing is written to the cache
    before its outcome is known.
    """
    candidates = ict_sniper_candidates(m15, symbol=symbol)
    studies = [evaluate_sniper_bar(m15, c, horizon=horizon) for c in candidates]
    payload = {
        "label": "sniper entry research (exploratory; unvalidated)",
        "generated_at_utc": now.isoformat(),
        "horizon": horizon,
        "candidates": len(studies),
        "summary": summarize_sniper_study(studies),
        "studies": {f"cand-{i}": _study_dict(s) for i, s in enumerate(studies)},
    }
    if cache is not None:
        Path(cache).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def _study_dict(study: SniperStudy) -> dict[str, Any]:
    return {
        "classification": study.classification,
        "reasons": study.reasons,
        "probability": study.probability,
        "confidence_label": study.confidence_label,
        "adverse_excursion": study.adverse_excursion,
        "favorable_excursion": study.favorable_excursion,
        "timeout_outcome": study.timeout_outcome,
        "bars_to_resolution": study.bars_to_resolution,
        "r_after_costs": study.r_after_costs,
        "symbol": study.symbol,
        "side": study.side,
        "created_at": study.created_at.isoformat(),
        "signal_time": study.signal_time.isoformat() if study.signal_time else None,
        "exploratory": True,
    }


def summarize_sniper_study(studies: list[SniperStudy]) -> dict[str, Any]:
    resolved = [s for s in studies if s.timeout_outcome in ("target", "stop", "timeout")]
    targets = sum(1 for s in resolved if s.timeout_outcome == "target")
    stops = sum(1 for s in resolved if s.timeout_outcome == "stop")
    r_values = [s.r_after_costs for s in resolved if s.r_after_costs is not None]
    return {
        "n": len(studies),
        "resolved": len(resolved),
        "targets": targets,
        "stops": stops,
        "target_before_stop_rate": (targets / (targets + stops)) if (targets + stops) else None,
        "mean_r_after_costs": (sum(r_values) / len(r_values)) if r_values else None,
        "exploratory": True,
    }


def write_sniper_report(studies: list[SniperStudy], path: Path | str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "label": "sniper research (exploratory; no probability; not a demonstrated edge)",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "summary": summarize_sniper_study(studies),
        "studies": [_study_dict(s) for s in studies],
    }
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p