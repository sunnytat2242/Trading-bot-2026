from __future__ import annotations

from engines.zero_dte.models import (
    DayType,
    ExpectedMove,
    MarketContext,
    PremiumContext,
    SessionPhase,
    StrategySelection,
    StrategyType,
)


class ZeroDTEStrategySelector:
    """MVP selector: condor-only on balanced days, otherwise no-trade."""

    def choose(
        self,
        *,
        context: MarketContext,
        expected_move: ExpectedMove,
        premium_context: PremiumContext,
        session_phase: SessionPhase,
        entry_allowed: bool,
    ) -> StrategySelection:
        reason_codes: list[str] = []

        if not entry_allowed:
            return StrategySelection(
                selected_strategy=StrategyType.NO_TRADE,
                confidence=1.0,
                reason_codes=["entry_window_closed"],
            )

        if context.day_type in {DayType.HIGH_EVENT_RISK, DayType.NO_TRADE}:
            return StrategySelection(
                selected_strategy=StrategyType.NO_TRADE,
                confidence=context.confidence,
                reason_codes=list(context.reason_codes),
            )

        if not premium_context.allow_0dte:
            return StrategySelection(
                selected_strategy=StrategyType.NO_TRADE,
                confidence=0.9,
                reason_codes=list(premium_context.reason_codes),
            )

        if expected_move.move_consumed_pct >= 0.70:
            return StrategySelection(
                selected_strategy=StrategyType.NO_TRADE,
                confidence=0.9,
                reason_codes=["expected_move_already_consumed"],
            )

        if context.day_type == DayType.NEUTRAL_BALANCED:
            reason_codes.extend(context.reason_codes)
            reason_codes.extend(premium_context.reason_codes)
            reason_codes.append(session_phase.value)
            return StrategySelection(
                selected_strategy=StrategyType.IRON_CONDOR_0DTE,
                confidence=min(0.95, max(0.55, context.confidence)),
                reason_codes=reason_codes,
            )

        return StrategySelection(
            selected_strategy=StrategyType.NO_TRADE,
            confidence=0.85,
            reason_codes=["mvp_neutral_condor_only"],
        )


zero_dte_strategy_selector = ZeroDTEStrategySelector()
