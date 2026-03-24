from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from config.settings import settings
from core.models import Direction, OptionQuote, OptionType, Regime, Signal
from execution.models import ExecutionIntent
from execution.order_manager import OrderResult
from execution.service import ExecutionService


def _make_signal() -> Signal:
    return Signal(
        instrument_id=1,
        ticker="XOM",
        direction=Direction.LONG,
        option_type=OptionType.CALL,
        strike=158.0,
        expiry=date(2026, 3, 27),
        dte=8,
        ml_confidence=0.72,
        confirming_indicators=["rsi_14", "adx_14"],
        expected_return=0.10,
        risk_score=0.4,
        execution_cost=0.03,
        alpha_score=0.7,
        regime=Regime.HIGH_VOL,
        fingerprint={"setup": "unit-test"},
        signal_time=datetime.now(timezone.utc),
    )


def _make_option_quote() -> OptionQuote:
    return OptionQuote(
        instrument_id=1,
        ticker="XOM",
        snapshot_time=datetime.now(timezone.utc),
        expiry=date(2026, 3, 27),
        strike=157.5,
        option_type=OptionType.CALL,
        bid=3.10,
        ask=3.12,
        mid=3.11,
        volume=400,
        open_interest=1200,
        delta=0.46,
        underlying_price=157.04,
    )


@pytest.mark.asyncio
async def test_insert_attempt_payload_includes_strategy_and_contract_context(monkeypatch):
    svc = ExecutionService()
    captured = {}

    async def fake_fetchval(query, *args):
        captured["query"] = query
        captured["args"] = args
        return 11

    monkeypatch.setattr("execution.service.db.fetchval", fake_fetchval)

    original_mode = settings.mode
    original_trade_mode = settings.trade_mode
    original_options_mode = settings.options.options_mode
    settings.mode = "paper"
    settings.trade_mode = "options"
    settings.options.options_mode = "aggressive"
    try:
        attempt_id = await svc._insert_attempt(
            ExecutionIntent(
                signal=_make_signal(),
                asset_class="option",
                quantity=2,
                current_price=157.04,
                option_quote=_make_option_quote(),
                risk_budget=970.0,
                ai_conviction=72,
                allocation_reason="ranked",
                leg="entry_1",
            )
        )
    finally:
        settings.mode = original_mode
        settings.trade_mode = original_trade_mode
        settings.options.options_mode = original_options_mode

    assert attempt_id == 11
    payload = json.loads(captured["args"][6])
    assert payload["trade_mode"] == "options"
    assert payload["options_mode"] == "aggressive"
    assert payload["regime"] == "high_vol"
    assert payload["ml_confidence"] == 0.72
    assert payload["quote"]["strike"] == 157.5
    assert payload["quote"]["delta"] == 0.46
    assert payload["quote"]["spread_pct"] == pytest.approx((3.12 - 3.10) / 3.11)


@pytest.mark.asyncio
async def test_finalize_attempt_merges_result_context_into_payload(monkeypatch):
    svc = ExecutionService()
    captured = {}

    async def fake_execute(query, *args):
        captured["query"] = query
        captured["args"] = args
        return "UPDATE 1"

    monkeypatch.setattr("execution.service.db.execute", fake_execute)

    result = OrderResult(
        success=True,
        trade_id=3,
        fill_price=2.22,
        contracts=2,
        slippage=0.07,
        action_taken="marketable_limit",
        reason="filled",
        broker_order_id="abc123",
        requested_qty=2,
        filled_qty=2,
    )

    await svc._finalize_attempt(99, result)

    payload = json.loads(captured["args"][6])
    assert payload["action_taken"] == "marketable_limit"
    assert payload["result_reason"] == "filled"
    assert payload["requested_qty"] == 2
    assert payload["filled_qty"] == 2
    assert payload["slippage"] == 0.07
    assert payload["success"] is True
