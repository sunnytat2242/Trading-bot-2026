"""
Portfolio construction layer (Rule 10) — capital allocation.

Separates signal generation from allocation.
Ranks candidates by: (expected_return × confidence) / (risk_score × execution_cost)
Applies 6 portfolio constraints at allocation time.

Usage:
    from strategy.portfolio_constructor import portfolio_constructor
"""

# TODO: Implement in Phase 3
