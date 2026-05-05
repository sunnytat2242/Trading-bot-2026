from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime

from core.models import Direction, OptionType, Regime, Signal
from engine.trade_expression.classifier import classify_setup_state
from engine.trade_expression.models import SetupState, TradeExpression
from engine.trade_expression.selector import (
    annotate_signal_with_trade_expression,
    resolve_trade_expression,
)


@contextmanager
def _temporary_trade_expression_settings(**overrides):
    from config.settings import settings

    original = {
        "enabled": settings.trade_expression.enabled,
        "shadow_mode": settings.trade_expression.shadow_mode,
        "fail_closed_on_missing_inputs": settings.trade_expression.fail_closed_on_missing_inputs,
        "enable_debit_spreads": settings.trade_expression.enable_debit_spreads,
        "enable_credit_spreads": settings.trade_expression.enable_credit_spreads,
        "enable_iron_condors": settings.trade_expression.enable_iron_condors,
        "allow_legacy_directional_fallback": settings.trade_expression.allow_legacy_directional_fallback,
    }
    for key, value in overrides.items():
        setattr(settings.trade_expression, key, value)
    try:
        yield
    finally:
        for key, value in original.items():
            setattr(settings.trade_expression, key, value)


def _signal(*, option_type=OptionType.CALL, fingerprint: dict | None = None) -> Signal:
    return Signal(
        instrument_id=1,
        ticker="AAPL",
        direction=Direction.LONG,
        thesis_direction=Direction.LONG,
        option_type=option_type,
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
        fingerprint=fingerprint or {},
        signal_time=datetime.utcnow(),
    )


def test_classifier_returns_invalid_when_required_inputs_missing():
    sig = _signal(fingerprint={"setup_type": "impulse"})
    result = classify_setup_state(sig)
    assert result.state == SetupState.INVALID
    assert "bars_since_event" in result.missing_inputs


def test_classifier_marks_reversal_risk_for_reversal_trade():
    sig = _signal(
        option_type=OptionType.PUT,
        fingerprint={
            "setup_type": "continuation",
            "bars_since_event": 1,
            "is_reversal_trade": True,
        },
    )
    result = classify_setup_state(sig)
    assert result.state == SetupState.REVERSAL_RISK


def test_selector_uses_legacy_expression_by_default():
    sig = _signal(
        fingerprint={
            "setup_type": "impulse",
            "bars_since_event": 0,
            "entry_intraday_chg": 0.01,
            "entry_volume_ratio": 1.5,
        }
    )
    decision = resolve_trade_expression(sig)
    assert decision.expression == TradeExpression.LONG_CALL
    assert decision.legacy_expression == TradeExpression.LONG_CALL


def test_selector_can_choose_credit_spread_for_late_stable():
    sig = _signal(
        fingerprint={
            "setup_type": "continuation",
            "bars_since_event": 3,
            "entry_intraday_chg": 0.002,
            "entry_volume_ratio": 1.0,
        }
    )
    with _temporary_trade_expression_settings(enable_credit_spreads=True):
        decision = resolve_trade_expression(sig)
    assert decision.state == SetupState.LATE_STABLE
    assert decision.expression == TradeExpression.BULL_PUT_SPREAD


def test_selector_rejects_early_breakout_when_regime_is_chop():
    sig = _signal(
        fingerprint={
            "setup_type": "impulse",
            "bars_since_event": 0,
            "entry_intraday_chg": 0.0015,
            "entry_volume_ratio": 12.0,
            "intraday_session_regime": "chop",
        }
    )
    with _temporary_trade_expression_settings(enable_credit_spreads=True):
        decision = resolve_trade_expression(sig)
    assert decision.state == SetupState.EARLY_BREAKOUT
    assert decision.expression == TradeExpression.REJECT
    assert "breakout_regime_conflict" in decision.reason_codes


def test_selector_keeps_directional_early_breakout_outside_chop_credit_case():
    sig = _signal(
        fingerprint={
            "setup_type": "impulse",
            "bars_since_event": 0,
            "entry_intraday_chg": 0.008,
            "entry_volume_ratio": 12.0,
            "intraday_session_regime": "trend",
        }
    )
    with _temporary_trade_expression_settings(enable_credit_spreads=True):
        decision = resolve_trade_expression(sig)
    assert decision.state == SetupState.EARLY_BREAKOUT
    assert decision.expression == TradeExpression.LONG_CALL


def test_classifier_treats_gap_extension_as_extended_not_fresh_breakout():
    sig = _signal(
        fingerprint={
            "setup_type": "impulse",
            "entry_lane": "gap_extension",
            "bars_since_event": 0,
            "entry_intraday_chg": 0.02,
            "entry_volume_ratio": 12.0,
        }
    )
    result = classify_setup_state(sig)
    assert result.state == SetupState.EXTENDED_CONTINUATION
    assert "gap_extension" in result.reason_codes


def test_selector_does_not_choose_credit_spread_for_gap_extension_in_chop():
    sig = _signal(
        fingerprint={
            "setup_type": "impulse",
            "entry_lane": "gap_extension",
            "bars_since_event": 0,
            "entry_intraday_chg": 0.0015,
            "entry_volume_ratio": 12.0,
            "intraday_session_regime": "chop",
        }
    )
    with _temporary_trade_expression_settings(enable_credit_spreads=True):
        decision = resolve_trade_expression(sig)
    assert decision.state == SetupState.EXTENDED_CONTINUATION
    assert decision.expression == TradeExpression.LONG_CALL


def test_classifier_keeps_mid_window_continuations_when_not_stable():
    sig = _signal(
        fingerprint={
            "setup_type": "continuation",
            "bars_since_event": 3,
            "entry_intraday_chg": 0.025,
            "entry_volume_ratio": 1.0,
        }
    )
    result = classify_setup_state(sig)
    assert result.state == SetupState.CONFIRMED_CONTINUATION


def test_annotate_signal_writes_deferred_candidate_for_spread_expression():
    sig = _signal(
        fingerprint={
            "setup_type": "continuation",
            "bars_since_event": 9,
            "entry_intraday_chg": 0.025,
            "entry_volume_ratio": 1.2,
            "preferred_dte_min": 14,
            "preferred_dte_max": 28,
        }
    )
    with _temporary_trade_expression_settings(
        enabled=True, shadow_mode=True, enable_debit_spreads=True
    ):
        annotate_signal_with_trade_expression(sig)

    candidate = sig.fingerprint["expression_deferred_candidate"]
    assert sig.fingerprint["expression_type"] == "call_debit_spread"
    assert sig.fingerprint["expression_live_behavior"] == "legacy_fallback"
    assert candidate["family"] == "debit_spread"
    assert candidate["template_id"] == "bull_call_debit"
    assert candidate["target_dte_min"] == 14
    assert candidate["target_dte_max"] == 28


def test_annotate_signal_writes_expression_metadata():
    sig = _signal(
        fingerprint={
            "setup_type": "impulse",
            "bars_since_event": 0,
            "entry_intraday_chg": 0.01,
            "entry_volume_ratio": 1.5,
        }
    )
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=True):
        annotate_signal_with_trade_expression(sig)

    assert sig.fingerprint["expression_layer_enabled"] is True
    assert sig.fingerprint["expression_shadow_mode"] is True
    assert sig.fingerprint["legacy_expression_type"] == "long_call"
    assert sig.fingerprint["expression_type"] == "long_call"
    assert sig.fingerprint["expression_state"] == "early_breakout"
    assert sig.fingerprint["expression_live_behavior"] == "legacy_single_leg"


def test_annotate_signal_writes_reject_metadata_for_breakout_regime_conflict():
    sig = _signal(
        fingerprint={
            "setup_type": "impulse",
            "bars_since_event": 0,
            "entry_intraday_chg": 0.001,
            "entry_volume_ratio": 12.0,
            "intraday_session_regime": "chop",
        }
    )
    with _temporary_trade_expression_settings(enabled=True, enable_credit_spreads=True):
        annotate_signal_with_trade_expression(sig)

    assert sig.fingerprint["expression_type"] == "reject"
    assert "breakout_regime_conflict" in sig.fingerprint["expression_reason_codes"]
    assert sig.fingerprint["expression_exit_policy"] == "no_trade"


def test_annotate_signal_rejects_stale_rv_bypass_no_flow_chop():
    sig = _signal(
        fingerprint={
            "setup_type": "continuation",
            "entry_lane": "call_continuation_rv_bypass",
            "bars_since_event": 49,
            "entry_intraday_chg": 0.0,
            "entry_volume_ratio": 16.1,
            "break_distance_pct": -0.034,
            "flow_detected": False,
            "flow_qualified": False,
            "core_intraday_structure_confirmed": False,
            "intraday_session_regime": "chop",
        }
    )
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=False):
        annotate_signal_with_trade_expression(sig)

    assert sig.fingerprint["expression_state"] == "extended_continuation"
    assert sig.fingerprint["expression_type"] == "reject"
    assert "stale_rv_bypass_no_flow_chop" in sig.fingerprint["expression_reason_codes"]
    assert sig.fingerprint["expression_exit_policy"] == "no_trade"


def test_annotate_signal_rejects_stale_rv_bypass_rejected_flow_chop():
    # flow_detected=True (data present) but flow_qualified=False (rejected quality) —
    # rejected flow must not rescue a stale chop continuation.
    sig = _signal(
        fingerprint={
            "setup_type": "continuation",
            "entry_lane": "call_continuation_rv_bypass",
            "bars_since_event": 49,
            "entry_intraday_chg": 0.0,
            "entry_volume_ratio": 16.1,
            "break_distance_pct": -0.034,
            "flow_detected": True,
            "flow_qualified": False,
            "core_intraday_structure_confirmed": False,
            "intraday_session_regime": "chop",
        }
    )
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=False):
        annotate_signal_with_trade_expression(sig)

    assert sig.fingerprint["expression_type"] == "reject"
    assert "stale_rv_bypass_no_flow_chop" in sig.fingerprint["expression_reason_codes"]


def test_annotate_signal_rejects_stale_late_high_rv_chop_override(monkeypatch):
    """chg-2026-05-05 defense-in-depth: the new `late_high_rv_chop_override`
    entry_lane is also subject to `_has_stale_rv_bypass_continuation_risk`.

    The freshness gate's own bars_since_event cap is the primary defense, but
    extending the selector's regex preserves the stale-chop continuation
    safety net for any future drift (e.g., if the cap is loosened or skipped).
    """
    sig = _signal(
        fingerprint={
            "setup_type": "continuation",
            "entry_lane": "late_high_rv_chop_override",
            "bars_since_event": 49,  # stale relative to default cap of 10
            "entry_intraday_chg": 0.0,
            "entry_volume_ratio": 25.0,
            "break_distance_pct": -0.025,
            "flow_detected": False,
            "flow_qualified": False,
            "core_intraday_structure_confirmed": False,
            "intraday_session_regime": "chop",
        }
    )
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=False):
        annotate_signal_with_trade_expression(sig)

    assert sig.fingerprint["expression_type"] == "reject"
    assert "stale_rv_bypass_no_flow_chop" in sig.fingerprint["expression_reason_codes"]


def test_annotate_signal_allows_stale_rv_bypass_qualified_flow_chop():
    # Qualified flow is genuine institutional backing — stale chop continuation should pass.
    sig = _signal(
        fingerprint={
            "setup_type": "continuation",
            "entry_lane": "call_continuation_rv_bypass",
            "bars_since_event": 49,
            "entry_intraday_chg": 0.0,
            "entry_volume_ratio": 16.1,
            "break_distance_pct": -0.034,
            "flow_detected": True,
            "flow_qualified": True,
            "core_intraday_structure_confirmed": False,
            "intraday_session_regime": "chop",
        }
    )
    with _temporary_trade_expression_settings(enabled=True, shadow_mode=False):
        annotate_signal_with_trade_expression(sig)

    assert sig.fingerprint[
        "expression_type"
    ] != "reject" or "stale_rv_bypass_no_flow_chop" not in sig.fingerprint.get(
        "expression_reason_codes", ()
    )
