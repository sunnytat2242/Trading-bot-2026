"""
Dual stop system (Rule 6, Fix #15).

Stop 1: ATR-based on underlying price
Stop 2: 40% premium decay on option price

Both run in parallel. First to trigger closes the position.

Usage:
    from execution.stop_manager import stop_manager
"""

# TODO: Implement in Phase 3
