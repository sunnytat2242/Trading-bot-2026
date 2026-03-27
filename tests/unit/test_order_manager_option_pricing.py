from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from config.settings import settings
from core.events import EventType
from core.models import Direction, OptionQuote, OptionType, OrderAction, Regime, Signal
from data.brokers.alpaca import AlpacaBroker
from execution.order_manager import OrderManager


@contextmanager
def _temporary_trade_settings(*, mode: str, trade_mode: str, options_mode: str):
    original_mode = settings.mode
    original_trade_mode = settings.trade_mode
    original_options_mode = settings.options.options_mode
    settings.mode = mode
    settings.trade_mode = trade_mode
    settings.options.options_mode = options_mode
    try:
        yield
    finally:
        settings.mode = original_mode
        settings.trade_mode = original_trade_mode
        settings.options.options_mode = original_options_mode


def test_marketable_long_option_limit_crosses_to_ask():
    om = OrderManager()

    limit_price = om._compute_limit_price(
        action=OrderAction.MARKETABLE_LIMIT,
        mid=2.25,
        ask=2.28,
        bid=2.23,
        direction=Direction.LONG,
    )

    assert limit_price == 2.28


def test_marketable_short_option_limit_crosses_to_bid():
    om = OrderManager()

    limit_price = om._compute_limit_price(
        action=OrderAction.MARKETABLE_LIMIT,
        mid=5.35,
        ask=5.40,
        bid=5.30,
        direction=Direction.SHORT,
    )

    assert limit_price == 5.30


def test_passive_option_limit_stays_at_mid():
    om = OrderManager()

    limit_price = om._compute_limit_price(
        action=OrderAction.PASSIVE_LIMIT,
        mid=3.14,
        ask=3.24,
        bid=3.04,
        direction=Direction.LONG,
    )

    assert limit_price == 3.14


def test_marketable_alpaca_option_entry_uses_market_in_aggressive_mode():
    om = OrderManager()

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        order_type, limit_price = om._resolve_alpaca_option_entry_order(
            action=OrderAction.MARKETABLE_LIMIT,
            spread_pct=0.002,
            limit_price=5.63,
        )

    assert order_type == "market"
    assert limit_price is None


def test_marketable_alpaca_option_entry_keeps_limit_in_stable_mode():
    om = OrderManager()

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="stable"):
        order_type, limit_price = om._resolve_alpaca_option_entry_order(
            action=OrderAction.MARKETABLE_LIMIT,
            spread_pct=0.002,
            limit_price=5.63,
        )

    assert order_type == "limit"
    assert limit_price == 5.63


def test_passive_alpaca_option_entry_uses_market_in_aggressive_mode():
    om = OrderManager()

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        order_type, limit_price = om._resolve_alpaca_option_entry_order(
            action=OrderAction.PASSIVE_LIMIT,
            spread_pct=0.053,
            limit_price=4.56,
        )

    assert order_type == "market"
    assert limit_price is None


def test_marketable_alpaca_option_entry_uses_market_in_live_aggressive_mode():
    om = OrderManager()

    with _temporary_trade_settings(mode="live", trade_mode="options", options_mode="aggressive"):
        order_type, limit_price = om._resolve_alpaca_option_entry_order(
            action=OrderAction.MARKETABLE_LIMIT,
            spread_pct=0.002,
            limit_price=5.63,
        )

    assert order_type == "market"
    assert limit_price is None


def _make_signal(
    *,
    direction: Direction = Direction.LONG,
    option_type: OptionType | None = None,
    thesis_direction: Direction | None = None,
) -> Signal:
    return Signal(
        instrument_id=1,
        ticker="MSFT",
        direction=direction,
        option_type=option_type
        or (OptionType.CALL if direction == Direction.LONG else OptionType.PUT),
        strike=385.0,
        expiry=date(2026, 4, 2),
        dte=14,
        ml_confidence=0.75,
        confirming_indicators=["adx_14", "rsi_14"],
        expected_return=0.10,
        risk_score=0.5,
        execution_cost=0.02,
        alpha_score=0.8,
        regime=Regime.HIGH_VOL,
        fingerprint={"setup": "unit-test"},
        signal_time=datetime.now(UTC),
        thesis_direction=thesis_direction,
    )


def _make_option_quote(*, bid: float, ask: float, option_type: OptionType) -> OptionQuote:
    mid = round((bid + ask) / 2, 2)
    return OptionQuote(
        instrument_id=1,
        ticker="MSFT",
        snapshot_time=datetime.now(UTC),
        expiry=date(2026, 4, 2),
        strike=385.0,
        option_type=option_type,
        bid=bid,
        ask=ask,
        mid=mid,
        volume=500,
        open_interest=1000,
        underlying_price=390.0,
    )


@pytest.mark.asyncio
async def test_execute_option_entry_uses_market_order_for_aggressive_paper(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    captured: dict[str, object] = {}
    broker = AlpacaBroker()

    async def fake_place_option_order(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(order_id="order-123")

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert order_id == "order-123"
        assert timeout_sec == 30
        return True, 5.65

    async def fake_record_trade_entry(**kwargs):
        return 101

    published_events: list[tuple[object, dict]] = []

    async def fake_publish(event_type, payload):
        published_events.append((event_type, payload))
        return None

    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    signal = _make_signal(
        direction=Direction.LONG,
        option_type=OptionType.PUT,
        thesis_direction=Direction.SHORT,
    )
    quote = _make_option_quote(bid=5.63, ask=5.64, option_type=OptionType.PUT)

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = await om.execute_option_entry(signal, 1, quote)

    assert result.success is True
    assert captured["side"] == "buy"
    assert captured["right"] == "P"
    assert captured["order_type"] == "market"
    assert captured["limit_price"] is None
    assert any(
        payload["order_type"] == "market" and payload["limit_price"] is None
        for _, payload in published_events
    )
    assert any(
        event_type == EventType.FILL_RECEIVED
        and payload["trade_id"] == 101
        and payload["reason"] == "entry_fill"
        for event_type, payload in published_events
    )


@pytest.mark.asyncio
async def test_execute_option_entry_keeps_limit_order_for_stable_mode(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    captured: dict[str, object] = {}
    broker = AlpacaBroker()

    async def fake_place_option_order(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(order_id="order-456")

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert order_id == "order-456"
        return True, 5.63

    async def fake_record_trade_entry(**kwargs):
        return 102

    published_events: list[tuple[object, dict]] = []

    async def fake_publish(event_type, payload):
        published_events.append((event_type, payload))
        return None

    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    signal = _make_signal(
        direction=Direction.LONG,
        option_type=OptionType.PUT,
        thesis_direction=Direction.SHORT,
    )
    quote = _make_option_quote(bid=5.63, ask=5.64, option_type=OptionType.PUT)

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="stable"):
        result = await om.execute_option_entry(signal, 1, quote)

    assert result.success is True
    assert captured["side"] == "buy"
    assert captured["right"] == "P"
    assert captured["order_type"] == "limit"
    assert captured["limit_price"] == 5.64
    assert any(
        payload["order_type"] == "limit" and payload["limit_price"] == 5.64
        for _, payload in published_events
    )


@pytest.mark.asyncio
async def test_execute_option_entry_uses_market_order_for_aggressive_paper_long(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    captured: dict[str, object] = {}
    broker = AlpacaBroker()

    async def fake_place_option_order(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(order_id="order-789")

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert order_id == "order-789"
        return True, 2.28

    async def fake_record_trade_entry(**kwargs):
        return 103

    async def fake_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    signal = _make_signal(direction=Direction.LONG)
    quote = _make_option_quote(bid=2.27, ask=2.28, option_type=OptionType.CALL)

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = await om.execute_option_entry(signal, 2, quote)

    assert result.success is True
    assert captured["order_type"] == "market"
    assert captured["limit_price"] is None


@pytest.mark.asyncio
async def test_execute_option_entry_enriches_missing_signal_expiry_from_option_quote(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    recorded_signal = None

    async def fake_place_option_order(**kwargs):
        return SimpleNamespace(order_id="order-999")

    async def fake_wait_for_fill(order_id, timeout_sec):
        return True, 2.28

    async def fake_record_trade_entry(**kwargs):
        nonlocal recorded_signal
        recorded_signal = kwargs["signal"]
        return 104

    async def fake_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    signal = _make_signal(direction=Direction.LONG)
    signal.expiry = None
    signal.dte = 0
    quote = _make_option_quote(bid=2.27, ask=2.28, option_type=OptionType.CALL)

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = await om.execute_option_entry(signal, 2, quote)

    assert result.success is True
    assert recorded_signal is not None
    assert recorded_signal.expiry == quote.expiry
    assert recorded_signal.dte == quote.dte
    assert recorded_signal.strike == quote.strike


@pytest.mark.asyncio
async def test_execute_option_entry_does_not_retry_when_aggressive_already_uses_market(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    cancellations: list[str] = []

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id=f"order-{len(placements)}")

    async def fake_cancel_order(order_id):
        cancellations.append(order_id)
        return True

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert order_id == "order-1"
        return False, 0.0

    async def fake_record_trade_entry(**kwargs):
        return 105

    async def fake_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(broker, "cancel_order", fake_cancel_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    signal = _make_signal(direction=Direction.LONG)
    quote = _make_option_quote(bid=1.02, ask=1.10, option_type=OptionType.CALL)

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = await om.execute_option_entry(signal, 2, quote)

    assert result.success is False
    assert [p["order_type"] for p in placements] == ["market"]
    assert placements[0]["limit_price"] is None
    assert cancellations == ["order-1"]


@pytest.mark.asyncio
async def test_execute_option_entry_records_partial_fill_on_market_timeout(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    cancellations: list[str] = []

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id="order-1")

    async def fake_cancel_order(order_id):
        cancellations.append(order_id)
        return True

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert order_id == "order-1"
        return False, 0.0

    async def fake_get_order(order_id):
        assert order_id == "order-1"
        return {
            "status": "partially_filled",
            "filled_qty": "1",
            "filled_avg_price": "1.12",
        }

    async def fake_record_trade_entry(**kwargs):
        return 106

    published_events: list[tuple[object, dict]] = []

    async def fake_publish(event_type, payload):
        published_events.append((event_type, payload))
        return None

    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(broker, "cancel_order", fake_cancel_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(
        om_mod,
        "alpaca_conn",
        SimpleNamespace(wait_for_fill=fake_wait_for_fill, get_order=fake_get_order),
    )
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    signal = _make_signal(direction=Direction.LONG)
    quote = _make_option_quote(bid=1.02, ask=1.10, option_type=OptionType.CALL)

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = await om.execute_option_entry(signal, 2, quote)

    assert result.success is True
    assert result.contracts == 1
    assert result.filled_qty == 1
    assert result.requested_qty == 2
    assert result.reason == "partial_fill_timeout"
    assert [p["order_type"] for p in placements] == ["market"]
    assert cancellations == ["order-1"]
    assert any(
        event_type == EventType.FILL_RECEIVED
        and payload["trade_id"] == 106
        and payload["reason"] == "partial_fill_timeout"
        and payload["is_partial"] is True
        for event_type, payload in published_events
    )


@pytest.mark.asyncio
async def test_execute_option_entry_does_not_retry_passive_stable_mode(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    cancellations: list[str] = []

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id="order-1")

    async def fake_cancel_order(order_id):
        cancellations.append(order_id)
        return True

    async def fake_wait_for_fill(order_id, timeout_sec):
        return False, 0.0

    async def fake_publish(*args, **kwargs):
        return None

    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(broker, "cancel_order", fake_cancel_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)

    signal = _make_signal(direction=Direction.LONG)
    quote = _make_option_quote(bid=1.02, ask=1.10, option_type=OptionType.CALL)

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="stable"):
        result = await om.execute_option_entry(signal, 2, quote)

    assert result.success is False
    assert [p["order_type"] for p in placements] == ["limit"]
    assert cancellations == ["order-1"]
