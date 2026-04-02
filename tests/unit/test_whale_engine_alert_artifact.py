from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from engine.whale_engine import WhaleEngine
from services.uw_alert_artifact import load_index_alert_records


@pytest.mark.asyncio
async def test_whale_engine_persists_index_alert_records(monkeypatch, tmp_path):
    from config.settings import settings

    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(settings.whale_engine, "enabled", True)
    monkeypatch.setattr(settings.whale_engine, "alerts_enabled", True)
    monkeypatch.setattr(settings.whale_engine, "index_alerts_enabled", True)
    monkeypatch.setattr(settings.whale_engine, "watchlist_alerts_enabled", False)
    monkeypatch.setattr(settings.whale_engine, "alert_flow_limit", 5)
    monkeypatch.setattr(settings.whale_engine, "alert_min_total_premium", 10_000_000.0)
    monkeypatch.setattr(settings.whale_engine, "alert_min_score", 0)
    monkeypatch.setattr(settings.whale_engine, "alert_max_age_minutes", 0.0)
    monkeypatch.setattr(settings.index_reaction, "snapshot_directory", str(tmp_path))
    monkeypatch.setattr(settings.index_reaction, "symbols", ("SPY", "QQQ"))

    flow_mock = AsyncMock(
        return_value=[
            {
                "id": "spy-index-alert",
                "ticker": "SPY",
                "type": "call",
                "strike": 510.0,
                "expiration": "2026-04-17",
                "total_premium": 12_500_000.0,
                "side": "ask",
                "volume": 3000,
                "open_interest": 1000,
                "volume_oi_ratio": 3.0,
                "all_opening_trades": True,
                "created_at": "2026-03-31T14:05:00Z",
            }
        ]
    )
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)

    engine = WhaleEngine()
    alerts = await engine.collect_unusual_trade_alerts()
    stored = load_index_alert_records(config=settings.index_reaction, symbols=("SPY",))

    assert len(alerts) == 1
    assert len(stored) == 1
    assert stored[0]["ticker"] == "SPY"
    assert stored[0]["strike"] == 510.0


@pytest.mark.asyncio
async def test_whale_engine_persists_spx_context_records(monkeypatch, tmp_path):
    from config.settings import settings

    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(settings.whale_engine, "enabled", True)
    monkeypatch.setattr(settings.whale_engine, "alerts_enabled", True)
    monkeypatch.setattr(settings.whale_engine, "index_alerts_enabled", True)
    monkeypatch.setattr(settings.whale_engine, "watchlist_alerts_enabled", False)
    monkeypatch.setattr(settings.whale_engine, "alert_flow_limit", 5)
    monkeypatch.setattr(settings.whale_engine, "alert_min_total_premium", 10_000_000.0)
    monkeypatch.setattr(settings.whale_engine, "alert_min_score", 0)
    monkeypatch.setattr(settings.whale_engine, "alert_max_age_minutes", 0.0)
    monkeypatch.setattr(settings.index_reaction, "snapshot_directory", str(tmp_path))
    monkeypatch.setattr(settings.index_reaction, "symbols", ("SPY", "QQQ"))
    monkeypatch.setattr(settings.index_reaction, "spy_context_symbols", ("SPX",))

    flow_mock = AsyncMock(
        return_value=[
            {
                "id": "spx-index-alert",
                "ticker": "SPX",
                "type": "put",
                "strike": 5100.0,
                "expiration": "2026-04-17",
                "total_premium": 25_000_000.0,
                "side": "ask",
                "volume": 1500,
                "open_interest": 700,
                "volume_oi_ratio": 2.5,
                "all_opening_trades": True,
                "created_at": "2026-03-31T14:05:00Z",
            }
        ]
    )
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)

    engine = WhaleEngine()
    alerts = await engine.collect_unusual_trade_alerts()
    stored = load_index_alert_records(config=settings.index_reaction, symbols=("SPX",))

    assert len(alerts) == 1
    assert len(stored) == 1
    assert stored[0]["ticker"] == "SPX"


@pytest.mark.asyncio
async def test_whale_engine_persists_spxw_context_records(monkeypatch, tmp_path):
    from config.settings import settings

    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(settings.whale_engine, "enabled", True)
    monkeypatch.setattr(settings.whale_engine, "alerts_enabled", True)
    monkeypatch.setattr(settings.whale_engine, "index_alerts_enabled", True)
    monkeypatch.setattr(settings.whale_engine, "watchlist_alerts_enabled", False)
    monkeypatch.setattr(settings.whale_engine, "alert_flow_limit", 10)
    monkeypatch.setattr(settings.whale_engine, "alert_min_total_premium", 10_000_000.0)
    monkeypatch.setattr(settings.whale_engine, "alert_min_score", 0)
    monkeypatch.setattr(settings.whale_engine, "alert_max_age_minutes", 0.0)
    monkeypatch.setattr(settings.index_reaction, "snapshot_directory", str(tmp_path))
    monkeypatch.setattr(settings.index_reaction, "symbols", ("SPY", "QQQ"))
    monkeypatch.setattr(settings.index_reaction, "spy_context_symbols", ("SPX", "SPXW"))

    flow_mock = AsyncMock(
        return_value=[
            {
                "id": "spxw-index-alert",
                "ticker": "SPXW",
                "type": "put",
                "strike": 6400.0,
                "expiration": "2026-04-30",
                "total_premium": 34_500_000.0,
                "side": "mid",
                "volume": 3635,
                "open_interest": 7249,
                "volume_oi_ratio": 0.50,
                "all_opening_trades": False,
                "created_at": "2026-03-31T20:07:13Z",
            }
        ]
    )
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)

    engine = WhaleEngine()
    alerts = await engine.collect_unusual_trade_alerts()
    stored = load_index_alert_records(config=settings.index_reaction, symbols=("SPXW",))

    assert len(alerts) == 1
    assert len(stored) == 1
    assert stored[0]["ticker"] == "SPXW"
    assert stored[0]["strike"] == 6400.0
