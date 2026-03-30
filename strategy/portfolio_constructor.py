"""
Portfolio construction layer (Rule 10) — capital allocation.

Separates signal generation from allocation.
Ranks candidates by: (expected_return x confidence) / (risk_score x execution_cost)
Applies portfolio constraints at allocation time.

Usage:
    from strategy.portfolio_constructor import portfolio_constructor
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from config.settings import settings
from core.models import Direction, RiskState, Signal
from strategy.options_policy import is_aggressive_paper_options_mode, resolve_options_policy

logger = logging.getLogger(__name__)


@dataclass
class AllocationResult:
    """One allocation decision from the portfolio constructor."""

    ticker: str
    signal: Signal
    ai_conviction: int  # 0-100 from AI verdict
    allocated_risk_budget: float  # USD risk allocated
    rank_score: float  # composite ranking score
    size_multiplier: float  # from regime/drawdown
    reason: str  # why selected


class PortfolioConstructor:
    """
    Rank and allocate capital to AI-approved signals.

    Takes the output of the AI verdict layer (approved signals with conviction
    scores) and decides which trades actually get capital, respecting all
    portfolio-level constraints.
    """

    def __init__(self) -> None:
        self._held_tickers: set[str] = set()

    def update_held_tickers(self, tickers: set[str]) -> None:
        """Update the set of currently held tickers (call on fill/exit events)."""
        self._held_tickers = set(tickers)
        logger.debug(f"Held tickers updated: {self._held_tickers}")

    def _compute_rank_score(
        self,
        signal: Signal,
        ai_conviction: int,
    ) -> float:
        """
        Composite ranking score:
            conviction * (expected_return or 1.0) / (risk_score * execution_cost)

        A small deterministic whale-flow bonus can be attached upstream via
        signal.fingerprint["whale_score_adjust"]. This changes ranking only;
        it does not alter sizing or risk checks.

        Higher is better. Guards against division by zero.
        """
        conviction_norm = ai_conviction / 100.0
        expected_return = signal.expected_return if signal.expected_return is not None else 1.0
        risk_score = max(signal.risk_score, 0.01)
        execution_cost = max(signal.execution_cost, 0.001)
        whale_score_adjust = 0.0
        if isinstance(signal.fingerprint, dict):
            raw_adjust = signal.fingerprint.get("whale_score_adjust", 0.0)
            try:
                whale_score_adjust = float(raw_adjust or 0.0)
            except (TypeError, ValueError):
                whale_score_adjust = 0.0

        score = ((conviction_norm * expected_return) / (risk_score * execution_cost)) + (
            whale_score_adjust
        )
        return round(score, 6)

    async def construct(
        self,
        approved_signals: list[tuple],  # list of (Signal, AIVerdictResult) tuples
        risk_state: RiskState,
        account_value: float,
        max_risk_pct: float | None = None,
    ) -> list[AllocationResult]:
        """
        Rank and allocate capital to AI-approved signals.

        Steps:
            1. Compute rank score for each candidate.
            2. Sort descending by rank score.
            3. Walk the list, applying constraints one by one.
            4. Allocate risk budget to survivors.

        Constraints:
            1. Max open positions (settings.risk.max_open_positions, default 5)
            2. Max per sector (settings.risk.max_per_sector, default 2)
            3. Portfolio beta cap (settings.risk.portfolio_beta_cap, default 2.0)
            4. Available capital (don't exceed account)
            5. Skip if already holding same ticker
            6. Skip if effective size multiplier disallows trading

        Args:
            approved_signals: List of (Signal, AIVerdictResult) tuples from the
                AI verdict layer. AIVerdictResult must have a `conviction` int attribute.
            risk_state: Current portfolio risk snapshot.
            account_value: Current account equity in USD.

        Returns:
            List of AllocationResult, ordered by rank_score descending.
        """
        if not approved_signals:
            logger.debug("No approved signals to construct portfolio from")
            return []

        # Check if trading is allowed at all
        size_mult = risk_state.effective_size_multiplier
        if size_mult <= 0:
            logger.warning(
                f"Trading paused — effective_size_multiplier={size_mult} "
                f"(drawdown={risk_state.drawdown_pct:.1f}%)"
            )
            return []

        max_open, max_sector, beta_cap = resolve_active_portfolio_limits()
        resolved_max_risk_pct = (
            settings.risk.max_risk_per_trade_pct if max_risk_pct is None else max_risk_pct
        )

        # Track constraints as we allocate
        current_open = risk_state.open_positions
        current_beta = risk_state.portfolio_beta
        sector_counts: dict[str, int] = dict(risk_state.sector_exposure)
        total_allocated = 0.0

        # 1. Score and sort candidates
        scored: list[tuple[float, Signal, int]] = []
        for item in approved_signals:
            try:
                signal, verdict = item
                conviction = getattr(verdict, "conviction", 50)
                rank = self._compute_rank_score(signal, conviction)
                scored.append((rank, signal, conviction))
            except Exception as e:
                logger.error(f"Failed to score signal: {e}")
                continue

        scored.sort(key=lambda x: x[0], reverse=True)
        relaxed_aggressive_paper = is_aggressive_paper_options_mode(settings_obj=settings)
        if relaxed_aggressive_paper:
            scored = _interleave_by_thesis_direction(scored)
        logger.info(
            f"Portfolio constructor: {len(scored)} candidates scored, "
            f"{current_open}/{max_open} positions open"
        )

        # 2. Walk sorted list and apply constraints
        results: list[AllocationResult] = []

        for rank_score, signal, conviction in scored:
            ticker = signal.ticker
            signal_size_mult = 1.0
            if isinstance(signal.fingerprint, dict):
                raw_signal_mult = signal.fingerprint.get("macro_size_multiplier", 1.0)
                try:
                    signal_size_mult = max(float(raw_signal_mult), 0.0)
                except (TypeError, ValueError):
                    signal_size_mult = 1.0

            # Constraint 5: already holding
            if ticker in self._held_tickers:
                logger.debug(f"Skip {ticker}: already holding")
                continue

            if signal_size_mult <= 0:
                logger.debug(f"Skip {ticker}: signal size multiplier reduced allocation to zero")
                continue

            # Constraint 1: max open positions
            if current_open >= max_open:
                logger.debug(
                    f"Skip {ticker}: max open positions reached ({current_open}/{max_open})"
                )
                break  # sorted by rank, no point continuing

            # Constraint 2: sector limit
            # Use the regime fingerprint sector if available, else "Unknown"
            sector = signal.fingerprint.get("gics_sector", "Unknown")
            sector_count = sector_counts.get(sector, 0)
            if not relaxed_aggressive_paper and sector_count >= max_sector:
                logger.debug(
                    f"Skip {ticker}: sector '{sector}' at limit " f"({sector_count}/{max_sector})"
                )
                continue

            # Constraint 3: portfolio beta cap
            candidate_beta = signal.fingerprint.get("beta", 1.0)
            if not relaxed_aggressive_paper and current_beta + abs(candidate_beta) > beta_cap:
                logger.debug(
                    f"Skip {ticker}: portfolio beta {current_beta:.2f} + "
                    f"{abs(candidate_beta):.2f} would exceed cap {beta_cap}"
                )
                continue

            # Constraint 4: available capital
            risk_budget = account_value * resolved_max_risk_pct * size_mult * signal_size_mult
            if total_allocated + risk_budget > account_value:
                logger.debug(
                    f"Skip {ticker}: insufficient capital "
                    f"(allocated={total_allocated:.0f}, budget={risk_budget:.0f})"
                )
                continue

            # All constraints pass — allocate
            allocation = AllocationResult(
                ticker=ticker,
                signal=signal,
                ai_conviction=conviction,
                allocated_risk_budget=round(risk_budget, 2),
                rank_score=rank_score,
                size_multiplier=round(size_mult * signal_size_mult, 4),
                reason=(
                    f"rank={rank_score:.4f} conviction={conviction} "
                    f"sector={sector}({sector_count + 1}/{max_sector})"
                ),
            )
            results.append(allocation)

            # Update running constraint trackers
            current_open += 1
            current_beta += abs(candidate_beta)
            sector_counts[sector] = sector_count + 1
            total_allocated += risk_budget

            logger.info(
                f"Allocated {ticker}: budget=${risk_budget:.0f} "
                f"rank={rank_score:.4f} conviction={conviction}"
            )

        logger.info(
            f"Portfolio construction complete: {len(results)}/{len(scored)} "
            f"candidates allocated, total_risk=${total_allocated:.0f}"
        )
        return results


# ---- Singleton ----
portfolio_constructor = PortfolioConstructor()


def resolve_active_portfolio_limits() -> tuple[int, int, float]:
    """Return the portfolio caps for the active trade mode."""
    max_open = settings.risk.max_open_positions
    max_sector = settings.risk.max_per_sector
    beta_cap = settings.risk.portfolio_beta_cap

    if settings.trade_mode == "options":
        policy = resolve_options_policy(settings_obj=settings)
        max_open = policy.max_open_positions
        max_sector = policy.max_per_sector
        beta_cap = policy.portfolio_beta_cap

    return max_open, max_sector, beta_cap


def _interleave_by_thesis_direction(
    scored: list[tuple[float, Signal, int]],
) -> list[tuple[float, Signal, int]]:
    """Alternate bullish and bearish candidates to avoid one-sided clustering."""
    bullish = [item for item in scored if item[1].resolved_thesis_direction == Direction.LONG]
    bearish = [item for item in scored if item[1].resolved_thesis_direction == Direction.SHORT]
    if not bullish or not bearish:
        return scored

    interleaved: list[tuple[float, Signal, int]] = []
    while bullish or bearish:
        if bullish:
            interleaved.append(bullish.pop(0))
        if bearish:
            interleaved.append(bearish.pop(0))
    return interleaved
