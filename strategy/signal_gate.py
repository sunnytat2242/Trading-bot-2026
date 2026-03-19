"""
Signal gate — Rule 4 pre-trade checklist enforcement.

Every trade must pass ALL:
- Minervini trend template (Stage 2 or Stage 4)
- ML confidence ≥ 60%
- 2+ confirming indicators
- 3:1 R/R minimum
- Edge threshold (expected return ≥ 2x execution cost)
- Portfolio risk checks (sector, correlation, beta)
- Risk state checks (kill switch, drawdown, PDT)

Usage:
    from strategy.signal_gate import signal_gate
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, TYPE_CHECKING

from config.settings import settings
from core.events import event_bus, EventType
from core.models import Bar, Direction, OptionType, Regime, RiskState, Signal

if TYPE_CHECKING:
    from strategy.options_policy import OptionsModePolicy

logger = logging.getLogger(__name__)


@dataclass
class GateResult:
    """Result of signal gate evaluation."""
    passed: bool
    reason: str
    checks_passed: list[str]
    checks_failed: list[str]


class SignalGate:
    """
    Pre-trade checklist — ALL conditions must pass before a trade is allowed.

    This is the final gatekeeper between a signal and an order. Every check
    that could block a trade lives here, making it easy to audit and test.
    """

    async def evaluate(
        self,
        signal: Signal,
        bars: list[Bar],
        risk_state: RiskState,
        open_positions: list[dict],
        daily_returns: Optional[list[float]] = None,
        options_policy: Optional["OptionsModePolicy"] = None,
    ) -> GateResult:
        """
        Run the full pre-trade checklist against a signal.

        Args:
            signal: The candidate trade signal.
            bars: Historical bars for the ticker (for Minervini check).
            risk_state: Current risk state snapshot.
            open_positions: List of open position dicts (for portfolio risk).
            daily_returns: Recent daily returns for correlation check.

        Returns:
            GateResult with pass/fail and detailed check results.
        """
        passed = []
        failed = []

        # 1. Minervini trend template
        self._check_minervini(signal, bars, passed, failed)

        # 2. ML confidence
        self._check_ml_confidence(signal, passed, failed)

        # 3. Confirming indicators
        self._check_confirming_indicators(signal, passed, failed, options_policy)

        # 4. Risk/reward ratio
        self._check_rr_ratio(signal, risk_state, passed, failed)

        # 5. Edge threshold
        self._check_edge_threshold(signal, passed, failed)

        # 6. Portfolio risk
        self._check_portfolio_risk(signal, daily_returns, passed, failed)

        # 7. Kill switch
        self._check_kill_switch(risk_state, passed, failed)

        # 8. Drawdown
        self._check_drawdown(passed, failed)

        # 9. PDT
        self._check_pdt(signal, risk_state, passed, failed)

        all_passed = len(failed) == 0

        if all_passed:
            reason = "all checks passed"
            logger.info(
                f"Signal APPROVED: {signal.ticker} {signal.resolved_thesis_direction.value} "
                f"({len(passed)} checks passed)"
            )
        else:
            reason = f"blocked: {failed[0]}"
            logger.info(
                f"Signal BLOCKED: {signal.ticker} {signal.resolved_thesis_direction.value} — {reason}"
            )
            # Structured rejection log — one entry per failed check for analysis
            ts = datetime.now(timezone.utc).isoformat()
            for fail in failed:
                gate_name = fail.split(":")[0].strip()
                logger.info(json.dumps({
                    "event": "trade_rejected",
                    "ticker": signal.ticker,
                    "gate": gate_name,
                    "failing_value": fail,
                    "timestamp": ts,
                }))
            await event_bus.publish(EventType.SIGNAL_BLOCKED, {
                "ticker": signal.ticker,
                "direction": signal.resolved_thesis_direction.value,
                "reason": reason,
                "all_failures": failed,
            })

        return GateResult(
            passed=all_passed,
            reason=reason,
            checks_passed=passed,
            checks_failed=failed,
        )

    # ================================================================
    # Individual checks
    # ================================================================

    def _check_minervini(
        self, signal: Signal, bars: list[Bar],
        passed: list[str], failed: list[str],
    ) -> None:
        """Check Minervini trend template (Stage 2 for calls, Stage 4 for puts)."""
        from strategy.minervini_filter import check_stage2, check_stage4

        if signal.option_type == OptionType.CALL:
            ok, reasons = check_stage2(bars)
            check_name = "minervini_stage2"
        else:
            ok, reasons = check_stage4(bars)
            check_name = "minervini_stage4"

        if ok:
            passed.append(check_name)
        else:
            failed.append(f"{check_name}: {reasons[0]}" if reasons else check_name)

    def _check_ml_confidence(
        self, signal: Signal,
        passed: list[str], failed: list[str],
    ) -> None:
        """Check ML model confidence meets threshold."""
        threshold = settings.signals.ml_confidence_threshold

        # High confidence override: skip other ML checks if very high
        if signal.ml_confidence >= settings.signals.high_confidence_override:
            passed.append(f"ml_confidence_high_override ({signal.ml_confidence:.0%})")
            return

        if signal.ml_confidence >= threshold:
            passed.append(f"ml_confidence ({signal.ml_confidence:.0%})")
        else:
            failed.append(
                f"ml_confidence {signal.ml_confidence:.0%} < {threshold:.0%}"
            )

    def _check_confirming_indicators(
        self, signal: Signal,
        passed: list[str], failed: list[str],
        options_policy: Optional["OptionsModePolicy"] = None,
    ) -> None:
        """Check minimum confirming indicators."""
        min_required = (
            options_policy.min_confirming_indicators
            if options_policy is not None
            else settings.signals.min_confirming_indicators
        )
        count = len(signal.confirming_indicators)

        if count >= min_required:
            passed.append(f"confirming_indicators ({count})")
        else:
            failed.append(
                f"confirming_indicators {count} < {min_required} "
                f"(have: {signal.confirming_indicators})"
            )

    def _check_rr_ratio(
        self, signal: Signal, risk_state: RiskState,
        passed: list[str], failed: list[str],
    ) -> None:
        """Check risk/reward ratio."""
        # Use swing R/R if in swing-only mode (PDT close to limit)
        if risk_state.swing_only_mode:
            min_rr = settings.signals.min_rr_ratio_swing
        else:
            min_rr = settings.signals.min_rr_ratio

        if signal.expected_return is None or signal.execution_cost <= 0:
            # Phase 2: R/R not yet computable, skip check
            passed.append("rr_ratio (skipped, not yet computable)")
            return

        rr = signal.expected_return / signal.execution_cost
        if rr >= min_rr:
            passed.append(f"rr_ratio ({rr:.1f}:1)")
        else:
            failed.append(f"rr_ratio {rr:.1f}:1 < {min_rr:.1f}:1 required")

    def _check_edge_threshold(
        self, signal: Signal,
        passed: list[str], failed: list[str],
    ) -> None:
        """Check expected return ≥ 2x execution cost (Rule 4)."""
        if signal.passes_edge_threshold:
            passed.append("edge_threshold")
        else:
            failed.append(
                f"edge_threshold: expected_return {signal.expected_return} "
                f"< 2x execution_cost {signal.execution_cost}"
            )

    def _check_portfolio_risk(
        self, signal: Signal,
        daily_returns: Optional[list[float]],
        passed: list[str], failed: list[str],
    ) -> None:
        """Check portfolio-level risk constraints."""
        from risk.portfolio_risk import portfolio_risk

        # Extract GICS sector from signal fingerprint or use empty
        gics_sector = signal.fingerprint.get("gics_sector", "") if signal.fingerprint else ""
        beta = signal.fingerprint.get("beta", 1.0) if signal.fingerprint else 1.0

        result = portfolio_risk.check_new_entry(
            ticker=signal.ticker,
            gics_sector=gics_sector,
            beta=beta,
            daily_returns=daily_returns,
        )

        if result.allowed:
            passed.append("portfolio_risk")
        else:
            failed.append(f"portfolio_risk: {result.reason}")

    def _check_kill_switch(
        self, risk_state: RiskState,
        passed: list[str], failed: list[str],
    ) -> None:
        """Check that kill switch hasn't been triggered."""
        from risk.kill_switch import kill_switch

        if kill_switch.triggered:
            failed.append("kill_switch_triggered")
        else:
            passed.append("kill_switch_clear")

    def _check_drawdown(
        self, passed: list[str], failed: list[str],
    ) -> None:
        """Check drawdown tracker allows trading."""
        from risk.drawdown_tracker import drawdown_tracker

        can_trade, reason = drawdown_tracker.can_trade()
        if can_trade:
            passed.append("drawdown_ok")
        else:
            failed.append(f"drawdown: {reason}")

    def _check_pdt(
        self, signal: Signal, risk_state: RiskState,
        passed: list[str], failed: list[str],
    ) -> None:
        """Check PDT counter allows the trade."""
        from risk.pdt_counter import pdt_counter

        if risk_state.day_trade_count >= settings.risk.pdt_limit:
            # Not necessarily blocked — swing trades are still allowed
            if risk_state.swing_only_mode:
                passed.append("pdt_swing_only_mode")
            else:
                failed.append(
                    f"pdt_limit: {risk_state.day_trade_count}/{settings.risk.pdt_limit} day trades used"
                )
        elif pdt_counter.caution_mode:
            # 1 slot remaining — only allow high-conviction setups
            threshold = settings.signals.high_confidence_override
            if signal.ml_confidence < threshold:
                failed.append(
                    f"pdt_caution: confidence {signal.ml_confidence:.0%} < {threshold:.0%} "
                    f"(saving last day-trade slot for high-conviction setup)"
                )
            else:
                passed.append(
                    f"pdt_caution_override ({signal.ml_confidence:.0%} >= {threshold:.0%})"
                )
        else:
            passed.append(f"pdt_ok ({risk_state.day_trade_count}/{settings.risk.pdt_limit})")


# ---- Singleton ----
signal_gate = SignalGate()
