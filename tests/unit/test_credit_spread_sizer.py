from __future__ import annotations

from risk.position_sizer import calculate_credit_spread_size


def test_basic_sizing():
    result = calculate_credit_spread_size(
        account_value=100_000,
        spread_width=5.0,
        net_credit_per_spread=1.50,
        regime_multiplier=1.0,
        risk_budget_override=1_000.0,  # explicit budget avoids settings dependency
    )
    # max_risk_per_spread = (5.0 - 1.50) * 100 = 350
    # contracts = floor(1_000 / 350) = 2
    assert result.contracts == 2
    assert abs(result.risk_per_contract - 350.0) < 0.01
    assert result.reason is None


def test_regime_multiplier_scales_contracts():
    full = calculate_credit_spread_size(
        account_value=100_000,
        spread_width=5.0,
        net_credit_per_spread=1.50,
        regime_multiplier=1.0,
    )
    half = calculate_credit_spread_size(
        account_value=100_000,
        spread_width=5.0,
        net_credit_per_spread=1.50,
        regime_multiplier=0.5,
    )
    assert half.contracts < full.contracts


def test_zero_contracts_when_credit_exceeds_width():
    result = calculate_credit_spread_size(
        account_value=100_000,
        spread_width=2.0,
        net_credit_per_spread=3.0,  # impossible but tests the guard
        regime_multiplier=1.0,
    )
    assert result.contracts == 0
    assert result.reason is not None
    assert "max risk" in result.reason


def test_zero_contracts_when_account_zero():
    result = calculate_credit_spread_size(
        account_value=0,
        spread_width=5.0,
        net_credit_per_spread=1.50,
        regime_multiplier=1.0,
    )
    assert result.contracts == 0


def test_drawdown_multiplier_overrides_streak():
    with_drawdown = calculate_credit_spread_size(
        account_value=100_000,
        spread_width=5.0,
        net_credit_per_spread=1.50,
        regime_multiplier=1.0,
        drawdown_multiplier=0.5,
        streak_multiplier=2.0,
    )
    no_drawdown = calculate_credit_spread_size(
        account_value=100_000,
        spread_width=5.0,
        net_credit_per_spread=1.50,
        regime_multiplier=1.0,
        drawdown_multiplier=1.0,
        streak_multiplier=1.0,
    )
    assert with_drawdown.contracts < no_drawdown.contracts
    assert with_drawdown.streak_was_applied is False


def test_vix_multiplier_reduces_contracts():
    normal = calculate_credit_spread_size(
        account_value=100_000,
        spread_width=5.0,
        net_credit_per_spread=1.50,
        regime_multiplier=1.0,
        vix_multiplier=1.0,
    )
    elevated = calculate_credit_spread_size(
        account_value=100_000,
        spread_width=5.0,
        net_credit_per_spread=1.50,
        regime_multiplier=1.0,
        vix_multiplier=0.7,
    )
    assert elevated.contracts <= normal.contracts


def test_risk_budget_override():
    result = calculate_credit_spread_size(
        account_value=100_000,
        spread_width=5.0,
        net_credit_per_spread=1.50,
        regime_multiplier=1.0,
        risk_budget_override=1_050.0,
    )
    # contracts = floor(1_050 / 350) = 3
    assert result.contracts == 3
    assert result.risk_budget == 1_050.0
