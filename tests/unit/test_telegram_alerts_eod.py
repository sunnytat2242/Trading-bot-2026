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


@pytest.mark.asyncio
async def test_eod_summary_includes_full_latest_cycle_funnel(monkeypatch):
    alerter = TelegramAlerter()

    async def fake_daily_summary():
        return {
            "bars_today": 10,
            "snaps_today": 5,
            "features_today": 3,
            "tickers_today": 2,
            "trade_count": 0,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "unrealized_pnl_source": "broker_truth",
            "broker_truth_status": "fresh",
            "protect_mode": False,
            "swing_only": False,
            "risk_events": [],
            "error_count": 0,
            "latest_cycle": {
                "scanner_count": 94,
                "priced_count": 50,
                "minervini_pass_count": 12,
                "gate_pass_count": 3,
                "ai_approved_count": 2,
                "trades_executed_count": 1,
                "metadata": {
                    "merged_count": 137,
                    "ready_count": 32,
                    "warming_count": 15,
                    "unavailable_count": 3,
                    "ai_queue_count": 5,
                    "ai_queue_cap": 8,
                    "ai_deferred_count": 3,
                    "enriched_count": 5,
                    "signals_built_count": 5,
                    "scan_duration_ms": 1842,
                },
            },
        }

    monkeypatch.setattr("monitoring.telegram_alerts.monitoring_queries.get_daily_summary", fake_daily_summary)
    monkeypatch.setattr("monitoring.telegram_alerts.monitoring_queries.get_todays_trades", AsyncMock(return_value=[]))
    monkeypatch.setattr("monitoring.telegram_alerts.monitoring_queries.get_open_positions", AsyncMock(return_value=[]))
    monkeypatch.setattr("monitoring.telegram_alerts.market_clock.next_trading_day", lambda: date(2026, 3, 20))
    monkeypatch.setattr(alerter, "send_message", AsyncMock(return_value=True))

    await alerter._send_eod_summary()

    message = alerter.send_message.await_args.args[0]
    assert "Scanner 94 | Merged 137 | Priced 50" in message
    assert "Ready 32 | Warming 15 | Unavailable 3" in message
    assert "Minervini 12 | AI queue 5/8 | Deferred 3 | Enriched 5 | Built 5 | Gate 3 | AI approved 2 | Executed 1" in message
    assert "Duration 1842 ms" in message
