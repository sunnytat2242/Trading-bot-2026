"""
Options feature engineering — Model B (Options Microstructure).

Features: IV rank, put/call ratio, OI change, unusual flow,
delta/gamma at strike, options volume vs OI ratio.

Usage:
    from features.options_features import compute_options_features
"""

from __future__ import annotations

from core.models import OptionQuote


def compute_options_features(
    current_quotes: list[OptionQuote],
    historical_quotes: list[OptionQuote],
) -> dict[str, float]:
    """
    Compute Model B features from options chain data.

    Requires both current snapshots and historical snapshots
    for computing changes and ratios.
    """
    # TODO: Implement in Task 7.2
    # - IV rank (52-week percentile of current IV)
    # - Put/call ratio (put volume / call volume)
    # - OI change 1-day (today's OI vs yesterday's OI)
    # - Unusual flow (today's volume vs 20-day avg volume)
    # - Delta/gamma at strike
    # - Options volume vs OI ratio
    return {}
