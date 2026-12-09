"""The demo executor must refuse strategies that fail the promotion gates.

Earlier in this project the owner was explicit: don't make a rejected strategy
the active one, and only let config select a strategy whose promotion gates
pass. That gate was implemented in ``promotion.py`` but never called from the
demo executor's cycle loop - so ``--execute-demo`` accepted a strategy whose own
replay reports REJECTED, and the journal even records
``eligibility_state: SHADOW_ELIGIBLE`` on a session that executed.

These tests pin the gate.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as N

import pytest

from xauusd.demo import DemoExecutor
from xauusd.domain import Quote
from xauusd.promotion import (
    EligibilityState,
    classify_eligibility,
    read_evidence,
    require_promotion,
    StrategyNotPromotedError,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)


def decision(candidate_over=None, **over):
    from xauusd.domain import Decision

    base = dict(
        decision_id="d1", created_at=NOW, symbol="XAUUSD",
        action=N.BUY if candidate_over is None else N.WAIT,
        mode=N.DEMO,
        candidate=candidate_over, lots=None, cash_risk=None,
        reasons=[], blockers=[], strategy_version="ob-fvg-v1",
        dataset_version="ds", config_version="0.3.0-active",
        quote_bid=3770.0, quote_ask=3770.6, quote_time=NOW, position_ticket=None,
    )
    base.update(over)
    return N(**base)


def candidate():
    from xauusd.domain import Candidate, EntryType, Side

    return Candidate(
        candidate_id="cand-1", symbol="XAUUSD", side=Side.BUY,
        entry_type=EntryType.STOP, entry=3773.0, reference_bid=3770.0,
        reference_ask=3770.6, stop=3757.0, target=3799.0, atr=8.0,
        expiry=NOW + timedelta(hours=1), created_at=NOW,
        strategy_version="ob-fvg-v1", trigger_note="ob+fvg",
        signal_bar_time=NOW,
    )


def executor():
    class _Broker:
        def account_info(self):
            return N(login=26950661, trade_mode=0, trade_allowed=True, trade_expert=True)

        def terminal_info(self):
            return N(connected=True, trade_allowed=True, tradeapi_disabled=False)

        def positions_get(self):
            return ()

        def orders_get(self):
            return ()

    return DemoExecutor(_Broker(), None, expected_login=26950661,
                        config=N(operating_mode="DEMO_RESEARCH", experimental_strategies=[],
                                 demo_research_owner_activated=True, strategy_version="trend-pullback-r2"),
                        snapshot_fn=None, now_fn=lambda: NOW)

def test_every_lab_strategy_is_currently_rejected():
    """The honest state of the research: nothing passes promotion."""
    import json as _json
    from pathlib import Path as _Path

    payload = _json.loads((_Path("var/reports/lab_comparison.json")).read_text(encoding="utf-8"))
    verdicts = {o["strategy"]: o["verdict"] for o in payload["outcomes"]}
    assert verdicts, "the lab comparison must exist"
    assert all(v == "REJECTED" for v in verdicts.values()), verdicts
def test_require_promotion_raises_for_a_rejected_strategy():
    with pytest.raises(StrategyNotPromotedError, match="promotion evidence"):
        require_promotion(load_cfg())


def load_cfg():
    from xauusd.config import load_config

    return load_config("config/active.yaml")


def test_shadow_eligible_is_not_demo_eligible():
    """SHADOW_ELIGIBLE must never permit demo execution."""
    state, _ = classify_eligibility(None, strategy_registered=True, owner_activated=True)
    assert state is EligibilityState.SHADOW_ELIGIBLE
    assert state.may_execute_demo is False


def test_executor_refuses_a_strategy_that_is_not_promoted():
    """The gate that was missing: demo execution requires promotion evidence."""
    ex = executor()
    blocker = ex._promotion_gate(candidate())
    assert blocker is not None
    assert "promotion evidence" in blocker or "not promoted" in blocker


def test_executor_allows_a_promoted_strategy(monkeypatch):
    """With ELIGIBLE evidence the gate opens."""
    from xauusd.promotion import PromotionEvidence

    monkeypatch.setattr(
        "xauusd.promotion.read_evidence",
        lambda strategy, **kw: PromotionEvidence(
            strategy=strategy, verdict="ELIGIBLE", expectancy=5.0, profit_factor=1.5,
            holdout_trades=250, trades=400, dataset_version="ds", artifact="a",
            evaluated_at=NOW.isoformat(),
        ),
    )
    ex = executor()
    assert ex._promotion_gate(candidate()) is None


def test_thegate_is_called_in_the_cycle_loop():
    """Structural: the executor must actually call the gate, not merely define it."""
    import inspect

    src = inspect.getsource(DemoExecutor.cycle)
    assert "_promotion_gate" in src, (
        "the promotion gate is defined but never called from cycle(); "
        "that is the gap that let a REJECTED strategy execute"
    )

