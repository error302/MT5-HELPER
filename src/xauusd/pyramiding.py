"""Intelligent pyramiding and multi-position management (Phase 11).

Pure decision logic only - no broker calls, no network, no wall clock. The
execution layer performs orders; this module answers one question: may another
entry be added to an existing campaign, at what risk allocation, and why.

Hard prohibitions are enforced in the configuration contract itself:
martingale, averaging down, grid recovery and opposite-direction hedging can
never be enabled. Pyramiding is disabled by default and must remain disabled
for live trading until independently validated.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from xauusd.domain import ensure_utc


class PyramidingMode(str, Enum):
    CAPITAL_PRESERVATION = "capital_preservation"
    STANDARD = "standard"
    TREND_EXPANSION = "trend_expansion"
    DEFENSIVE = "defensive"


class AccountType(str, Enum):
    HEDGING = "hedging"
    NETTING = "netting"


_MODE_ENTRY_CAP = {
    PyramidingMode.CAPITAL_PRESERVATION: 1,
    PyramidingMode.STANDARD: 2,
    PyramidingMode.TREND_EXPANSION: 3,
    PyramidingMode.DEFENSIVE: 0,
}


class PyramidingConfig(BaseModel):
    """Phase 11 research defaults with hard safety limits."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    mode: PyramidingMode = PyramidingMode.CAPITAL_PRESERVATION
    max_entries: int = Field(default=3, ge=1, le=3)
    risk_allocations: list[float] = Field(default_factory=lambda: [0.005, 0.003, 0.002])
    max_combined_risk: float = Field(default=0.01, gt=0, le=0.01)
    min_progress_r: float = Field(default=1.0, ge=0)
    max_entries_per_signal: int = Field(default=1, ge=0)
    require_fresh_confirmation: bool = True
    min_reward_remaining_r: float = Field(default=1.0, ge=0)
    max_margin_utilization: float = Field(default=0.5, gt=0, le=1)
    max_basket_loss_fraction: float = Field(default=0.02, gt=0, le=0.1)

    # Hard prohibitions - enabling any of these is a configuration error.
    allow_averaging_down: bool = False
    allow_martingale: bool = False
    allow_grid: bool = False
    allow_hedging: bool = False

    @model_validator(mode="after")
    def _hard_prohibitions(self) -> "PyramidingConfig":
        forbidden = [
            name
            for name in ("allow_averaging_down", "allow_martingale", "allow_grid", "allow_hedging")
            if getattr(self, name)
        ]
        if forbidden:
            raise ValueError(f"forbidden behaviours can never be enabled: {forbidden}")
        return self

    @model_validator(mode="after")
    def _allocations(self) -> "PyramidingConfig":
        allocs = self.risk_allocations
        if not allocs or any(a <= 0 for a in allocs):
            raise ValueError("risk_allocations must be positive fractions")
        if any(allocs[i] < allocs[i + 1] for i in range(len(allocs) - 1)):
            raise ValueError("risk_allocations must be non-increasing (progressive de-risking)")
        if sum(allocs) > self.max_combined_risk + 1e-12:
            raise ValueError("sum of risk_allocations exceeds max_combined_risk")
        if len(allocs) > self.max_entries:
            raise ValueError("more risk allocations than permitted entries")
        return self


class PositionEntry(BaseModel):
    """One broker position belonging to a campaign."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticket: int = Field(gt=0)
    side: Literal["BUY", "SELL"]
    entry: float = Field(gt=0, allow_inf_nan=False)
    stop: float = Field(gt=0, allow_inf_nan=False)
    lots: float = Field(gt=0, allow_inf_nan=False)
    risk_amount: float = Field(gt=0, allow_inf_nan=False)
    opened_at: datetime
    signal_id: str = Field(min_length=1)
    strategy: str = Field(min_length=1)

    @field_validator("opened_at")
    @classmethod
    def _utc(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        return ensure_utc(v, info.field_name or "opened_at")

    @model_validator(mode="after")
    def _stop_sane(self) -> "PositionEntry":
        # A protective stop may sit above a BUY entry (trailing / break-even
        # profit lock) or below a SELL entry; it just may not equal the entry.
        if self.stop == self.entry:
            raise ValueError("stop must differ from entry")
        return self


class BasketMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    total_volume: float
    weighted_avg_entry: float
    unrealized_pnl: float
    stop_risk: float            # monetary risk from entries to stops (positive = loss)
    potential_loss_all_stops: float  # signed PnL if every stop executes
    remaining_downside: float   # loss from current price to all stops
    margin_utilization: float


class Campaign(BaseModel):
    """Related positions managed as one logical trading campaign."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    campaign_id: str = Field(min_length=1)
    symbol: str = Field(min_length=1)
    side: Literal["BUY", "SELL"]
    positions: list[PositionEntry] = Field(min_length=1)
    contract_value_per_unit: float = Field(gt=0, allow_inf_nan=False)
    initial_risk: float = Field(gt=0, allow_inf_nan=False)
    realized_pnl: float = 0.0
    peak_basket_profit: float = 0.0
    account_type: AccountType = AccountType.HEDGING

    @model_validator(mode="after")
    def _consistent_side(self) -> "Campaign":
        if any(p.side != self.side for p in self.positions):
            raise ValueError("all campaign positions must share the campaign side")
        return self

    # -------------------------------------------------------- metrics

    def metrics(self, *, price: float, margin_used: float, equity: float) -> BasketMetrics:
        cvu = self.contract_value_per_unit
        total_volume = sum(p.lots for p in self.positions)
        weighted = sum(p.entry * p.lots for p in self.positions) / total_volume
        sign = 1.0 if self.side == "BUY" else -1.0
        unrealized = sum(sign * (price - p.entry) * p.lots for p in self.positions) * cvu
        stop_risk = sum(abs(p.entry - p.stop) * p.lots for p in self.positions) * cvu
        potential_all = sum(sign * (p.stop - p.entry) * p.lots for p in self.positions) * cvu
        remaining_downside = sum(max(0.0, sign * (price - p.stop)) * p.lots for p in self.positions) * cvu
        utilization = (margin_used / equity) if equity > 0 else float("inf")
        return BasketMetrics(
            total_volume=total_volume,
            weighted_avg_entry=weighted,
            unrealized_pnl=unrealized,
            stop_risk=stop_risk,
            potential_loss_all_stops=potential_all,
            remaining_downside=remaining_downside,
            margin_utilization=utilization,
        )

    def with_peak(self, *, price: float, margin_used: float, equity: float) -> "Campaign":
        current = self.metrics(price=price, margin_used=margin_used, equity=equity).unrealized_pnl
        peak = max(self.peak_basket_profit, current)
        if peak == self.peak_basket_profit:
            return self
        return self.model_copy(update={"peak_basket_profit": peak})

    def progress_r(self, *, price: float) -> float:
        cvu = self.contract_value_per_unit
        sign = 1.0 if self.side == "BUY" else -1.0
        unrealized = sum(sign * (price - p.entry) * p.lots for p in self.positions) * cvu
        return unrealized / self.initial_risk

    # -------------------------------------------------------- apply entry

    def apply_entry(self, position: PositionEntry, *, new_basket_stop: float | None = None) -> "Campaign":
        """Return a campaign including ``position``.

        HEDGING accounts keep independent positions and stops untouched.
        NETTING accounts share one protective stop: adding volume may never
        LOWER that protection (for BUY; never raise it for SELL).
        """
        if position.side != self.side:
            raise ValueError("new entry must match the campaign side")
        if self.account_type is AccountType.NETTING and new_basket_stop is not None:
            current_stop = min(p.stop for p in self.positions) if self.side == "BUY" else max(
                p.stop for p in self.positions
            )
            weaker = (
                new_basket_stop < current_stop
                if self.side == "BUY"
                else new_basket_stop > current_stop
            )
            if weaker:
                raise ValueError(
                    f"netting basket stop {new_basket_stop} would weaken protection at {current_stop}"
                )
        return self.model_copy(update={"positions": [*self.positions, position]})


class ExpansionContext(BaseModel):
    """Market and account state supplied by the orchestrator."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    price: float = Field(gt=0, allow_inf_nan=False)
    equity: float = Field(gt=0, allow_inf_nan=False)
    free_margin: float = Field(ge=0, allow_inf_nan=False)
    margin_required: float = Field(ge=0, allow_inf_nan=False)
    fresh_confirmation: bool
    regime_ok: bool
    spread_ok: bool
    event_ok: bool
    exhaustion: bool = False
    entries_for_signal: int = Field(default=0, ge=0)
    side: Literal["BUY", "SELL"] | None = None


class ExpansionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    reasons: list[str] = Field(default_factory=list)
    risk_fraction: float | None = None
    mode: PyramidingMode = PyramidingMode.CAPITAL_PRESERVATION


def _deny(reasons: list[str], mode: PyramidingMode) -> ExpansionDecision:
    return ExpansionDecision(allowed=False, reasons=reasons, risk_fraction=None, mode=mode)


def evaluate_expansion(
    campaign: Campaign,
    ctx: ExpansionContext,
    config: PyramidingConfig,
) -> ExpansionDecision:
    """Decide whether another entry may be added to ``campaign``.

    Every gate must pass; the first failing gate returns the reasons.
    """
    mode = config.mode
    if not config.enabled:
        return _deny(["pyramiding disabled"], mode)
    if mode is PyramidingMode.DEFENSIVE:
        return _deny(["defensive mode blocks additional entries"], mode)

    entry_cap = min(_MODE_ENTRY_CAP[mode], config.max_entries)
    if len(campaign.positions) >= entry_cap:
        return _deny(
            [f"entry cap reached: {len(campaign.positions)} of {entry_cap} for mode {mode.value}"],
            mode,
        )

    metrics = campaign.metrics(
        price=ctx.price, margin_used=ctx.margin_required, equity=ctx.equity
    )
    if metrics.unrealized_pnl <= 0:
        return _deny(["basket is not profitable after costs"], mode)

    progress = campaign.progress_r(price=ctx.price)
    if progress < config.min_progress_r:
        return _deny(
            [f"progress {progress:.2f}R below minimum {config.min_progress_r:.2f}R"], mode
        )

    last_entry = campaign.positions[-1].entry
    averaging_down = ctx.price < last_entry if campaign.side == "BUY" else ctx.price > last_entry
    if averaging_down:
        return _deny(
            [f"new entry at {ctx.price} would average down below/above last entry {last_entry}"],
            mode,
        )

    if config.require_fresh_confirmation and not ctx.fresh_confirmation:
        return _deny(["no fresh entry confirmation"], mode)
    if ctx.entries_for_signal >= config.max_entries_per_signal:
        return _deny(["maximum additional entries for this signal reached"], mode)
    if ctx.exhaustion:
        return _deny(["trend exhaustion detected"], mode)
    if not ctx.regime_ok:
        return _deny(["market regime does not support pyramiding"], mode)
    if not ctx.spread_ok:
        return _deny(["spread unacceptable"], mode)
    if not ctx.event_ok:
        return _deny(["economic calendar restriction"], mode)
    if ctx.side is not None and ctx.side != campaign.side:
        return _deny(["opposite-direction entry is not pyramiding (hedging disabled)"], mode)

    index = len(campaign.positions)
    if index >= len(config.risk_allocations):
        return _deny(["no risk allocation configured for this entry"], mode)
    risk_fraction = config.risk_allocations[index]
    new_risk = risk_fraction * ctx.equity
    combined = metrics.stop_risk + new_risk
    if combined > config.max_combined_risk * ctx.equity + 1e-9:
        return _deny(
            [
                f"combined stop risk {combined:.2f} would exceed cap "
                f"{config.max_combined_risk * ctx.equity:.2f}"
            ],
            mode,
        )

    if ctx.margin_required > ctx.free_margin:
        return _deny(["insufficient free margin"], mode)
    utilization = ctx.margin_required / ctx.equity
    if utilization > config.max_margin_utilization:
        return _deny(
            [f"margin utilization {utilization:.2f} exceeds {config.max_margin_utilization:.2f}"],
            mode,
        )
    if metrics.remaining_downside > config.max_basket_loss_fraction * ctx.equity:
        return _deny(
            [
                f"remaining downside {metrics.remaining_downside:.2f} exceeds "
                f"basket loss limit {config.max_basket_loss_fraction * ctx.equity:.2f}"
            ],
            mode,
        )

    return ExpansionDecision(
        allowed=True,
        reasons=[f"expansion permitted: entry {len(campaign.positions) + 1} at {risk_fraction:.3%} risk"],
        risk_fraction=risk_fraction,
        mode=mode,
    )