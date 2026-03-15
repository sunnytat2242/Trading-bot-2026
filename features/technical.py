"""
Technical feature engineering — Model A (Trend/Momentum) + Model D (Mean Reversion).

All features computed from normalized, adjusted bars.
Returns float values ready for ML consumption.

Warmup requirements:
    EMA(200): 200 bars
    RSI(14):  15 bars
    MACD:     35 bars (26 + 9)
    Bollinger(20): 20 bars
    ATR(14):  15 bars

Usage:
    from features.technical import compute_technical_features

    features = compute_technical_features(bars)
"""

from __future__ import annotations

import numpy as np
from typing import Optional

from core.models import Bar


def compute_technical_features(bars: list[Bar]) -> dict[str, float]:
    """
    Compute all technical features from a list of bars.

    Returns dict of feature_name → value for the most recent bar.
    Returns empty dict if insufficient data for warmup.
    """
    if len(bars) < 200:
        return {}  # need 200 bars for EMA(200)

    closes = np.array([b.close for b in bars])
    highs = np.array([b.high for b in bars])
    lows = np.array([b.low for b in bars])
    volumes = np.array([b.volume for b in bars], dtype=float)

    features = {}

    # ---- Model A: Trend / Momentum ----
    features["rsi_14"] = _rsi(closes, 14)
    macd_line, signal_line, histogram = _macd(closes, 12, 26, 9)
    features["macd_line"] = macd_line
    features["macd_signal"] = signal_line
    features["macd_histogram"] = histogram

    features["ema_9"] = _ema(closes, 9)
    features["ema_21"] = _ema(closes, 21)
    features["ema_50"] = _ema(closes, 50)
    features["ema_200"] = _ema(closes, 200)

    # EMA alignment score: +1 for each pair in correct order (bullish)
    emas = [features["ema_9"], features["ema_21"], features["ema_50"], features["ema_200"]]
    features["ema_alignment"] = sum(
        1 if emas[i] > emas[i + 1] else -1 for i in range(len(emas) - 1)
    ) / 3.0  # normalized to [-1, 1]

    # Volume surge ratio
    vol_20_avg = np.mean(volumes[-20:])
    features["volume_surge_ratio"] = volumes[-1] / vol_20_avg if vol_20_avg > 0 else 1.0

    # Price vs MAs
    price = closes[-1]
    features["price_vs_ema50"] = (price - features["ema_50"]) / features["ema_50"]
    features["price_vs_ema200"] = (price - features["ema_200"]) / features["ema_200"]

    # ATR(14)
    features["atr_14"] = _atr(highs, lows, closes, 14)
    if len(bars) > 20:
        atr_prev = _atr(highs[:-5], lows[:-5], closes[:-5], 14)
        features["atr_direction"] = (features["atr_14"] - atr_prev) / atr_prev if atr_prev > 0 else 0

    # ---- Model D: Mean Reversion ----
    bb_upper, bb_lower, bb_mid = _bollinger_bands(closes, 20, 2)
    bb_width = bb_upper - bb_lower
    features["bollinger_zscore"] = (price - bb_mid) / (bb_width / 4) if bb_width > 0 else 0
    features["bollinger_width"] = bb_width / bb_mid if bb_mid > 0 else 0

    features["rsi_extreme_oversold"] = 1.0 if features["rsi_14"] < 30 else 0.0
    features["rsi_extreme_overbought"] = 1.0 if features["rsi_14"] > 70 else 0.0

    # VWAP deviation (approximation using stored vwap if available)
    vwaps = [b.vwap for b in bars if b.vwap is not None]
    if vwaps:
        features["vwap_deviation"] = (price - vwaps[-1]) / vwaps[-1]
    else:
        features["vwap_deviation"] = 0.0

    # Price vs 20-day MA
    ma_20 = np.mean(closes[-20:])
    features["price_vs_ma20"] = (price - ma_20) / ma_20

    # Stochastic oscillator
    features["stochastic_k"], features["stochastic_d"] = _stochastic(highs, lows, closes, 14, 3)

    return features


# ================================================================
# Indicator implementations
# ================================================================

def _ema(data: np.ndarray, period: int) -> float:
    """Exponential moving average — returns latest value."""
    multiplier = 2.0 / (period + 1)
    ema = data[0]
    for price in data[1:]:
        ema = (price - ema) * multiplier + ema
    return float(ema)


def _rsi(closes: np.ndarray, period: int = 14) -> float:
    """Relative Strength Index."""
    deltas = np.diff(closes)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)

    avg_gain = np.mean(gains[-period:])
    avg_loss = np.mean(losses[-period:])

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return float(100.0 - (100.0 / (1.0 + rs)))


def _macd(closes: np.ndarray, fast: int, slow: int, signal: int) -> tuple[float, float, float]:
    """MACD line, signal line, histogram."""
    ema_fast = _ema(closes, fast)
    ema_slow = _ema(closes, slow)
    macd_line = ema_fast - ema_slow

    # For signal line, we'd need full MACD history — simplified here
    # TODO: Compute full MACD series for proper signal line
    signal_line = macd_line * 0.9  # placeholder
    histogram = macd_line - signal_line
    return macd_line, signal_line, histogram


def _atr(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, period: int) -> float:
    """Average True Range."""
    trs = []
    for i in range(1, len(highs)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    return float(np.mean(trs[-period:])) if trs else 0.0


def _bollinger_bands(closes: np.ndarray, period: int, std_mult: float) -> tuple[float, float, float]:
    """Bollinger Bands — upper, lower, middle."""
    sma = np.mean(closes[-period:])
    std = np.std(closes[-period:])
    return float(sma + std_mult * std), float(sma - std_mult * std), float(sma)


def _stochastic(
    highs: np.ndarray, lows: np.ndarray, closes: np.ndarray,
    k_period: int = 14, d_period: int = 3,
) -> tuple[float, float]:
    """Stochastic oscillator %K and %D."""
    highest = np.max(highs[-k_period:])
    lowest = np.min(lows[-k_period:])
    current = closes[-1]

    if highest == lowest:
        k = 50.0
    else:
        k = ((current - lowest) / (highest - lowest)) * 100.0

    # %D is SMA of %K — simplified to just return %K for now
    # TODO: Compute rolling %K values for proper %D
    d = k  # placeholder
    return float(k), float(d)
