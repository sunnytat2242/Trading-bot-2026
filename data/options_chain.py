"""
Options chain retrieval — fetches and filters options chains from IBKR.

Used by market_data.py Stage 2 for strike selection.

Usage:
    from data.options_chain import get_chain, select_strikes
"""

from __future__ import annotations

# TODO: Implement in Task 5b.3
# - reqSecDefOptParams() to get available chains (no data lines consumed)
# - Filter by DTE (preferred_dte_min to preferred_dte_max)
# - Select strikes near the money (delta 0.30-0.50)
# - Return qualified Contract objects for Greeks streaming
