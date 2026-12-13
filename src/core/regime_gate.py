"""
src/core/regime_gate.py — single fail-closed reading of a regime's trade permission
==================================================================================

Regime payloads arrive as dicts or objects from several producers. Many call
sites used ``regime.get("should_trade", True)``, which turns a *missing* key
into permission to trade. This helper is the one place that answers "may we
trade?" and it only says yes when the payload explicitly says so and is
backed by real data.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

__all__ = ["regime_allows_trading", "regime_is_verified"]


def _read(regime: Any, key: str) -> Any:
    if isinstance(regime, Mapping):
        return regime.get(key)
    return getattr(regime, key, None)


def explicit_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    t = type(value)
    if t.__module__ == "numpy" and t.__name__ in ("bool_", "bool"):
        return bool(value)
    return None


def regime_is_verified(regime: Any) -> bool:
    """Validate provenance independently of a risk-off decision."""
    if explicit_bool(_read(regime, "verified")) is not True:
        return False
    for key in ("synthetic", "stale"):
        flag = _read(regime, key)
        if flag is not None and explicit_bool(flag) is not False:
            return False
    return explicit_bool(_read(regime, "should_trade")) is not None


def regime_allows_trading(regime: Any) -> bool:
    """True only for an explicit, non-synthetic, non-unverified permission."""
    return (
        regime_is_verified(regime)
        and explicit_bool(_read(regime, "should_trade")) is True
    )
