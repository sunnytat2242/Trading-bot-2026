from __future__ import annotations

from config.settings import settings
from core.models import Signal

from .models import ExpressionDecision, TradeExpression


def _base_candidate(signal: Signal, decision: ExpressionDecision) -> dict[str, object]:
    fingerprint = signal.fingerprint or {}
    preferred_dte_min = int(
        fingerprint.get("preferred_dte_min", settings.options.preferred_dte_min)
        or settings.options.preferred_dte_min
    )
    preferred_dte_max = int(
        fingerprint.get("preferred_dte_max", settings.options.preferred_dte_max)
        or settings.options.preferred_dte_max
    )
    return {
        "execution_ready": False,
        "execution_mode": "deferred_multi_leg_candidate",
        "state": decision.state.value,
        "expression_type": decision.expression.value,
        "legacy_execution_fallback": decision.legacy_expression.value,
        "confidence": round(float(decision.confidence), 4),
        "reason_codes": list(decision.reason_codes),
        "target_dte_min": preferred_dte_min,
        "target_dte_max": preferred_dte_max,
        "underlying_ticker": signal.ticker,
    }


def build_deferred_structure_candidate(
    signal: Signal,
    decision: ExpressionDecision,
) -> dict[str, object] | None:
    base = _base_candidate(signal, decision)

    if decision.expression == TradeExpression.CALL_DEBIT_SPREAD:
        base.update(
            {
                "family": "debit_spread",
                "template_id": "bull_call_debit",
                "legs_template": [
                    {"leg_id": "long_call", "action": "BUY", "right": "CALL"},
                    {"leg_id": "short_call", "action": "SELL", "right": "CALL"},
                ],
            }
        )
        return base

    if decision.expression == TradeExpression.PUT_DEBIT_SPREAD:
        base.update(
            {
                "family": "debit_spread",
                "template_id": "bear_put_debit",
                "legs_template": [
                    {"leg_id": "long_put", "action": "BUY", "right": "PUT"},
                    {"leg_id": "short_put", "action": "SELL", "right": "PUT"},
                ],
            }
        )
        return base

    if decision.expression == TradeExpression.BULL_PUT_SPREAD:
        base.update(
            {
                "family": "credit_spread",
                "template_id": "bull_put_credit",
                "legs_template": [
                    {"leg_id": "short_put", "action": "SELL", "right": "PUT"},
                    {"leg_id": "long_put", "action": "BUY", "right": "PUT"},
                ],
            }
        )
        return base

    if decision.expression == TradeExpression.BEAR_CALL_SPREAD:
        base.update(
            {
                "family": "credit_spread",
                "template_id": "bear_call_credit",
                "legs_template": [
                    {"leg_id": "short_call", "action": "SELL", "right": "CALL"},
                    {"leg_id": "long_call", "action": "BUY", "right": "CALL"},
                ],
            }
        )
        return base

    if decision.expression == TradeExpression.IRON_CONDOR:
        base.update(
            {
                "family": "iron_condor",
                "template_id": "iron_condor",
                "legs_template": [
                    {"leg_id": "short_put", "action": "SELL", "right": "PUT"},
                    {"leg_id": "long_put", "action": "BUY", "right": "PUT"},
                    {"leg_id": "short_call", "action": "SELL", "right": "CALL"},
                    {"leg_id": "long_call", "action": "BUY", "right": "CALL"},
                ],
            }
        )
        return base

    return None
