"""
Portfolio-level risk controls (Rule 7).

- Max 2 positions per GICS sector
- Max 3 correlated positions (EWMA > 0.75)
- Portfolio beta to SPY ≤ 2.0 net equivalent
- 10-day EWMA correlation matrix

Usage:
    from risk.portfolio_risk import portfolio_risk
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from config.settings import settings
from strategy.options_policy import is_aggressive_paper_options_mode, resolve_options_policy

logger = logging.getLogger(__name__)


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


@dataclass
class OpenPosition:
    """Minimal position info needed for portfolio risk checks."""
    ticker: str
    gics_sector: str
    beta: float
    contracts: int
    daily_returns: Optional[list[float]] = None  # recent daily returns for correlation


@dataclass
class PortfolioCheckResult:
    """Result of portfolio risk check for a new entry."""
    allowed: bool
    reason: str
    sector_count: int = 0
    max_correlation: float = 0.0
    portfolio_beta: float = 0.0


def _ewma_correlation(returns_a: list[float], returns_b: list[float], span: int = 10) -> float:
    """
    Compute EWMA correlation between two return series.

    Uses exponentially weighted covariance / (std_a × std_b).
    The span parameter controls decay (higher = slower decay).
    """
    n = min(len(returns_a), len(returns_b))
    if n < 3:
        return 0.0

    a = np.array(returns_a[-n:], dtype=np.float64)
    b = np.array(returns_b[-n:], dtype=np.float64)

    # EWMA weights (most recent gets highest weight)
    alpha = 2.0 / (span + 1)
    weights = np.array([(1 - alpha) ** i for i in range(n - 1, -1, -1)])
    weights /= weights.sum()

    mean_a = np.average(a, weights=weights)
    mean_b = np.average(b, weights=weights)

    cov = np.average((a - mean_a) * (b - mean_b), weights=weights)
    var_a = np.average((a - mean_a) ** 2, weights=weights)
    var_b = np.average((b - mean_b) ** 2, weights=weights)

    denom = math.sqrt(var_a * var_b)
    if denom < 1e-12:
        return 0.0

    corr = cov / denom
    return float(np.clip(corr, -1.0, 1.0))


class PortfolioRisk:
    """
    Portfolio-level risk manager.

    Enforces sector limits, correlation limits, and portfolio beta cap
    before allowing new position entries.
    """

    def __init__(self):
        self.open_positions: list[OpenPosition] = []

    def update_positions(self, positions: list[OpenPosition]) -> None:
        """Replace the current position list (called on fill events)."""
        self.open_positions = positions
        logger.debug(f"Portfolio risk updated: {len(positions)} open positions")

    def add_position(self, position: OpenPosition) -> None:
        """Add a single position after a fill."""
        self.open_positions.append(position)

    def remove_position(self, ticker: str) -> None:
        """Remove a position after exit."""
        self.open_positions = [p for p in self.open_positions if p.ticker != ticker]

    def get_sector_count(self, sector: str) -> int:
        """Count open positions in a given GICS sector."""
        return sum(1 for p in self.open_positions if p.gics_sector == sector)

    def get_portfolio_beta(self) -> float:
        """
        Sum of absolute underlying betas across open names.

        For options, raw contract count is a poor proxy for directional beta
        because premium, delta, and strike all matter. Using one beta weight
        per underlying keeps the portfolio-level signal bounded and avoids
        exaggerated blocking from multi-contract paper positions.
        """
        return sum(abs(p.beta) for p in self.open_positions)

    def get_max_correlation(
        self, new_returns: list[float], span: int = None
    ) -> tuple[float, Optional[str]]:
        """
        Find the maximum EWMA correlation between a new candidate and all
        open positions.

        Returns (max_corr, most_correlated_ticker).
        """
        if span is None:
            span = settings.risk.correlation_lookback_days

        max_corr = 0.0
        max_ticker = None

        for pos in self.open_positions:
            if pos.daily_returns is None or len(pos.daily_returns) < 3:
                continue
            corr = _ewma_correlation(new_returns, pos.daily_returns, span)
            if abs(corr) > abs(max_corr):
                max_corr = corr
                max_ticker = pos.ticker

        return max_corr, max_ticker

    def count_correlated_positions(self) -> int:
        """Count how many position pairs exceed the correlation threshold."""
        threshold = settings.risk.correlation_block_threshold
        count = 0

        for i in range(len(self.open_positions)):
            for j in range(i + 1, len(self.open_positions)):
                a = self.open_positions[i]
                b = self.open_positions[j]
                if a.daily_returns and b.daily_returns:
                    corr = _ewma_correlation(
                        a.daily_returns, b.daily_returns,
                        settings.risk.correlation_lookback_days,
                    )
                    if abs(corr) > threshold:
                        count += 1

        return count

    def check_new_entry(
        self,
        ticker: str,
        gics_sector: str,
        beta: float,
        daily_returns: Optional[list[float]] = None,
    ) -> PortfolioCheckResult:
        """
        Check if a new position entry is allowed by portfolio constraints.

        Returns PortfolioCheckResult with allowed=True/False and reason.
        """
        # 0. Duplicate ticker — never open a second position in the same name
        if any(p.ticker == ticker for p in self.open_positions):
            return PortfolioCheckResult(
                allowed=False,
                reason=f"duplicate ticker: {ticker} already open",
                sector_count=self.get_sector_count(gics_sector),
                portfolio_beta=self.get_portfolio_beta(),
            )

        # Aggressive paper options intentionally keeps the gate broad.
        # We still let later allocation / premium checks shape the book,
        # but we do not want beta/correlation/sector to suppress fresh ideas
        # before they can even reach selection.
        if is_aggressive_paper_options_mode(settings_obj=settings):
            return PortfolioCheckResult(
                allowed=True,
                reason="ok_aggressive_paper_options",
                sector_count=self.get_sector_count(gics_sector),
                portfolio_beta=self.get_portfolio_beta(),
            )

        # 1. Max open positions
        max_pos, max_sector, beta_cap = resolve_active_portfolio_limits()
        if len(self.open_positions) >= max_pos:
            return PortfolioCheckResult(
                allowed=False,
                reason=f"max open positions ({max_pos}) reached",
                sector_count=self.get_sector_count(gics_sector),
                portfolio_beta=self.get_portfolio_beta(),
            )

        # 2. Sector limit
        sector_count = self.get_sector_count(gics_sector)
        if sector_count >= max_sector:
            return PortfolioCheckResult(
                allowed=False,
                reason=f"sector '{gics_sector}' at limit ({sector_count}/{max_sector})",
                sector_count=sector_count,
                portfolio_beta=self.get_portfolio_beta(),
            )

        # 3. Correlation check
        max_corr = 0.0
        if daily_returns and len(daily_returns) >= 3:
            max_corr, corr_ticker = self.get_max_correlation(daily_returns)
            threshold = settings.risk.correlation_block_threshold
            if abs(max_corr) > threshold:
                return PortfolioCheckResult(
                    allowed=False,
                    reason=(
                        f"correlation {max_corr:.2f} with {corr_ticker} "
                        f"exceeds threshold {threshold}"
                    ),
                    sector_count=sector_count,
                    max_correlation=max_corr,
                    portfolio_beta=self.get_portfolio_beta(),
                )

        # 4. Portfolio beta cap
        current_beta = self.get_portfolio_beta()
        if current_beta + abs(beta) > beta_cap:
            return PortfolioCheckResult(
                allowed=False,
                reason=(
                    f"portfolio beta {current_beta:.2f} + {abs(beta):.2f} "
                    f"would exceed cap {beta_cap}"
                ),
                sector_count=sector_count,
                max_correlation=max_corr,
                portfolio_beta=current_beta,
            )

        return PortfolioCheckResult(
            allowed=True,
            reason="ok",
            sector_count=sector_count,
            max_correlation=max_corr,
            portfolio_beta=current_beta,
        )


# ---- Singleton ----
portfolio_risk = PortfolioRisk()
