"""
Position sizing — formula-driven only (Rule 6, Fix #1).

contracts = floor(risk_budget / effective_stop_per_contract)
risk_budget = account_value × 0.01 (hard cap: 1% per trade)
effective_stop = (entry_ask - exit_bid_at_stop_level)

Spread cost is NEVER ignored.

Usage:
    from risk.position_sizer import calculate_position_size
"""

# TODO: Implement in Phase 3 (Task: Signal + Risk Layer)
# - Formula-driven sizing with spread cost
# - Streak scaling multiplier (Rule 1)
# - Drawdown ladder multiplier (Rule 7, overrides streak)
# - Regime size cap (Rule 9)
# - Pyramiding risk constraint (Fix #2)
