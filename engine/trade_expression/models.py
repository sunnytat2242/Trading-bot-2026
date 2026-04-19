from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class SetupState(str, Enum):
    EARLY_BREAKOUT = "early_breakout"
    CONFIRMED_CONTINUATION = "confirmed_continuation"
    EXTENDED_CONTINUATION = "extended_continuation"
    LATE_STABLE = "late_stable"
    RANGE_COMPRESSION = "range_compression"
    REVERSAL_RISK = "reversal_risk"
    INVALID = "invalid"


class TradeExpression(str, Enum):
    LONG_CALL = "long_call"
    LONG_PUT = "long_put"
    CALL_DEBIT_SPREAD = "call_debit_spread"
    PUT_DEBIT_SPREAD = "put_debit_spread"
    BULL_PUT_SPREAD = "bull_put_spread"
    BEAR_CALL_SPREAD = "bear_call_spread"
    IRON_CONDOR = "iron_condor"
    REJECT = "reject"


@dataclass(frozen=True)
class StateClassification:
    state: SetupState
    confidence: float
    reason_codes: tuple[str, ...] = ()
    missing_inputs: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExpressionDecision:
    state: SetupState
    expression: TradeExpression
    legacy_expression: TradeExpression
    confidence: float
    reason_codes: tuple[str, ...] = ()
    missing_inputs: tuple[str, ...] = ()
    exit_policy: str = ""
    metadata: dict[str, object] = field(default_factory=dict)
