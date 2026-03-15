"""
Order manager — places orders via IBKR with execution policy.

Execution policy (Rule 6):
- Spread ≤ 5%: marketable limit
- Spread 5-10%: passive limit, 30s timeout
- Spread widens: cancel
- Partial fill + edge decays: do not complete

Usage:
    from execution.order_manager import order_manager
"""

# TODO: Implement in Phase 3
