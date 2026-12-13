"""Cross-check evidence, market data and alert boundaries without live I/O."""

import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest

from src.core.trade_decision import normalize_regime_state
from src.engines.regime_router import RegimeRouter
from src.engines.strategy_evidence import TradeRecord, grade_strategy_evidence
from src.notifications import alert_gate
from src.notifications.discord import DiscordNotifier
from src.notifications.whatsapp import WhatsAppNotifier
from src.services import market_data, strategy_health_service


@pytest.mark.parametrize("n", [1, 99, 100])
def test_only_held_out_trades_can_qualify(n):
    held = [TradeRecord(-1 if i % 4 == 0 else 1, out_of_sample=True) for i in range(n)]
    mixed = grade_strategy_evidence([TradeRecord(2)] * 119 + held)
    assert mixed == grade_strategy_evidence(held)
    assert mixed.sample_size == n
    assert mixed.is_actionable == (n == 100)


def test_losses_still_veto_a_profitable_subset():
    held = [TradeRecord(r, out_of_sample=True) for r in (1, 1, 1, -1)] * 25
    assert (
        grade_strategy_evidence([TradeRecord(-1)] * 120 + held).grade.value
        == "FAILED_VALIDATION"
    )


def test_skip_invalid_units(tmp_path):
    ledger = tmp_path / "trades.jsonl"
    rows = [
        None,
        {"pnl_pct": 30},
        {"r_multiple": True},
        {"r_multiple": "inf"},
        {"r_multiple": 1},
    ]
    ledger.write_text("\n".join(map(json.dumps, rows)))
    rows = strategy_health_service.load_per_strategy(0, str(ledger))["strategies"]
    assert rows[0]["evidence"]["sample_size"] == 1


def test_regime_inputs():
    router = RegimeRouter()
    data = dict(vix=15, spy_return_20d=0.05, breadth_pct=0.8)
    assert router.classify(data).verified
    for key in data:
        for value in (None, False, float("nan")):
            state = router.classify({**data, key: value})
            assert (
                not state.verified and not state.should_trade and state.size_scalar == 0
            )
    assert not router.classify(dict(data, stale=True)).verified
    assert not normalize_regime_state({"verified": True, "should_trade": "false"})[
        "should_trade"
    ]


def test_market_session_cutoff(monkeypatch):
    clock = Mock()
    monkeypatch.setattr(market_data, "datetime", clock)
    frame = pd.DataFrame({"Close": [100.0]}, index=pd.to_datetime(["2026-12-11"]))
    for day, hour, valid in [
        (10, 17, False),
        (13, 12, True),
        (14, 9, True),
        (14, 17, False),
    ]:
        clock.now.return_value = datetime(2026, 12, day, hour)
        assert (not market_data.recent_us_closes(frame).empty) == valid
    closes = pd.Series(range(100, 121), dtype=float)
    assert market_data.close_return(closes, 20) == pytest.approx(0.2)
    assert market_data.close_return(closes[1:], 20) is None
    closes.iloc[4] = float("nan")
    assert market_data.close_return(closes, 20) is None


@pytest.mark.parametrize("channel", [DiscordNotifier, WhatsAppNotifier])
def test_direct_delivery_retry_and_concurrency(channel, monkeypatch):
    monkeypatch.setattr(
        strategy_health_service,
        "evidence_for_strategy",
        lambda sid: {"grade": "VALIDATED" if sid == "good" else "PRELIMINARY"},
    )
    sig = dict(strategy_id="good", signal_id=17, ticker="AAA")
    other = dict(sig, ticker="BBB")
    assert alert_gate.filter_validated([sig, dict(sig), other]) == (
        [sig, other],
        {"DUPLICATE": 1},
    )
    notifier = channel()
    notifier._formatter = Mock()
    notifier.send_message = AsyncMock(return_value=False)

    async def check():
        assert not await notifier.send_signal(dict(sig, strategy_id="unknown"))
        notifier.send_message.assert_not_called()
        assert not await notifier.send_signal(sig)

        async def success(_):
            await asyncio.sleep(0)
            return True

        notifier.send_message.side_effect = success
        assert (
            sum(await asyncio.gather(*(notifier.send_signal(sig) for _ in range(3))))
            == 1
        )
        assert await notifier.send_signals_batch([sig, other]) == 1
        assert notifier.send_message.await_count == 3

    asyncio.run(check())


def test_future_brief_is_stale():
    from datetime import date
    from src.engines.trade_levels import assess_signal_quality

    result = assess_signal_quality(
        section="actionable", brief_date=date(2026, 12, 14), today=date(2026, 12, 13)
    )
    assert result["status"] == "STALE"
