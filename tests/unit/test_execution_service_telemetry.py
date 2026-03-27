from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from config.settings import settings
from core.models import (
    Direction,
    OptionExposure,
    OptionQuote,
    OptionType,
    PortfolioGreekSnapshot,
    Regime,
    Signal,
)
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
        signal_time=datetime.now(UTC),
    )


def _make_option_quote() -> OptionQuote:
    return OptionQuote(
        instrument_id=1,
        ticker="XOM",
        snapshot_time=datetime.now(UTC),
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


def _make_candidate_exposure() -> OptionExposure:
    return OptionExposure(
        ticker="XOM",
        expiry=date(2026, 3, 27),
        contracts=2,
        entry_price=3.12,
        underlying_price=157.04,
        signed_delta=92.0,
        signed_gamma=4.0,
        signed_theta=-16.0,
        signed_vega=24.0,
        gross_premium=624.0,
        dollar_gamma_1pct=6.2816,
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
        signal = _make_signal()
        signal.fingerprint.update(
            {
                "setup_type": "impulse",
                "bars_since_event": 0,
                "htf_bias_aligned": True,
                "preferred_dte_min": 7,
                "preferred_dte_max": 12,
                "theta_burden": 0.22,
                "spread_tax": 0.03,
                "iv_richness_soft_penalty": 0.18,
                "premium_to_move_ratio": 1.7,
                "dte_preference_penalty": 0.10,
                "ev_proxy": 42.0,
                "ev_proxy_ratio": 0.13,
            }
        )
        attempt_id = await svc._insert_attempt(
            ExecutionIntent(
                signal=signal,
                asset_class="option",
                quantity=2,
                current_price=157.04,
                option_quote=_make_option_quote(),
                risk_budget=970.0,
                ai_conviction=72,
                allocation_reason="ranked",
                leg="entry_1",
                portfolio_greek_snapshot=PortfolioGreekSnapshot(
                    net_delta=140.0,
                    gross_delta=180.0,
                    gross_premium=2200.0,
                ),
                candidate_option_exposure=_make_candidate_exposure(),
                post_trade_portfolio_greek_snapshot=PortfolioGreekSnapshot(
                    net_delta=232.0,
                    gross_delta=272.0,
                    gross_premium=2824.0,
                ),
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
    assert payload["signal_context"]["setup_type"] == "impulse"
    assert payload["signal_context"]["preferred_dte_min"] == 7
    assert payload["quote"]["strike"] == 157.5
    assert payload["quote"]["delta"] == 0.46
    assert payload["quote"]["spread_pct"] == pytest.approx((3.12 - 3.10) / 3.11)
    assert payload["portfolio_greek_snapshot"]["gross_premium"] == 2200.0
    assert payload["candidate_option_exposure"]["gross_premium"] == 624.0
    assert payload["post_trade_portfolio_greek_snapshot"]["net_delta"] == 232.0
    assert payload["option_economics"]["theta_burden"] == 0.22
    assert payload["option_economics"]["dte_preference_penalty"] == 0.10
    assert payload["option_economics"]["ev_proxy"] == 42.0


@pytest.mark.asyncio
async def test_insert_attempt_payload_keeps_stock_path_unchanged(monkeypatch):
    svc = ExecutionService()
    captured = {}

    async def fake_fetchval(query, *args):
        captured["query"] = query
        captured["args"] = args
        return 21

    monkeypatch.setattr("execution.service.db.fetchval", fake_fetchval)

    signal = _make_signal()
    attempt_id = await svc._insert_attempt(
        ExecutionIntent(
            signal=signal,
            asset_class="stock",
            quantity=25,
            current_price=157.04,
            risk_budget=1000.0,
            ai_conviction=70,
            allocation_reason="stock-check",
            leg="stock_entry",
        )
    )

    assert attempt_id == 21
    payload = json.loads(captured["args"][6])
    assert payload["option_type"] == "call"
    assert payload["allocation_reason"] == "stock-check"
    assert "quote" not in payload
    assert "option_economics" not in payload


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
