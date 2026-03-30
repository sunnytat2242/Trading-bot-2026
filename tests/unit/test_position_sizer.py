"""Tests for risk/position_sizer.py — formula-driven position sizing."""

import pytest

from risk.position_sizer import (
    calculate_position_size,
    cap_contracts_to_premium,
    max_premium_check,
)


class TestBasicSizing:
    def test_basic_calculation(self):
        """Standard sizing: $100k account, $2 stop width, $0.10 spread."""
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
        )
        # risk_budget = 100k * 0.10 * 0.50 (entry_1) = $5000
        # effective_stop = |5-3| + 0.10 = $2.10
        # risk_per_contract = 2.10 * 100 = $210
        # raw = 5000 / 210 = 23.8 → floor = 23
        assert result.contracts == 23
        assert result.risk_per_contract == pytest.approx(210.0)

    def test_spread_cost_matters(self):
        """Wider spread should reduce contract count."""
        narrow = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.05,
            regime_multiplier=1.0,
        )
        wide = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=1.00,
            regime_multiplier=1.0,
        )
        assert wide.contracts <= narrow.contracts

    def test_zero_stop_returns_zero(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=5.00,
            spread_cost=0.0,
            regime_multiplier=1.0,
        )
        assert result.contracts == 0
        assert "effective_stop" in result.reason

    def test_zero_account_returns_zero(self):
        result = calculate_position_size(
            account_value=0,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
        )
        assert result.contracts == 0


class TestMultipliers:
    def test_regime_crisis_zeros_out(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=0.0,
        )
        assert result.contracts == 0

    def test_drawdown_paused_zeros_out(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            drawdown_multiplier=0.0,
        )
        assert result.contracts == 0

    def test_drawdown_overrides_streak(self):
        """When drawdown multiplier < 1.0, streak is ignored."""
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            streak_multiplier=1.25,  # winning streak (ignored)
            drawdown_multiplier=0.50,  # 8% drawdown
        )
        # Combined = 0.50 * 1.0 = 0.50 (streak ignored)
        assert result.combined_multiplier == pytest.approx(0.50)

    def test_streak_used_when_no_drawdown(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            streak_multiplier=0.50,  # losing streak
            drawdown_multiplier=1.0,  # no drawdown
        )
        assert result.combined_multiplier == pytest.approx(0.50)

    def test_mode_multiplier_reduces_contracts_when_enabled(self):
        aggressive = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            mode_multiplier=1.0,
        )
        stable = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            mode_multiplier=0.85,
        )

        assert aggressive.contracts > stable.contracts
        assert aggressive.mode_multiplier == pytest.approx(1.0)
        assert stable.mode_multiplier == pytest.approx(0.85)

    def test_vix_multiplier_reduces_contracts_when_enabled(self):
        base = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
        )
        penalized = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            vix_multiplier=0.70,
        )

        assert penalized.contracts < base.contracts
        assert penalized.vix_multiplier == pytest.approx(0.70)

    def test_confirmation_multiplier_reduces_contracts_when_enabled(self):
        base = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
        )
        penalized = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            confirmation_multiplier=0.50,
        )

        assert penalized.contracts < base.contracts
        assert penalized.confirmation_multiplier == pytest.approx(0.50)

    def test_session_regime_multiplier_reduces_contracts_when_enabled(self):
        base = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
        )
        penalized = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            session_regime_multiplier=0.80,
        )

        assert penalized.contracts < base.contracts
        assert penalized.session_regime_multiplier == pytest.approx(0.80)

    def test_cascade_multipliers_stack_multiplicatively(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=0.90,
            streak_multiplier=0.80,
            drawdown_multiplier=1.0,
            mode_multiplier=0.85,
            vix_multiplier=0.70,
            confirmation_multiplier=0.50,
            session_regime_multiplier=0.80,
        )

        assert result.combined_multiplier == pytest.approx(0.1714)

    def test_max_risk_pct_override_increases_contract_budget(self):
        base = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.01,
        )
        aggressive = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.05,
        )

        assert aggressive.risk_budget == pytest.approx(base.risk_budget * 5)
        assert aggressive.contracts > base.contracts

    def test_risk_budget_override_bypasses_default_budget_calculation(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=4.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.05,
            risk_budget_override=1_250.0,
        )

        assert result.risk_budget == pytest.approx(1_250.0)
        assert result.contracts == 11


class TestPyramiding:
    def test_options_entry_gets_full_budget(self):
        """Options enter a full position at once — no pyramid split."""
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            leg="options_entry",
        )
        # 100% of full budget: 100k * 0.10 = $10,000
        assert result.risk_budget == pytest.approx(10_000.0)

    def test_stock_entry_gets_full_budget(self):
        """Stock single-entry uses full budget (no pyramiding)."""
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            leg="stock_entry",
        )
        assert result.risk_budget == pytest.approx(10_000.0)

    def test_options_entry_gives_more_contracts_than_entry_1(self):
        """Regression: options_entry must never produce fewer contracts than entry_1."""
        options = calculate_position_size(
            account_value=92_000,
            entry_price=19.42,
            stop_price=11.65,
            spread_cost=0.25,
            regime_multiplier=0.5,
            leg="options_entry",
            max_risk_pct=0.02,
        )
        pyramid = calculate_position_size(
            account_value=92_000,
            entry_price=19.42,
            stop_price=11.65,
            spread_cost=0.25,
            regime_multiplier=0.5,
            leg="entry_1",
            max_risk_pct=0.02,
        )
        # options_entry should yield >= 1 contract; entry_1 was the bug (0 contracts)
        assert options.contracts >= 1
        assert options.contracts > pyramid.contracts

    def test_entry_1_gets_50pct(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            leg="entry_1",
        )
        # 50% of full budget
        assert result.risk_budget == pytest.approx(5000.0)

    def test_pyramid_2_gets_30pct(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            leg="pyramid_2",
        )
        assert result.risk_budget == pytest.approx(3000.0)

    def test_pyramid_3_gets_20pct(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            leg="pyramid_3",
        )
        assert result.risk_budget == pytest.approx(2000.0)


class TestMaxPremiumCheck:
    def test_within_limit(self):
        ok, reason = max_premium_check(
            contracts=2,
            entry_price=5.00,
            account_value=100_000,
        )
        # 2 * 5 * 100 = $1000, limit = 100k * 0.08 = $8000
        assert ok

    def test_exceeds_limit(self):
        ok, reason = max_premium_check(
            contracts=50,
            entry_price=20.00,
            account_value=100_000,
        )
        # 50 * 20 * 100 = $100,000 > $8,000 limit
        assert not ok
        assert "exceeds" in reason


class TestPremiumCapContractResize:
    def test_keeps_contracts_when_within_premium_cap(self):
        contracts, reason = cap_contracts_to_premium(
            contracts=10,
            entry_price=5.00,
            account_value=100_000,
        )

        assert contracts == 10
        assert reason == "ok"

    def test_reduces_contracts_to_fit_premium_cap(self):
        # 15% cap: $95,446 × 15% = $14,316. 50 × $3.38 × 100 = $16,900 → capped to 42.
        contracts, reason = cap_contracts_to_premium(
            contracts=50,
            entry_price=3.38,
            account_value=95_446.15,
        )

        assert contracts == 42
        assert "capped from 50 to 42" in reason

    def test_returns_zero_when_one_contract_exceeds_premium_cap(self):
        contracts, reason = cap_contracts_to_premium(
            contracts=3,
            entry_price=100.00,
            account_value=10_000,
        )

        assert contracts == 0
        assert "too small for 1 contract" in reason
