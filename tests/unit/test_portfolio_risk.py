"""Tests for risk/portfolio_risk.py — sector, correlation, beta, and option-book checks."""

from contextlib import contextmanager
from datetime import date, timedelta

import numpy as np
import pytest

from config.settings import settings
from risk.limits import resolve_active_portfolio_limits
from risk.portfolio_risk import (
    OpenPosition,
    PortfolioRisk,
    _ewma_correlation,
    build_option_exposure,
)


@contextmanager
def _temporary_trade_settings(*, trade_mode: str, options_mode: str, mode: str | None = None):
    original_trade_mode = settings.trade_mode
    original_options_mode = settings.options.options_mode
    original_mode = settings.mode
    settings.trade_mode = trade_mode
    settings.options.options_mode = options_mode
    if mode is not None:
        settings.mode = mode
    try:
        yield
    finally:
        settings.trade_mode = original_trade_mode
        settings.options.options_mode = original_options_mode
        settings.mode = original_mode


@contextmanager
def _temporary_risk_overrides(**overrides):
    originals = {key: getattr(settings.risk, key) for key in overrides}
    for key, value in overrides.items():
        setattr(settings.risk, key, value)
    try:
        yield
    finally:
        for key, value in originals.items():
            setattr(settings.risk, key, value)


def _make_option_position(
    *,
    ticker: str,
    contracts: int,
    delta: float,
    gamma: float = 0.02,
    theta: float = -0.08,
    vega: float = 0.14,
    entry_price: float = 5.0,
    underlying_price: float = 100.0,
    expiry: date | None = None,
    gics_sector: str = "Technology",
    beta: float = 1.0,
    missing_fields: tuple[str, ...] = (),
) -> OpenPosition:
    expiry = expiry or (date.today() + timedelta(days=21))
    exposure = build_option_exposure(
        ticker=ticker,
        expiry=expiry,
        contracts=contracts,
        entry_price=entry_price,
        underlying_price=underlying_price,
        delta=delta,
        gamma=gamma,
        theta=theta,
        vega=vega,
        missing_fields=missing_fields,
    )
    return OpenPosition(
        ticker=ticker,
        gics_sector=gics_sector,
        beta=beta,
        contracts=contracts,
        asset_class="option",
        option_exposures=[exposure],
        option_greeks_complete=not missing_fields,
        option_greeks_missing_symbols=(
            [f"{ticker}: {', '.join(missing_fields)}"] if missing_fields else []
        ),
    )


class TestEWMACorrelation:
    def test_perfect_correlation(self):
        returns = [0.01, -0.02, 0.03, -0.01, 0.02, 0.01, -0.03, 0.02, 0.01, -0.01]
        corr = _ewma_correlation(returns, returns, span=10)
        assert corr == pytest.approx(1.0)

    def test_negative_correlation(self):
        a = [0.01, -0.02, 0.03, -0.01, 0.02, 0.01, -0.03, 0.02, 0.01, -0.01]
        b = [-x for x in a]
        corr = _ewma_correlation(a, b, span=10)
        assert corr == pytest.approx(-1.0)

    def test_uncorrelated(self):
        np.random.seed(42)
        a = list(np.random.normal(0, 0.02, 100))
        b = list(np.random.normal(0, 0.02, 100))
        corr = _ewma_correlation(a, b, span=10)
        assert abs(corr) < 0.5  # low correlation

    def test_insufficient_data(self):
        corr = _ewma_correlation([0.01], [0.02], span=10)
        assert corr == 0.0

    def test_bounded(self):
        a = list(np.random.normal(0, 0.02, 50))
        b = list(np.random.normal(0, 0.02, 50))
        corr = _ewma_correlation(a, b, span=10)
        assert -1.0 <= corr <= 1.0


class TestSectorLimits:
    def test_sector_allowed(self):
        pr = PortfolioRisk()
        result = pr.check_new_entry("AAPL", "Technology", 1.2)
        assert result.allowed

    def test_sector_blocked(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            OpenPosition(ticker="AAPL", gics_sector="Technology", beta=1.2, contracts=1),
            OpenPosition(ticker="MSFT", gics_sector="Technology", beta=1.0, contracts=1),
        ]
        with _temporary_trade_settings(trade_mode="stocks", options_mode="aggressive"):
            result = pr.check_new_entry("NVDA", "Technology", 1.5)
        assert not result.allowed
        assert "sector" in result.reason.lower()

    def test_different_sector_allowed(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            OpenPosition(ticker="AAPL", gics_sector="Technology", beta=0.5, contracts=1),
            OpenPosition(ticker="MSFT", gics_sector="Technology", beta=0.5, contracts=1),
        ]
        result = pr.check_new_entry("JPM", "Financials", 0.8)
        assert result.allowed

    def test_aggressive_paper_options_skips_sector_block(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            OpenPosition(ticker="AAPL", gics_sector="Technology", beta=0.5, contracts=1),
            OpenPosition(ticker="MSFT", gics_sector="Technology", beta=0.5, contracts=1),
        ]

        with _temporary_trade_settings(
            trade_mode="options", options_mode="aggressive", mode="paper"
        ):
            result = pr.check_new_entry("NVDA", "Technology", 0.8)

        assert result.allowed


class TestCorrelationBlocking:
    def test_high_correlation_blocked(self):
        pr = PortfolioRisk()
        # Two very correlated series
        base = [0.01, -0.02, 0.03, -0.01, 0.02, 0.01, -0.03, 0.02, 0.01, -0.01]
        similar = [x * 1.1 for x in base]  # scaled version = perfect correlation

        pr.open_positions = [
            OpenPosition(
                ticker="AAPL",
                gics_sector="Technology",
                beta=1.2,
                contracts=1,
                daily_returns=base,
            ),
        ]
        with _temporary_trade_settings(trade_mode="stocks", options_mode="aggressive"):
            result = pr.check_new_entry("MSFT", "Software", 1.0, daily_returns=similar)
        assert not result.allowed
        assert "correlation" in result.reason.lower()

    def test_uncorrelated_allowed(self):
        pr = PortfolioRisk()
        np.random.seed(42)
        a = list(np.random.normal(0, 0.02, 50))
        b = list(np.random.normal(0, 0.02, 50))

        pr.open_positions = [
            OpenPosition(
                ticker="AAPL",
                gics_sector="Technology",
                beta=1.0,
                contracts=1,
                daily_returns=a,
            ),
        ]
        result = pr.check_new_entry("GLD", "Commodities", 0.1, daily_returns=b)
        assert result.allowed


class TestBetaCap:
    def test_beta_within_cap(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            OpenPosition(ticker="AAPL", gics_sector="Technology", beta=0.5, contracts=1),
        ]
        result = pr.check_new_entry("MSFT", "Software", 0.8)
        assert result.allowed

    def test_beta_exceeds_cap(self):
        pr = PortfolioRisk()
        # Fill with 4 high-beta positions: 4 × 1.2 = 4.8; adding 1.0 → 5.8 > 5.0 cap
        pr.open_positions = [
            OpenPosition(ticker=f"T{i}", gics_sector="Technology", beta=1.2, contracts=1)
            for i in range(4)
        ]
        with _temporary_trade_settings(trade_mode="stocks", options_mode="aggressive"):
            result = pr.check_new_entry("TSLA", "Consumer", 1.0)
        # 4.8 + 1.0 = 5.8 > 5.0 cap
        assert not result.allowed
        assert "beta" in result.reason.lower()

    def test_aggressive_paper_options_skips_beta_cap(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            OpenPosition(ticker=f"T{i}", gics_sector=f"Sector{i}", beta=1.2, contracts=1)
            for i in range(4)
        ]

        with _temporary_trade_settings(
            trade_mode="options", options_mode="aggressive", mode="paper"
        ):
            result = pr.check_new_entry("TSLA", "Consumer", 1.0)

        assert result.allowed


class TestMaxPositions:
    def test_max_positions_reached(self):
        pr = PortfolioRisk()
        # Fill to max (default 5)
        pr.open_positions = [
            OpenPosition(ticker=f"T{i}", gics_sector=f"Sector{i}", beta=0.3, contracts=1)
            for i in range(5)
        ]
        with _temporary_trade_settings(trade_mode="stocks", options_mode="aggressive"):
            result = pr.check_new_entry("NEW", "Other", 0.5)
        assert not result.allowed
        assert "max open positions" in result.reason

    def test_aggressive_options_max_positions_override_allows_eighth_slot(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            OpenPosition(ticker=f"T{i}", gics_sector=f"Sector{i}", beta=0.3, contracts=1)
            for i in range(7)
        ]

        with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
            result = pr.check_new_entry("NEW", "Other", 0.5)

        assert result.allowed

    def test_aggressive_paper_options_still_blocks_duplicate_ticker(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            OpenPosition(ticker="QQQ", gics_sector="ETF", beta=1.0, contracts=4),
        ]

        with _temporary_trade_settings(
            trade_mode="options", options_mode="aggressive", mode="paper"
        ):
            result = pr.check_new_entry("QQQ", "ETF", 1.0)

        assert not result.allowed
        assert "duplicate ticker" in result.reason


def test_resolve_active_portfolio_limits_uses_aggressive_option_overrides():
    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        limits = resolve_active_portfolio_limits()

    assert limits == (8, 2, 5.0)


# ---------------------------------------------------------------------------
# Single-source-of-truth: verify both callers receive identical outputs
# ---------------------------------------------------------------------------


def test_portfolio_risk_and_constructor_receive_same_limits_options_mode():
    """Both callers import from risk.limits — verify they see the same values."""
    import risk.portfolio_risk as pr_module
    import strategy.portfolio_constructor as pc_module

    # Both modules should re-export the same function object
    assert pr_module.resolve_active_portfolio_limits is pc_module.resolve_active_portfolio_limits

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        pr_limits = pr_module.resolve_active_portfolio_limits()
        pc_limits = pc_module.resolve_active_portfolio_limits()

    assert pr_limits == pc_limits


def test_portfolio_risk_and_constructor_receive_same_limits_stock_mode():
    import risk.portfolio_risk as pr_module
    import strategy.portfolio_constructor as pc_module

    with _temporary_trade_settings(trade_mode="stocks", options_mode="stable"):
        pr_limits = pr_module.resolve_active_portfolio_limits()
        pc_limits = pc_module.resolve_active_portfolio_limits()

    assert pr_limits == pc_limits


class TestPositionManagement:
    def test_add_and_remove(self):
        pr = PortfolioRisk()
        pr.add_position(OpenPosition(ticker="AAPL", gics_sector="Tech", beta=1.0, contracts=1))
        assert len(pr.open_positions) == 1
        pr.remove_position("AAPL")
        assert len(pr.open_positions) == 0


class TestOptionPortfolioExposureLimits:
    def test_portfolio_net_delta_block(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            _make_option_position(ticker="SPY", contracts=10, delta=-0.40, gics_sector="ETF"),
        ]
        candidate = build_option_exposure(
            ticker="QQQ",
            expiry=date.today() + timedelta(days=21),
            contracts=4,
            entry_price=6.0,
            underlying_price=450.0,
            delta=-0.35,
            gamma=0.02,
            theta=-0.09,
            vega=0.16,
        )

        with (
            _temporary_trade_settings(trade_mode="options", options_mode="stable"),
            _temporary_risk_overrides(
                max_abs_portfolio_net_delta_shares=500,
                max_abs_portfolio_net_delta_pct_equity=0.005,
            ),
        ):
            result = pr.check_new_entry(
                "QQQ",
                "ETF",
                1.0,
                asset_class="option",
                candidate_option_exposure=candidate,
                account_value=100_000,
                fail_closed_on_missing_option_greeks=True,
            )

        assert not result.allowed
        assert "net delta" in result.reason

    def test_per_ticker_delta_block(self):
        pr = PortfolioRisk()
        candidate = build_option_exposure(
            ticker="MSFT",
            expiry=date.today() + timedelta(days=28),
            contracts=12,
            entry_price=4.0,
            underlying_price=420.0,
            delta=0.45,
            gamma=0.02,
            theta=-0.07,
            vega=0.12,
        )

        with (
            _temporary_trade_settings(trade_mode="options", options_mode="stable"),
            _temporary_risk_overrides(
                max_abs_ticker_net_delta_shares=500,
                max_abs_ticker_net_delta_pct_equity=0.005,
            ),
        ):
            result = pr.check_new_entry(
                "MSFT",
                "Technology",
                1.0,
                asset_class="option",
                candidate_option_exposure=candidate,
                account_value=100_000,
                fail_closed_on_missing_option_greeks=True,
            )

        assert not result.allowed
        assert "per-ticker cap" in result.reason

    def test_single_expiry_premium_block(self):
        pr = PortfolioRisk()
        shared_expiry = date.today() + timedelta(days=21)
        pr.open_positions = [
            _make_option_position(
                ticker="SPY",
                contracts=10,
                delta=-0.30,
                entry_price=8.0,
                expiry=shared_expiry,
                gics_sector="ETF",
            ),
        ]
        candidate = build_option_exposure(
            ticker="QQQ",
            expiry=shared_expiry,
            contracts=5,
            entry_price=7.0,
            underlying_price=450.0,
            delta=-0.32,
            gamma=0.02,
            theta=-0.08,
            vega=0.14,
        )

        with (
            _temporary_trade_settings(trade_mode="options", options_mode="stable"),
            _temporary_risk_overrides(max_single_expiry_premium_pct_equity=0.10),
        ):
            result = pr.check_new_entry(
                "QQQ",
                "ETF",
                1.0,
                asset_class="option",
                candidate_option_exposure=candidate,
                account_value=100_000,
                fail_closed_on_missing_option_greeks=True,
            )

        assert not result.allowed
        assert "expiry" in result.reason

    def test_front_week_premium_block(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            _make_option_position(
                ticker="SPY",
                contracts=8,
                delta=-0.30,
                entry_price=7.0,
                expiry=date.today() + timedelta(days=4),
                gics_sector="ETF",
            ),
        ]
        candidate = build_option_exposure(
            ticker="IWM",
            expiry=date.today() + timedelta(days=5),
            contracts=4,
            entry_price=7.0,
            underlying_price=210.0,
            delta=-0.35,
            gamma=0.03,
            theta=-0.09,
            vega=0.11,
        )

        with (
            _temporary_trade_settings(trade_mode="options", options_mode="stable"),
            _temporary_risk_overrides(max_front_week_premium_pct_equity=0.08),
        ):
            result = pr.check_new_entry(
                "IWM",
                "ETF",
                1.0,
                asset_class="option",
                candidate_option_exposure=candidate,
                account_value=100_000,
                fail_closed_on_missing_option_greeks=True,
            )

        assert not result.allowed
        assert "front-week" in result.reason

    def test_vega_block(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            _make_option_position(ticker="AAPL", contracts=10, delta=0.30, vega=0.18),
        ]
        candidate = build_option_exposure(
            ticker="AMZN",
            expiry=date.today() + timedelta(days=28),
            contracts=6,
            entry_price=6.0,
            underlying_price=180.0,
            delta=0.30,
            gamma=0.03,
            theta=-0.08,
            vega=0.22,
        )

        with (
            _temporary_trade_settings(trade_mode="options", options_mode="stable"),
            _temporary_risk_overrides(
                max_gross_vega_dollars_per_iv_point=300,
                max_ticker_gross_vega_dollars_per_iv_point=1000,
            ),
        ):
            result = pr.check_new_entry(
                "AMZN",
                "Consumer",
                1.0,
                asset_class="option",
                candidate_option_exposure=candidate,
                account_value=100_000,
                fail_closed_on_missing_option_greeks=True,
            )

        assert not result.allowed
        assert "gross vega" in result.reason

    def test_gamma_block(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            _make_option_position(
                ticker="NVDA",
                contracts=8,
                delta=0.35,
                gamma=0.08,
                underlying_price=900.0,
            ),
        ]
        candidate = build_option_exposure(
            ticker="AMD",
            expiry=date.today() + timedelta(days=14),
            contracts=4,
            entry_price=4.5,
            underlying_price=170.0,
            delta=0.32,
            gamma=0.07,
            theta=-0.08,
            vega=0.10,
        )

        with (
            _temporary_trade_settings(trade_mode="options", options_mode="stable"),
            _temporary_risk_overrides(max_gross_gamma_1pct_dollars=60),
        ):
            result = pr.check_new_entry(
                "AMD",
                "Technology",
                1.0,
                asset_class="option",
                candidate_option_exposure=candidate,
                account_value=100_000,
                fail_closed_on_missing_option_greeks=True,
            )

        assert not result.allowed
        assert "gamma 1pct" in result.reason

    def test_stock_path_still_works_without_option_exposure(self):
        pr = PortfolioRisk()

        with (
            _temporary_trade_settings(trade_mode="stocks", options_mode="aggressive"),
            _temporary_risk_overrides(
                max_abs_portfolio_net_delta_shares=1,
                max_abs_portfolio_net_delta_pct_equity=0.0,
            ),
        ):
            result = pr.check_new_entry(
                "JPM",
                "Financials",
                0.8,
                asset_class="stock",
                account_value=100_000,
                fail_closed_on_missing_option_greeks=True,
            )

        assert result.allowed

    def test_portfolio_net_delta_cap_scales_with_account_value(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            _make_option_position(ticker="SPY", contracts=10, delta=-0.40, gics_sector="ETF"),
        ]
        candidate = build_option_exposure(
            ticker="QQQ",
            expiry=date.today() + timedelta(days=21),
            contracts=4,
            entry_price=6.0,
            underlying_price=450.0,
            delta=-0.35,
            gamma=0.02,
            theta=-0.09,
            vega=0.16,
        )

        with (
            _temporary_trade_settings(trade_mode="options", options_mode="stable"),
            _temporary_risk_overrides(
                max_abs_portfolio_net_delta_shares=0,
                max_abs_portfolio_net_delta_pct_equity=0.02,
            ),
        ):
            small_account = pr.check_new_entry(
                "QQQ",
                "ETF",
                1.0,
                asset_class="option",
                candidate_option_exposure=candidate,
                account_value=20_000,
                fail_closed_on_missing_option_greeks=True,
            )
            large_account = pr.check_new_entry(
                "QQQ",
                "ETF",
                1.0,
                asset_class="option",
                candidate_option_exposure=candidate,
                account_value=100_000,
                fail_closed_on_missing_option_greeks=True,
            )

        assert not small_account.allowed
        assert "exceeds cap 400" in small_account.reason
        assert large_account.allowed

    def test_portfolio_net_delta_pct_overrides_fixed_share_floor(self):
        pr = PortfolioRisk()
        pr.open_positions = [
            _make_option_position(ticker="SPY", contracts=10, delta=-0.40, gics_sector="ETF"),
        ]
        candidate = build_option_exposure(
            ticker="QQQ",
            expiry=date.today() + timedelta(days=21),
            contracts=4,
            entry_price=6.0,
            underlying_price=450.0,
            delta=-0.35,
            gamma=0.02,
            theta=-0.09,
            vega=0.16,
        )

        with (
            _temporary_trade_settings(trade_mode="options", options_mode="stable"),
            _temporary_risk_overrides(
                max_abs_portfolio_net_delta_shares=10_000,
                max_abs_portfolio_net_delta_pct_equity=0.005,
            ),
        ):
            result = pr.check_new_entry(
                "QQQ",
                "ETF",
                1.0,
                asset_class="option",
                candidate_option_exposure=candidate,
                account_value=100_000,
                fail_closed_on_missing_option_greeks=True,
            )

        assert not result.allowed
        assert "exceeds cap 500" in result.reason
