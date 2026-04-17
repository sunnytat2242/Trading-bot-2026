from __future__ import annotations

from dataclasses import dataclass

from .models import ExitDecision, MonitoredPosition


@dataclass(frozen=True)
class ExitRules:
    # TP=100%/SL=50% → break-even win rate = 33%.  Prior defaults (35%/25%)
    # required 42% win rate — structurally unprofitable at the bot's observed 36%.
    take_profit_pct: float = 1.00
    stop_loss_pct: float = 0.50
    min_dte_exit: int = 3
    max_spread_pct: float = 0.18
    # Tighter exits for reversal/counter-trend trades.
    # Reversals have lower conviction and must be cut quickly.
    reversal_take_profit_pct: float = 0.50
    reversal_stop_loss_pct: float = 0.25
    reversal_min_dte_exit: int = 2
    # Time stop: kill theta bleeders that haven't moved enough after N days.
    # Exit if holding_days >= time_stop_days AND unrealized_pnl < time_stop_min_gain_pct.
    # 0 disables the check (default — must be set from active OptionsModePolicy).
    time_stop_days: int = 0
    time_stop_min_gain_pct: float = 0.0
    # DTE-aware premium decay stops for long options.
    # When set (>0), they override the generic stop_loss_pct for normal trades.
    decay_stop_short_dte_pct: float = 0.0  # applies when DTE <= 14
    decay_stop_mid_dte_pct: float = 0.0  # applies when 15 <= DTE <= 30


class ExitStrategy:
    def __init__(self, rules: ExitRules | None = None) -> None:
        self._rules = rules or ExitRules()

    def _resolve_stop_loss_pct(self, position: MonitoredPosition) -> float:
        if position.is_reversal_trade:
            return self._rules.reversal_stop_loss_pct

        if position.dte <= 14 and self._rules.decay_stop_short_dte_pct > 0:
            return self._rules.decay_stop_short_dte_pct
        if position.dte <= 30 and self._rules.decay_stop_mid_dte_pct > 0:
            return self._rules.decay_stop_mid_dte_pct
        return self._rules.stop_loss_pct

    def decide(self, position: MonitoredPosition) -> ExitDecision:
        if position.thesis_failure_reason:
            return ExitDecision(
                action="exit",
                reason=position.thesis_failure_reason,
                confidence=0.96,
            )

        if position.trend_reversal:
            return ExitDecision(action="exit", reason="trend_reversal", confidence=0.97)

        if position.is_reversal_trade:
            tp = self._rules.reversal_take_profit_pct
            min_dte = self._rules.reversal_min_dte_exit
        else:
            tp = self._rules.take_profit_pct
            min_dte = self._rules.min_dte_exit
        sl = self._resolve_stop_loss_pct(position)

        if position.unrealized_pnl_pct >= tp:
            return ExitDecision(action="exit", reason="take_profit", confidence=0.95)
        if position.unrealized_pnl_pct <= -sl:
            return ExitDecision(action="exit", reason="stop_loss", confidence=0.95)
        if position.dte <= min_dte:
            return ExitDecision(action="exit", reason="low_dte", confidence=0.90)

        # Time stop: exit theta bleeders that are stuck after N days without
        # sufficient gain.  Only fires when time_stop_days > 0 (set from policy).
        if (
            self._rules.time_stop_days > 0
            and position.holding_days >= self._rules.time_stop_days
            and position.unrealized_pnl_pct < self._rules.time_stop_min_gain_pct
        ):
            return ExitDecision(
                action="exit",
                reason=f"time_stop ({position.holding_days}d held, "
                f"{position.unrealized_pnl_pct:.1%} < {self._rules.time_stop_min_gain_pct:.0%} threshold)",
                confidence=0.88,
            )

        if position.spread_pct >= self._rules.max_spread_pct:
            return ExitDecision(action="review", reason="spread_widening", confidence=0.75)
        return ExitDecision(action="hold", reason="within_exit_bounds", confidence=0.80)
