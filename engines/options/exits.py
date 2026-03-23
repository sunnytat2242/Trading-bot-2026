from __future__ import annotations

from dataclasses import dataclass

from .models import ExitDecision, MonitoredPosition


@dataclass(frozen=True)
class ExitRules:
    take_profit_pct: float = 0.35
    stop_loss_pct: float = 0.15
    min_dte_exit: int = 3
    max_spread_pct: float = 0.18


class ExitStrategy:
    def __init__(self, rules: ExitRules | None = None) -> None:
        self._rules = rules or ExitRules()

    def decide(self, position: MonitoredPosition) -> ExitDecision:
        if position.trend_reversal:
            return ExitDecision(action="exit", reason="trend_reversal", confidence=0.97)
        if position.unrealized_pnl_pct >= self._rules.take_profit_pct:
            return ExitDecision(action="exit", reason="take_profit", confidence=0.95)
        if position.unrealized_pnl_pct <= -self._rules.stop_loss_pct:
            return ExitDecision(action="exit", reason="stop_loss", confidence=0.95)
        if position.dte <= self._rules.min_dte_exit:
            return ExitDecision(action="exit", reason="low_dte", confidence=0.90)
        if position.spread_pct >= self._rules.max_spread_pct:
            return ExitDecision(action="review", reason="spread_widening", confidence=0.75)
        return ExitDecision(action="hold", reason="within_exit_bounds", confidence=0.80)
