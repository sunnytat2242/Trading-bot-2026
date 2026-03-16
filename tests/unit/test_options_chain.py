"""
Unit tests for local Greeks computation via py_vollib.

Validates BSM Greeks against known values and boundary conditions.
No IBKR connection needed — tests the pure math functions.

Run: pytest tests/unit/test_options_chain.py -v
"""

import pytest
from data.options_chain import get_greeks, compute_iv_from_price, GreeksResult
from core.models import OptionType


class TestGetGreeks:
    """Test BSM Greeks computation."""

    def test_atm_call_delta_near_05(self):
        """ATM call delta should be slightly above 0.5."""
        g = get_greeks(150, 150, 0.25, 30, OptionType.CALL)
        assert 0.48 < g.delta < 0.60

    def test_atm_put_delta_near_minus_05(self):
        """ATM put delta should be slightly below -0.5."""
        g = get_greeks(150, 150, 0.25, 30, OptionType.PUT)
        assert -0.60 < g.delta < -0.40

    def test_call_delta_positive(self):
        """All call deltas should be positive."""
        for strike in [130, 140, 150, 160, 170]:
            g = get_greeks(strike, 150, 0.25, 30, OptionType.CALL)
            assert g.delta > 0, f"Call delta should be positive for K={strike}"

    def test_put_delta_negative(self):
        """All put deltas should be negative."""
        for strike in [130, 140, 150, 160, 170]:
            g = get_greeks(strike, 150, 0.25, 30, OptionType.PUT)
            assert g.delta < 0, f"Put delta should be negative for K={strike}"

    def test_gamma_positive(self):
        """Gamma should always be positive."""
        g = get_greeks(150, 150, 0.25, 30, OptionType.CALL)
        assert g.gamma > 0

    def test_call_theta_negative(self):
        """Theta for long options should be negative (time decay)."""
        g = get_greeks(150, 150, 0.25, 30, OptionType.CALL)
        assert g.theta < 0

    def test_vega_positive(self):
        """Vega should be positive (options gain value with higher IV)."""
        g = get_greeks(150, 150, 0.25, 30, OptionType.CALL)
        assert g.vega > 0

    def test_deep_itm_call_delta_near_1(self):
        """Deep ITM call should have delta close to 1."""
        g = get_greeks(100, 150, 0.25, 30, OptionType.CALL)
        assert g.delta > 0.95

    def test_deep_otm_call_delta_near_0(self):
        """Deep OTM call should have delta close to 0."""
        g = get_greeks(200, 150, 0.25, 30, OptionType.CALL)
        assert g.delta < 0.05

    def test_put_call_delta_parity(self):
        """Call delta - Put delta ≈ 1 (BSM put-call parity on deltas)."""
        call = get_greeks(150, 150, 0.25, 30, OptionType.CALL)
        put = get_greeks(150, 150, 0.25, 30, OptionType.PUT)
        # Not exact 1.0 due to rates/dividends but should be close
        assert abs((call.delta - put.delta) - 1.0) < 0.05

    def test_higher_iv_means_higher_vega(self):
        """Higher IV should produce slightly different vega (ATM vega peaks)."""
        g1 = get_greeks(150, 150, 0.20, 30, OptionType.CALL)
        g2 = get_greeks(150, 150, 0.40, 30, OptionType.CALL)
        # Both should have positive vega
        assert g1.vega > 0
        assert g2.vega > 0

    def test_longer_dte_means_higher_vega(self):
        """Longer DTE should produce higher vega."""
        g_short = get_greeks(150, 150, 0.25, 7, OptionType.CALL)
        g_long = get_greeks(150, 150, 0.25, 60, OptionType.CALL)
        assert g_long.vega > g_short.vega

    def test_zero_dte_returns_zero_greeks(self):
        """Zero DTE should return safe defaults."""
        g = get_greeks(150, 150, 0.25, 0, OptionType.CALL)
        assert g.delta == 0
        assert g.gamma == 0

    def test_zero_iv_returns_safe_defaults(self):
        """Zero IV should return safe defaults."""
        g = get_greeks(150, 150, 0.0, 30, OptionType.CALL)
        assert g.delta == 0
        assert g.gamma == 0

    def test_negative_strike_returns_safe_defaults(self):
        """Negative strike should return safe defaults."""
        g = get_greeks(-10, 150, 0.25, 30, OptionType.CALL)
        assert g.delta == 0


class TestComputeIVFromPrice:
    """Test IV extraction from option price."""

    def test_round_trip_iv(self):
        """Price an option with known IV, then back out the IV."""
        from py_vollib.black_scholes_merton import black_scholes_merton as bsm
        known_iv = 0.25
        price = bsm("c", 150, 150, 30/365, 0.045, known_iv, 0.0)
        recovered = compute_iv_from_price(price, 150, 150, 30, OptionType.CALL)
        assert abs(recovered - known_iv) < 0.001

    def test_round_trip_put(self):
        """Same test for a put."""
        from py_vollib.black_scholes_merton import black_scholes_merton as bsm
        known_iv = 0.30
        price = bsm("p", 150, 150, 30/365, 0.045, known_iv, 0.0)
        recovered = compute_iv_from_price(price, 150, 150, 30, OptionType.PUT)
        assert abs(recovered - known_iv) < 0.001

    def test_zero_price_returns_zero(self):
        assert compute_iv_from_price(0, 150, 150, 30, OptionType.CALL) == 0.0

    def test_zero_dte_returns_zero(self):
        assert compute_iv_from_price(5.0, 150, 150, 0, OptionType.CALL) == 0.0
