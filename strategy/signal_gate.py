"""
Signal gate — Rule 4 pre-trade checklist enforcement.

Every trade must pass ALL:
- Minervini trend template (Stage 2 or Stage 4)
- ML confidence ≥ 60%
- 2+ confirming indicators
- 3:1 R/R minimum
- Edge threshold (expected return ≥ 2x execution cost)
- Pattern historical win rate ≥ 55%

Usage:
    from strategy.signal_gate import signal_gate
"""

# TODO: Implement in Phase 3
