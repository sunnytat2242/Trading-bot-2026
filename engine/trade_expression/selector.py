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


def _has_stale_rv_bypass_continuation_risk(signal: Signal, state: SetupState) -> bool:
    if state != SetupState.EXTENDED_CONTINUATION or _normalize_option_type(signal) != "call":
        return False

    fingerprint = signal.fingerprint or {}
    entry_lane = str(fingerprint.get("entry_lane") or "").strip().lower()
    # `late_high_rv_chop_override` (chg-2026-05-05) admits below-trigger
    # chop_no_flow CALL candidates that the standard rv_bypass would reject.
    # The lane name does not contain `rv_bypass` literally, so include it
    # explicitly here as defense-in-depth — the override's own bars_since_event
    # cap is the primary defense, but adding it to the regex preserves the
    # stale-chop continuation safety net for any future drift.
    if (
        "rv_bypass" not in entry_lane
        and entry_lane != "call_continuation"
        and entry_lane != "late_high_rv_chop_override"
    ):
        return False

    cfg = settings.freshness_gate
    try:
        bars_since_event = int(fingerprint.get("bars_since_event", -1) or -1)
    except (TypeError, ValueError):
        bars_since_event = -1
    try:
        break_distance = float(
            fingerprint.get("live_break_distance_pct", fingerprint.get("break_distance_pct", 0.0))
            or 0.0
        )
    except (TypeError, ValueError):
        break_distance = 0.0

    stale_event = (
        bars_since_event < 0
        or bars_since_event > cfg.call_continuation_rv_bypass_max_bars_since_event
    )
    no_flow = not bool(fingerprint.get("flow_qualified", False))
    session_regime = str(fingerprint.get("intraday_session_regime") or "").strip().lower()
    below_near_trigger = break_distance < cfg.call_continuation_rv_bypass_near_trigger_min
    no_core_structure = not bool(fingerprint.get("core_intraday_structure_confirmed", False))

    return (
        stale_event
        and no_flow
        and no_core_structure
        and below_near_trigger
        and session_regime == "chop"
    )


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

    if _has_stale_rv_bypass_continuation_risk(signal, classification.state):
        return ExpressionDecision(
            state=classification.state,
            expression=TradeExpression.REJECT,
            legacy_expression=legacy,
            confidence=classification.confidence,
            reason_codes=classification.reason_codes + ("stale_rv_bypass_no_flow_chop",),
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
