"""
Daily Decision State Router
===========================

Single truthful first-page decision endpoint.

This endpoint intentionally separates actionable trades from watchlist ideas:
- BUY_NOW only when action, confidence, R:R, entry/stop/target, and regime pass.
- RS leaders are WATCHLIST candidates only; they never become buy-now without levels.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from fastapi import APIRouter, Query, Request

from src.api.deps import sanitize_for_json
from src.core.regime_gate import regime_allows_trading
from src.core.trading_calendar import EXCHANGE_TZ, session_close
from src.core.trade_decision import TradeDecision
from src.core.quote_provenance import (
    provenance_from_mapping,
    price_matches_quote,
    quote_age_seconds,
)
from src.engines.data_quality_engine import DataQualityEngine
from src.notifications.alert_gate import strategy_of
from src.services.strategy_health_service import evidence_for_strategy
from src.services.regime_service import RegimeService, app_cache_fresh

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v7/daily-decision", tags=["daily-decision"])

_RS_CACHE_TTL_SECONDS = 5 * 60
_rs_cache: Dict[str, Any] = {"ts": 0.0, "rows": [], "refreshing": False}
_SNAPSHOT_REGIME_CACHE: Dict[str, Any] = {}


def _as_dict(item: Any) -> Dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    if hasattr(item, "model_dump"):
        try:
            return dict(item.model_dump())
        except Exception:
            pass
    if hasattr(item, "__dict__"):
        return {k: v for k, v in vars(item).items() if not k.startswith("_")}
    return {}


from src.utils.numeric_parse import parse_numeric


def _as_float(value: Any, default: float = 0.0) -> float:
    return parse_numeric(value, default)


def _unit_confidence(row: Dict[str, Any]) -> float:
    for key in ("confidence", "final_conf", "confidence_score"):
        raw = row.get(key)
        if raw is not None:
            value = _as_float(raw)
            if (
                isinstance(raw, bool)
                or not math.isfinite(value)
                or not 0 <= value <= 100
            ):
                return 0.0
            return value / 100 if value > 1 else value
    return 0.0


def _risk_reward(row: Dict[str, Any]) -> float:
    """Compute unrounded long R:R. Never trust a cached ratio."""
    levels = [row.get(k) for k in ("entry_price", "stop_price", "target_price")]
    if any(isinstance(v, bool) for v in levels):
        return 0.0
    entry, stop, target = map(_as_float, levels)
    if (
        not all(map(math.isfinite, (entry, stop, target)))
        or not 0 < stop < entry < target
    ):
        return 0.0
    return (target - entry) / (entry - stop)


def _fresh_quote(row):
    for data in (row, row.get("metadata"), row.get("trust")):
        if not isinstance(data, dict):
            continue
        if any(
            data.get(k) is not False
            for k in ("stale", "synthetic", "is_stale")
            if k in data
        ):
            return False
        if "verified" in data and data["verified"] is not True:
            return False
        if str(data.get("mode", "")).upper() in {
            "SYNTHETIC",
            "DEMO",
            "MOCK",
            "DELAYED",
            "BACKTEST",
        }:
            return False
        if str(data.get("freshness", "")).lower() in {
            "stale",
            "unverified",
            "expired",
            "delayed",
        }:
            return False
    if "quote_price" in row and (
        isinstance(row["quote_price"], bool) or not _as_float(row["quote_price"]) > 0
    ):
        return False
    quote = provenance_from_mapping(row)
    source = (quote.quote_source or "").lower()
    if not source or any(
        word in source
        for word in ("mock", "synthetic", "demo", "delayed", "trust_mode:", "backtest")
    ):
        return False
    try:
        stamp = datetime.fromisoformat(
            (quote.quote_timestamp or "").replace("Z", "+00:00")
        )
    except ValueError:
        return False
    now = datetime.now(EXCHANGE_TZ)
    close = session_close(now.date())
    opened = now.replace(hour=9, minute=30, second=0, microsecond=0)
    if not close or not opened <= now < close or stamp.tzinfo is None or stamp < opened:
        return False
    age = quote_age_seconds(quote.quote_timestamp, now=now)
    return (
        stamp.tzinfo is not None
        and age is not None
        and age < DataQualityEngine.AGING_THRESHOLD_S
        and price_matches_quote(_as_float(row["entry_price"]), quote.quote_price)
    )


def _regime_tradeable(regime: Dict[str, Any]) -> bool:
    if not regime_allows_trading(regime):
        return False
    vix = _as_float(regime.get("vix"))
    if isinstance(regime.get("vix"), bool) or not 0 < vix < 28:
        return False
    tradeability = str(regime.get("tradeability") or "").upper()
    if tradeability in {"NO_TRADE", "WAIT"}:
        return False
    return True


def _normalize_trade_candidate(row: Dict[str, Any], source: str) -> Dict[str, Any]:
    ticker = row.get("ticker") or row.get("symbol") or ""
    action = str(
        row.get("action")
        or row.get("recommendation")
        or row.get("conviction")
        or "WATCH"
    ).upper()
    confidence = _unit_confidence(row)
    normalized = {
        **row,
        "ticker": ticker,
        "action": action,
        "confidence": confidence,
        "final_conf": confidence,
        "risk_reward": 0,
        "entry_price": row.get("entry_price", row.get("entry")),
        "stop_price": row.get("stop_price", row.get("stop")),
        "target_price": row.get(
            "target_price", row.get("target", row.get("target_2r"))
        ),
        "setup": row.get("setup") or row.get("strategy") or source,
        "why_now": row.get("why_now") or row.get("reason") or row.get("notes") or "",
        "confidence_source": row.get("confidence_source") or source,
        "source": source,
    }
    normalized["risk_reward"] = _risk_reward(normalized)
    normalized["buy_now"] = False
    normalized["strategy_verified"] = False
    if not normalized.get("grade"):
        normalized["grade"] = (
            "A" if confidence >= 0.75 else "B" if confidence >= 0.6 else "C"
        )
    return normalized


def _is_actionable(row: Dict[str, Any], *, regime_ok: bool) -> bool:
    return not _get_blocker_reason(row, regime_ok=regime_ok)


def _get_blocker_reason(row: Dict[str, Any], *, regime_ok: bool) -> str:
    action = str(row.get("action") or "").upper()
    if not regime_ok:
        return "regime"
    if action not in {"BUY", "TRADE", "STRONG_TRADE", "PILOT"}:
        return "thesis/action"
    if str(row.get("direction") or row.get("side") or "LONG").upper() not in {
        "LONG",
        "BUY",
    }:
        return "direction"
    if _risk_reward(row) <= 0:
        return "missing entry/stop/target"
    if _risk_reward(row) < 2.0:
        return "poor R:R"
    if _unit_confidence(row) < (0.65 if action != "PILOT" else 0.55):
        return "low conviction"
    if not _fresh_quote(row):
        return "outside US session or quote unverified"
    quote_price = provenance_from_mapping(row).quote_price
    if _risk_reward({**row, "entry_price": quote_price}) < 2.0:
        return "poor R:R"
    if row.get("strategy_verified") is not True:
        return "strategy not validated"
    return ""


def _check_candidates(rows, regime_ok):
    checked, seen, grades = [], set(), {}
    for row in rows:
        ticker = str(row.get("ticker") or "").strip().upper()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        row["ticker"] = ticker
        sid = strategy_of(row)
        if sid and sid not in grades:
            try:
                grades[sid] = evidence_for_strategy(sid).get("grade")
            except Exception:
                logger.warning("Strategy evidence unavailable for %s", sid)
                grades[sid] = "UNAVAILABLE"
        row["strategy_verified"] = grades.get(sid) == "VALIDATED"
        row["buy_now"] = _is_actionable(row, regime_ok=regime_ok)
        if not row["buy_now"]:
            row["why_not"] = _get_blocker_reason(row, regime_ok=regime_ok)
        checked.append(row)
    return checked


def _normalize_regime(data: Dict[str, Any]) -> Dict[str, Any]:
    data = dict(data or {})

    label = (
        data.get("label") or data.get("regime") or data.get("risk_state") or "UNKNOWN"
    )
    confidence = _as_float(data.get("confidence"), 0.0)
    if confidence > 1:
        confidence /= 100.0
    return {
        **data,
        "label": label,
        "confidence": confidence,
        "tradeability": data.get("tradeability")
        or ("TRADE" if regime_allows_trading(data) else "NO_TRADE"),
        "vix": data.get("vix"),
        "breadth": data.get("breadth") or data.get("breadth_pct"),
        "trend": str(data.get("trend") or data.get("trend_regime") or "").upper()
        or "UNKNOWN",
    }


def _snapshot_regime() -> Dict[str, Any]:
    global _SNAPSHOT_REGIME_CACHE
    if _SNAPSHOT_REGIME_CACHE:
        return dict(_SNAPSHOT_REGIME_CACHE)
    try:
        path = Path.cwd() / "data" / "market_overview_last_good.json"
        if not path.exists():
            path = Path("/app/data/market_overview_last_good.json")
        data = json.loads(path.read_text()) if path.exists() else {}
        regime = data.get("regime") or {}
        if regime:
            # A last-good snapshot of unknown age is context, never permission.
            _SNAPSHOT_REGIME_CACHE = _normalize_regime(
                {
                    **regime,
                    "regime": regime.get("label") or regime.get("regime"),
                    "source": "market_overview_last_good",
                    "stale": True,
                    "verified": False,
                    "tradeability": None,
                }
            )
            return dict(_SNAPSHOT_REGIME_CACHE)
    except Exception as exc:
        logger.debug("daily decision snapshot regime unavailable: %s", exc)
    return _normalize_regime(
        {
            "regime": "UNKNOWN",
            "should_trade": False,
            "confidence": 0.0,
            "vix": None,
            "synthetic": True,
            "verified": False,
        }
    )


def _request_cached_regime(request: Request) -> Dict[str, Any] | None:
    state = request.app.state
    data = _as_dict(getattr(state, "regime_cache", None))
    if data:
        fresh = app_cache_fresh(
            getattr(state, "regime_cache_ts", None), time.monotonic()
        )
    elif RegimeService._cache:
        data = dict(RegimeService._cache)
        fresh = RegimeService.cache_fresh(time.time())
    else:
        return None
    if not fresh or data.get("stale"):
        data = {
            **data,
            "stale": True,
            "verified": False,
            "should_trade": False,
            "tradeability": "NO_TRADE",
            "size_scalar": 0.0,
        }
    return _normalize_regime(data)


async def _warm_regime_cache(request: Request) -> None:
    try:
        from src.services.regime_service import get_regime

        if getattr(request.app.state, "regime_cache", None) is not None:
            await get_regime(request)
        else:
            await RegimeService.aget()
    except Exception as exc:
        logger.debug("daily decision background regime warm failed: %s", exc)


def _engine_recommendations(request: Request, limit: int) -> List[Dict[str, Any]]:
    engine = getattr(request.app.state, "engine", None)
    if not engine:
        return []
    rows = []
    for rec in list(getattr(engine, "_cached_recommendations", []) or [])[:limit]:
        data = _as_dict(rec)
        if data:
            rows.append(_normalize_trade_candidate(data, "engine_cache"))
    return rows


def _map_rs_rankings(
    rankings: List[Dict[str, Any]], limit: int, source: str
) -> List[Dict[str, Any]]:
    rows = []
    for item in rankings[:limit]:
        rs_percentile = _as_float(
            item.get("rs_percentile") or item.get("rs_composite"), 0.0
        )
        confidence = min(
            0.74, max(0.55, rs_percentile / 100.0 if rs_percentile else 0.55)
        )
        rows.append(
            {
                "ticker": item.get("ticker"),
                "action": "WATCH",
                "buy_now": False,
                "score": rs_percentile,
                "rs_percentile": item.get("rs_percentile"),
                "rs_composite": item.get("rs_composite"),
                "confidence": confidence,
                "final_conf": confidence,
                "confidence_source": "rs-watchlist",
                "sector": item.get("sector") or "",
                "sector_type": item.get("sector") or "",
                "entry_price": item.get("price"),
                "stop_price": None,
                "target_price": None,
                "risk_reward": 0,
                "setup": "relative_strength_watchlist",
                "grade": (
                    "A" if rs_percentile >= 90 else "B" if rs_percentile >= 75 else "C"
                ),
                "why_now": f"RS leader · {item.get('status', 'WATCH')} · percentile {item.get('rs_percentile', '—')} · trend {item.get('trend', '—')}",
                "why_not": "No confirmed setup levels yet; target/stop hidden until scanner or brief confirms.",
                "position_hint": "Watchlist only — no full-size entry",
                "source": source,
            }
        )
    return rows


async def _refresh_rs_cache(limit: int) -> None:
    if _rs_cache.get("refreshing"):
        return
    _rs_cache["refreshing"] = True
    try:
        from src.api.routers.playbook import rs_ranking  # noqa: PLC0415

        payload = await asyncio.wait_for(
            rs_ranking(sector=None, cap=None, limit=max(limit, 8)), timeout=10.0
        )
        rankings = payload.get("rankings", []) if isinstance(payload, dict) else []
        rows = _map_rs_rankings(rankings, max(limit, 8), "rs-watchlist")
        if rows:
            _rs_cache.update({"ts": time.time(), "rows": rows})
    except Exception as exc:
        logger.warning("daily decision RS background refresh failed: %s", exc)
    finally:
        _rs_cache["refreshing"] = False


async def _brief_watchlist(limit: int) -> List[Dict[str, Any]]:
    try:
        from src.services.brief_data_service import load_brief  # noqa: PLC0415

        brief = await asyncio.to_thread(load_brief)
    except Exception as exc:
        logger.warning("daily decision brief watchlist unavailable: %s", exc)
        return []

    rows = []
    for item in list(brief.get("watch") or [])[:limit]:
        rs_score = _as_float(item.get("rs_score"), 0.0)
        confidence = min(0.7, max(0.5, rs_score / 100.0 if rs_score else 0.55))
        rows.append(
            {
                "ticker": item.get("ticker") or item.get("symbol"),
                "action": "WATCH",
                "buy_now": False,
                "score": rs_score,
                "confidence": confidence,
                "final_conf": confidence,
                "confidence_source": "stale-brief-watchlist",
                "sector": item.get("sector") or "",
                "sector_type": item.get("sector") or "",
                "entry_price": item.get("price") or item.get("entry"),
                "stop_price": None,
                "target_price": None,
                "risk_reward": 0,
                "setup": "stale_brief_watchlist",
                "grade": (
                    "B"
                    if str(item.get("conviction") or "").upper() in {"LEADER", "TRADE"}
                    else "C"
                ),
                "why_now": f"Stale brief watchlist · RS {item.get('rs_score', '—')} · conviction {item.get('conviction', 'WATCH')}",
                "why_not": "Brief data is stale and lacks current confirmation; wait for live RS/scanner levels.",
                "position_hint": "Stale watchlist only — no entry until live confirmation",
                "source": "stale-brief-watchlist",
            }
        )
    return rows


async def _rs_watchlist(limit: int) -> List[Dict[str, Any]]:
    age = time.time() - float(_rs_cache.get("ts") or 0.0)
    cached = list(_rs_cache.get("rows") or [])
    if cached and age < _RS_CACHE_TTL_SECONDS:
        return cached[:limit]

    if not _rs_cache.get("refreshing"):
        asyncio.create_task(_refresh_rs_cache(limit))

    if cached:
        return [{**row, "source": "rs-watchlist-stale"} for row in cached[:limit]]

    try:
        return await asyncio.wait_for(_brief_watchlist(limit), timeout=0.45)
    except asyncio.TimeoutError:
        logger.debug("daily decision brief fallback timed out; returning refresh state")
        return []


def _no_trade_reasons(
    *,
    regime: Dict[str, Any],
    actionable_count: int,
    engine_count: int,
    watchlist_count: int,
) -> List[str]:
    reasons: List[str] = []
    if not _regime_tradeable(regime):
        reasons.append(
            str(
                regime.get("no_trade_reason")
                or "Regime gate is not permissive enough for new buy-now entries."
            )
        )
    if actionable_count == 0:
        reasons.append(
            "No candidate passed all session, quote, strategy and risk checks."
        )
    if engine_count == 0:
        reasons.append(
            "Engine recommendation cache is empty (0 candidates matched strict setup rules); using watchlist diagnostics instead of fabricating trades."
        )
    if watchlist_count > 0:
        reasons.append(
            "Relative-strength leaders are available as WATCH only until setup levels confirm."
        )
    return list(dict.fromkeys([r for r in reasons if r]))


@router.get("/pipeline")
async def daily_decision_pipeline(
    request: Request,
    limit: int = Query(10, ge=1, le=30),
) -> Dict[str, Any]:
    """
    Typed daily decision pipeline (TradeDecision contract).

    Reuses engine cache + regime; does not submit orders.
    """
    from src.engines.daily_decision_engine import daily_decision_engine

    regime = _request_cached_regime(request) or _snapshot_regime()
    if regime.get("stale") or regime.get("source") == "market_overview_last_good":
        asyncio.create_task(_warm_regime_cache(request))
    rows = _engine_recommendations(request, limit)
    checked = await asyncio.to_thread(
        _check_candidates, rows, _regime_tradeable(regime)
    )
    result = daily_decision_engine.build(
        [r for r in checked if r["buy_now"]], regime=regime
    )
    for row in checked:
        if not row["buy_now"]:
            watch = TradeDecision(
                symbol=row["ticker"], action="WATCH", invalidation_reason=row["why_not"]
            )
            result.watchlist.append(watch)
            result.decisions.append(watch)
    payload = result.to_api_dict()
    payload["status"] = "ok"
    payload["trust"] = {
        "execution": "insights_only",
        "live_trading": "disabled",
        "note": "Decisions require approval; not auto-routed to broker.",
    }
    return sanitize_for_json(payload)


@router.get("")
async def daily_decision_state(
    request: Request,
    limit: int = Query(8, ge=1, le=30),
) -> Dict[str, Any]:
    """Canonical daily PM decision state for first-page dashboard UX."""
    started = time.perf_counter()
    rs_rows_raw = await _rs_watchlist(limit)
    regime = _request_cached_regime(request) or _snapshot_regime()
    if regime.get("stale") or regime.get("source") == "market_overview_last_good":
        asyncio.create_task(_warm_regime_cache(request))

    regime_ok = _regime_tradeable(regime)
    engine_rows = _engine_recommendations(request, limit)

    trade_candidates = await asyncio.to_thread(
        _check_candidates, engine_rows, regime_ok
    )
    seen = {row["ticker"] for row in trade_candidates}
    actionable = [row for row in trade_candidates if row["buy_now"]]
    watch_from_engine = [row for row in trade_candidates if not row["buy_now"]]

    rs_rows = []
    for row in rs_rows_raw:
        tk = str(row.get("ticker") or "").strip().upper()
        if tk and tk not in seen:
            seen.add(tk)
            rs_rows.append({**row, "ticker": tk, "action": "WATCH", "buy_now": False})

    watchlist = (watch_from_engine + rs_rows)[:limit]

    # Calculate blockers
    blockers = {
        "regime": 0,
        "thesis/action": 0,
        "poor R:R": 0,
        "low conviction": 0,
        "missing entry/stop/target": 0,
        "unknown": 0,
    }
    for tc in trade_candidates + rs_rows:
        if tc not in actionable:
            br = _get_blocker_reason(tc, regime_ok=regime_ok)
            blockers[br] = blockers.get(br, 0) + 1

    pruned_watchlist = []
    for w in watchlist:
        action = str(w.get("action") or "").upper()
        if action in {"BUY", "TRADE", "STRONG_TRADE", "PILOT"}:
            w["action"] = "WATCH"
        pruned_watchlist.append(w)

    best_near_miss = None
    if pruned_watchlist:
        near_misses = sorted(
            [w for w in pruned_watchlist],
            key=lambda x: _unit_confidence(x),
            reverse=True,
        )
        if near_misses:
            best_near_miss = near_misses[0]
            best_near_miss["upgrade_trigger"] = best_near_miss.get(
                "why_not"
            ) or _get_blocker_reason(best_near_miss, regime_ok=regime_ok)

    if actionable:
        decision = "BUY_NOW"
        tradeability = "TRADE"
        summary = (
            "Actionable setups identified. Trade only with stated stop and target."
        )
    elif best_near_miss:
        decision = "WATCHLIST" if regime_ok else "WAIT"
        tradeability = "WAIT"
        summary = "No buy-now setup. Focus on near-miss upgrades and watchlist."
    else:
        decision = "WAIT"
        tradeability = "WAIT"
        summary = "No actionable setups. Market context requires patience."

    reasons = _no_trade_reasons(
        regime=regime,
        actionable_count=len(actionable),
        engine_count=len(engine_rows),
        watchlist_count=len(watchlist),
    )

    top_ranked = actionable + pruned_watchlist
    payload = {
        "status": "ok",
        "date": date.today().isoformat(),
        "decision": decision,
        "tradeability": tradeability,
        "summary": summary,
        "buy_now": actionable[0] if actionable else None,
        "best_near_miss": best_near_miss,
        "blockers": blockers,
        "actionable": actionable,
        "watchlist": pruned_watchlist,
        "top_ranked": top_ranked[:limit],
        "avoid_list": [{"ticker": "⚠", "reason": reason} for reason in reasons],
        "no_trade_reasons": reasons,
        "regime_gate": {
            "ok": regime_ok,
            "label": regime.get("label"),
            "tradeability": tradeability,
            "should_trade": regime_allows_trading(regime),
            "confidence": regime.get("confidence"),
            "trend": regime.get("trend"),
            "vix": regime.get("vix"),
            "breadth": regime.get("breadth"),
        },
        "confidence": {
            "status": "unproven" if not actionable else "candidate-level",
            "source": (
                "decision-ledger + live engine"
                if engine_rows
                else "rs-watchlist fallback"
            ),
            "sample_note": "Show sample size/Brier proof before treating confidence as predictive.",
        },
        "sources": {
            "engine_cache": {"count": len(engine_rows)},
            "actionable": {"count": len(actionable)},
            "rs_watchlist": {
                "count": len(rs_rows),
                "stale": bool(_rs_cache.get("rows"))
                and (time.time() - float(_rs_cache.get("ts") or 0.0))
                >= _RS_CACHE_TTL_SECONDS,
                "refreshing": bool(_rs_cache.get("refreshing")),
            },
        },
        "trust": {
            "mode": (
                "PAPER"
                if getattr(getattr(request.app.state, "engine", None), "dry_run", True)
                else "LIVE"
            ),
            "source": "daily-decision-state",
            "feature_stage": "BETA",
            "as_of": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "rule": "Requires regular US session, verified regime, validated strategy, fresh quote, long levels, R:R >=2 and confidence >=65% (pilot >=55%).",
        },
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    return sanitize_for_json(payload)
