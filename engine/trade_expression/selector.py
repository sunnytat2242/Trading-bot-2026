from __future__ import annotations

from config.settings import settings
from core.models import Signal

from .classifier import classify_setup_state
from .models import ExpressionDecision, SetupState, TradeExpression
from .structures import build_deferred_structure_candidate


def _normalize_option_type(signal: Signal) -> str:
    option_type = getattr(signal, "option_type", None)
    value = getattr(option_type, "value", option_type)
    return str(value or "").strip().lower()


def _legacy_expression(signal: Signal) -> TradeExpression:
    normalized = _normalize_option_type(signal)
    if normalized == "call":
        return TradeExpression.LONG_CALL
    if normalized == "put":
        return TradeExpression.LONG_PUT
    return TradeExpression.REJECT


def _has_breakout_regime_conflict(signal: Signal, state: SetupState) -> bool:
    if state != SetupState.EARLY_BREAKOUT:
        return False
    fingerprint = signal.fingerprint or {}
    session_regime = str(fingerprint.get("intraday_session_regime") or "").strip().lower()
    return session_regime == "chop"


def resolve_trade_expression(signal: Signal) -> ExpressionDecision:
    classification = classify_setup_state(signal)
    legacy = _legacy_expression(signal)
    cfg = settings.trade_expression

    if classification.state == SetupState.INVALID:
        expression = (
            TradeExpression.REJECT
            if cfg.fail_closed_on_missing_inputs
            else legacy
            if cfg.allow_legacy_directional_fallback
            else TradeExpression.REJECT
        )
        return ExpressionDecision(
            state=classification.state,
            expression=expression,
            legacy_expression=legacy,
            confidence=classification.confidence,
            reason_codes=classification.reason_codes,
            missing_inputs=classification.missing_inputs,
            exit_policy="legacy_single_leg" if expression == legacy else "no_trade",
            metadata={"shadow_only": bool(cfg.shadow_mode)},
        )

    if classification.state == SetupState.REVERSAL_RISK:
        return ExpressionDecision(
            state=classification.state,
            expression=TradeExpression.REJECT,
            legacy_expression=legacy,
            confidence=classification.confidence,
            reason_codes=classification.reason_codes + ("reversal_risk_reject",),
            exit_policy="no_trade",
            metadata={"shadow_only": bool(cfg.shadow_mode)},
        )

    if _has_breakout_regime_conflict(signal, classification.state):
        return ExpressionDecision(
            state=classification.state,
            expression=TradeExpression.REJECT,
            legacy_expression=legacy,
            confidence=classification.confidence,
            reason_codes=classification.reason_codes + ("breakout_regime_conflict",),
            missing_inputs=classification.missing_inputs,
            exit_policy="no_trade",
            metadata={"shadow_only": bool(cfg.shadow_mode)},
        )

    expression = legacy
    exit_policy = "legacy_single_leg"

    if cfg.enable_credit_spreads and classification.state == SetupState.LATE_STABLE:
        expression = (
            TradeExpression.BULL_PUT_SPREAD
            if _normalize_option_type(signal) == "call"
            else TradeExpression.BEAR_CALL_SPREAD
        )
        exit_policy = "credit_spread_candidate"
    elif classification.state == SetupState.EXTENDED_CONTINUATION and cfg.enable_debit_spreads:
        expression = (
            TradeExpression.CALL_DEBIT_SPREAD
            if _normalize_option_type(signal) == "call"
            else TradeExpression.PUT_DEBIT_SPREAD
        )
        exit_policy = "debit_spread_candidate"
    elif classification.state == SetupState.RANGE_COMPRESSION and cfg.enable_iron_condors:
        expression = TradeExpression.IRON_CONDOR
        exit_policy = "iron_condor_candidate"

    return ExpressionDecision(
        state=classification.state,
        expression=expression,
        legacy_expression=legacy,
        confidence=classification.confidence,
        reason_codes=classification.reason_codes,
        missing_inputs=classification.missing_inputs,
        exit_policy=exit_policy,
        metadata={"shadow_only": bool(cfg.shadow_mode)},
    )


def annotate_signal_with_trade_expression(signal: Signal) -> ExpressionDecision:
    fingerprint = signal.fingerprint or {}
    signal.fingerprint = fingerprint

    cfg = settings.trade_expression
    decision = resolve_trade_expression(signal)

    fingerprint["expression_layer_enabled"] = bool(cfg.enabled)
    fingerprint["expression_shadow_mode"] = bool(cfg.shadow_mode)
    fingerprint["legacy_expression_type"] = decision.legacy_expression.value
    fingerprint["expression_state"] = decision.state.value
    fingerprint["expression_type"] = decision.expression.value
    fingerprint["expression_reason_codes"] = list(decision.reason_codes)
    fingerprint["expression_exit_policy"] = decision.exit_policy
    fingerprint["expression_missing_inputs"] = list(decision.missing_inputs)
    fingerprint["expression_shadow_decision"] = bool(cfg.shadow_mode)
    deferred_candidate = build_deferred_structure_candidate(signal, decision)
    fingerprint["expression_live_behavior"] = (
        "legacy_fallback" if deferred_candidate is not None else "legacy_single_leg"
    )
    if deferred_candidate is not None:
        fingerprint["expression_deferred_candidate"] = deferred_candidate
        fingerprint["expression_structure_family"] = str(deferred_candidate.get("family") or "")
        fingerprint["expression_structure_template_id"] = str(
            deferred_candidate.get("template_id") or ""
        )
    else:
        fingerprint.pop("expression_deferred_candidate", None)
        fingerprint.pop("expression_structure_family", None)
        fingerprint.pop("expression_structure_template_id", None)
    return decision
