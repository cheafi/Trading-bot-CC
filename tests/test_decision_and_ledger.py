from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.api.routers import daily_decision as dd
from src.api.routers import v7_surfaces as lab
from src.core.trading_calendar import EXCHANGE_TZ


@pytest.fixture
def candidate(monkeypatch):
    now = datetime(2026, 12, 14, 11, tzinfo=EXCHANGE_TZ)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(dd, "datetime", Clock)
    monkeypatch.setattr(
        dd, "evidence_for_strategy", Mock(return_value={"grade": "VALIDATED"})
    )
    monkeypatch.setattr(dd, "_rs_watchlist", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        dd,
        "_request_cached_regime",
        lambda req: dict(verified=True, should_trade=True, vix=16, regime="RISK_ON"),
    )
    return dict(
        ticker="XYZ",
        strategy_id="trend",
        action="BUY",
        confidence=0.8,
        entry_price=100,
        stop_price=95,
        target_price=110,
        risk_reward=99,
        price_source="live_feed",
        quote_price=100,
        quote_timestamp=now.isoformat(),
    )


def request(*rows):
    engine = SimpleNamespace(_cached_recommendations=rows)
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(engine=engine)))


@pytest.mark.asyncio
async def test_verified_signal_deduplicates_and_recomputes_rr(candidate):
    result = await dd.daily_decision_state(
        request(candidate, dict(candidate, ticker=" xyz ")), 10
    )
    assert result["decision"] == "BUY_NOW"
    assert len(result["actionable"]) == 1
    assert result["buy_now"]["risk_reward"] == 2
    dd.evidence_for_strategy.assert_called_once_with("trend")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"quote_timestamp": None},
        {"quote_timestamp": "2026-12-14T11:01:00-05:00"},
        {"quote_timestamp": "2026-12-14T10:45:00-05:00"},
        {"price_source": "mock"},
        {"quote_price": 110},
        {"quote_price": 101},
        {"quote_price": 0, "price": 100},
        {"entry_price": None, "price": 100},
        {"target_price": 109.99},
        {"stop_price": 103},
        {"target_price": 90},
        {"direction": "SHORT"},
        {"confidence": 0, "score": 99},
        {"strategy_id": None, "strategy_verified": True},
        {"trust": {"mode": "DELAYED"}},
        {"metadata": {"stale": True}},
        {"synthetic": True},
    ],
)
async def test_blocked_on_both_surfaces(candidate, changes):
    req = request({**candidate, **changes, "buy_now": True})
    result = await dd.daily_decision_state(req, 10)
    assert result["buy_now"] is None
    assert result["top_ranked"][0]["action"] == "WATCH"
    assert result["top_ranked"][0]["buy_now"] is False
    pipeline = await dd.daily_decision_pipeline(req, 10)
    assert pipeline["no_trade"] and not pipeline["top_3"]
    assert pipeline["watchlist"][0]["action"] == "WATCH"


@pytest.mark.asyncio
async def test_evidence_outage_denies_permission(candidate):
    dd.evidence_for_strategy.side_effect = RuntimeError("offline")
    result = await dd.daily_decision_state(request(candidate), 10)
    assert result["blockers"]["strategy not validated"] == 1
    assert result["buy_now"] is None


@pytest.mark.asyncio
async def test_early_close_blocks_even_a_new_quote(candidate, monkeypatch):
    now = datetime(2026, 12, 24, 13, tzinfo=EXCHANGE_TZ)
    monkeypatch.setattr(dd.datetime, "now", lambda tz=None: now.astimezone(tz))
    candidate["quote_timestamp"] = (now - timedelta(seconds=1)).isoformat()
    assert not (await dd.daily_decision_state(request(candidate), 10))["actionable"]


@pytest.mark.asyncio
async def test_closed_never_substitutes_demo(monkeypatch):
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(lab, "_recent_outcomes", read)
    result = await lab.performance_lab_data("closed", "all", "1y")
    assert result["trust"]["mode"] == "UNAVAILABLE"
    assert result["summary"]["mean_trade_pct"] is None
    assert not result["equity_curve"]["values"]
    now = datetime.now(EXCHANGE_TZ)
    read.return_value = [dict(exit_time=now, pnl_pct=x) for x in [4, -2, 1]]
    result = await lab.performance_lab_data("closed", "all", "1y")
    assert result["summary"]["mean_trade_pct"] == 1
    assert result["summary"]["annual_return"] is None
