"""Tests for risk/portfolio_risk.py — sector, correlation, beta checks."""

from contextlib import contextmanager

import pytest
import numpy as np
from config.settings import settings
from risk.portfolio_risk import (
    PortfolioRisk,
    OpenPosition,
    _ewma_correlation,
    resolve_active_portfolio_limits,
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

        with _temporary_trade_settings(trade_mode="options", options_mode="aggressive", mode="paper"):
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
                ticker="AAPL", gics_sector="Technology", beta=1.2,
                contracts=1, daily_returns=base,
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
                ticker="AAPL", gics_sector="Technology", beta=1.0,
                contracts=1, daily_returns=a,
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

        with _temporary_trade_settings(trade_mode="options", options_mode="aggressive", mode="paper"):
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

        with _temporary_trade_settings(trade_mode="options", options_mode="aggressive", mode="paper"):
            result = pr.check_new_entry("QQQ", "ETF", 1.0)

        assert not result.allowed
        assert "duplicate ticker" in result.reason


def test_resolve_active_portfolio_limits_uses_aggressive_option_overrides():
    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        limits = resolve_active_portfolio_limits()

    assert limits == (8, 2, 5.0)


class TestPositionManagement:
    def test_add_and_remove(self):
        pr = PortfolioRisk()
        pr.add_position(OpenPosition(ticker="AAPL", gics_sector="Tech", beta=1.0, contracts=1))
        assert len(pr.open_positions) == 1
        pr.remove_position("AAPL")
        assert len(pr.open_positions) == 0
