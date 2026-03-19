from __future__ import annotations

from datetime import date, datetime
from unittest.mock import AsyncMock

import pytest

from monitoring.telegram_alerts import TelegramAlerter


@pytest.mark.asyncio
async def test_eod_summary_includes_resolved_open_position_status_and_fallback_source(monkeypatch):
    alerter = TelegramAlerter()

    async def fake_daily_summary():
        return {
            "bars_today": 10,
            "snaps_today": 5,
            "features_today": 3,
            "tickers_today": 2,
            "trade_count": 1,
            "realized_pnl": 25.0,
            "unrealized_pnl": -9.5,
            "unrealized_pnl_source": "daily_state",
            "broker_truth_status": "query_error",
            "protect_mode": False,
            "swing_only": False,
            "risk_events": [],
            "error_count": 0,
            "latest_cycle": None,
        }

    async def fake_todays_trades():
        return [
            {
                "ticker": "XOM",
                "option_type": "call",
                "direction": "long",
                "strike": 160.0,
                "entry_price": 2.18,
                "contracts": 4,
                "pnl": None,
                "status": "open",
            }
        ]

    async def fake_open_positions():
        return [
            {
                "ticker": "MSFT",
                "option_type": "put",
                "direction": "long",
                "strike": 390.0,
                "entry_price": 5.50,
                "contracts": 1,
                "resolution_status": "matched",
            },
            {
                "ticker": "XOM",
                "option_type": "call",
                "direction": "long",
                "strike": 160.0,
                "entry_price": 2.18,
                "contracts": 4,
                "resolution_status": "quantity_mismatch",
                "broker_qty": 4,
                "db_qty": 2,
            },
        ]

    monkeypatch.setattr("monitoring.telegram_alerts.monitoring_queries.get_daily_summary", fake_daily_summary)
    monkeypatch.setattr("monitoring.telegram_alerts.monitoring_queries.get_todays_trades", fake_todays_trades)
    monkeypatch.setattr("monitoring.telegram_alerts.monitoring_queries.get_open_positions", fake_open_positions)
    monkeypatch.setattr("monitoring.telegram_alerts.market_clock.next_trading_day", lambda: date(2026, 3, 20))
    monkeypatch.setattr(alerter, "send_message", AsyncMock(return_value=True))

    await alerter._send_eod_summary()

    alerter.send_message.assert_awaited_once()
    message = alerter.send_message.await_args.args[0]
    assert "Source: daily_state fallback (query_error)" in message
    assert "MSFT P $390 L 1x @ $5.50 [matched]" in message
    assert "XOM C $160 L 4x @ $2.18 [quantity_mismatch] broker=4 db=2" in message
