from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from config.settings import settings
from monitoring.telegram_alerts import TelegramAlerter
from services.uw_alert_artifact import load_index_alert_records


@pytest.mark.asyncio
async def test_send_uw_hourly_flow_digest_filters_and_formats(monkeypatch, tmp_path):
    alerter = TelegramAlerter()
    alerter._enabled = True
    alerter._chat_id = "test_chat"
    alerter._bot = object()

    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_alerts_enabled", True)
    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_interval_sec", 3600)
    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_min_total_premium", 10_000_000.0)
    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_max_alerts", 2)
    monkeypatch.setattr(settings.whale_engine, "alert_max_age_minutes", 60.0)
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(settings.unusual_whales, "api_key", "uw-test-key")
    monkeypatch.setattr(settings.index_reaction, "snapshot_directory", str(tmp_path))
    now_utc = datetime.now(UTC)

    monkeypatch.setattr(
        "monitoring.telegram_alerts.unusual_whales.get_flow_alerts",
        AsyncMock(
            return_value=[
                {
                    "id": "uw-1",
                    "ticker": "SPXW",
                    "type": "put",
                    "expiry": "2026-04-30",
                    "strike": "6855",
                    "total_premium": "11038336",
                    "side": "mid",
                    "volume": 332,
                    "open_interest": 36,
                    "volume_oi_ratio": "9.22",
                    "created_at": (now_utc - timedelta(minutes=8))
                    .isoformat()
                    .replace("+00:00", "Z"),
                },
                {
                    "id": "uw-2",
                    "ticker": "SPY",
                    "type": "call",
                    "expiry": "2026-05-15",
                    "strike": "650",
                    "total_premium": "976859",
                    "side": "bid",
                    "volume": 6708,
                    "open_interest": 7213,
                    "volume_oi_ratio": "0.93",
                    "created_at": (now_utc - timedelta(minutes=12))
                    .isoformat()
                    .replace("+00:00", "Z"),
                },
                {
                    "id": "uw-3",
                    "ticker": "QQQ",
                    "type": "call",
                    "expiry": "2026-05-15",
                    "strike": "520",
                    "total_premium": "12500000",
                    "side": "ask",
                    "volume": 6000,
                    "open_interest": 1200,
                    "volume_oi_ratio": "5.00",
                    "created_at": (now_utc - timedelta(minutes=95))
                    .isoformat()
                    .replace("+00:00", "Z"),
                },
            ]
        ),
    )
    send_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(alerter, "send_message", send_mock)

    sent = await alerter._send_uw_hourly_flow_digest()

    assert sent is True
    send_mock.assert_awaited_once()
    message = send_mock.await_args.args[0]
    alert_type = send_mock.await_args.args[1]
    assert "UW Hourly Flow Digest" in message
    assert "SPXW" in message
    assert "SPY" not in message
    assert "QQQ" not in message
    assert "premium >= $10,000,000" in message
    assert "Trade: <code>" in message
    assert "Age: <code>" in message
    assert "Session: <code>" in message
    assert "Confidence: <code>context_only</code>" in message
    assert "Usage: <code>display_only</code>" in message
    assert "Opening: <code>unclear</code>" in message
    assert "Structure: <code>hedge_like</code>" in message
    assert "Reason:" in message
    assert "Caution:" in message
    assert alert_type.startswith("uw_hourly_flow_")


@pytest.mark.asyncio
async def test_send_uw_hourly_flow_digest_persists_spxw_records(monkeypatch, tmp_path):
    alerter = TelegramAlerter()
    alerter._enabled = True
    alerter._chat_id = "test_chat"
    alerter._bot = object()

    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_alerts_enabled", True)
    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_interval_sec", 3600)
    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_min_total_premium", 10_000_000.0)
    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_max_alerts", 2)
    monkeypatch.setattr(settings.whale_engine, "alert_max_age_minutes", 60.0)
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(settings.unusual_whales, "api_key", "uw-test-key")
    monkeypatch.setattr(settings.index_reaction, "snapshot_directory", str(tmp_path))
    monkeypatch.setattr(settings.index_reaction, "spy_context_symbols", ("SPX", "SPXW"))
    now_utc = datetime.now(UTC)

    monkeypatch.setattr(
        "monitoring.telegram_alerts.unusual_whales.get_flow_alerts",
        AsyncMock(
            return_value=[
                {
                    "id": "uw-spxw-persist",
                    "ticker": "SPXW",
                    "type": "put",
                    "expiry": "2026-04-30",
                    "strike": "6400",
                    "total_premium": "34500000",
                    "side": "mid",
                    "volume": 3635,
                    "open_interest": 7249,
                    "volume_oi_ratio": "0.50",
                    "created_at": (now_utc - timedelta(minutes=8))
                    .isoformat()
                    .replace("+00:00", "Z"),
                }
            ]
        ),
    )
    send_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(alerter, "send_message", send_mock)

    sent = await alerter._send_uw_hourly_flow_digest()
    stored = load_index_alert_records(config=settings.index_reaction, symbols=("SPXW",))

    assert sent is True
    assert len(stored) == 1
    assert stored[0]["ticker"] == "SPXW"


@pytest.mark.asyncio
async def test_send_uw_hourly_flow_digest_feature_flag_off(monkeypatch):
    alerter = TelegramAlerter()
    alerter._enabled = True
    alerter._chat_id = "test_chat"
    alerter._bot = object()

    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_alerts_enabled", False)
    fetch_mock = AsyncMock(return_value=[])
    monkeypatch.setattr("monitoring.telegram_alerts.unusual_whales.get_flow_alerts", fetch_mock)
    send_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(alerter, "send_message", send_mock)

    sent = await alerter._send_uw_hourly_flow_digest()

    assert sent is False
    fetch_mock.assert_not_awaited()
    send_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_uw_hourly_flow_loop_runs_without_market_open_check(monkeypatch):
    alerter = TelegramAlerter()
    alerter._running = True

    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_alerts_enabled", True)
    monkeypatch.setattr(settings.whale_engine, "hourly_telegram_interval_sec", 3600)
    send_digest_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(alerter, "_send_uw_hourly_flow_digest", send_digest_mock)
    sleep_mock = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    monkeypatch.setattr("monitoring.telegram_alerts.asyncio.sleep", sleep_mock)

    await alerter._uw_hourly_flow_digest_loop()

    send_digest_mock.assert_awaited_once()
