"""Tests for risk/position_sizer.py — formula-driven position sizing."""

import pytest

from risk.position_sizer import (
    calculate_position_size,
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
            max_risk_pct=0.10,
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

    def test_minimum_one_contract_floor_can_rescue_penalized_trade(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.98,
            stop_price=3.588,
            spread_cost=0.50,
            regime_multiplier=1.0,
            risk_budget_override=1_024.0,
            mode_multiplier=1.0,
            vix_multiplier=0.70,
            confirmation_multiplier=0.50,
            session_regime_multiplier=0.80,
            allow_minimum_one_contract=True,
        )

        assert result.contracts == 1
        assert result.minimum_contract_floor_used is True
        assert "minimum 1-contract floor applied" in str(result.reason)

    def test_minimum_one_contract_floor_does_not_bypass_true_underfunding(self):
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.98,
            stop_price=3.588,
            spread_cost=0.50,
            regime_multiplier=1.0,
            risk_budget_override=200.0,
            mode_multiplier=1.0,
            vix_multiplier=0.70,
            confirmation_multiplier=0.50,
            session_regime_multiplier=0.80,
            allow_minimum_one_contract=True,
        )

        assert result.contracts == 0
        assert result.minimum_contract_floor_used is False
        assert "risk_budget too small" in str(result.reason)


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
            max_risk_pct=0.10,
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
            max_risk_pct=0.10,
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
            max_risk_pct=0.10,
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
            max_risk_pct=0.10,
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
            max_risk_pct=0.10,
        )
        assert result.risk_budget == pytest.approx(2000.0)


class TestStreakWasApplied:
    """streak_was_applied must reflect which branch of the combined-multiplier logic ran.

    Rule 7: when drawdown_multiplier < 1.0, streak is silently ignored. Without this
    flag, a postmortem shows streak_multiplier=1.3 even though it contributed nothing.
    """

    _BASE = dict(
        account_value=100_000,
        entry_price=5.00,
        stop_price=3.00,
        spread_cost=0.10,
        regime_multiplier=1.0,
    )

    def test_streak_only_no_drawdown(self):
        """drawdown=1.0 (no drawdown) → streak is used → True."""
        result = calculate_position_size(
            **self._BASE,
            streak_multiplier=1.3,
            drawdown_multiplier=1.0,
        )
        assert result.streak_was_applied is True

    def test_drawdown_active_streak_not_applied(self):
        """drawdown<1.0 → streak is ignored → False, even with a large streak."""
        result = calculate_position_size(
            **self._BASE,
            streak_multiplier=1.3,
            drawdown_multiplier=0.7,
        )
        assert result.streak_was_applied is False
        # Combined uses drawdown, not streak
        assert result.combined_multiplier == pytest.approx(0.7)

    def test_trading_paused_streak_not_applied(self):
        """drawdown=0.0 (paused) → streak is ignored → False."""
        result = calculate_position_size(
            **self._BASE,
            streak_multiplier=1.3,
            drawdown_multiplier=0.0,
        )
        assert result.streak_was_applied is False
        assert result.contracts == 0

    def test_neither_streak_nor_drawdown_applied(self):
        """Flat market: drawdown=1.0, streak=1.0 → streak is 'applied' but neutral."""
        result = calculate_position_size(
            **self._BASE,
            streak_multiplier=1.0,
            drawdown_multiplier=1.0,
        )
        # Streak path is taken (True), even though the multiplier is 1.0 (neutral)
        assert result.streak_was_applied is True

    def test_boundary_drawdown_exactly_one_uses_streak(self):
        """drawdown=1.0 is the boundary — streak is used, not drawdown path."""
        result = calculate_position_size(
            **self._BASE,
            streak_multiplier=0.8,
            drawdown_multiplier=1.0,
        )
        assert result.streak_was_applied is True
        assert result.combined_multiplier == pytest.approx(0.8)

    def test_boundary_drawdown_below_one_skips_streak(self):
        """drawdown=0.999 is below the boundary — streak is skipped."""
        result = calculate_position_size(
            **self._BASE,
            streak_multiplier=1.5,
            drawdown_multiplier=0.999,
        )
        assert result.streak_was_applied is False
        assert result.combined_multiplier == pytest.approx(0.999)

    def test_no_ghost_value_streak_multiplier_preserved_but_flagged(self):
        """streak_multiplier field still stores the input; streak_was_applied=False
        makes clear it was NOT used — both facts are visible in the result."""
        result = calculate_position_size(
            **self._BASE,
            streak_multiplier=1.4,
            drawdown_multiplier=0.6,
        )
        assert result.streak_multiplier == pytest.approx(1.4)  # raw input preserved
        assert result.streak_was_applied is False  # but did NOT contribute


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
