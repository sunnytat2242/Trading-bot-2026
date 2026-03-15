"""
Regime classifier (Rule 9) — determines market regime before any trade.

Regimes: Trending, Mean-Reversion, High-Vol, Low-Vol, Crisis
Crisis = full stop. Each regime has strategy activation matrix.

Usage:
    from strategy.regime_classifier import regime_classifier
"""

# TODO: Implement in Phase 2 (trained as separate model)
# - ADX > 25 → Trending
# - Hurst < 0.45, ADX < 20 → Mean-Reversion
# - VIX 70-89th percentile → High-Vol
# - VIX < 20th percentile → Low-Vol
# - VIX ≥ 90th percentile OR SPY down >3% → Crisis
