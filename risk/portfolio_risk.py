"""
Portfolio-level risk controls (Rule 7).

- Max 2 positions per GICS sector
- Max 3 correlated positions (EWMA > 0.75)
- Portfolio beta to SPY ≤ configured cap
- Option-book concentration caps for delta / premium / vega / gamma
- Supports two-stage option enforcement:
  - normalized candidate precheck during signal approval
  - exact-size recheck immediately before execution

Usage:
    from risk.portfolio_risk import portfolio_risk
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import numpy as np

from config.settings import settings
from core.models import OptionExposure, PortfolioGreekSnapshot
from risk.limits import resolve_active_portfolio_limits  # single source of truth
from strategy.options_policy import is_aggressive_paper_options_mode

logger = logging.getLogger(__name__)


def required_option_greek_fields() -> tuple[str, ...]:
    """Return the Greek fields required for the currently enabled option caps."""
    fields = ["delta"]
    if (
        settings.risk.max_gross_vega_dollars_per_iv_point > 0
        or settings.risk.max_ticker_gross_vega_dollars_per_iv_point > 0
    ):
        fields.append("vega")
    if settings.risk.max_gross_gamma_1pct_dollars > 0:
        fields.append("gamma")
    return tuple(fields)


def build_option_exposure(
    *,
    ticker: str,
    expiry: date,
    contracts: int,
    entry_price: float,
    underlying_price: float,
    delta: float | None,
    gamma: float | None,
    theta: float | None,
    vega: float | None,
    position_sign: int = 1,
    missing_fields: tuple[str, ...] = (),
) -> OptionExposure:
    """Build a normalized per-position option exposure record."""
    signed_contracts = abs(int(contracts)) * (1 if position_sign >= 0 else -1)
    delta_value = float(delta or 0.0)
    gamma_value = float(gamma or 0.0)
    theta_value = float(theta or 0.0)
    vega_value = float(vega or 0.0)
    gross_premium = abs(int(contracts)) * 100.0 * max(float(entry_price or 0.0), 0.0)
    signed_delta = signed_contracts * 100.0 * delta_value
    signed_gamma = signed_contracts * 100.0 * gamma_value
    signed_theta = signed_contracts * 100.0 * theta_value
    signed_vega = signed_contracts * 100.0 * vega_value
    dollar_gamma_1pct = signed_gamma * max(float(underlying_price or 0.0), 0.0) * 0.01
    return OptionExposure(
        ticker=ticker,
        expiry=expiry,
        contracts=signed_contracts,
        entry_price=float(entry_price or 0.0),
        underlying_price=float(underlying_price or 0.0),
        signed_delta=signed_delta,
        signed_gamma=signed_gamma,
        signed_theta=signed_theta,
        signed_vega=signed_vega,
        gross_premium=gross_premium,
        dollar_gamma_1pct=dollar_gamma_1pct,
        missing_fields=tuple(sorted(set(missing_fields))),
    )


def build_portfolio_greek_snapshot(
    exposures: list[OptionExposure],
    *,
    as_of: date | None = None,
    missing_positions: list[str] | None = None,
    required_fields: tuple[str, ...] | None = None,
) -> PortfolioGreekSnapshot:
    """Aggregate an option-book Greek snapshot from position-level exposures."""
    as_of = as_of or datetime.now(UTC).date()
    missing_positions = missing_positions or []
    required_fields = required_fields or required_option_greek_fields()

    ticker_net_delta: dict[str, float] = defaultdict(float)
    ticker_gross_vega: dict[str, float] = defaultdict(float)
    ticker_gross_premium: dict[str, float] = defaultdict(float)
    expiry_gross_premium: dict[str, float] = defaultdict(float)

    snapshot = PortfolioGreekSnapshot(
        required_greek_fields=required_fields,
        missing_positions=list(missing_positions),
    )

    front_week_cutoff = as_of + timedelta(days=7)
    for exposure in exposures:
        snapshot.net_delta += exposure.signed_delta
        snapshot.gross_delta += abs(exposure.signed_delta)
        snapshot.gross_vega += abs(exposure.signed_vega)
        snapshot.gross_gamma_1pct += abs(exposure.dollar_gamma_1pct)
        snapshot.gross_theta += abs(exposure.signed_theta)
        snapshot.gross_premium += exposure.gross_premium

        ticker_net_delta[exposure.ticker] += exposure.signed_delta
        ticker_gross_vega[exposure.ticker] += abs(exposure.signed_vega)
        ticker_gross_premium[exposure.ticker] += exposure.gross_premium

        expiry_key = exposure.expiry.isoformat()
        expiry_gross_premium[expiry_key] += exposure.gross_premium
        if exposure.expiry <= front_week_cutoff:
            snapshot.front_week_gross_premium += exposure.gross_premium

    snapshot.ticker_net_delta = dict(ticker_net_delta)
    snapshot.ticker_gross_vega = dict(ticker_gross_vega)
    snapshot.ticker_gross_premium = dict(ticker_gross_premium)
    snapshot.expiry_gross_premium = dict(expiry_gross_premium)
    return snapshot


@dataclass
class OpenPosition:
    """Minimal position info needed for portfolio risk checks."""

    ticker: str
    gics_sector: str
    beta: float
    contracts: int
    daily_returns: list[float] | None = None  # recent daily returns for correlation
    asset_class: str = "us_equity"
    option_exposures: list[OptionExposure] = field(default_factory=list)
    option_greeks_complete: bool = True
    option_greeks_missing_symbols: list[str] = field(default_factory=list)
    # True when this position was opened as a reversal trade (bounce/fade).
    # Used by signal_gate._check_reversal_constraints to enforce max-concurrent
    # reversal cap.  Always False for positions sourced from the live broker
    # (they carry no reversal metadata); set True by _build_new_option_position.
    is_reversal_trade: bool = False


@dataclass
class PortfolioCheckResult:
    """Result of portfolio risk check for a new entry."""

    allowed: bool
    reason: str
    sector_count: int = 0
    max_correlation: float = 0.0
    portfolio_beta: float = 0.0
    portfolio_greek_snapshot: PortfolioGreekSnapshot | None = None
    post_trade_portfolio_greek_snapshot: PortfolioGreekSnapshot | None = None
    candidate_option_exposure: OptionExposure | None = None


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

    Enforces sector limits, correlation limits, beta cap, and option-book Greek
    concentration caps before allowing new position entries. For options, the
    caller may supply either a normalized candidate exposure or the exact
    execution-sized exposure; the same caps apply in both stages.
    """

    def __init__(self):
        self.open_positions: list[OpenPosition] = []

    def update_positions(self, positions: list[OpenPosition]) -> None:
        """Replace the current position list (called on fill events)."""
        self.open_positions = positions
        logger.debug("Portfolio risk updated: %s open positions", len(positions))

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

    def get_portfolio_greek_snapshot(self, *, as_of: date | None = None) -> PortfolioGreekSnapshot:
        """Aggregate the current option-book Greek snapshot from tracked open positions."""
        exposures: list[OptionExposure] = []
        missing_positions: list[str] = []
        for position in self.open_positions:
            exposures.extend(position.option_exposures)
            if not position.option_greeks_complete:
                missing_positions.extend(
                    position.option_greeks_missing_symbols or [position.ticker]
                )
        return build_portfolio_greek_snapshot(
            exposures,
            as_of=as_of,
            missing_positions=missing_positions,
            required_fields=required_option_greek_fields(),
        )

    def get_max_correlation(
        self, new_returns: list[float], span: int = None
    ) -> tuple[float, str | None]:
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
                        a.daily_returns, b.daily_returns, settings.risk.correlation_lookback_days
                    )
                    if abs(corr) > threshold:
                        count += 1

        return count

    def _check_option_exposure_caps(
        self,
        *,
        account_value: float,
        candidate_exposure: OptionExposure,
        post_snapshot: PortfolioGreekSnapshot,
    ) -> str | None:
        """Return a blocking reason when the option-book caps are exceeded."""
        risk_cfg = settings.risk
        ticker = candidate_exposure.ticker
        expiry_key = candidate_exposure.expiry.isoformat()
        portfolio_delta_cap = (
            float(account_value) * float(risk_cfg.max_abs_portfolio_net_delta_pct_equity)
            if float(risk_cfg.max_abs_portfolio_net_delta_pct_equity) > 0
            else float(risk_cfg.max_abs_portfolio_net_delta_shares)
        )
        ticker_delta_cap = (
            float(account_value) * float(risk_cfg.max_abs_ticker_net_delta_pct_equity)
            if float(risk_cfg.max_abs_ticker_net_delta_pct_equity) > 0
            else float(risk_cfg.max_abs_ticker_net_delta_shares)
        )

        if abs(post_snapshot.net_delta) > portfolio_delta_cap:
            return (
                f"portfolio option net delta {post_snapshot.net_delta:.0f} exceeds cap "
                f"{portfolio_delta_cap:.0f}"
            )
        ticker_net_delta = abs(post_snapshot.ticker_net_delta.get(ticker, 0.0))
        if ticker_net_delta > ticker_delta_cap:
            return (
                f"{ticker} option net delta {ticker_net_delta:.0f} exceeds per-ticker cap "
                f"{ticker_delta_cap:.0f}"
            )

        gross_premium_cap = account_value * risk_cfg.max_gross_premium_pct_equity
        if post_snapshot.gross_premium > gross_premium_cap:
            return (
                f"gross premium ${post_snapshot.gross_premium:.0f} exceeds cap "
                f"${gross_premium_cap:.0f}"
            )

        ticker_gross_premium_cap = account_value * risk_cfg.max_ticker_gross_premium_pct_equity
        ticker_gross_premium = post_snapshot.ticker_gross_premium.get(ticker, 0.0)
        if ticker_gross_premium > ticker_gross_premium_cap:
            return (
                f"{ticker} gross premium ${ticker_gross_premium:.0f} exceeds per-ticker cap "
                f"${ticker_gross_premium_cap:.0f}"
            )

        single_expiry_cap = account_value * risk_cfg.max_single_expiry_premium_pct_equity
        expiry_gross_premium = post_snapshot.expiry_gross_premium.get(expiry_key, 0.0)
        if expiry_gross_premium > single_expiry_cap:
            return (
                f"expiry {expiry_key} gross premium ${expiry_gross_premium:.0f} exceeds cap "
                f"${single_expiry_cap:.0f}"
            )

        front_week_cap = account_value * risk_cfg.max_front_week_premium_pct_equity
        if post_snapshot.front_week_gross_premium > front_week_cap:
            return (
                f"front-week gross premium ${post_snapshot.front_week_gross_premium:.0f} exceeds cap "
                f"${front_week_cap:.0f}"
            )

        if risk_cfg.max_gross_vega_dollars_per_iv_point > 0:
            if post_snapshot.gross_vega > risk_cfg.max_gross_vega_dollars_per_iv_point:
                return (
                    f"gross vega {post_snapshot.gross_vega:.0f} exceeds cap "
                    f"{risk_cfg.max_gross_vega_dollars_per_iv_point:.0f}"
                )
        if risk_cfg.max_ticker_gross_vega_dollars_per_iv_point > 0:
            ticker_gross_vega = post_snapshot.ticker_gross_vega.get(ticker, 0.0)
            if ticker_gross_vega > risk_cfg.max_ticker_gross_vega_dollars_per_iv_point:
                return (
                    f"{ticker} gross vega {ticker_gross_vega:.0f} exceeds per-ticker cap "
                    f"{risk_cfg.max_ticker_gross_vega_dollars_per_iv_point:.0f}"
                )
        if risk_cfg.max_gross_gamma_1pct_dollars > 0:
            if post_snapshot.gross_gamma_1pct > risk_cfg.max_gross_gamma_1pct_dollars:
                return (
                    f"gross gamma 1pct ${post_snapshot.gross_gamma_1pct:.0f} exceeds cap "
                    f"${risk_cfg.max_gross_gamma_1pct_dollars:.0f}"
                )

        return None

    def check_new_entry(
        self,
        ticker: str,
        gics_sector: str,
        beta: float,
        daily_returns: list[float] | None = None,
        *,
        asset_class: str = "us_equity",
        candidate_option_exposure: OptionExposure | None = None,
        account_value: float | None = None,
        fail_closed_on_missing_option_greeks: bool = False,
    ) -> PortfolioCheckResult:
        """
        Check if a new position entry is allowed by portfolio constraints.

        Returns PortfolioCheckResult with allowed=True/False and reason.
        """
        sector_count = self.get_sector_count(gics_sector)
        current_beta = self.get_portfolio_beta()
        current_greek_snapshot = self.get_portfolio_greek_snapshot()
        option_post_snapshot: PortfolioGreekSnapshot | None = None

        # 0. Duplicate ticker — never open a second position in the same name
        if any(p.ticker == ticker for p in self.open_positions):
            return PortfolioCheckResult(
                allowed=False,
                reason=f"duplicate ticker: {ticker} already open",
                sector_count=sector_count,
                portfolio_beta=current_beta,
                portfolio_greek_snapshot=current_greek_snapshot,
                candidate_option_exposure=candidate_option_exposure,
            )

        # 0b. Option-book exposure caps — always enforce for option entries, even
        # when aggressive paper mode relaxes the generic sector/correlation/beta
        # gates that are still used for both stocks and options.
        if asset_class == "option":
            if candidate_option_exposure is None:
                if fail_closed_on_missing_option_greeks:
                    return PortfolioCheckResult(
                        allowed=False,
                        reason=f"missing option exposure for {ticker} candidate",
                        sector_count=sector_count,
                        portfolio_beta=current_beta,
                        portfolio_greek_snapshot=current_greek_snapshot,
                    )
            else:
                required_fields = current_greek_snapshot.required_greek_fields
                missing_candidate_fields = [
                    field
                    for field in required_fields
                    if field in candidate_option_exposure.missing_fields
                ]
                # Warn on stale/missing open-book Greeks (common for near-expiry 0DTE
                # contracts where the broker chain omits Greeks) but do NOT hard-block.
                # Those positions are already in the book — we can't unwind them by
                # refusing new entries. Block only when the *candidate* Greeks are
                # unknown, since that means we can't measure what we're about to buy.
                if current_greek_snapshot.missing_positions:
                    import logging as _logging

                    _logging.getLogger(__name__).warning(
                        "open book missing Greeks for %s — Greek cap checks understated, proceeding",
                        ", ".join(sorted(current_greek_snapshot.missing_positions)),
                    )
                if fail_closed_on_missing_option_greeks and missing_candidate_fields:
                    return PortfolioCheckResult(
                        allowed=False,
                        reason=f"candidate missing Greeks ({', '.join(sorted(missing_candidate_fields))})",
                        sector_count=sector_count,
                        portfolio_beta=current_beta,
                        portfolio_greek_snapshot=current_greek_snapshot,
                        candidate_option_exposure=candidate_option_exposure,
                    )
                if account_value is None or account_value <= 0:
                    return PortfolioCheckResult(
                        allowed=False,
                        reason="missing account value for option portfolio exposure check",
                        sector_count=sector_count,
                        portfolio_beta=current_beta,
                        portfolio_greek_snapshot=current_greek_snapshot,
                        candidate_option_exposure=candidate_option_exposure,
                    )

                current_exposures: list[OptionExposure] = []
                for position in self.open_positions:
                    current_exposures.extend(position.option_exposures)
                post_snapshot = build_portfolio_greek_snapshot(
                    current_exposures + [candidate_option_exposure],
                    missing_positions=list(current_greek_snapshot.missing_positions),
                    required_fields=required_fields,
                )
                option_post_snapshot = post_snapshot
                exposure_block = self._check_option_exposure_caps(
                    account_value=float(account_value),
                    candidate_exposure=candidate_option_exposure,
                    post_snapshot=post_snapshot,
                )
                if exposure_block is not None:
                    return PortfolioCheckResult(
                        allowed=False,
                        reason=f"option exposure: {exposure_block}",
                        sector_count=sector_count,
                        portfolio_beta=current_beta,
                        portfolio_greek_snapshot=current_greek_snapshot,
                        post_trade_portfolio_greek_snapshot=post_snapshot,
                        candidate_option_exposure=candidate_option_exposure,
                    )

        # Aggressive paper options intentionally keeps the gate broad on the
        # generic sector / beta / correlation / max-open constraints, but still
        # honors duplicate ticker and option-book concentration caps above.
        if is_aggressive_paper_options_mode(settings_obj=settings):
            return PortfolioCheckResult(
                allowed=True,
                reason="ok_aggressive_paper_options",
                sector_count=sector_count,
                portfolio_beta=current_beta,
                portfolio_greek_snapshot=current_greek_snapshot,
                post_trade_portfolio_greek_snapshot=option_post_snapshot,
                candidate_option_exposure=candidate_option_exposure,
            )

        # 1. Max open positions
        max_pos, max_sector, beta_cap = resolve_active_portfolio_limits()
        if len(self.open_positions) >= max_pos:
            return PortfolioCheckResult(
                allowed=False,
                reason=f"max open positions ({max_pos}) reached",
                sector_count=sector_count,
                portfolio_beta=current_beta,
                portfolio_greek_snapshot=current_greek_snapshot,
                candidate_option_exposure=candidate_option_exposure,
            )

        # 2. Sector limit
        if sector_count >= max_sector:
            return PortfolioCheckResult(
                allowed=False,
                reason=f"sector '{gics_sector}' at limit ({sector_count}/{max_sector})",
                sector_count=sector_count,
                portfolio_beta=current_beta,
                portfolio_greek_snapshot=current_greek_snapshot,
                candidate_option_exposure=candidate_option_exposure,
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
                        f"correlation {max_corr:.2f} with {corr_ticker} exceeds threshold {threshold}"
                    ),
                    sector_count=sector_count,
                    max_correlation=max_corr,
                    portfolio_beta=current_beta,
                    portfolio_greek_snapshot=current_greek_snapshot,
                    candidate_option_exposure=candidate_option_exposure,
                )

        # 4. Portfolio beta cap
        if current_beta + abs(beta) > beta_cap:
            return PortfolioCheckResult(
                allowed=False,
                reason=(
                    f"portfolio beta {current_beta:.2f} + {abs(beta):.2f} would exceed cap {beta_cap}"
                ),
                sector_count=sector_count,
                max_correlation=max_corr,
                portfolio_beta=current_beta,
                portfolio_greek_snapshot=current_greek_snapshot,
                candidate_option_exposure=candidate_option_exposure,
            )

        return PortfolioCheckResult(
            allowed=True,
            reason="ok",
            sector_count=sector_count,
            max_correlation=max_corr,
            portfolio_beta=current_beta,
            portfolio_greek_snapshot=current_greek_snapshot,
            post_trade_portfolio_greek_snapshot=option_post_snapshot,
            candidate_option_exposure=candidate_option_exposure,
        )


# ---- Singleton ----
portfolio_risk = PortfolioRisk()
