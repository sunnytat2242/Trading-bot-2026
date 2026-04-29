"""Tests that the HMC lane_multiplier composes correctly with existing sizing.

I7 (rules doc): "Every HMC admission carries a size_multiplier ≤
hmc.size_multiplier. The multiplier is applied in addition to existing
multipliers (VIX, confirmation, regime, drawdown), never replacing them."
"""

from __future__ import annotations

import pytest

from risk.position_sizer import calculate_position_size


class TestHMCLaneMultiplier:
    def test_lane_multiplier_default_is_no_op(self):
        """When lane_multiplier=1.0 (default), result matches existing behavior."""
        baseline = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.10,
            leg="options_entry",
        )
        with_default = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.10,
            leg="options_entry",
            lane_multiplier=1.0,
        )
        assert baseline.contracts == with_default.contracts

    def test_lane_multiplier_half_halves_contract_count(self):
        """lane_multiplier=0.5 should produce roughly half the contracts of 1.0."""
        full = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.10,
            leg="options_entry",
            lane_multiplier=1.0,
        )
        half = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.10,
            leg="options_entry",
            lane_multiplier=0.5,
        )
        # Floor((raw * 1.0)) vs Floor((raw * 0.5)) — half should be approximately full/2
        assert half.contracts <= full.contracts // 2 + 1
        assert half.contracts >= max(0, full.contracts // 2 - 1)

    def test_lane_multiplier_composes_with_other_multipliers(self):
        """I7: lane_multiplier multiplies on top of, does not replace, others.

        With confirmation_multiplier=0.5 AND lane_multiplier=0.5, the result
        should be smaller than either applied alone.
        """
        only_confirmation = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.10,
            leg="options_entry",
            confirmation_multiplier=0.5,
            lane_multiplier=1.0,
        )
        only_lane = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.10,
            leg="options_entry",
            confirmation_multiplier=1.0,
            lane_multiplier=0.5,
        )
        both = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.10,
            leg="options_entry",
            confirmation_multiplier=0.5,
            lane_multiplier=0.5,
        )
        assert both.contracts < only_confirmation.contracts
        assert both.contracts < only_lane.contracts

    def test_lane_multiplier_recorded_in_result(self):
        """For attribution, the lane_multiplier value must surface in the result."""
        result = calculate_position_size(
            account_value=100_000,
            entry_price=5.00,
            stop_price=3.00,
            spread_cost=0.10,
            regime_multiplier=1.0,
            max_risk_pct=0.10,
            leg="options_entry",
            lane_multiplier=0.5,
        )
        assert hasattr(result, "lane_multiplier")
        assert result.lane_multiplier == pytest.approx(0.5)
