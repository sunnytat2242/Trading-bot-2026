"""
Shared portfolio limit resolution (single source of truth).

Both `risk/portfolio_risk.py` and `strategy/portfolio_constructor.py` need the
same active-mode portfolio caps.  This module owns the one implementation so
the two callers cannot silently diverge.

Usage:
    from risk.limits import resolve_active_portfolio_limits
"""

from __future__ import annotations

from config.settings import settings
from strategy.options_policy import resolve_options_policy


def resolve_active_portfolio_limits() -> tuple[int, int, float]:
    """Return (max_open_positions, max_per_sector, portfolio_beta_cap) for the active trade mode.

    In options mode the values come from the active OptionsPolicy; in all other
    modes they come from the base risk settings.
    """
    max_open = settings.risk.max_open_positions
    max_sector = settings.risk.max_per_sector
    beta_cap = settings.risk.portfolio_beta_cap

    if settings.trade_mode == "options":
        policy = resolve_options_policy(settings_obj=settings)
        max_open = policy.max_open_positions
        max_sector = policy.max_per_sector
        beta_cap = policy.portfolio_beta_cap

    return max_open, max_sector, beta_cap
