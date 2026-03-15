"""
Drawdown tracker — monitors account peak and drawdown ladder (Rule 7).

Drawdown ladder:
    5% → reduce 25%
    8% → reduce 50%
    10% → pause 3 days
    15% → full stop, manual review

Usage:
    from risk.drawdown_tracker import drawdown_tracker
"""

# TODO: Implement in Phase 3
# - Track account_peak (high water mark)
# - Calculate current drawdown_pct
# - Enforce drawdown ladder
# - Persist to daily_state table
