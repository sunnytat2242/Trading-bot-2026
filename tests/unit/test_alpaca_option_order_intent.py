from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from data.brokers.alpaca import AlpacaBroker


@pytest.mark.asyncio
async def test_place_option_order_includes_position_intent(monkeypatch):
    broker = AlpacaBroker()
    captured: dict[str, object] = {}

    class FakeResponse:
        is_success = True

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "id": "order-123",
                "symbol": "META260417P00550000",
                "side": "sell",
                "type": "limit",
                "status": "accepted",
                "qty": "1",
                "filled_qty": "0",
                "filled_avg_price": None,
                "limit_price": "15.3",
                "created_at": "2026-03-31T15:31:24Z",
            }

    class FakeClient:
        async def post(self, path: str, json: dict[str, object]) -> FakeResponse:
            captured["path"] = path
            captured["json"] = dict(json)
            return FakeResponse()

    async def fake_api_client() -> FakeClient:
        return FakeClient()

    monkeypatch.setattr(broker, "_alpaca", SimpleNamespace(api_client=fake_api_client))

    order = await broker.place_option_order(
        symbol="META",
        right="P",
        expiry=date(2026, 4, 17),
        strike=550.0,
        qty=1,
        side="sell",
        order_type="limit",
        limit_price=15.30,
        position_intent="sell_to_close",
    )

    assert order.order_id == "order-123"
    assert captured["path"] == "/orders"
    assert captured["json"]["symbol"] == "META260417P00550000"
    assert captured["json"]["position_intent"] == "sell_to_close"


@pytest.mark.asyncio
async def test_place_option_order_normalizes_call_put_labels(monkeypatch):
    broker = AlpacaBroker()
    captured: dict[str, object] = {}

    class FakeResponse:
        is_success = True

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "id": "order-456",
                "symbol": "SPXW260413P06780000",
                "side": "sell",
                "type": "limit",
                "status": "accepted",
                "qty": "1",
                "filled_qty": "0",
                "filled_avg_price": None,
                "limit_price": "8.48",
                "created_at": "2026-04-13T16:50:18Z",
            }

    class FakeClient:
        async def post(self, path: str, json: dict[str, object]) -> FakeResponse:
            captured["path"] = path
            captured["json"] = dict(json)
            return FakeResponse()

    async def fake_api_client() -> FakeClient:
        return FakeClient()

    monkeypatch.setattr(broker, "_alpaca", SimpleNamespace(api_client=fake_api_client))

    order = await broker.place_option_order(
        symbol="SPXW",
        right="PUT",
        expiry=date(2026, 4, 13),
        strike=6780.0,
        qty=1,
        side="sell",
        order_type="limit",
        limit_price=8.48,
        position_intent="sell_to_open",
    )

    assert order.order_id == "order-456"
    assert captured["path"] == "/orders"
    assert captured["json"]["symbol"] == "SPXW260413P06780000"
    assert captured["json"]["position_intent"] == "sell_to_open"
