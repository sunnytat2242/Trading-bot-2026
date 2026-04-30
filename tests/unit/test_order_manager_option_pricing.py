from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.settings import settings
from core.events import EventType
from core.models import Direction, OptionQuote, OptionType, OrderAction, Regime, Signal
from data.brokers.alpaca import AlpacaBroker
from data.brokers.base import BrokerPosition
from execution.models import StructuredExecutionLegPlan, StructuredExecutionPlan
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


@contextmanager
def _temporary_option_exit_settings(**overrides):
    config = settings.option_exit_execution
    originals = {key: getattr(config, key) for key in overrides}
    try:
        for key, value in overrides.items():
            setattr(config, key, value)
        yield
    finally:
        for key, value in originals.items():
            setattr(config, key, value)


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


def test_thesis_failure_exit_classifies_as_urgent_risk_exit():
    om = OrderManager()

    assert (
        om._classify_option_exit_mode(reason="thesis_failed_breakout", is_partial=False)
        == "urgent_risk_exit"
    )


def test_tape_conflict_exit_classifies_as_urgent_risk_exit():
    om = OrderManager()

    assert (
        om._classify_option_exit_mode(reason="inherited_tape_conflict", is_partial=False)
        == "urgent_risk_exit"
    )


def test_profit_protection_exit_classifies_as_profit_harvest_exit():
    om = OrderManager()

    assert (
        om._classify_option_exit_mode(reason="profit_protect_trend_reversal", is_partial=False)
        == "profit_harvest_exit"
    )


def test_marketable_alpaca_option_entry_keeps_limit_in_aggressive_mode():
    om = OrderManager()

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        order_type, limit_price = om._resolve_alpaca_option_entry_order(
            action=OrderAction.MARKETABLE_LIMIT,
            spread_pct=0.002,
            limit_price=5.63,
        )

    assert order_type == "limit"
    assert limit_price == 5.63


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


@pytest.mark.asyncio
async def test_record_trade_entry_persists_structure_plan_when_present(monkeypatch):
    om = OrderManager()
    signal = _make_signal()
    signal.instrument_id = 0
    structure_plan = StructuredExecutionPlan(
        family="debit_spread",
        template_id="bull_call_debit",
        execution_mode="deferred_multi_leg_candidate",
        live_behavior="legacy_fallback",
        legs=(
            StructuredExecutionLegPlan(
                leg_id="long_call",
                action="BUY",
                right="CALL",
            ),
        ),
    )

    persisted = {}

    async def fake_persist_trade_structure_plan(*, trade_id, structure_plan):
        persisted["trade_id"] = trade_id
        persisted["structure_plan"] = structure_plan

    monkeypatch.setattr(om, "_persist_trade_structure_plan", fake_persist_trade_structure_plan)
    monkeypatch.setattr(
        "execution.order_manager.db.fetchval",
        AsyncMock(side_effect=[17, 101]),
    )

    trade_id = await om._record_trade_entry(
        signal,
        fill_price=5.25,
        contracts=2,
        slippage=0.03,
        leg="entry_1",
        structure_plan=structure_plan,
    )

    assert trade_id == 101
    assert persisted["trade_id"] == 101
    assert persisted["structure_plan"] is structure_plan


@pytest.mark.asyncio
async def test_record_trade_entry_without_structure_plan_skips_structure_persistence(monkeypatch):
    om = OrderManager()
    signal = _make_signal()
    signal.instrument_id = 0

    persist_mock = AsyncMock()
    monkeypatch.setattr(om, "_persist_trade_structure_plan", persist_mock)
    monkeypatch.setattr(
        "execution.order_manager.db.fetchval",
        AsyncMock(side_effect=[17, 102]),
    )

    trade_id = await om._record_trade_entry(
        signal,
        fill_price=5.25,
        contracts=1,
        slippage=0.01,
        leg="entry_1",
    )

    assert trade_id == 102
    persist_mock.assert_not_awaited()


def test_passive_alpaca_option_entry_keeps_mid_limit_in_aggressive_mode():
    om = OrderManager()

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        order_type, limit_price = om._resolve_alpaca_option_entry_order(
            action=OrderAction.PASSIVE_LIMIT,
            spread_pct=0.053,
            limit_price=4.56,
        )

    assert order_type == "limit"
    assert limit_price == 4.56


def test_marketable_alpaca_option_entry_keeps_limit_in_live_aggressive_mode():
    om = OrderManager()

    with _temporary_trade_settings(mode="live", trade_mode="options", options_mode="aggressive"):
        order_type, limit_price = om._resolve_alpaca_option_entry_order(
            action=OrderAction.MARKETABLE_LIMIT,
            spread_pct=0.002,
            limit_price=5.63,
        )

    assert order_type == "limit"
    assert limit_price == 5.63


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
        expiry=date.today() + timedelta(days=14),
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
        expiry=date.today() + timedelta(days=14),
        strike=385.0,
        option_type=option_type,
        bid=bid,
        ask=ask,
        mid=mid,
        volume=500,
        open_interest=1000,
        underlying_price=390.0,
    )


def _make_option_snapshot(
    *,
    bid: float,
    ask: float,
    right: str = "C",
    strike: float = 385.0,
    expiry: date = date(2026, 4, 2),
):
    return SimpleNamespace(
        contract=SimpleNamespace(
            right=right,
            strike=strike,
            expiry=expiry,
            exchange="alpaca",
        ),
        last=round((bid + ask) / 2, 2),
        bid=bid,
        ask=ask,
        volume=200,
        open_interest=800,
        iv=0.28,
        delta=0.45,
        gamma=0.03,
        theta=-0.12,
        vega=0.08,
    )


def _make_open_trade_row(
    *,
    direction: str = "long",
    option_type: str = "call",
) -> dict[str, object]:
    return {
        "instrument_id": 1,
        "ticker": "MSFT",
        "direction": direction,
        "option_type": option_type,
        "strike": 385.0,
        "expiry": date(2026, 4, 2),
        "entry_price": 6.20,
        "contracts": 10,
    }


@pytest.mark.asyncio
async def test_execute_option_entry_uses_limit_order_for_aggressive_paper(monkeypatch):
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
    assert captured["order_type"] == "limit"
    assert captured["limit_price"] == 5.64
    assert captured["position_intent"] == "buy_to_open"
    assert any(
        payload["order_type"] == "limit" and payload["limit_price"] == 5.64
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
async def test_execute_option_entry_uses_limit_order_for_aggressive_paper_long(monkeypatch):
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
    assert captured["order_type"] == "limit"
    assert captured["limit_price"] == 2.28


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
async def test_execute_option_entry_retries_passive_aggressive_limit_as_market_after_timeout(
    monkeypatch,
):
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
    monkeypatch.setattr(broker, "get_option_chain", AsyncMock(return_value=[]))
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    signal = _make_signal(direction=Direction.LONG)
    # bid=1.02, ask=1.08 → spread_pct=5.71% (PASSIVE zone, below 6% retry cap)
    quote = _make_option_quote(bid=1.02, ask=1.08, option_type=OptionType.CALL)

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = await om.execute_option_entry(signal, 2, quote)

    assert result.success is False
    assert [p["order_type"] for p in placements] == ["limit", "market"]
    assert placements[0]["limit_price"] == 1.05
    assert placements[1]["limit_price"] is None
    assert cancellations == ["order-1"]


@pytest.mark.asyncio
async def test_execute_option_entry_reprices_wide_passive_limit_before_cancelling(monkeypatch):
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
        if order_id == "order-1":
            return False, 0.0
        assert order_id == "order-2"
        assert timeout_sec == 30
        return True, 1.08

    async def fake_record_trade_entry(**kwargs):
        return 205

    async def fake_publish(*args, **kwargs):
        return None

    signal = _make_signal(direction=Direction.LONG)
    quote = _make_option_quote(bid=1.02, ask=1.10, option_type=OptionType.CALL)

    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(broker, "cancel_order", fake_cancel_order)
    monkeypatch.setattr(
        broker,
        "get_option_chain",
        AsyncMock(
            return_value=[
                _make_option_snapshot(
                    bid=1.04,
                    ask=1.08,
                    strike=quote.strike,
                    expiry=quote.expiry,
                )
            ]
        ),
    )
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = await om.execute_option_entry(signal, 2, quote)

    assert result.success is True
    assert [p["order_type"] for p in placements] == ["limit", "limit"]
    assert [p["limit_price"] for p in placements] == [1.06, 1.08]
    assert cancellations == ["order-1"]
    assert result.action_taken == "passive_limit_repriced_limit"
    assert result.reason == "filled_after_reprice"


@pytest.mark.asyncio
async def test_execute_credit_spread_entry_uses_atomic_multi_leg_order(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    multi_leg_calls: list[dict[str, object]] = []
    cancellations: list[str] = []

    async def fake_place_multi_leg_option_order(**kwargs):
        multi_leg_calls.append(dict(kwargs))
        return SimpleNamespace(order_id="mleg-1", filled_avg_price=1.35, status="filled")

    async def fake_cancel_order(order_id):
        cancellations.append(order_id)
        return True

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert order_id == "mleg-1"
        return True, 1.35

    async def fake_record_trade_entry(**kwargs):
        return 207

    monkeypatch.setattr(broker, "place_multi_leg_option_order", fake_place_multi_leg_option_order)
    monkeypatch.setattr(broker, "cancel_order", fake_cancel_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    signal = _make_signal(direction=Direction.LONG)
    signal.fingerprint["expression_type"] = "bull_put_spread"
    short_quote = _make_option_quote(bid=1.90, ask=2.00, option_type=OptionType.PUT)
    short_quote.strike = 105.0
    long_quote = _make_option_quote(bid=0.50, ask=0.55, option_type=OptionType.PUT)
    long_quote.strike = 100.0

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = await om.execute_credit_spread_entry(
            signal=signal,
            contracts=3,
            short_quote=short_quote,
            long_quote=long_quote,
            spread_width=5.0,
        )

    assert result.success is True
    assert result.trade_id == 207
    assert result.fill_price == 1.35
    assert len(multi_leg_calls) == 1
    assert multi_leg_calls[0]["underlying"] == signal.ticker
    assert multi_leg_calls[0]["qty"] == 3
    assert multi_leg_calls[0]["net_limit_price"] is None
    assert multi_leg_calls[0]["legs"][0]["side"] == "sell"
    assert multi_leg_calls[0]["legs"][1]["side"] == "buy"
    assert cancellations == []


@pytest.mark.asyncio
async def test_execute_credit_spread_entry_normalizes_negative_credit_fill(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()

    async def fake_place_multi_leg_option_order(**kwargs):
        return SimpleNamespace(order_id="mleg-neg", filled_avg_price=-0.73, status="filled")

    async def fake_cancel_order(order_id):
        raise AssertionError("credit spread fill should not be cancelled")

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert order_id == "mleg-neg"
        return True, -0.73

    recorded_entries: list[dict[str, object]] = []

    async def fake_record_trade_entry(**kwargs):
        recorded_entries.append(dict(kwargs))
        return 208

    monkeypatch.setattr(broker, "place_multi_leg_option_order", fake_place_multi_leg_option_order)
    monkeypatch.setattr(broker, "cancel_order", fake_cancel_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    signal = _make_signal(direction=Direction.SHORT)
    signal.fingerprint["expression_type"] = "bear_call_spread"
    short_quote = _make_option_quote(bid=1.60, ask=1.72, option_type=OptionType.CALL)
    short_quote.strike = 20.0
    long_quote = _make_option_quote(bid=0.82, ask=0.87, option_type=OptionType.CALL)
    long_quote.strike = 25.0

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = await om.execute_credit_spread_entry(
            signal=signal,
            contracts=8,
            short_quote=short_quote,
            long_quote=long_quote,
            spread_width=5.0,
        )

    assert result.success is True
    assert result.trade_id == 208
    assert result.fill_price == pytest.approx(0.73)
    assert recorded_entries[0]["fill_price"] == pytest.approx(0.73)
    assert signal.fingerprint["credit_spread_net_credit"] == pytest.approx(0.73)
    assert signal.fingerprint["credit_spread_raw_fill_price"] == pytest.approx(-0.73)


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
    monkeypatch.setattr(broker, "get_option_chain", AsyncMock(return_value=[]))
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(
        om_mod,
        "alpaca_conn",
        SimpleNamespace(wait_for_fill=fake_wait_for_fill, get_order=fake_get_order),
    )
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_record_trade_entry", fake_record_trade_entry)

    signal = _make_signal(direction=Direction.LONG)
    # bid=1.02, ask=1.10 → spread_pct=7.5% (PASSIVE zone, above 6% retry cap)
    quote = _make_option_quote(bid=1.02, ask=1.10, option_type=OptionType.CALL)

    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = await om.execute_option_entry(signal, 2, quote)

    assert result.success is True
    assert result.contracts == 1
    assert result.filled_qty == 1
    assert result.requested_qty == 2
    assert result.reason == "partial_fill_timeout"
    # Wide spread (7.5%) → initial order is a passive limit, not a market order.
    # Partial fill fires before the market retry check, so only one placement.
    assert [p["order_type"] for p in placements] == ["limit"]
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
    monkeypatch.setattr(broker, "get_option_chain", AsyncMock(return_value=[]))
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


@pytest.mark.asyncio
async def test_execute_option_exit_urgent_uses_immediate_market_path(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    finalizations: list[dict[str, object]] = []

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id="exit-1")

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert order_id == "exit-1"
        return True, 6.05

    async def fake_publish(*args, **kwargs):
        return None

    async def fake_create_exit_attempt(**kwargs):
        return 41

    async def fake_finalize_exit_attempt(*args, **kwargs):
        finalizations.append(kwargs)
        return None

    async def fake_record_fill(**kwargs):
        return None

    monkeypatch.setattr(broker, "get_option_chain", lambda ticker: [])
    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om_mod.fill_tracker, "record_fill", fake_record_fill)
    monkeypatch.setattr(om, "_record_trade_exit", AsyncMock(return_value=True))
    monkeypatch.setattr(om, "_create_exit_attempt", fake_create_exit_attempt)
    monkeypatch.setattr(om, "_finalize_exit_attempt", fake_finalize_exit_attempt)
    monkeypatch.setattr(om_mod.db, "fetchrow", AsyncMock(return_value=_make_open_trade_row()))

    result = await om.execute_option_exit(17, contracts=2, reason="stop_loss", is_partial=False)

    assert result.success is True
    assert placements[0]["order_type"] == "market"
    assert placements[0]["limit_price"] is None
    assert placements[0]["position_intent"] == "sell_to_close"
    assert result.action_taken == "market"
    assert finalizations[-1]["payload_extra"]["exit_mode"] == "urgent_risk_exit"
    assert finalizations[-1]["payload_extra"]["final_execution_path"] == "market"


@pytest.mark.asyncio
async def test_execute_option_exit_thesis_failure_uses_immediate_market_path(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    finalizations: list[dict[str, object]] = []

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id="exit-thesis-1")

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert order_id == "exit-thesis-1"
        return True, 5.88

    async def fake_publish(*args, **kwargs):
        return None

    async def fake_create_exit_attempt(**kwargs):
        return 43

    async def fake_finalize_exit_attempt(*args, **kwargs):
        finalizations.append(kwargs)
        return None

    async def fake_record_fill(**kwargs):
        return None

    monkeypatch.setattr(broker, "get_option_chain", lambda ticker: [])
    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om_mod.fill_tracker, "record_fill", fake_record_fill)
    monkeypatch.setattr(om, "_record_trade_exit", AsyncMock(return_value=True))
    monkeypatch.setattr(om, "_create_exit_attempt", fake_create_exit_attempt)
    monkeypatch.setattr(om, "_finalize_exit_attempt", fake_finalize_exit_attempt)
    monkeypatch.setattr(om_mod.db, "fetchrow", AsyncMock(return_value=_make_open_trade_row()))

    result = await om.execute_option_exit(
        19,
        contracts=2,
        reason="thesis_failed_breakout",
        is_partial=False,
    )

    assert result.success is True
    assert placements[0]["order_type"] == "market"
    assert placements[0]["limit_price"] is None
    assert result.action_taken == "market"
    assert finalizations[-1]["payload_extra"]["exit_mode"] == "urgent_risk_exit"


@pytest.mark.asyncio
async def test_execute_option_exit_normal_uses_marketable_limit_for_tight_spread(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    finalizations: list[dict[str, object]] = []
    snapshot = _make_option_snapshot(bid=6.45, ask=6.55)

    async def fake_get_option_chain(ticker):
        return [snapshot]

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id="exit-2")

    async def fake_wait_for_fill(order_id, timeout_sec):
        return True, 6.45

    async def fake_publish(*args, **kwargs):
        return None

    async def fake_create_exit_attempt(**kwargs):
        return 42

    async def fake_finalize_exit_attempt(*args, **kwargs):
        finalizations.append(kwargs)
        return None

    async def fake_record_fill(**kwargs):
        return None

    monkeypatch.setattr(broker, "get_option_chain", fake_get_option_chain)
    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om_mod.fill_tracker, "record_fill", fake_record_fill)
    monkeypatch.setattr(om, "_record_trade_exit", AsyncMock(return_value=True))
    monkeypatch.setattr(om, "_create_exit_attempt", fake_create_exit_attempt)
    monkeypatch.setattr(om, "_finalize_exit_attempt", fake_finalize_exit_attempt)
    monkeypatch.setattr(om_mod.db, "fetchrow", AsyncMock(return_value=_make_open_trade_row()))

    result = await om.execute_option_exit(18, contracts=2, reason="time_stop", is_partial=False)

    assert result.success is True
    assert placements[0]["order_type"] == "limit"
    assert placements[0]["limit_price"] == 6.45
    assert result.action_taken == "marketable_limit"
    assert finalizations[-1]["payload_extra"]["exit_mode"] == "normal_exit"
    assert finalizations[-1]["payload_extra"]["spread_bucket"] == "tight"
    assert finalizations[-1]["payload_extra"]["escalated"] is False


@pytest.mark.asyncio
async def test_execute_option_exit_profit_harvest_passive_first_then_escalates(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    cancellations: list[str] = []
    finalizations: list[dict[str, object]] = []
    snapshots = [
        [_make_option_snapshot(bid=6.40, ask=6.60)],
        [_make_option_snapshot(bid=6.38, ask=6.62)],
    ]
    fill_results = [(False, 0.0), (True, 6.39)]

    async def fake_get_option_chain(ticker):
        return snapshots.pop(0)

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id=f"exit-{len(placements)}")

    async def fake_cancel_order(order_id):
        cancellations.append(order_id)
        return True

    async def fake_wait_for_fill(order_id, timeout_sec):
        return fill_results.pop(0)

    async def fake_publish(*args, **kwargs):
        return None

    async def fake_create_exit_attempt(**kwargs):
        return 43

    async def fake_finalize_exit_attempt(*args, **kwargs):
        finalizations.append(kwargs)
        return None

    async def fake_record_fill(**kwargs):
        return None

    monkeypatch.setattr(broker, "get_option_chain", fake_get_option_chain)
    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(broker, "cancel_order", fake_cancel_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om_mod.fill_tracker, "record_fill", fake_record_fill)
    monkeypatch.setattr(om, "_record_partial_exit", AsyncMock(return_value=True))
    monkeypatch.setattr(om, "_create_exit_attempt", fake_create_exit_attempt)
    monkeypatch.setattr(om, "_finalize_exit_attempt", fake_finalize_exit_attempt)
    monkeypatch.setattr(om_mod.db, "fetchrow", AsyncMock(return_value=_make_open_trade_row()))

    with _temporary_option_exit_settings(
        allow_profit_harvest_passive=True,
        max_exit_retries=2,
        passive_timeout_sec=3,
        passive_retry_timeout_sec=2,
    ):
        result = await om.execute_option_exit(
            19,
            contracts=3,
            reason="profit_trim_1",
            is_partial=True,
        )

    assert result.success is True
    assert [placement["limit_price"] for placement in placements] == [6.50, 6.38]
    assert [placement["order_type"] for placement in placements] == ["limit", "limit"]
    assert cancellations == ["exit-1"]
    assert result.action_taken == "passive_limit->marketable_limit"
    assert finalizations[-1]["payload_extra"]["exit_mode"] == "profit_harvest_exit"
    assert finalizations[-1]["payload_extra"]["escalated"] is True
    assert finalizations[-1]["payload_extra"]["retry_count"] == 1


@pytest.mark.asyncio
async def test_execute_option_exit_profit_harvest_reuses_last_quote_when_refresh_fails(
    monkeypatch,
):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    cancellations: list[str] = []
    finalizations: list[dict[str, object]] = []
    snapshots = [
        [_make_option_snapshot(bid=6.40, ask=6.60)],
        [],
    ]
    fill_results = [(False, 0.0), (True, 6.40)]

    async def fake_get_option_chain(ticker):
        return snapshots.pop(0)

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id=f"exit-{len(placements)}")

    async def fake_cancel_order(order_id):
        cancellations.append(order_id)
        return True

    async def fake_wait_for_fill(order_id, timeout_sec):
        return fill_results.pop(0)

    async def fake_publish(*args, **kwargs):
        return None

    async def fake_create_exit_attempt(**kwargs):
        return 430

    async def fake_finalize_exit_attempt(*args, **kwargs):
        finalizations.append(kwargs)
        return None

    async def fake_record_fill(**kwargs):
        return None

    monkeypatch.setattr(broker, "get_option_chain", fake_get_option_chain)
    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(broker, "cancel_order", fake_cancel_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om_mod.fill_tracker, "record_fill", fake_record_fill)
    monkeypatch.setattr(om, "_record_trade_exit", AsyncMock(return_value=True))
    monkeypatch.setattr(om, "_create_exit_attempt", fake_create_exit_attempt)
    monkeypatch.setattr(om, "_finalize_exit_attempt", fake_finalize_exit_attempt)
    monkeypatch.setattr(om_mod.db, "fetchrow", AsyncMock(return_value=_make_open_trade_row()))

    with _temporary_option_exit_settings(
        allow_profit_harvest_passive=True,
        max_exit_retries=2,
        passive_timeout_sec=3,
        passive_retry_timeout_sec=2,
    ):
        result = await om.execute_option_exit(
            190,
            contracts=2,
            reason="post_trim_giveback",
            is_partial=False,
        )

    assert result.success is True
    assert [placement["limit_price"] for placement in placements] == [6.50, 6.40]
    assert [placement["order_type"] for placement in placements] == ["limit", "limit"]
    assert cancellations == ["exit-1"]
    assert result.action_taken == "passive_limit->marketable_limit"
    assert finalizations[-1]["payload_extra"]["exit_mode"] == "profit_harvest_exit"
    assert finalizations[-1]["payload_extra"]["escalated"] is True
    assert finalizations[-1]["payload_extra"]["retry_count"] == 1


@pytest.mark.asyncio
async def test_execute_option_exit_non_urgent_skips_when_quote_cannot_be_refreshed(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    finalizations: list[dict[str, object]] = []

    async def fake_get_option_chain(ticker):
        return []

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id="should-not-place")

    async def fake_publish(*args, **kwargs):
        return None

    async def fake_create_exit_attempt(**kwargs):
        return 44

    async def fake_finalize_exit_attempt(*args, **kwargs):
        finalizations.append(kwargs)
        return None

    monkeypatch.setattr(broker, "get_option_chain", fake_get_option_chain)
    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_create_exit_attempt", fake_create_exit_attempt)
    monkeypatch.setattr(om, "_finalize_exit_attempt", fake_finalize_exit_attempt)
    monkeypatch.setattr(om_mod.db, "fetchrow", AsyncMock(return_value=_make_open_trade_row()))

    result = await om.execute_option_exit(20, contracts=2, reason="time_stop", is_partial=False)

    assert result.success is False
    assert placements == []
    assert "no fresh option quote" in result.reason
    assert finalizations[-1]["payload_extra"]["final_execution_path"] == "quote_refresh_failed"


@pytest.mark.asyncio
async def test_execute_option_exit_non_urgent_skips_when_quote_is_stale(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    finalizations: list[dict[str, object]] = []
    stale_snapshot = _make_option_snapshot(bid=6.40, ask=6.60)
    stale_snapshot.timestamp = datetime.now(UTC) - timedelta(seconds=15)

    async def fake_get_option_chain(ticker):
        return [stale_snapshot]

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id="should-not-place")

    async def fake_publish(*args, **kwargs):
        return None

    async def fake_create_exit_attempt(**kwargs):
        return 45

    async def fake_finalize_exit_attempt(*args, **kwargs):
        finalizations.append(kwargs)
        return None

    monkeypatch.setattr(broker, "get_option_chain", fake_get_option_chain)
    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om, "_create_exit_attempt", fake_create_exit_attempt)
    monkeypatch.setattr(om, "_finalize_exit_attempt", fake_finalize_exit_attempt)
    monkeypatch.setattr(om_mod.db, "fetchrow", AsyncMock(return_value=_make_open_trade_row()))

    with _temporary_option_exit_settings(stale_quote_max_age_sec=1.0):
        result = await om.execute_option_exit(
            21,
            contracts=2,
            reason="time_stop",
            is_partial=False,
        )

    assert result.success is False
    assert placements == []
    assert "no fresh option quote" in result.reason
    assert finalizations[-1]["payload_extra"]["final_execution_path"] == "quote_refresh_failed"


@pytest.mark.asyncio
async def test_execute_option_exit_profit_harvest_allows_stale_live_quote(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    finalizations: list[dict[str, object]] = []
    stale_snapshot = _make_option_snapshot(bid=6.40, ask=6.60)
    stale_snapshot.timestamp = datetime.now(UTC) - timedelta(seconds=20)

    async def fake_get_option_chain(ticker):
        return [stale_snapshot]

    async def fake_place_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id="profit-stale-1")

    async def fake_wait_for_fill(order_id, timeout_sec):
        return True, 6.40

    async def fake_publish(*args, **kwargs):
        return None

    async def fake_create_exit_attempt(**kwargs):
        return 46

    async def fake_finalize_exit_attempt(*args, **kwargs):
        finalizations.append(kwargs)
        return None

    async def fake_record_fill(**kwargs):
        return None

    monkeypatch.setattr(broker, "get_option_chain", fake_get_option_chain)
    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(om_mod.fill_tracker, "record_fill", fake_record_fill)
    monkeypatch.setattr(om, "_record_partial_exit", AsyncMock(return_value=True))
    monkeypatch.setattr(om, "_create_exit_attempt", fake_create_exit_attempt)
    monkeypatch.setattr(om, "_finalize_exit_attempt", fake_finalize_exit_attempt)
    monkeypatch.setattr(om_mod.db, "fetchrow", AsyncMock(return_value=_make_open_trade_row()))

    with _temporary_option_exit_settings(stale_quote_max_age_sec=1.0):
        result = await om.execute_option_exit(
            22,
            contracts=2,
            reason="profit_trim_1",
            is_partial=True,
        )

    assert result.success is True
    assert placements[0]["order_type"] == "limit"
    assert placements[0]["limit_price"] == 6.40
    assert result.action_taken == "marketable_limit"
    assert finalizations[-1]["payload_extra"]["quote_freshness"] == "stale"
    assert finalizations[-1]["payload_extra"]["exit_mode"] == "profit_harvest_exit"


@pytest.mark.asyncio
async def test_execute_credit_spread_exit_accepts_string_fingerprint(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    placements: list[dict[str, object]] = []
    db_updates: list[tuple[object, ...]] = []

    async def fake_place_multi_leg_option_order(**kwargs):
        placements.append(dict(kwargs))
        return SimpleNamespace(order_id="mleg-exit-1", filled_avg_price=3.15)

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert timeout_sec == 30
        assert order_id == "mleg-exit-1"
        return True, 3.15

    async def fake_db_execute(*args):
        db_updates.append(args)
        return "UPDATE 1"

    trade_row = {
        "instrument_id": 1,
        "ticker": "NKTR",
        "option_type": "put",
        "strike": 105.0,
        "expiry": date(2026, 5, 15),
        "entry_price": 0.40,
        "contracts": 8,
        "fingerprint": json.dumps(
            {
                "is_credit_spread": True,
                "credit_spread_right": "P",
                "credit_spread_short_strike": 105.0,
                "credit_spread_long_strike": 100.0,
            }
        ),
    }

    broker_positions = [
        BrokerPosition(
            symbol="NKTR260515P00105000",
            qty=-8,
            avg_entry_price=0.40,
            market_value=-8400.0,
            unrealized_pl=-8080.0,
            unrealized_plpc=-25.25,
            asset_class="option",
        ),
        BrokerPosition(
            symbol="NKTR260515P00100000",
            qty=8,
            avg_entry_price=5.3,
            market_value=4720.0,
            unrealized_pl=480.0,
            unrealized_plpc=0.11321,
            asset_class="option",
        ),
    ]

    monkeypatch.setattr(broker, "get_positions", AsyncMock(return_value=broker_positions))
    monkeypatch.setattr(broker, "place_multi_leg_option_order", fake_place_multi_leg_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.db, "fetchrow", AsyncMock(return_value=trade_row))
    monkeypatch.setattr(om_mod.db, "execute", fake_db_execute)

    result = await om.execute_credit_spread_exit(
        trade_id=42,
        contracts=8,
        reason="credit_spread_stop_loss",
    )

    assert result.success is True
    assert result.action_taken == "credit_spread_exit"
    assert placements[0]["underlying"] == "NKTR"
    assert placements[0]["legs"][0]["strike"] == 105.0
    assert placements[0]["legs"][0]["position_intent"] == "buy_to_close"
    assert placements[0]["legs"][1]["strike"] == 100.0
    assert placements[0]["legs"][1]["position_intent"] == "sell_to_close"
    assert result.fill_price == pytest.approx(3.15)
    assert db_updates
    assert db_updates[0][1] == pytest.approx(3.15)
    assert db_updates[0][2] == pytest.approx(-2200.0)
    assert db_updates[0][3] == "credit_spread_stop_loss"
    assert db_updates[0][4] == 42


@pytest.mark.asyncio
async def test_execute_credit_spread_exit_recovers_when_only_long_leg_remains(monkeypatch):
    import execution.order_manager as om_mod

    om = OrderManager()
    broker = AlpacaBroker()
    single_leg_orders: list[dict[str, object]] = []
    db_updates: list[tuple[object, ...]] = []

    async def fake_place_option_order(**kwargs):
        single_leg_orders.append(dict(kwargs))
        return SimpleNamespace(order_id="recover-1", filled_avg_price=0.25)

    async def fake_wait_for_fill(order_id, timeout_sec):
        assert order_id == "recover-1"
        assert timeout_sec == 30
        return True, 0.25

    async def fake_db_execute(*args):
        db_updates.append(args)
        return "UPDATE 1"

    async def fake_recent_orders(limit=200):
        assert limit == 200
        return [
            {
                "symbol": "NKTR260515P00105000",
                "position_intent": "buy_to_close",
                "status": "filled",
                "filled_avg_price": "10.5",
            }
        ]

    trade_row = {
        "instrument_id": 1,
        "ticker": "NKTR",
        "option_type": "put",
        "strike": 105.0,
        "expiry": date(2026, 5, 15),
        "entry_price": 0.40,
        "contracts": 8,
        "fingerprint": json.dumps(
            {
                "is_credit_spread": True,
                "credit_spread_right": "P",
                "credit_spread_short_strike": 105.0,
                "credit_spread_long_strike": 100.0,
            }
        ),
    }

    broker_positions = [
        BrokerPosition(
            symbol="NKTR260515P00100000",
            qty=8,
            avg_entry_price=5.3,
            market_value=4720.0,
            unrealized_pl=480.0,
            unrealized_plpc=0.11321,
            asset_class="option",
        )
    ]

    monkeypatch.setattr(broker, "get_positions", AsyncMock(return_value=broker_positions))
    monkeypatch.setattr(broker, "place_option_order", fake_place_option_order)
    monkeypatch.setattr(om_mod, "execution_broker", broker)
    monkeypatch.setattr(om_mod, "alpaca_conn", SimpleNamespace(wait_for_fill=fake_wait_for_fill))
    monkeypatch.setattr(om_mod.db, "fetchrow", AsyncMock(return_value=trade_row))
    monkeypatch.setattr(om_mod.db, "execute", fake_db_execute)
    monkeypatch.setattr(om, "_recent_alpaca_orders", fake_recent_orders)

    result = await om.execute_credit_spread_exit(
        trade_id=42,
        contracts=8,
        reason="credit_spread_stop_loss",
    )

    assert result.success is True
    assert result.action_taken == "credit_spread_exit_recovery"
    assert single_leg_orders[0]["symbol"] == "NKTR"
    assert single_leg_orders[0]["strike"] == 100.0
    assert single_leg_orders[0]["side"] == "sell"
    assert single_leg_orders[0]["position_intent"] == "sell_to_close"
    assert result.fill_price == pytest.approx(10.25)
    assert db_updates
    assert db_updates[0][1] == pytest.approx(10.25)
    assert db_updates[0][2] == pytest.approx(-7880.0)


# ---------------------------------------------------------------------------
# Market-retry spread cap tests
# ---------------------------------------------------------------------------


def test_market_retry_allowed_for_narrow_spread_passive_limit():
    om = OrderManager()
    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = om._should_retry_alpaca_option_entry_as_market(
            action=OrderAction.PASSIVE_LIMIT,
            spread_pct=0.05,
        )
    assert result is True


def test_market_retry_blocked_for_wide_spread():
    # Spread of 0.07 (7%) exceeds _PASSIVE_RETRY_MARKET_MAX_SPREAD_PCT (0.06).
    # A wide-spread passive limit that didn't fill should not chase with a market order.
    om = OrderManager()
    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = om._should_retry_alpaca_option_entry_as_market(
            action=OrderAction.PASSIVE_LIMIT,
            spread_pct=0.07,
        )
    assert result is False


def test_market_retry_blocked_at_boundary_spread():
    # Exactly at threshold (0.06) should still be allowed (<=).
    om = OrderManager()
    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        at_threshold = om._should_retry_alpaca_option_entry_as_market(
            action=OrderAction.PASSIVE_LIMIT,
            spread_pct=0.06,
        )
        above_threshold = om._should_retry_alpaca_option_entry_as_market(
            action=OrderAction.PASSIVE_LIMIT,
            spread_pct=0.061,
        )
    assert at_threshold is True
    assert above_threshold is False


def test_market_retry_blocked_for_stable_mode():
    om = OrderManager()
    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="stable"):
        result = om._should_retry_alpaca_option_entry_as_market(
            action=OrderAction.PASSIVE_LIMIT,
            spread_pct=0.03,
        )
    assert result is False


def test_market_retry_blocked_for_marketable_limit_action():
    # Only PASSIVE_LIMIT entries are eligible for market retry.
    om = OrderManager()
    with _temporary_trade_settings(mode="paper", trade_mode="options", options_mode="aggressive"):
        result = om._should_retry_alpaca_option_entry_as_market(
            action=OrderAction.MARKETABLE_LIMIT,
            spread_pct=0.03,
        )
    assert result is False


# =====================================================================
# EOD market-order fallback for failed profit-harvest exits
# (PR motivated by INTC trade_id=49 on 2026-04-29)
# =====================================================================


def _build_attempts_at(
    om,
    *,
    exit_mode,
    spread_bucket,
    et_hour,
    et_minute,
    eod_window=30,
    allow_passive=True,
    max_retries=2,
):
    """Helper: invoke _build_option_exit_attempts with a frozen ET 'now'.

    Uses a 2026-04-30 (Thursday) date so trading-day logic is normal —
    avoids weekend / holiday quirks in the clock module.
    """
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    now_et = datetime(2026, 4, 30, et_hour, et_minute, 0, tzinfo=et)
    cfg = settings.option_exit_execution
    orig_window = cfg.profit_harvest_eod_market_fallback_minutes_to_close
    orig_passive = cfg.allow_profit_harvest_passive
    orig_retries = cfg.max_exit_retries
    cfg.profit_harvest_eod_market_fallback_minutes_to_close = eod_window
    cfg.allow_profit_harvest_passive = allow_passive
    cfg.max_exit_retries = max_retries
    try:
        return om._build_option_exit_attempts(
            exit_mode=exit_mode,
            spread_bucket=spread_bucket,
            now=now_et,
        )
    finally:
        cfg.profit_harvest_eod_market_fallback_minutes_to_close = orig_window
        cfg.allow_profit_harvest_passive = orig_passive
        cfg.max_exit_retries = orig_retries


def test_eod_market_fallback_appended_in_window():
    """profit_harvest_exit at 15:35 ET (25 min to 16:00 close) → market_eod_fallback last."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="profit_harvest_exit",
        spread_bucket="tight",
        et_hour=15,
        et_minute=35,
    )
    assert attempts[-1].order_type == "market"
    assert attempts[-1].path_label == "market_eod_fallback"
    # The two limit attempts (passive_limit + marketable_limit retry) come first.
    assert len(attempts) == 3
    assert attempts[0].path_label == "passive_limit"
    assert attempts[1].path_label == "marketable_limit"


def test_eod_market_fallback_not_appended_mid_day():
    """profit_harvest_exit at 12:00 ET (240 min to close) → no market fallback."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="profit_harvest_exit",
        spread_bucket="tight",
        et_hour=12,
        et_minute=0,
    )
    # No market-order attempt — existing behavior preserved.
    assert all(a.order_type == "limit" for a in attempts)
    assert all("eod" not in (a.path_label or "") for a in attempts)


def test_eod_fallback_just_outside_window():
    """At 15:00 ET (60 min to close) with default eod_window=30 → no fallback."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="profit_harvest_exit",
        spread_bucket="tight",
        et_hour=15,
        et_minute=0,
        eod_window=30,
    )
    assert all(a.order_type == "limit" for a in attempts)


def test_eod_fallback_at_boundary_inclusive():
    """At 15:30 ET (exactly 30 min to close) with eod_window=30 → fallback fires (inclusive)."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="profit_harvest_exit",
        spread_bucket="tight",
        et_hour=15,
        et_minute=30,
        eod_window=30,
    )
    assert attempts[-1].path_label == "market_eod_fallback"


def test_eod_fallback_after_market_close_does_not_fire():
    """At 16:30 ET (market closed) → minutes_until_close returns -1 → no fallback."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="profit_harvest_exit",
        spread_bucket="tight",
        et_hour=16,
        et_minute=30,
    )
    # No market-order attempt because clock signals market is closed.
    assert all(a.order_type == "limit" for a in attempts)


def test_eod_fallback_disabled_when_window_is_zero():
    """eod_window=0 disables the fallback even at 15:35 ET (would otherwise fire)."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="profit_harvest_exit",
        spread_bucket="tight",
        et_hour=15,
        et_minute=35,
        eod_window=0,
    )
    assert all(a.order_type == "limit" for a in attempts)


def test_eod_fallback_does_not_affect_urgent_risk_exit():
    """urgent_risk_exit always returns one market attempt — EOD branching MUST NOT touch it."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="urgent_risk_exit",
        spread_bucket="tight",
        et_hour=15,
        et_minute=35,
    )
    assert len(attempts) == 1
    assert attempts[0].order_type == "market"
    assert attempts[0].path_label == "market"  # plain "market", not "market_eod_fallback"


def test_eod_fallback_does_not_affect_normal_exit_at_eod():
    """normal_exit ladder already has its own market fallback. EOD branching MUST NOT add a second."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="normal_exit",
        spread_bucket="medium",
        et_hour=15,
        et_minute=35,
    )
    market_paths = [a.path_label for a in attempts if a.order_type == "market"]
    # Exactly one market — the existing normal_exit market, NOT a duplicate "market_eod_fallback".
    assert market_paths == ["market"], f"Expected one 'market' path, got {market_paths}"


def test_eod_fallback_works_when_passive_disabled():
    """allow_profit_harvest_passive=False + EOD → fallback still appended after marketable_touch."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="profit_harvest_exit",
        spread_bucket="tight",
        et_hour=15,
        et_minute=35,
        allow_passive=False,
    )
    assert attempts[0].price_style == "marketable_touch"
    assert attempts[-1].path_label == "market_eod_fallback"
    assert attempts[-1].order_type == "market"


def test_eod_fallback_works_when_no_retries():
    """max_exit_retries=0 + EOD → only one limit attempt, then fallback (no marketable_limit retry)."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="profit_harvest_exit",
        spread_bucket="tight",
        et_hour=15,
        et_minute=35,
        max_retries=0,
    )
    assert len(attempts) == 2
    assert attempts[0].order_type == "limit"
    assert attempts[1].path_label == "market_eod_fallback"


def test_eod_fallback_skipped_on_weekend_clock_returns_negative():
    """Weekend (no minutes_until_close) → fallback skipped gracefully."""
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    saturday_15_35 = datetime(2026, 4, 25, 15, 35, 0, tzinfo=et)  # Saturday
    om = OrderManager()
    cfg = settings.option_exit_execution
    orig = cfg.profit_harvest_eod_market_fallback_minutes_to_close
    cfg.profit_harvest_eod_market_fallback_minutes_to_close = 30
    try:
        attempts = om._build_option_exit_attempts(
            exit_mode="profit_harvest_exit",
            spread_bucket="tight",
            now=saturday_15_35,
        )
    finally:
        cfg.profit_harvest_eod_market_fallback_minutes_to_close = orig
    # Weekend → minutes_until_close returns -1 → no fallback.
    assert all(a.order_type == "limit" for a in attempts)


def test_eod_fallback_uses_marketable_timeout():
    """Market fallback uses cfg.marketable_timeout_sec (not passive_retry which can be longer)."""
    om = OrderManager()
    attempts = _build_attempts_at(
        om,
        exit_mode="profit_harvest_exit",
        spread_bucket="tight",
        et_hour=15,
        et_minute=35,
    )
    market = next(a for a in attempts if a.path_label == "market_eod_fallback")
    assert market.timeout_sec == settings.option_exit_execution.marketable_timeout_sec


def test_production_call_without_now_uses_live_clock_no_error():
    """Calling builder without `now` (production path) must not raise even if clock is in unusual state."""
    om = OrderManager()
    # No `now` argument — exercises the live-clock branch.
    attempts = om._build_option_exit_attempts(
        exit_mode="profit_harvest_exit",
        spread_bucket="tight",
    )
    # Should always produce a non-empty list of limit attempts at minimum.
    assert len(attempts) >= 1
    assert all(isinstance(a.timeout_sec, int) for a in attempts)
