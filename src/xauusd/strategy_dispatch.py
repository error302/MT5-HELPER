"""Route ``config.strategy_version`` to the candidate generator that owns it.

The frozen baseline lives in :mod:`xauusd.strategy` and stays the default path,
so every existing caller (and every test that monkeypatches
``decision.generate_candidate``) keeps working. Anything else must be a
registered lab strategy, which means it went through the same data gates and
risk engine during research.

Unknown versions fail loudly: a config typo must not silently fall back to a
different strategy than the one the owner selected.
"""

from __future__ import annotations

from typing import Any, Callable

from xauusd.domain import Candidate, MarketSnapshot
from xauusd.strategy import STRATEGY_VERSION


def candidate_generator(
    config: Any,
) -> Callable[[MarketSnapshot, dict[str, Any]], Candidate | None] | None:
    """Return a generator for the configured version, or ``None`` for the default.

    ``None`` means "use :func:`xauusd.strategy.generate_candidate`", which keeps
    the frozen baseline path (and every test that substitutes it) untouched.
    """
    version = str(getattr(config, "strategy_version", STRATEGY_VERSION) or STRATEGY_VERSION)
    if version == STRATEGY_VERSION:
        return None
    # Imported lazily: strategies_lab imports decision/risk, so a module-level
    # import here would close an import cycle.
    from xauusd.strategies_lab import default_registry

    spec, generator = default_registry().get(version)

    def _generate(snapshot: MarketSnapshot, features: dict[str, Any]) -> Candidate | None:
        return generator(snapshot, features, spec.params)

    return _generate