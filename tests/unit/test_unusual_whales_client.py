from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from config.settings import UnusualWhalesConfig
from data.research.service import ResearchService
from services.unusual_whales_client import UnusualWhalesClient, unusual_whales


def test_unusual_whales_config_defaults():
    config = UnusualWhalesConfig()
    assert config.enabled is False
    assert config.base_url.startswith("https://")
    assert config.rate_limit_per_min > 0


def test_unusual_whales_config_rejects_invalid_rate_limit():
    with pytest.raises(ValidationError):
        UnusualWhalesConfig(rate_limit_per_min=0)


def test_unusual_whales_usage_snapshot_tracks_bucketed_daily_counts():
    client = UnusualWhalesClient()

    client._record_usage_start("/stock/USO/ohlc/1d")
    client._record_usage_result("/stock/USO/ohlc/1d", succeeded=True)
    client._record_usage_start("/option-trades/flow-alerts")
    client._record_usage_result("/option-trades/flow-alerts", succeeded=False)

    snapshot = client.get_usage_snapshot()

    assert snapshot["total_calls"] == 2
    assert snapshot["successful_calls"] == 1
    assert snapshot["failed_calls"] == 1
    assert snapshot["by_bucket"]["stock_ohlc_1d"] == 1
    assert snapshot["by_bucket"]["option_flow_alerts"] == 1
    assert snapshot["successful_by_bucket"]["stock_ohlc_1d"] == 1
    assert snapshot["failed_by_bucket"]["option_flow_alerts"] == 1


@pytest.mark.asyncio
async def test_unusual_whales_client_returns_none_when_disabled(monkeypatch):
    import services.unusual_whales_client as uw

    original_enabled = uw.settings.unusual_whales.enabled
    original_api_key = uw.settings.unusual_whales.api_key
    uw.settings.unusual_whales.enabled = False
    uw.settings.unusual_whales.api_key = ""

    try:
        result = await unusual_whales.get_whale_data("AAPL")
    finally:
        uw.settings.unusual_whales.enabled = original_enabled
        uw.settings.unusual_whales.api_key = original_api_key

    assert result is None


@pytest.mark.asyncio
async def test_unusual_whales_client_passes_flow_alert_recency_params(monkeypatch):
    client = UnusualWhalesClient()
    request_mock = AsyncMock(return_value={"data": []})
    monkeypatch.setattr(client, "_rate_limited_get", request_mock)

    await client.get_flow_alerts(
        "TSLA",
        limit=10,
        min_premium=1_000_000.0,
        newer_than="2026-03-30T18:30:00Z",
        older_than="2026-03-30T19:00:00Z",
    )

    request_mock.assert_awaited_once_with(
        "/option-trades/flow-alerts",
        {
            "limit": 10,
            "ticker_symbol": "TSLA",
            "min_premium": 1_000_000.0,
            "newer_than": "2026-03-30T18:30:00Z",
            "older_than": "2026-03-30T19:00:00Z",
        },
    )


@pytest.mark.asyncio
async def test_unusual_whales_client_derives_whale_fields(monkeypatch):
    import services.unusual_whales_client as uw

    original_enabled = uw.settings.unusual_whales.enabled
    original_api_key = uw.settings.unusual_whales.api_key
    uw.settings.unusual_whales.enabled = True
    uw.settings.unusual_whales.api_key = "test-key"

    monkeypatch.setattr(
        unusual_whales,
        "get_net_prem_ticks",
        AsyncMock(
            return_value=[
                {"net_call_premium": "1000000", "net_put_premium": "500000"},
                {"net_call_premium": "2000000", "net_put_premium": "700000"},
                {"net_call_premium": "3000000", "net_put_premium": "900000"},
                {"net_call_premium": "12000000", "net_put_premium": "7500000"},
            ]
        ),
    )
    monkeypatch.setattr(
        unusual_whales,
        "get_flow_alerts",
        AsyncMock(
            return_value=[
                {
                    "type": "call",
                    "total_premium": "186705",
                    "total_ask_side_prem": "151875",
                    "total_bid_side_prem": "405",
                    "volume": 2442,
                    "open_interest": 7913,
                    "has_multileg": False,
                    "all_opening_trades": True,
                    "vol_greater_oi": False,
                    "size_greater_oi": False,
                    "volume_oi_ratio": "0.30860609124226",
                }
            ]
        ),
    )

    try:
        result = await unusual_whales.get_whale_data("AAPL")
    finally:
        uw.settings.unusual_whales.enabled = original_enabled
        uw.settings.unusual_whales.api_key = original_api_key

    assert result is not None
    assert result["ncp_net"] == pytest.approx(18_000_000.0)
    assert result["npp_zscore"] > 0.0
    assert result["uwd_direction"] == "bullish"
    assert result["flow_structure"] == "one_sided"
    assert result["volume"] == 2442
    assert result["open_interest"] == 7913
    assert result["side"] == "ask"
    assert result["is_multileg"] is False
    assert result["all_opening_trades"] is True
    assert result["source"] == "unusual_whales"


@pytest.mark.asyncio
async def test_unusual_whales_client_prefers_representative_cohort_and_explicit_side(monkeypatch):
    import services.unusual_whales_client as uw

    original_enabled = uw.settings.unusual_whales.enabled
    original_api_key = uw.settings.unusual_whales.api_key
    uw.settings.unusual_whales.enabled = True
    uw.settings.unusual_whales.api_key = "test-key"

    monkeypatch.setattr(
        unusual_whales,
        "get_net_prem_ticks",
        AsyncMock(
            return_value=[
                {"net_call_premium": "1000000", "net_put_premium": "500000"},
                {"net_call_premium": "2000000", "net_put_premium": "700000"},
                {"net_call_premium": "3000000", "net_put_premium": "900000"},
            ]
        ),
    )
    monkeypatch.setattr(
        unusual_whales,
        "get_flow_alerts",
        AsyncMock(
            return_value=[
                {
                    "type": "call",
                    "side": "ask",
                    "total_premium": "5000000",
                    "total_ask_side_prem": "4900000",
                    "total_bid_side_prem": "100000",
                    "volume": 2000,
                    "open_interest": 1000,
                    "has_multileg": False,
                    "all_opening_trades": True,
                },
                {
                    "type": "put",
                    "side": "ask",
                    "total_premium": "4500000",
                    "total_ask_side_prem": "4400000",
                    "total_bid_side_prem": "100000",
                    "volume": 2200,
                    "open_interest": 1100,
                    "has_multileg": False,
                    "all_opening_trades": True,
                },
            ]
        ),
    )

    try:
        result = await unusual_whales.get_whale_data("AAPL")
    finally:
        uw.settings.unusual_whales.enabled = original_enabled
        uw.settings.unusual_whales.api_key = original_api_key

    assert result is not None
    assert result["side"] == "ask"
    assert result["uwd_direction"] == "bullish"
    assert result["flow_structure"] == "one_sided"


@pytest.mark.asyncio
async def test_unusual_whales_client_prefers_explicit_side_over_premium_inference(monkeypatch):
    import services.unusual_whales_client as uw

    original_enabled = uw.settings.unusual_whales.enabled
    original_api_key = uw.settings.unusual_whales.api_key
    uw.settings.unusual_whales.enabled = True
    uw.settings.unusual_whales.api_key = "test-key"

    monkeypatch.setattr(
        unusual_whales,
        "get_net_prem_ticks",
        AsyncMock(
            return_value=[
                {"net_call_premium": "1000000", "net_put_premium": "500000"},
                {"net_call_premium": "2000000", "net_put_premium": "700000"},
                {"net_call_premium": "3000000", "net_put_premium": "900000"},
            ]
        ),
    )
    monkeypatch.setattr(
        unusual_whales,
        "get_flow_alerts",
        AsyncMock(
            return_value=[
                {
                    "type": "call",
                    "side": "bid",
                    "total_premium": "5000000",
                    "total_ask_side_prem": "4900000",
                    "total_bid_side_prem": "100000",
                    "volume": 2000,
                    "open_interest": 1000,
                    "has_multileg": False,
                    "all_opening_trades": True,
                }
            ]
        ),
    )

    try:
        result = await unusual_whales.get_whale_data("AAPL")
    finally:
        uw.settings.unusual_whales.enabled = original_enabled
        uw.settings.unusual_whales.api_key = original_api_key

    assert result is not None
    assert result["side"] == "bid"


@pytest.mark.asyncio
async def test_unusual_whales_client_returns_none_on_incomplete_payload(monkeypatch):
    import services.unusual_whales_client as uw

    original_enabled = uw.settings.unusual_whales.enabled
    original_api_key = uw.settings.unusual_whales.api_key
    uw.settings.unusual_whales.enabled = True
    uw.settings.unusual_whales.api_key = "test-key"

    monkeypatch.setattr(unusual_whales, "get_net_prem_ticks", AsyncMock(return_value=[]))
    monkeypatch.setattr(unusual_whales, "get_flow_alerts", AsyncMock(return_value=[]))

    try:
        result = await unusual_whales.get_whale_data("AAPL")
    finally:
        uw.settings.unusual_whales.enabled = original_enabled
        uw.settings.unusual_whales.api_key = original_api_key

    assert result is None


@pytest.mark.asyncio
async def test_research_service_attaches_whale_data_when_enabled(monkeypatch):
    from config.settings import settings as app_settings

    service = ResearchService()
    original_engine_enabled = app_settings.whale_engine.enabled
    original_uw_enabled = app_settings.unusual_whales.enabled
    original_filter_enabled = app_settings.whale_filter.enabled
    app_settings.whale_engine.enabled = True
    app_settings.unusual_whales.enabled = True
    app_settings.whale_filter.enabled = True

    try:
        monkeypatch.setattr(
            "data.research.service.polygon.get_news",
            AsyncMock(return_value=[{"title": "Headline"}]),
        )
        monkeypatch.setattr(
            "data.research.service.finnhub.get_analyst_consensus",
            AsyncMock(return_value={"buy": 5}),
        )
        monkeypatch.setattr(
            "data.research.service.finnhub.get_earnings_calendar",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "data.research.service.whale_engine.fetch_enrichment",
            AsyncMock(
                return_value={
                    "ncp_net": 25_000_000.0,
                    "npp_zscore": 1.4,
                    "uwd_direction": "bullish",
                    "flow_structure": "one_sided",
                    "volume": 1000,
                    "open_interest": 500,
                    "side": "ask",
                    "is_multileg": False,
                }
            ),
        )

        enrichment = await service.enrich_candidate("AAPL", 250.0)
    finally:
        app_settings.whale_engine.enabled = original_engine_enabled
        app_settings.unusual_whales.enabled = original_uw_enabled
        app_settings.whale_filter.enabled = original_filter_enabled

    assert enrichment["ticker"] == "AAPL"
    assert enrichment["price"] == 250.0
    assert enrichment["whale_data"]["uwd_direction"] == "bullish"


@pytest.mark.asyncio
async def test_research_service_skips_whale_data_when_module_returns_none(monkeypatch):
    from config.settings import settings as app_settings

    service = ResearchService()
    original_engine_enabled = app_settings.whale_engine.enabled
    original_uw_enabled = app_settings.unusual_whales.enabled
    original_filter_enabled = app_settings.whale_filter.enabled
    app_settings.whale_engine.enabled = True
    app_settings.unusual_whales.enabled = True
    app_settings.whale_filter.enabled = True

    try:
        monkeypatch.setattr("data.research.service.polygon.get_news", AsyncMock(return_value=[]))
        monkeypatch.setattr(
            "data.research.service.finnhub.get_analyst_consensus",
            AsyncMock(return_value={}),
        )
        monkeypatch.setattr(
            "data.research.service.finnhub.get_earnings_calendar",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "data.research.service.whale_engine.fetch_enrichment",
            AsyncMock(return_value=None),
        )

        enrichment = await service.enrich_candidate("MSFT", 410.0)
    finally:
        app_settings.whale_engine.enabled = original_engine_enabled
        app_settings.unusual_whales.enabled = original_uw_enabled
        app_settings.whale_filter.enabled = original_filter_enabled

    assert enrichment["ticker"] == "MSFT"
    assert "whale_data" not in enrichment


@pytest.mark.asyncio
async def test_research_service_does_not_fetch_whale_data_when_module_or_filter_disabled(
    monkeypatch,
):
    from config.settings import settings as app_settings

    service = ResearchService()
    original_engine_enabled = app_settings.whale_engine.enabled
    original_uw_enabled = app_settings.unusual_whales.enabled
    original_filter_enabled = app_settings.whale_filter.enabled
    app_settings.unusual_whales.enabled = False
    app_settings.whale_filter.enabled = False
    app_settings.whale_engine.enabled = False

    whale_mock = AsyncMock(return_value={"unexpected": True})

    try:
        monkeypatch.setattr("data.research.service.polygon.get_news", AsyncMock(return_value=[]))
        monkeypatch.setattr(
            "data.research.service.finnhub.get_analyst_consensus",
            AsyncMock(return_value={}),
        )
        monkeypatch.setattr(
            "data.research.service.finnhub.get_earnings_calendar",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr("data.research.service.whale_engine.fetch_enrichment", whale_mock)

        enrichment = await service.enrich_candidate("NVDA", 900.0)
    finally:
        app_settings.whale_engine.enabled = original_engine_enabled
        app_settings.unusual_whales.enabled = original_uw_enabled
        app_settings.whale_filter.enabled = original_filter_enabled

    whale_mock.assert_not_awaited()
    assert enrichment["ticker"] == "NVDA"
    assert "whale_data" not in enrichment


@pytest.mark.asyncio
async def test_research_service_does_not_fetch_whale_data_when_engine_disabled(monkeypatch):
    from config.settings import settings as app_settings

    service = ResearchService()
    original_engine_enabled = app_settings.whale_engine.enabled
    original_uw_enabled = app_settings.unusual_whales.enabled
    original_filter_enabled = app_settings.whale_filter.enabled
    app_settings.whale_engine.enabled = False
    app_settings.unusual_whales.enabled = True
    app_settings.whale_filter.enabled = True

    whale_mock = AsyncMock(return_value={"unexpected": True})

    try:
        monkeypatch.setattr("data.research.service.polygon.get_news", AsyncMock(return_value=[]))
        monkeypatch.setattr(
            "data.research.service.finnhub.get_analyst_consensus",
            AsyncMock(return_value={}),
        )
        monkeypatch.setattr(
            "data.research.service.finnhub.get_earnings_calendar",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr("data.research.service.whale_engine.fetch_enrichment", whale_mock)

        enrichment = await service.enrich_candidate("META", 640.0)
    finally:
        app_settings.whale_engine.enabled = original_engine_enabled
        app_settings.unusual_whales.enabled = original_uw_enabled
        app_settings.whale_filter.enabled = original_filter_enabled

    whale_mock.assert_not_awaited()
    assert enrichment["ticker"] == "META"
    assert "whale_data" not in enrichment
