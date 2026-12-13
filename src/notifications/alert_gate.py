"""Validated-only gate for outbound trade-signal alerts.

A setup is pushed to a channel only when its strategy's evidence grade is
VALIDATED. Unknown strategy, missing evidence or any lookup error withholds
the alert. Informational messages (risk, exits, reports) are not gated here.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

ALERTABLE_GRADE = "VALIDATED"


def strategy_of(signal: Any, default: Optional[str] = None) -> Optional[str]:
    for key in ("strategy_id", "strategy"):
        val = (
            signal.get(key) if isinstance(signal, dict) else getattr(signal, key, None)
        )
        if isinstance(val, str) and val.strip():
            return val.strip()
    return default


def _grade(strategy_id: Optional[str], cache: Dict[Optional[str], str]) -> str:
    if strategy_id not in cache:
        grade = "NO_BACKTEST"
        if strategy_id:
            try:
                from src.services.strategy_health_service import evidence_for_strategy

                grade = str(evidence_for_strategy(strategy_id).get("grade") or grade)
            except Exception as exc:
                logger.warning("alert gate: evidence lookup failed: %s", exc)
                grade = "UNAVAILABLE"
        cache[strategy_id] = grade
    return cache[strategy_id]


def filter_validated(
    signals: Iterable[Any], default_strategy: Optional[str] = None
) -> Tuple[List[Any], Dict[str, int]]:
    """Split signals into (alertable, withheld-count-by-grade)."""
    cache: Dict[Optional[str], str] = {}
    seen = set()
    keep: List[Any] = []
    withheld: Dict[str, int] = {}
    for sig in signals or []:
        strategy = strategy_of(sig, default_strategy)
        grade = _grade(strategy, cache)
        if grade == ALERTABLE_GRADE:
            key = _event_key(sig, strategy)
            if key is not None:
                if key in seen:
                    withheld["DUPLICATE"] = withheld.get("DUPLICATE", 0) + 1
                    continue
                seen.add(key)
            keep.append(sig)
        else:
            withheld[grade] = withheld.get(grade, 0) + 1
    if withheld:
        logger.info("alert gate withheld %s", withheld)
    return keep, withheld


def withheld_note(withheld: Dict[str, int]) -> str:
    n = sum(withheld.values())
    detail = ", ".join(f"{g} {c}" for g, c in sorted(withheld.items()))
    return f"{n} setup(s) withheld ({detail})"


def _event_key(sig, strategy):
    def field(name):
        return sig.get(name) if isinstance(sig, dict) else getattr(sig, name, None)

    for value in map(field, ("event_id", "signal_id", "id")):
        if value is not None and str(value).strip():
            ticker = str(field("ticker") or field("symbol") or "").strip().upper()
            return (strategy, ticker, str(value).strip())
    return None


class SignalDelivery:
    """One channel instance. Reserve before awaiting and remember successes only."""

    def __init__(self):
        self.pending = set()
        self.sent = {}

    async def send(self, signal, deliver) -> bool:
        if not filter_validated([signal])[0]:
            return False
        key = _event_key(signal, strategy_of(signal))
        if key is None:
            return await deliver()
        now = time.monotonic()
        while self.sent and self.sent[next(iter(self.sent))] <= now:
            self.sent.pop(next(iter(self.sent)))
        if key in self.pending or key in self.sent:
            return False
        self.pending.add(key)
        try:
            ok = await deliver()
            if ok:
                if len(self.sent) >= 4096:
                    self.sent.pop(next(iter(self.sent)))
                self.sent[key] = time.monotonic() + 86400
            return ok
        finally:
            self.pending.discard(key)
