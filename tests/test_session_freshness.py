"""Equity session boundaries and cache handoff. No provider connections."""

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest

from src.api.routers import daily_decision as daily
from src.core.trading_calendar import EXCHANGE_TZ, session_close, trading_days_between
from src.services import market_data, regime_service as service


@pytest.mark.parametrize(
    "day,hour",
    [
        ("2026-11-27", 13),
        ("2026-12-24", 13),
        ("2027-11-26", 13),
        ("2028-07-03", 13),
        ("2028-11-24", 13),
        ("2027-12-31", 16),
        ("2026-07-02", 16),
        ("2026-12-25", None),
        ("2027-12-24", None),
        ("2026-07-03", None),
        ("2023-01-02", None),
    ],
)
def test_equity_close(day, hour):
    close = session_close(date.fromisoformat(day))
    assert (close.hour if close else None) == hour


def test_overlap_does_not_remove_two_sessions():
    holiday = date(2026, 12, 25)
    assert (
        trading_days_between(
            date(2026, 12, 24), date(2026, 12, 28), extra_holidays=[holiday]
        )
        == 1
    )


def test_previous_bar_expires_at_early_close(monkeypatch):
    clock = Mock()
    monkeypatch.setattr(market_data, "datetime", clock)
    frame = pd.DataFrame({"Close": [100.0]}, index=pd.to_datetime(["2026-12-23"]))
    close = datetime(2026, 12, 24, 13, tzinfo=EXCHANGE_TZ)
    clock.now.return_value = close - timedelta(seconds=1)
    assert not market_data.recent_us_closes(frame).empty
    clock.now.return_value = close
    assert market_data.recent_us_closes(frame).empty


@pytest.mark.parametrize("stamp", [None, 0, 40, 101, "99", float("nan")])
def test_invalid_cache_never_authorizes_a_trade(monkeypatch, stamp):
    cache = dict(verified=True, should_trade=True, vix=12, tradeability="TRADE")
    state = SimpleNamespace(regime_cache=cache, regime_cache_ts=stamp)
    monkeypatch.setattr(daily, "time", SimpleNamespace(monotonic=lambda: 100))
    result = daily._request_cached_regime(
        SimpleNamespace(app=SimpleNamespace(state=state))
    )
    assert result["stale"] and not daily._regime_tradeable(result)
    assert result["tradeability"] == "NO_TRADE" and result["size_scalar"] == 0
    assert cache["should_trade"]


def test_both_cache_clocks_expire_on_close(monkeypatch):
    close = datetime(2026, 12, 24, 13, tzinfo=EXCHANGE_TZ).timestamp()
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: close))
    monkeypatch.setattr(service.RegimeService, "_cache_time", close - 30)
    assert service.RegimeService.cache_fresh(close - 1)
    assert not service.RegimeService.cache_fresh(close)
    assert not service.app_cache_fresh(99, 100)
    assert service.app_cache_fresh(100, 100)


def test_parallel_refresh_fetches_once():
    async def fetch():
        await asyncio.sleep(0)
        return {"vix": 12}

    state = SimpleNamespace(
        market_data=SimpleNamespace(get_market_state=AsyncMock(side_effect=fetch)),
        regime_router=Mock(),
    )

    async def check():
        results = await asyncio.gather(
            *(service.refresh_app_regime(state) for _ in range(12))
        )
        assert all(r is state.regime_cache for r in results)
        state.market_data.get_market_state.assert_awaited_once()
        state.regime_router.classify.assert_called_once()

    asyncio.run(check())


def test_trade_returns_do_not_become_monthly_portfolio_returns():
    from src.api.routers.v7_surfaces import _trade_summary

    now = datetime(2026, 12, 13, tzinfo=EXCHANGE_TZ)
    one = {
        "trade_id": "a",
        "exit_time": now.isoformat(),
        "pnl_pct": 4,
        "strategy": "trend",
    }
    rows = [
        one,
        one,
        SimpleNamespace(exit_time=now, pnl_pct=-2, strategy="trend"),
        dict(one, trade_id="b", pnl_pct="NaN"),
        dict(one, trade_id="c", exit_time=now + timedelta(days=1)),
        dict(one, trade_id="d", exit_time=now - timedelta(days=400)),
        dict(one, trade_id="e", strategy="other"),
    ]
    report = _trade_summary(rows, "trend", "1y", now)
    assert report["trust"]["sample_size"] == 2
    assert report["summary"]["profit_factor"] == 2
    assert report["summary"]["win_rate"] == 0.5
    assert report["summary"]["annual_return"] is None
    assert report["summary"]["beta"] is None
    assert not report["monthly_returns"]
    assert _trade_summary([one], "all", "1y", now)["summary"]["profit_factor"] is None


def test_personal_brief_cannot_replace_shared_archive(tmp_path, monkeypatch):
    from src.api.routers import v7_surfaces as routes

    monkeypatch.chdir(tmp_path)
    root = tmp_path / "data"
    root.mkdir()
    archive = root / f"brief-{date.today().isoformat()}.json"
    archive.write_text('{"shared": true}')
    monkeypatch.setattr(
        routes, "live_quote", AsyncMock(side_effect=RuntimeError("offline"))
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(market_data=AsyncMock()))
    )
    result = asyncio.run(routes.portfolio_brief_data(request, date_str=None, holdings="TEST,TEST"))
    assert result["trust"]["missing_tickers"] == ["TEST"]
    assert result["trust"]["sample_size"] == 0
    assert result["trust"]["mode"] == "UNAVAILABLE"
    assert "stable" not in result["headline"].lower()
    assert archive.read_text() == '{"shared": true}'
    archive.unlink()
    asyncio.run(routes.portfolio_brief_data(request, date_str=None, holdings=None))
    assert not archive.exists()


def test_fetch_straddling_close_never_publishes_permission(monkeypatch):
    cls = service.RegimeService
    close = datetime(2026, 12, 24, 13, tzinfo=EXCHANGE_TZ).timestamp()
    monkeypatch.setattr(
        service, "time", SimpleNamespace(time=Mock(side_effect=[close - 1, close]))
    )
    monkeypatch.setattr(cls, "_cache", {})
    monkeypatch.setattr(
        cls,
        "_fetch_and_compute",
        Mock(return_value={"should_trade": True, "verified": True}),
    )
    assert cls.get()["should_trade"] is False
    assert not cls._cache
