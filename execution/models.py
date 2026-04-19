from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.models import OptionExposure, OptionQuote, PortfolioGreekSnapshot, Signal


@dataclass(frozen=True)
class StructuredExecutionLegPlan:
    leg_id: str
    action: str
    right: str
    quantity_ratio: int = 1
    role: str | None = None
    target_delta: float | None = None
    target_width: float | None = None


@dataclass(frozen=True)
class StructuredExecutionPlan:
    family: str
    template_id: str
    execution_mode: str
    execution_ready: bool = False
    live_behavior: str = "legacy_fallback"
    underlying_ticker: str | None = None
    state: str | None = None
    expression_type: str | None = None
    legacy_execution_fallback: str | None = None
    confidence: float | None = None
    target_dte_min: int | None = None
    target_dte_max: int | None = None
    reason_codes: tuple[str, ...] = ()
    legs: tuple[StructuredExecutionLegPlan, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_deferred_candidate(
        cls,
        candidate: dict[str, Any],
        *,
        live_behavior: str = "legacy_fallback",
    ) -> StructuredExecutionPlan | None:
        if not isinstance(candidate, dict) or not candidate:
            return None

        family = str(candidate.get("family") or "").strip()
        template_id = str(candidate.get("template_id") or "").strip()
        execution_mode = str(candidate.get("execution_mode") or "").strip()
        if not family or not template_id or not execution_mode:
            return None

        raw_legs = candidate.get("legs_template")
        legs: list[StructuredExecutionLegPlan] = []
        if isinstance(raw_legs, list):
            for raw_leg in raw_legs:
                if not isinstance(raw_leg, dict):
                    continue
                leg_id = str(raw_leg.get("leg_id") or "").strip()
                action = str(raw_leg.get("action") or "").strip()
                right = str(raw_leg.get("right") or "").strip()
                if not leg_id or not action or not right:
                    continue
                quantity_ratio = int(raw_leg.get("quantity_ratio") or 1)
                legs.append(
                    StructuredExecutionLegPlan(
                        leg_id=leg_id,
                        action=action,
                        right=right,
                        quantity_ratio=quantity_ratio,
                        role=(
                            str(raw_leg.get("role")).strip()
                            if raw_leg.get("role") is not None
                            else None
                        ),
                        target_delta=(
                            float(raw_leg["target_delta"])
                            if raw_leg.get("target_delta") is not None
                            else None
                        ),
                        target_width=(
                            float(raw_leg["target_width"])
                            if raw_leg.get("target_width") is not None
                            else None
                        ),
                    )
                )

        reserved_keys = {
            "family",
            "template_id",
            "execution_mode",
            "execution_ready",
            "underlying_ticker",
            "state",
            "expression_type",
            "legacy_execution_fallback",
            "confidence",
            "target_dte_min",
            "target_dte_max",
            "reason_codes",
            "legs_template",
        }

        return cls(
            family=family,
            template_id=template_id,
            execution_mode=execution_mode,
            execution_ready=bool(candidate.get("execution_ready", False)),
            live_behavior=live_behavior,
            underlying_ticker=(
                str(candidate.get("underlying_ticker")).strip()
                if candidate.get("underlying_ticker") is not None
                else None
            ),
            state=str(candidate.get("state")).strip()
            if candidate.get("state") is not None
            else None,
            expression_type=(
                str(candidate.get("expression_type")).strip()
                if candidate.get("expression_type") is not None
                else None
            ),
            legacy_execution_fallback=(
                str(candidate.get("legacy_execution_fallback")).strip()
                if candidate.get("legacy_execution_fallback") is not None
                else None
            ),
            confidence=(
                float(candidate["confidence"]) if candidate.get("confidence") is not None else None
            ),
            target_dte_min=(
                int(candidate["target_dte_min"])
                if candidate.get("target_dte_min") is not None
                else None
            ),
            target_dte_max=(
                int(candidate["target_dte_max"])
                if candidate.get("target_dte_max") is not None
                else None
            ),
            reason_codes=tuple(str(code) for code in candidate.get("reason_codes", []) or []),
            legs=tuple(legs),
            metadata={
                str(key): value for key, value in candidate.items() if str(key) not in reserved_keys
            },
        )


@dataclass(frozen=True)
class ExecutionIntent:
    signal: Signal
    asset_class: str  # "stock" | "option"
    quantity: int
    current_price: float | None = None
    option_quote: OptionQuote | None = None
    risk_budget: float | None = None
    ai_conviction: float | None = None
    allocation_reason: str = ""
    leg: str = "entry_1"
    portfolio_greek_snapshot: PortfolioGreekSnapshot | None = None
    candidate_option_exposure: OptionExposure | None = None
    post_trade_portfolio_greek_snapshot: PortfolioGreekSnapshot | None = None
    structure_plan: StructuredExecutionPlan | None = None

    @property
    def ticker(self) -> str:
        return self.signal.ticker
