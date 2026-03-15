"""
Portfolio-level risk controls (Rule 7).

- Max 2 positions per GICS sector
- Max 3 correlated positions (EWMA > 0.75)
- Portfolio beta to SPY ≤ 2.0 net equivalent
- 10-day EWMA correlation matrix

Usage:
    from risk.portfolio_risk import portfolio_risk
"""

# TODO: Implement in Phase 3
# - Sector exposure tracking
# - EWMA correlation matrix (10-day lookback)
# - Portfolio beta calculation
# - Constraint checking before new entries
