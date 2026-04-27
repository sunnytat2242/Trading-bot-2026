"""
Signal gate — Rule 4 pre-trade checklist enforcement.

Every trade must pass ALL:
- Minervini trend template (Stage 2 or Stage 4)
- ML confidence ≥ 60%
- 2+ confirming indicators
- 3:1 R/R minimum
- Edge threshold (expected return ≥ 2x execution cost)
- Portfolio risk checks
  - Stocks: sector / correlation / beta
  - Options: same plus Greek-aware option-book precheck using a candidate OptionExposure
- Risk state checks (kill switch, drawdown, PDT)

Usage:
    from strategy.signal_gate import signal_gate
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from config.settings import settings
from core.clock import market_clock
from core.events import EventType, event_bus
from core.models import Bar, OptionExposure, OptionType, Regime, RiskState, Signal
from risk.portfolio_risk import OpenPosition

if TYPE_CHECKING:
    from strategy.options_policy import OptionsModePolicy

logger = logging.getLogger(__name__)


def _resolve_minervini_bypass_label(signal: Signal) -> str:
    fingerprint = signal.fingerprint or {}
    thesis_source = str(fingerprint.get("thesis_source") or "").strip().lower()
    if thesis_source == "dealer_tape_flow":
        setup_type = str(fingerprint.get("dealer_tape_setup_type") or "").strip()
        if setup_type:
            return f"minervini_skipped (dealer tape {setup_type.replace('_', ' ')})"
        return "minervini_skipped (dealer tape setup)"
    if thesis_source == "macro_momentum":
        return "minervini_skipped (macro momentum setup)"
    if thesis_source == "uw_flow":
        return "minervini_skipped (uw flow setup)"
    return "minervini_skipped (bypass setup)"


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
        open_positions: list[OpenPosition],
        daily_returns: list[float] | None = None,
        options_policy: OptionsModePolicy | None = None,
        *,
        asset_class: str = "stock",
        candidate_option_exposure: OptionExposure | None = None,
        account_value: float | None = None,
        fail_closed_on_missing_option_greeks: bool = False,
        mechanical_approval_mode: bool = False,
    ) -> GateResult:
        """
        Run the full pre-trade checklist against a signal.

        Args:
            signal: The candidate trade signal.
            bars: Historical bars for the ticker (for Minervini check).
            risk_state: Current risk state snapshot.
            open_positions: Gate-time typed open-position view for reversal concurrency.
            daily_returns: Recent daily returns for correlation check.
            asset_class: "stock" or "option" for portfolio-risk routing.
            candidate_option_exposure: Normalized option-book precheck exposure for options.
            account_value: Current account equity for premium/Greek concentration checks.
            fail_closed_on_missing_option_greeks: Whether missing option Greeks block the trade.

        Returns:
            GateResult with pass/fail and detailed check results.
        """
        passed = []
        failed = []

        # 1. Minervini trend template (skipped for reversal trades — they are by
        #    definition counter-trend and will always fail Minervini checks)
        is_reversal = bool(signal.fingerprint and signal.fingerprint.get("is_reversal_trade"))
        bypass_minervini = bool(
            signal.fingerprint and signal.fingerprint.get("bypass_minervini_gate")
        )
        if not is_reversal and not bypass_minervini:
            self._check_minervini(signal, bars, passed, failed)
        elif bypass_minervini:
            passed.append(_resolve_minervini_bypass_label(signal))
        else:
            passed.append("minervini_skipped (reversal trade)")

        # 2. ML confidence
        self._check_ml_confidence(
            signal,
            passed,
            failed,
            mechanical_approval_mode=mechanical_approval_mode,
        )

        # 3. Confirming indicators
        self._check_confirming_indicators(signal, passed, failed, options_policy)

        # 4. Risk/reward ratio
        self._check_rr_ratio(
            signal,
            risk_state,
            passed,
            failed,
            asset_class=asset_class,
        )

        # 5. Edge threshold
        self._check_edge_threshold(signal, passed, failed, asset_class=asset_class)

        # 6. Live option contract quality
        self._check_option_contract_quality(
            signal,
            passed,
            failed,
            asset_class=asset_class,
            options_policy=options_policy,
        )

        # 7. Portfolio risk
        self._check_portfolio_risk(
            signal,
            daily_returns,
            passed,
            failed,
            asset_class=asset_class,
            candidate_option_exposure=candidate_option_exposure,
            account_value=account_value,
            fail_closed_on_missing_option_greeks=fail_closed_on_missing_option_greeks,
        )

        # 8. Kill switch
        self._check_kill_switch(risk_state, passed, failed)

        # 9. Drawdown
        self._check_drawdown(passed, failed)

        # 10. PDT
        self._check_pdt(
            signal,
            risk_state,
            passed,
            failed,
            mechanical_approval_mode=mechanical_approval_mode,
        )

        # 11. Reversal-specific constraints (time window, max concurrent, enabled flag)
        if is_reversal:
            self._check_reversal_constraints(signal, open_positions, options_policy, passed, failed)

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
            ts = datetime.now(UTC).isoformat()
            for fail in failed:
                gate_name = fail.split(":")[0].strip()
                logger.info(
                    json.dumps(
                        {
                            "event": "trade_rejected",
                            "ticker": signal.ticker,
                            "gate": gate_name,
                            "failing_value": fail,
                            "timestamp": ts,
                        }
                    )
                )
            await event_bus.publish(
                EventType.SIGNAL_BLOCKED,
                {
                    "ticker": signal.ticker,
                    "direction": signal.resolved_thesis_direction.value,
                    "reason": reason,
                    "all_failures": failed,
                },
            )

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
        self,
        signal: Signal,
        bars: list[Bar],
        passed: list[str],
        failed: list[str],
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
        self,
        signal: Signal,
        passed: list[str],
        failed: list[str],
        *,
        mechanical_approval_mode: bool = False,
    ) -> None:
        """Check ML model confidence meets threshold."""
        if mechanical_approval_mode:
            passed.append("ml_confidence_skipped_mechanical_mode")
            return

        threshold = settings.signals.ml_confidence_threshold

        # High confidence override: skip other ML checks if very high
        if signal.ml_confidence >= settings.signals.high_confidence_override:
            passed.append(f"ml_confidence_high_override ({signal.ml_confidence:.0%})")
            return

        if signal.ml_confidence >= threshold:
            passed.append(f"ml_confidence ({signal.ml_confidence:.0%})")
        else:
            failed.append(f"ml_confidence {signal.ml_confidence:.0%} < {threshold:.0%}")

    def _check_confirming_indicators(
        self,
        signal: Signal,
        passed: list[str],
        failed: list[str],
        options_policy: OptionsModePolicy | None = None,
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
        self,
        signal: Signal,
        risk_state: RiskState,
        passed: list[str],
        failed: list[str],
        *,
        asset_class: str = "stock",
    ) -> None:
        """Check risk/reward ratio."""
        if asset_class == "option":
            passed.append("rr_ratio (deferred until live contract economics)")
            return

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
        self,
        signal: Signal,
        passed: list[str],
        failed: list[str],
        *,
        asset_class: str = "stock",
    ) -> None:
        """Check expected return ≥ 2x execution cost (Rule 4)."""
        if asset_class == "option":
            passed.append("edge_threshold (deferred until live contract economics)")
            return

        if signal.passes_edge_threshold:
            passed.append("edge_threshold")
        else:
            failed.append(
                f"edge_threshold: expected_return {signal.expected_return} "
                f"< 2x execution_cost {signal.execution_cost}"
            )

    def _check_option_contract_quality(
        self,
        signal: Signal,
        passed: list[str],
        failed: list[str],
        *,
        asset_class: str = "stock",
        options_policy: OptionsModePolicy | None = None,
    ) -> None:
        """Fail closed when gate-time option preflight already shows bad economics."""
        if asset_class != "option" or options_policy is None:
            return

        fingerprint = signal.fingerprint or {}

        def _safe_float(key: str) -> float | None:
            value = fingerprint.get(key)
            if value is None:
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        local_failures: list[str] = []
        spread_pct = _safe_float("gate_quote_spread_pct")
        if spread_pct is not None and spread_pct > options_policy.max_spread_pct:
            local_failures.append(
                "option_contract_quality: spread "
                f"{spread_pct:.1%} > {options_policy.max_spread_pct:.1%}"
            )

        # EV proxy is skipped when hv_20 < 5% annualised: bars are insufficient
        # (synthetic test data or new tickers) and the IV-richness penalty inflates
        # the proxy to a meaninglessly negative value.
        hv_20 = _safe_float("hv_20")
        ev_proxy_reliable = hv_20 is None or hv_20 >= 0.05

        ev_proxy = _safe_float("gate_ev_proxy")
        if (
            ev_proxy_reliable
            and ev_proxy is not None
            and ev_proxy < settings.option_ev.min_ev_proxy_dollars
        ):
            local_failures.append(
                "option_contract_quality: EV proxy "
                f"${ev_proxy:.0f}/contract < ${settings.option_ev.min_ev_proxy_dollars:.0f}"
            )

        ev_proxy_ratio = _safe_float("gate_ev_proxy_ratio")
        if (
            ev_proxy_reliable
            and ev_proxy_ratio is not None
            and ev_proxy_ratio < settings.option_ev.min_ev_proxy_premium_ratio
        ):
            local_failures.append(
                "option_contract_quality: EV proxy ratio "
                f"{ev_proxy_ratio:.2f} < {settings.option_ev.min_ev_proxy_premium_ratio:.2f}"
            )

        if local_failures:
            failed.extend(local_failures)
        elif any(
            key in fingerprint
            for key in ("gate_quote_spread_pct", "gate_ev_proxy", "gate_ev_proxy_ratio")
        ):
            passed.append("option_contract_quality")

    def _check_portfolio_risk(
        self,
        signal: Signal,
        daily_returns: list[float] | None,
        passed: list[str],
        failed: list[str],
        *,
        asset_class: str = "stock",
        candidate_option_exposure: OptionExposure | None = None,
        account_value: float | None = None,
        fail_closed_on_missing_option_greeks: bool = False,
    ) -> None:
        """Check portfolio-level risk constraints for stocks and option-book exposure."""
        from risk.portfolio_risk import portfolio_risk

        # Extract portfolio context from the signal fingerprint.
        gics_sector = signal.fingerprint.get("gics_sector", "") if signal.fingerprint else ""
        beta = signal.fingerprint.get("beta", 1.0) if signal.fingerprint else 1.0

        result = portfolio_risk.check_new_entry(
            ticker=signal.ticker,
            gics_sector=gics_sector,
            beta=beta,
            daily_returns=daily_returns,
            asset_class=asset_class,
            candidate_option_exposure=candidate_option_exposure,
            account_value=account_value,
            fail_closed_on_missing_option_greeks=fail_closed_on_missing_option_greeks,
        )

        if asset_class == "option":
            # Persist a compact audit snapshot on the signal so later stages can
            # explain what the normalized precheck saw before final sizing.
            current_snapshot = result.portfolio_greek_snapshot
            post_snapshot = result.post_trade_portfolio_greek_snapshot or current_snapshot
            fingerprint = signal.fingerprint or {}
            signal.fingerprint = fingerprint
            fingerprint["portfolio_greek_precheck"] = {
                "normalized_contracts": (
                    int(candidate_option_exposure.contracts)
                    if candidate_option_exposure is not None
                    else 0
                ),
                "candidate_gross_premium": (
                    float(candidate_option_exposure.gross_premium)
                    if candidate_option_exposure is not None
                    else 0.0
                ),
                "current_net_delta": (
                    float(current_snapshot.net_delta) if current_snapshot is not None else 0.0
                ),
                "current_gross_vega": (
                    float(current_snapshot.gross_vega) if current_snapshot is not None else 0.0
                ),
                "current_gross_gamma_1pct": (
                    float(current_snapshot.gross_gamma_1pct)
                    if current_snapshot is not None
                    else 0.0
                ),
                "current_gross_premium": (
                    float(current_snapshot.gross_premium) if current_snapshot is not None else 0.0
                ),
                "post_net_delta": (
                    float(post_snapshot.net_delta) if post_snapshot is not None else 0.0
                ),
                "post_gross_vega": (
                    float(post_snapshot.gross_vega) if post_snapshot is not None else 0.0
                ),
                "post_gross_gamma_1pct": (
                    float(post_snapshot.gross_gamma_1pct) if post_snapshot is not None else 0.0
                ),
                "post_gross_premium": (
                    float(post_snapshot.gross_premium) if post_snapshot is not None else 0.0
                ),
            }
            logger.info(
                "Option portfolio precheck %s: net_delta %.0f -> %.0f, gross_vega %.0f -> %.0f, "
                "gross_gamma_1pct $%.0f -> $%.0f, gross_premium $%.0f -> $%.0f",
                signal.ticker,
                current_snapshot.net_delta if current_snapshot is not None else 0.0,
                post_snapshot.net_delta if post_snapshot is not None else 0.0,
                current_snapshot.gross_vega if current_snapshot is not None else 0.0,
                post_snapshot.gross_vega if post_snapshot is not None else 0.0,
                current_snapshot.gross_gamma_1pct if current_snapshot is not None else 0.0,
                post_snapshot.gross_gamma_1pct if post_snapshot is not None else 0.0,
                current_snapshot.gross_premium if current_snapshot is not None else 0.0,
                post_snapshot.gross_premium if post_snapshot is not None else 0.0,
            )

        if result.allowed:
            passed.append("portfolio_risk")
        else:
            if asset_class == "option" and signal.fingerprint is not None:
                signal.fingerprint["portfolio_greek_block_reason"] = result.reason
            failed.append(f"portfolio_risk: {result.reason}")

    def _check_kill_switch(
        self,
        risk_state: RiskState,
        passed: list[str],
        failed: list[str],
    ) -> None:
        """Check that kill switch hasn't been triggered."""
        from risk.kill_switch import kill_switch

        if kill_switch.triggered:
            failed.append("kill_switch_triggered")
        else:
            passed.append("kill_switch_clear")

    def _check_drawdown(
        self,
        passed: list[str],
        failed: list[str],
    ) -> None:
        """Check drawdown tracker allows trading."""
        from risk.drawdown_tracker import drawdown_tracker

        can_trade, reason = drawdown_tracker.can_trade()
        if can_trade:
            passed.append("drawdown_ok")
        else:
            failed.append(f"drawdown: {reason}")

    def _check_reversal_constraints(
        self,
        signal: Signal,
        open_positions: list[OpenPosition],
        options_policy: OptionsModePolicy | None,
        passed: list[str],
        failed: list[str],
    ) -> None:
        """Reversal-specific guardrails: enabled flag, time window, max concurrent, regime.

        open_positions must already reflect both broker-held reversal trades and any
        earlier same-cycle reversal signals that cleared the gate.
        """
        # Guard: reversal must be enabled for this mode
        if options_policy is not None and not options_policy.reversal_enabled:
            failed.append("reversal_disabled: reversal trades off in stable mode")
            return

        # Guard: only trade reversals in the first hour (9:30-10:30 ET).
        # Research finding: first-hour reversals have the best volume confirmation
        # and lowest spread-widening risk. Last-hour reversals are avoided because
        # IV crush and widening spreads dominate after 15:00 ET.
        now_et = market_clock.now_et()
        time_minutes = now_et.hour * 60 + now_et.minute
        first_hour_start = 9 * 60 + 30  # 9:30 ET
        first_hour_end = 10 * 60 + 30  # 10:30 ET
        in_window = first_hour_start <= time_minutes <= first_hour_end
        if not in_window:
            failed.append(
                f"reversal_time_window: reversals only 09:30-10:30 ET "
                f"(now {now_et.strftime('%H:%M')} ET)"
            )
            return

        # Guard: regime check — disable in mean-reversion / choppy regime (ADX < 20).
        # In a choppy market, intraday "reversals" whipsaw repeatedly with no follow-through.
        from strategy.regime_classifier import regime_classifier

        current_regime = regime_classifier.current_regime
        if current_regime == Regime.MEAN_REVERSION:
            failed.append(
                "reversal_regime: MEAN_REVERSION regime (ADX<20) disables reversal entries "
                "(high false-positive rate in choppy markets)"
            )
            return

        # Guard: max 1 concurrent reversal trade.
        max_reversal = options_policy.reversal_max_concurrent if options_policy else 1
        open_reversal_count = sum(1 for pos in open_positions if pos.is_reversal_trade)
        if open_reversal_count >= max_reversal:
            failed.append(
                f"reversal_max_concurrent: {open_reversal_count} reversal(s) already open "
                f"(max={max_reversal})"
            )
            return

        strength = signal.fingerprint.get("reversal_strength", 0.0) if signal.fingerprint else 0.0
        passed.append(f"reversal_ok (strength={strength:.2f})")

    def _check_pdt(
        self,
        signal: Signal,
        risk_state: RiskState,
        passed: list[str],
        failed: list[str],
        *,
        mechanical_approval_mode: bool = False,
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
            if mechanical_approval_mode:
                passed.append("pdt_caution_skipped_mechanical_mode")
                return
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
