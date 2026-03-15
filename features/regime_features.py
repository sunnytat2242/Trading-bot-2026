"""
Regime feature engineering — Model C (Volatility) + regime classifier inputs.

Features: ADX, Hurst exponent, VIX percentile, realized vol ratio,
ATR expansion/contraction, VIX term structure, market breadth.

Usage:
    from features.regime_features import compute_regime_features
"""

from __future__ import annotations

import numpy as np
from core.models import Bar


def compute_regime_features(
    bars: list[Bar],
    vix_bars: list[Bar],
    spy_bars: list[Bar],
    breadth_pct: float = 0.0,
) -> dict[str, float]:
    """
    Compute regime classifier features.

    Args:
        bars: bars for the target instrument
        vix_bars: VIX daily bars (for VIX percentile)
        spy_bars: SPY daily bars (for directional consistency)
        breadth_pct: % of S&P 500 above 50-day MA
    """
    if len(bars) < 60:
        return {}

    closes = np.array([b.close for b in bars])
    features = {}

    # ADX(14) — trend strength
    features["adx_14"] = _adx(bars, 14)

    # Hurst exponent (rolling 60-day)
    features["hurst_exponent"] = _hurst_exponent(closes[-60:])

    # VIX percentile (52-week)
    if vix_bars and len(vix_bars) >= 252:
        vix_closes = [b.close for b in vix_bars[-252:]]
        current_vix = vix_closes[-1]
        features["vix_percentile"] = (
            sum(1 for v in vix_closes if v < current_vix) / len(vix_closes) * 100
        )
        features["vix_current"] = current_vix
    else:
        features["vix_percentile"] = 50.0
        features["vix_current"] = 0.0

    # Realized vol ratio vs 30-day average
    if len(closes) >= 30:
        recent_vol = np.std(np.diff(np.log(closes[-5:]))) * np.sqrt(252)
        avg_vol = np.std(np.diff(np.log(closes[-30:]))) * np.sqrt(252)
        features["realized_vol_ratio"] = recent_vol / avg_vol if avg_vol > 0 else 1.0

    # SPY directional consistency
    if spy_bars and len(spy_bars) >= 5:
        spy_returns = [
            spy_bars[i].close - spy_bars[i - 1].close
            for i in range(-5, 0)
        ]
        direction_changes = sum(
            1 for i in range(1, len(spy_returns))
            if (spy_returns[i] > 0) != (spy_returns[i - 1] > 0)
        )
        features["spy_direction_changes_5d"] = float(direction_changes)

    # Market breadth
    features["market_breadth"] = breadth_pct

    return features


def _hurst_exponent(series: np.ndarray) -> float:
    """
    Hurst exponent via R/S analysis.

    H > 0.55: trending
    H < 0.45: mean-reverting
    ~0.50: random walk
    """
    if len(series) < 20:
        return 0.5

    n = len(series)
    max_k = min(n // 2, 50)

    rs_values = []
    for k in range(10, max_k):
        subseries = series[:k]
        mean = np.mean(subseries)
        deviate = np.cumsum(subseries - mean)
        r = np.max(deviate) - np.min(deviate)
        s = np.std(subseries)
        if s > 0:
            rs_values.append((k, r / s))

    if len(rs_values) < 3:
        return 0.5

    log_n = np.log([x[0] for x in rs_values])
    log_rs = np.log([x[1] for x in rs_values])

    # Linear regression slope = Hurst exponent
    slope = np.polyfit(log_n, log_rs, 1)[0]
    return float(np.clip(slope, 0.0, 1.0))


def _adx(bars: list[Bar], period: int = 14) -> float:
    """Average Directional Index — trend strength."""
    if len(bars) < period + 1:
        return 0.0

    # TODO: Full ADX implementation
    # Placeholder returning simplified trend strength
    closes = [b.close for b in bars]
    returns = [abs(closes[i] - closes[i-1]) / closes[i-1]
               for i in range(-period, 0)]
    return float(np.mean(returns) * 1000)  # rough proxy
