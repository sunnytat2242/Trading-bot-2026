from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime

from config.settings import settings
from core.models import Direction, OptionType, Regime, Signal
from engine.scan_cycle import _trade_expression_block_reason


@contextmanager
def _temporary_trade_expression_settings(**overrides):
    original = {
        "enabled": settings.trade_expression.enabled,
        "shadow_mode": settings.trade_expression.shadow_mode,
    }
    for key, value in overrides.items():
        setattr(settings.trade_expression, key, value)
    try:
        yield
    finally:
        for key, value in original.items():
            setattr(settings.trade_expression, key, value)


def _signal(expression_type: str, reason_codes: list[str] | None = None) -> Signal:
    return Signal(
        instrument_id=1,
        ticker="AAPL",
        direction=Direction.LONG,
        thesis_direction=Direction.LONG,
        option_type=OptionType.CALL,
        strike=200.0,
        expiry=None,
        dte=21,
        ml_confidence=0.8,
        confirming_indicators=["rsi_bullish"],
        expected_return=None,
        risk_score=0.2,
        execution_cost=0.02,
        alpha_score=0.4,
        regime=Regime.TRENDING,
        fingerprint={
            "expression_type": expression_type,
            "expression_reason_codes": reason_codes or [],
        },
        signal_time=datetime.utcnow(),
    )


def test_trade_expression_block_reason_none_when_feature_disabled():
    sig = _signal("reject", ["reversal_risk_reject"])
    with _temporary_trade_expression_settings(enabled=False, shadow_mode=False):
        assert _trade_expression_block_reason(sig) is None


def test_trade_expression_block_reason_none_in_shadow_mode():
    sig = _signal("reject", ["reversal_risk_reject"])
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=True):
        assert _trade_expression_block_reason(sig) is None


def test_trade_expression_block_reason_none_for_non_reject_expression():
    sig = _signal("long_call")
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=False):
        assert _trade_expression_block_reason(sig) is None


def test_trade_expression_block_reason_returns_reason_for_active_reject():
    sig = _signal("reject", ["reversal_risk_reject", "late_but_stable"])
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=False):
        reason = _trade_expression_block_reason(sig)
    assert reason == "trade_expression_reject: reversal_risk_reject, late_but_stable"
