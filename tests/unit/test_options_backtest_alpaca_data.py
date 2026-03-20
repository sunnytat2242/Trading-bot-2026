from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.options_backtest.alpaca_data import (
    AlpacaHistoricalOptionsLoader,
    bars_to_backtest_inputs,
    parse_occ_option_symbol,
)


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self, payloads: list[dict]):
        self.payloads = payloads
        self.calls = []

    async def get(self, path: str, params: dict):
        self.calls.append((path, dict(params)))
        return _FakeResponse(self.payloads[len(self.calls) - 1])


@pytest.mark.asyncio
async def test_alpaca_loader_builds_request_and_normalizes_rows(monkeypatch):
    import services.options_backtest.alpaca_data as mod

    fake_client = _FakeClient(
        [
            {
                "bars": [
                    {
                        "S": "XOM260327C00160000",
                        "t": "2026-03-19T15:35:00Z",
                        "o": 2.10,
                        "h": 2.20,
                        "l": 2.05,
                        "c": 2.18,
                        "v": 12,
                    }
                ]
            }
        ]
    )

    async def fake_data_client():
        return fake_client

    monkeypatch.setattr(mod.alpaca, "data_client", fake_data_client)

    loader = AlpacaHistoricalOptionsLoader()
    rows = await loader.fetch_historical_bars(
        symbols=["XOM260327C00160000"],
        start=datetime(2026, 3, 19, 15, 30, tzinfo=timezone.utc),
        end=datetime(2026, 3, 19, 16, 0, tzinfo=timezone.utc),
    )

    assert fake_client.calls[0][0] == "/v1beta1/options/bars"
    assert fake_client.calls[0][1]["symbols"] == "XOM260327C00160000"
    assert "feed" not in fake_client.calls[0][1]
    assert rows[0].symbol == "XOM260327C00160000"
    assert rows[0].close == 2.18
    assert rows[0].timestamp.isoformat() == "2026-03-19T15:35:00+00:00"


@pytest.mark.asyncio
async def test_alpaca_loader_follows_pagination(monkeypatch):
    import services.options_backtest.alpaca_data as mod

    fake_client = _FakeClient(
        [
            {
                "bars": [
                    {"S": "A", "t": "2026-03-19T15:35:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}
                ],
                "next_page_token": "next-token",
            },
            {
                "bars": [
                    {"S": "A", "t": "2026-03-19T15:36:00Z", "o": 2, "h": 2, "l": 2, "c": 2, "v": 2}
                ]
            },
        ]
    )

    async def fake_data_client():
        return fake_client

    monkeypatch.setattr(mod.alpaca, "data_client", fake_data_client)

    loader = AlpacaHistoricalOptionsLoader()
    rows = await loader.fetch_historical_bars(
        symbols=["A"],
        start=datetime(2026, 3, 19, 15, 30, tzinfo=timezone.utc),
        end=datetime(2026, 3, 19, 16, 0, tzinfo=timezone.utc),
    )

    assert len(rows) == 2
    assert fake_client.calls[1][1]["page_token"] == "next-token"


@pytest.mark.asyncio
async def test_alpaca_loader_handles_symbol_keyed_bar_payload(monkeypatch):
    import services.options_backtest.alpaca_data as mod

    fake_client = _FakeClient(
        [
            {
                "bars": {
                    "XOM260327C00160000": [
                        {"t": "2026-03-19T15:35:00Z", "o": 2.1, "h": 2.2, "l": 2.0, "c": 2.18, "v": 5},
                        {"t": "2026-03-19T15:36:00Z", "o": 2.2, "h": 2.3, "l": 2.1, "c": 2.25, "v": 8},
                    ]
                }
            }
        ]
    )

    async def fake_data_client():
        return fake_client

    monkeypatch.setattr(mod.alpaca, "data_client", fake_data_client)

    loader = AlpacaHistoricalOptionsLoader()
    rows = await loader.fetch_historical_bars(
        symbols=["XOM260327C00160000"],
        start=datetime(2026, 3, 19, 15, 30, tzinfo=timezone.utc),
        end=datetime(2026, 3, 19, 16, 0, tzinfo=timezone.utc),
    )

    assert [row.symbol for row in rows] == ["XOM260327C00160000", "XOM260327C00160000"]
    assert rows[1].close == 2.25


def test_parse_occ_option_symbol_extracts_contract_metadata():
    parsed = parse_occ_option_symbol("XOM260327C00160000")

    assert parsed["underlying"] == "XOM"
    assert parsed["option_type"] == "call"
    assert parsed["strike"] == 160.0
    assert parsed["expiry"].isoformat() == "2026-03-27"


def test_bars_to_backtest_inputs_builds_position_and_quotes():
    symbol = "XOM260327C00160000"
    bars = [
        AlpacaHistoricalOptionsLoader._normalize_bar(
            {"S": symbol, "t": "2026-03-19T15:35:00Z", "o": 2.1, "h": 2.2, "l": 2.0, "c": 2.18, "v": 5}
        ),
        AlpacaHistoricalOptionsLoader._normalize_bar(
            {"S": symbol, "t": "2026-03-19T15:36:00Z", "o": 2.2, "h": 2.3, "l": 2.1, "c": 2.25, "v": 8}
        ),
    ]

    position, quotes = bars_to_backtest_inputs(
        symbol=symbol,
        bars=bars,
        strategy_variant="strategy_a_current_aggressive",
        contracts=2,
    )

    assert position.ticker == "XOM"
    assert position.option_type == "call"
    assert position.entry_price == 2.18
    assert position.contracts == 2
    assert quotes[0].mid == 2.18
    assert quotes[0].dte == 8
