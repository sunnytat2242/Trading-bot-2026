"""Tests for execution/service.py — pure helper functions.

Covers: _json_default, _serialize_dataclass, ExecutionService._build_attempt_payload.

The async execute() path (DB + order_manager) is left to integration tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.models import Direction, OptionType, Regime
from execution.models import StructuredExecutionLegPlan, StructuredExecutionPlan
from execution.order_manager import OrderResult
from execution.service import (
    ExecutionService,
    _json_default,
    _serialize_dataclass,
)

# ---------------------------------------------------------------------------
# _json_default
# ---------------------------------------------------------------------------


class TestJsonDefault:
    def test_decimal_converted_to_float(self):
        result = _json_default(Decimal("3.14"))
        assert result == pytest.approx(3.14)
        assert isinstance(result, float)

    def test_date_converted_to_iso_string(self):
        result = _json_default(date(2026, 3, 27))
        assert result == "2026-03-27"
        assert isinstance(result, str)

    def test_datetime_converted_to_iso_string(self):
        dt = datetime(2026, 3, 27, 9, 30, 0, tzinfo=UTC)
        result = _json_default(dt)
        assert "2026-03-27" in result
        assert "09:30:00" in result

    def test_plain_string_returned_unchanged(self):
        assert _json_default("hello") == "hello"

    def test_integer_returned_unchanged(self):
        assert _json_default(42) == 42

    def test_none_returned_unchanged(self):
        assert _json_default(None) is None


# ---------------------------------------------------------------------------
# _serialize_dataclass
# ---------------------------------------------------------------------------


@dataclass
class _SampleDataclass:
    name: str
    count: int
    expiry: date
    timestamp: datetime


class TestSerializeDataclass:
    def test_dataclass_converted_to_dict(self):
        dt = datetime(2026, 3, 27, 14, 0, 0, tzinfo=UTC)
        obj = _SampleDataclass(
            name="AAPL",
            count=5,
            expiry=date(2026, 3, 27),
            timestamp=dt,
        )
        result = _serialize_dataclass(obj)
        assert isinstance(result, dict)
        assert result["name"] == "AAPL"
        assert result["count"] == 5

    def test_date_field_converted_to_iso_string(self):
        obj = _SampleDataclass(
            name="X",
            count=1,
            expiry=date(2026, 3, 27),
            timestamp=datetime(2026, 3, 27, tzinfo=UTC),
        )
        result = _serialize_dataclass(obj)
        assert result["expiry"] == "2026-03-27"
        assert isinstance(result["expiry"], str)

    def test_datetime_field_converted_to_iso_string(self):
        dt = datetime(2026, 3, 27, 9, 30, 0, tzinfo=UTC)
        obj = _SampleDataclass(name="X", count=1, expiry=date(2026, 1, 1), timestamp=dt)
        result = _serialize_dataclass(obj)
        assert isinstance(result["timestamp"], str)
        assert "09:30:00" in result["timestamp"]

    def test_non_dataclass_returned_unchanged(self):
        plain = {"key": "value"}
        assert _serialize_dataclass(plain) is plain

    def test_non_dataclass_string_returned_unchanged(self):
        assert _serialize_dataclass("hello") == "hello"

    def test_nested_structure_plan_serialized(self):
        plan = StructuredExecutionPlan(
            family="debit_spread",
            template_id="bull_call_debit",
            execution_mode="deferred_multi_leg_candidate",
            live_behavior="legacy_fallback",
            reason_codes=("extended_continuation",),
            legs=(
                StructuredExecutionLegPlan(
                    leg_id="long_call",
                    action="BUY",
                    right="CALL",
                ),
                StructuredExecutionLegPlan(
                    leg_id="short_call",
                    action="SELL",
                    right="CALL",
                ),
            ),
        )
        result = _serialize_dataclass(plan)
        assert result["family"] == "debit_spread"
        assert result["legs"][0]["leg_id"] == "long_call"
        assert result["legs"][1]["action"] == "SELL"


# ---------------------------------------------------------------------------
# _build_attempt_payload helpers
# ---------------------------------------------------------------------------


def _make_signal(
    ticker: str = "AAPL",
    direction: Direction = Direction.LONG,
    option_type: OptionType | None = OptionType.CALL,
    strike: float = 157.0,
    expiry: date | None = None,
    regime: Regime = Regime.TRENDING,
    ml_confidence: float | None = 0.75,
    fingerprint: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        ticker=ticker,
        direction=direction,
        option_type=option_type,
        strike=strike,
        expiry=expiry or date(2026, 3, 27),
        regime=regime,
        ml_confidence=ml_confidence,
        fingerprint=fingerprint or {},
    )


def _make_intent(
    signal: SimpleNamespace | None = None,
    asset_class: str = "option",
    quantity: int = 2,
    current_price: float = 5.0,
    option_quote=None,
    risk_budget: float | None = 1250.0,
    ai_conviction: float | None = 0.80,
    allocation_reason: str = "test_reason",
    leg: str = "options_entry",
    portfolio_greek_snapshot=None,
    candidate_option_exposure=None,
    post_trade_portfolio_greek_snapshot=None,
    structure_plan=None,
) -> SimpleNamespace:
    return SimpleNamespace(
        signal=signal or _make_signal(),
        asset_class=asset_class,
        quantity=quantity,
        current_price=current_price,
        option_quote=option_quote,
        risk_budget=risk_budget,
        ai_conviction=ai_conviction,
        allocation_reason=allocation_reason,
        leg=leg,
        portfolio_greek_snapshot=portfolio_greek_snapshot,
        candidate_option_exposure=candidate_option_exposure,
        post_trade_portfolio_greek_snapshot=post_trade_portfolio_greek_snapshot,
        structure_plan=structure_plan,
    )


_MOCK_SETTINGS = SimpleNamespace(
    trade_mode="options",
    mode="stable",
    options=SimpleNamespace(options_mode="aggressive"),
)


class TestBuildAttemptPayload:
    def _build(self, intent=None):
        svc = ExecutionService()
        intent = intent or _make_intent()
        with patch("execution.service.settings", _MOCK_SETTINGS):
            return svc._build_attempt_payload(intent)

    def test_core_keys_always_present(self):
        payload = self._build()
        for key in (
            "direction",
            "option_type",
            "allocation_reason",
            "risk_budget",
            "ai_conviction",
            "leg",
            "current_price",
            "strike",
            "expiry",
            "trade_mode",
            "runtime_mode",
            "regime",
            "ml_confidence",
        ):
            assert key in payload, f"missing key: {key}"

    def test_direction_value_is_string(self):
        payload = self._build()
        assert payload["direction"] == "long"

    def test_option_type_value_is_string(self):
        payload = self._build()
        assert payload["option_type"] == "call"

    def test_none_option_type_produces_none_in_payload(self):
        intent = _make_intent(signal=_make_signal(option_type=None))
        payload = self._build(intent)
        assert payload["option_type"] is None

    def test_expiry_serialized_as_iso_string(self):
        intent = _make_intent(signal=_make_signal(expiry=date(2026, 3, 27)))
        payload = self._build(intent)
        assert payload["expiry"] == "2026-03-27"

    def test_none_expiry_produces_none(self):
        sig = _make_signal()
        sig.expiry = None
        intent = _make_intent(signal=sig)
        payload = self._build(intent)
        assert payload["expiry"] is None

    def test_ml_confidence_converted_to_float(self):
        payload = self._build()
        assert isinstance(payload["ml_confidence"], float)
        assert payload["ml_confidence"] == pytest.approx(0.75)

    def test_none_ml_confidence_produces_none(self):
        intent = _make_intent(signal=_make_signal(ml_confidence=None))
        payload = self._build(intent)
        assert payload["ml_confidence"] is None

    def test_regime_value_is_string(self):
        payload = self._build()
        assert payload["regime"] == "trending"

    def test_options_mode_included_when_trade_mode_is_options(self):
        payload = self._build()
        assert payload["options_mode"] == "aggressive"

    def test_options_mode_excluded_when_trade_mode_is_not_options(self):
        mock_settings = SimpleNamespace(
            trade_mode="stock",
            mode="stable",
            options=SimpleNamespace(options_mode="aggressive"),
        )
        svc = ExecutionService()
        intent = _make_intent(asset_class="stock")
        with patch("execution.service.settings", mock_settings):
            payload = svc._build_attempt_payload(intent)
        assert payload["options_mode"] is None

    def test_fingerprint_signal_context_keys_included(self):
        fingerprint = {
            "setup_type": "breakout",
            "bars_since_event": 2,
            "htf_bias_aligned": True,
            "preferred_dte_min": 1,
            "preferred_dte_max": 5,
            "legacy_expression_type": "long_call",
            "expression_state": "confirmed_continuation",
            "expression_type": "long_call",
            "expression_exit_policy": "legacy_single_leg",
            "expression_shadow_mode": True,
            "expression_live_behavior": "legacy_single_leg",
            "unrelated_key": "ignored",
        }
        intent = _make_intent(signal=_make_signal(fingerprint=fingerprint))
        payload = self._build(intent)
        assert "signal_context" in payload
        assert payload["signal_context"]["setup_type"] == "breakout"
        assert payload["signal_context"]["bars_since_event"] == 2
        assert payload["signal_context"]["expression_type"] == "long_call"
        assert "unrelated_key" not in payload["signal_context"]

    def test_fingerprint_with_deferred_expression_candidate_included(self):
        fingerprint = {
            "expression_type": "call_debit_spread",
            "expression_live_behavior": "legacy_fallback",
            "expression_structure_family": "debit_spread",
            "expression_structure_template_id": "bull_call_debit",
            "expression_deferred_candidate": {
                "family": "debit_spread",
                "template_id": "bull_call_debit",
                "execution_ready": False,
                "execution_mode": "deferred_multi_leg_candidate",
                "legs_template": [
                    {"leg_id": "long_call", "action": "BUY", "right": "CALL"},
                    {"leg_id": "short_call", "action": "SELL", "right": "CALL"},
                ],
            },
        }
        intent = _make_intent(signal=_make_signal(fingerprint=fingerprint))
        payload = self._build(intent)
        assert payload["signal_context"]["expression_structure_family"] == "debit_spread"
        assert (
            payload["expression_context"]["deferred_candidate"]["template_id"] == "bull_call_debit"
        )
        assert payload["expression_context"]["structure_plan_present"] is True
        assert payload["structure_plan"]["family"] == "debit_spread"
        assert payload["structure_plan"]["legs"][0]["leg_id"] == "long_call"

    def test_explicit_structure_plan_takes_precedence_over_fingerprint_candidate(self):
        fingerprint = {
            "expression_live_behavior": "legacy_fallback",
            "expression_deferred_candidate": {
                "family": "credit_spread",
                "template_id": "bear_call_credit",
                "execution_ready": False,
                "execution_mode": "deferred_multi_leg_candidate",
                "legs_template": [
                    {"leg_id": "short_call", "action": "SELL", "right": "CALL"},
                    {"leg_id": "long_call", "action": "BUY", "right": "CALL"},
                ],
            },
        }
        explicit_plan = StructuredExecutionPlan(
            family="debit_spread",
            template_id="bull_call_debit",
            execution_mode="deferred_multi_leg_candidate",
            live_behavior="legacy_fallback",
            expression_type="call_debit_spread",
            legs=(
                StructuredExecutionLegPlan(
                    leg_id="long_call",
                    action="BUY",
                    right="CALL",
                ),
                StructuredExecutionLegPlan(
                    leg_id="short_call",
                    action="SELL",
                    right="CALL",
                ),
            ),
        )
        intent = _make_intent(
            signal=_make_signal(fingerprint=fingerprint),
            structure_plan=explicit_plan,
        )
        payload = self._build(intent)
        assert payload["structure_plan"]["family"] == "debit_spread"
        assert payload["structure_plan"]["template_id"] == "bull_call_debit"

    def test_invalid_deferred_candidate_does_not_create_structure_plan(self):
        fingerprint = {
            "expression_deferred_candidate": {
                "family": "debit_spread",
                "execution_mode": "deferred_multi_leg_candidate",
            }
        }
        intent = _make_intent(signal=_make_signal(fingerprint=fingerprint))
        payload = self._build(intent)
        assert "structure_plan" not in payload
        assert payload["expression_context"]["deferred_candidate"]["family"] == "debit_spread"


@pytest.mark.asyncio
async def test_execute_option_intent_passes_structure_plan_to_order_manager(monkeypatch):
    svc = ExecutionService()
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
    intent = _make_intent(
        signal=_make_signal(),
        option_quote=SimpleNamespace(
            expiry=date(2026, 3, 27),
            strike=157.0,
            bid=4.9,
            ask=5.1,
            mid=5.0,
            delta=0.45,
            volume=100,
            open_interest=200,
            dte=5,
            spread_pct=0.04,
        ),
        structure_plan=structure_plan,
    )

    async def fake_ensure_schema():
        return None

    async def fake_insert_attempt(_intent):
        return 77

    async def fake_finalize_attempt(_attempt_id, _result):
        return None

    captured = {}

    async def fake_execute_option_entry(**kwargs):
        captured.update(kwargs)
        return OrderResult(
            success=True,
            trade_id=101,
            fill_price=5.02,
            contracts=2,
            slippage=0.02,
            action_taken="marketable_limit",
            reason="filled",
        )

    monkeypatch.setattr(svc, "ensure_schema", fake_ensure_schema)
    monkeypatch.setattr(svc, "_insert_attempt", fake_insert_attempt)
    monkeypatch.setattr(svc, "_finalize_attempt", fake_finalize_attempt)
    monkeypatch.setattr(
        "execution.service.order_manager.execute_option_entry", fake_execute_option_entry
    )

    result = await svc.execute(intent)

    assert result.success is True
    assert captured["structure_plan"] is structure_plan
    assert captured["leg"] == "options_entry"


@pytest.mark.asyncio
async def test_execute_option_intent_resolves_structure_plan_from_fingerprint(monkeypatch):
    svc = ExecutionService()
    fingerprint = {
        "expression_live_behavior": "legacy_fallback",
        "expression_deferred_candidate": {
            "family": "debit_spread",
            "template_id": "bull_call_debit",
            "execution_ready": False,
            "execution_mode": "deferred_multi_leg_candidate",
            "legs_template": [
                {"leg_id": "long_call", "action": "BUY", "right": "CALL"},
                {"leg_id": "short_call", "action": "SELL", "right": "CALL"},
            ],
        },
    }
    intent = _make_intent(
        signal=_make_signal(fingerprint=fingerprint),
        option_quote=SimpleNamespace(
            expiry=date(2026, 3, 27),
            strike=157.0,
            bid=4.9,
            ask=5.1,
            mid=5.0,
            delta=0.45,
            volume=100,
            open_interest=200,
            dte=5,
            spread_pct=0.04,
        ),
    )

    async def fake_ensure_schema():
        return None

    async def fake_insert_attempt(_intent):
        return 78

    async def fake_finalize_attempt(_attempt_id, _result):
        return None

    captured = {}

    async def fake_execute_option_entry(**kwargs):
        captured.update(kwargs)
        return OrderResult(
            success=True,
            trade_id=102,
            fill_price=5.02,
            contracts=2,
            slippage=0.02,
            action_taken="marketable_limit",
            reason="filled",
        )

    monkeypatch.setattr(svc, "ensure_schema", fake_ensure_schema)
    monkeypatch.setattr(svc, "_insert_attempt", fake_insert_attempt)
    monkeypatch.setattr(svc, "_finalize_attempt", fake_finalize_attempt)
    monkeypatch.setattr(
        "execution.service.order_manager.execute_option_entry", fake_execute_option_entry
    )

    result = await svc.execute(intent)

    assert result.success is True
    assert captured["structure_plan"] is not None
    assert captured["structure_plan"].family == "debit_spread"
    assert captured["structure_plan"].template_id == "bull_call_debit"
    assert captured["structure_plan"].legs[0].leg_id == "long_call"

    def test_fingerprint_option_economics_keys_included(self):
        fingerprint = {
            "theta_burden": 0.15,
            "spread_tax": 0.02,
            "ev_proxy": 0.8,
        }
        intent = _make_intent(signal=_make_signal(fingerprint=fingerprint))
        payload = self._build(intent)
        assert "option_economics" in payload
        assert payload["option_economics"]["theta_burden"] == pytest.approx(0.15)
        assert payload["option_economics"]["ev_proxy"] == pytest.approx(0.8)

    def test_empty_fingerprint_produces_no_signal_context(self):
        intent = _make_intent(signal=_make_signal(fingerprint={}))
        payload = self._build(intent)
        assert "signal_context" not in payload
        assert "option_economics" not in payload

    def test_fingerprint_with_no_matching_keys_produces_no_context_sections(self):
        fingerprint = {"completely_unrelated": 123}
        intent = _make_intent(signal=_make_signal(fingerprint=fingerprint))
        payload = self._build(intent)
        assert "signal_context" not in payload
        assert "option_economics" not in payload

    def test_option_quote_included_when_present(self):
        quote = SimpleNamespace(
            expiry=date(2026, 3, 27),
            strike=157.0,
            bid=4.9,
            ask=5.1,
            mid=5.0,
            delta=0.45,
            volume=500,
            open_interest=1200,
            dte=1,
            spread_pct=0.04,
        )
        intent = _make_intent(option_quote=quote)
        payload = self._build(intent)
        assert "quote" in payload
        assert payload["quote"]["strike"] == pytest.approx(157.0)
        assert payload["quote"]["bid"] == pytest.approx(4.9)
        assert payload["quote"]["expiry"] == "2026-03-27"
        assert payload["quote"]["dte"] == 1

    def test_option_quote_none_produces_no_quote_key(self):
        intent = _make_intent(option_quote=None)
        payload = self._build(intent)
        assert "quote" not in payload

    def test_portfolio_greek_snapshot_serialized_when_present(self):
        @dataclass
        class _FakeGreeks:
            total_delta: float
            total_gamma: float

        snapshot = _FakeGreeks(total_delta=0.5, total_gamma=0.01)
        intent = _make_intent(portfolio_greek_snapshot=snapshot)
        payload = self._build(intent)
        assert "portfolio_greek_snapshot" in payload
        assert payload["portfolio_greek_snapshot"]["total_delta"] == pytest.approx(0.5)

    def test_no_greek_snapshot_produces_no_key(self):
        intent = _make_intent(portfolio_greek_snapshot=None)
        payload = self._build(intent)
        assert "portfolio_greek_snapshot" not in payload
