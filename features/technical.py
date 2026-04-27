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

from core.models import Bar


def compute_confirming_indicators(bars: list[Bar]) -> dict[str, float]:
    """Compute only the four indicators used by the signal gate confirming-indicators check.

    Requires 35 bars (MACD worst case).  Returns {} only when bars are truly
    insufficient — far below the 200-bar gate on the full ML feature pipeline.

    Keys returned: rsi_14, macd_histogram, adx_14, volume_surge.
    """
    if len(bars) < 35:
        return {}

    closes = np.array([b.close for b in bars], dtype=float)
    highs = np.array([b.high for b in bars], dtype=float)
    lows = np.array([b.low for b in bars], dtype=float)
    volumes = np.array([b.volume for b in bars], dtype=float)

    valid = ~(np.isnan(closes) | np.isnan(highs) | np.isnan(lows) | np.isnan(volumes))
    if not valid.all():
        closes = closes[valid]
        highs = highs[valid]
        lows = lows[valid]
        volumes = volumes[valid]
        if len(closes) < 35:
            return {}

    features: dict[str, float] = {}
    features["rsi_14"] = _rsi(closes, 14)
    _, _, histogram = _macd(closes, 12, 26, 9)
    features["macd_histogram"] = histogram
    features["adx_14"] = _adx(highs, lows, closes, 14)

    vol_20_avg = float(np.mean(volumes[-20:])) if len(volumes) >= 20 else 0.0
    features["volume_surge"] = float(volumes[-1] / vol_20_avg) if vol_20_avg > 0 else 1.0

    return features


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

    # Drop bars with NaN values (e.g. from yfinance gaps)
    valid = ~(np.isnan(closes) | np.isnan(highs) | np.isnan(lows) | np.isnan(volumes))
    if not valid.all():
        closes = closes[valid]
        highs = highs[valid]
        lows = lows[valid]
        volumes = volumes[valid]
        if len(closes) < 200:
            return {}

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
    features["ema_alignment"] = (
        sum(1 if emas[i] > emas[i + 1] else -1 for i in range(len(emas) - 1)) / 3.0
    )  # normalized to [-1, 1]

    # Volume surge ratio
    # NOTE: stored under both keys — "volume_surge_ratio" for scripts/validate_system,
    # "volume_surge" for scan_cycle confirming-indicators lookup.
    vol_20_avg = np.mean(volumes[-20:])
    features["volume_surge_ratio"] = volumes[-1] / vol_20_avg if vol_20_avg > 0 else 1.0
    features["volume_surge"] = features["volume_surge_ratio"]

    # Price vs MAs
    price = closes[-1]
    features["price_vs_ema50"] = (price - features["ema_50"]) / features["ema_50"]
    features["price_vs_ema200"] = (price - features["ema_200"]) / features["ema_200"]

    # ATR(14)
    features["atr_14"] = _atr(highs, lows, closes, 14)
    if len(bars) > 20:
        atr_prev = _atr(highs[:-5], lows[:-5], closes[:-5], 14)
        features["atr_direction"] = (
            (features["atr_14"] - atr_prev) / atr_prev if atr_prev > 0 else 0
        )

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

    # ---- Regime classification inputs ----
    features["adx_14"] = _adx(highs, lows, closes, 14)
    features["hurst"] = _hurst_exponent(closes[-60:])  # 60-day lookback per settings

    # ---- Donchian channel breakout/breakdown (20-day) ----
    # Uses prior 20 bars (excludes today) so crossing the channel is a genuine new event.
    # volume_confirmed = today's volume >= 1.3x the prior 20-day average.
    if len(closes) >= 22:
        prior_20_high = float(np.max(highs[-21:-1]))
        prior_20_low = float(np.min(lows[-21:-1]))
        prior_vol_avg = float(np.mean(volumes[-21:-1])) if np.mean(volumes[-21:-1]) > 0 else 1.0
        vol_confirmed = volumes[-1] >= prior_vol_avg * 1.3
        features["donchian_upper_20"] = prior_20_high
        features["donchian_lower_20"] = prior_20_low
        features["donchian_breakout"] = 1.0 if closes[-1] > prior_20_high and vol_confirmed else 0.0
        features["donchian_breakdown"] = 1.0 if closes[-1] < prior_20_low and vol_confirmed else 0.0
        features["donchian_breakout_weak"] = (
            1.0 if closes[-1] > prior_20_high and not vol_confirmed else 0.0
        )
        features["donchian_breakdown_weak"] = (
            1.0 if closes[-1] < prior_20_low and not vol_confirmed else 0.0
        )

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


def _ema_series(data: np.ndarray, period: int) -> np.ndarray:
    """Exponential moving average — returns full series (same length as input)."""
    multiplier = 2.0 / (period + 1)
    result = np.empty_like(data, dtype=float)
    result[0] = data[0]
    for i in range(1, len(data)):
        result[i] = (data[i] - result[i - 1]) * multiplier + result[i - 1]
    return result


def wilder_rsi14(closes: list[float] | np.ndarray) -> float:
    """Wilder RSI-14 — public single source of truth for the trading engine.

    Applies the canonical 29-bar guard: returns 50.0 (neutral) when fewer than
    29 closes are supplied.  The 29-bar minimum ensures that closes[:-1] (used
    by the 2-bar RSI check in the direction engine) also has enough data.

    Accepts either a plain list[float] or a numpy array.

    Usage:
        from features.technical import wilder_rsi14
    """
    if len(closes) < 29:
        return 50.0
    arr = np.asarray(closes, dtype=float)
    return _rsi(arr, 14)


def _rsi(closes: np.ndarray, period: int = 14) -> float:
    """
    Relative Strength Index using Wilder's exponential smoothing.

    Step 1: Seed avg_gain / avg_loss with SMA of first `period` deltas.
    Step 2: Apply Wilder's smoothing: avg = (prev_avg * (period-1) + current) / period
    Step 3: RS = avg_gain / avg_loss → RSI = 100 - 100/(1+RS)
    """
    deltas = np.diff(closes)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)

    if len(gains) < period:
        # Not enough data — fall back to simple average
        avg_gain = np.mean(gains) if len(gains) > 0 else 0.0
        avg_loss = np.mean(losses) if len(losses) > 0 else 0.0
    else:
        # Seed with SMA of first `period` values
        avg_gain = np.mean(gains[:period])
        avg_loss = np.mean(losses[:period])

        # Wilder's smoothing for the remaining values
        for i in range(period, len(gains)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return float(100.0 - (100.0 / (1.0 + rs)))


def _macd(closes: np.ndarray, fast: int, slow: int, signal: int) -> tuple[float, float, float]:
    """
    MACD with proper signal line.

    1. Compute full EMA(fast) and EMA(slow) series.
    2. MACD line series = EMA(fast) - EMA(slow).
    3. Signal line = EMA(signal) of the MACD line series.
    4. Histogram = MACD line - Signal line.
    """
    ema_fast_series = _ema_series(closes, fast)
    ema_slow_series = _ema_series(closes, slow)
    macd_series = ema_fast_series - ema_slow_series

    # Signal line = EMA of the MACD series (only meaningful after `slow` bars)
    signal_series = _ema_series(macd_series, signal)

    macd_line = float(macd_series[-1])
    signal_line = float(signal_series[-1])
    histogram = macd_line - signal_line
    return macd_line, signal_line, histogram


def _atr(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, period: int) -> float:
    """Average True Range using Wilder's smoothing."""
    if len(highs) < 2:
        return 0.0

    trs = np.empty(len(highs) - 1)
    for i in range(1, len(highs)):
        trs[i - 1] = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )

    if len(trs) < period:
        return float(np.mean(trs))

    # Wilder's smoothing: seed with SMA, then exponential
    atr = np.mean(trs[:period])
    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period

    return float(atr)


def _bollinger_bands(
    closes: np.ndarray, period: int, std_mult: float
) -> tuple[float, float, float]:
    """Bollinger Bands — upper, lower, middle. Uses sample std (ddof=1)."""
    sma = np.mean(closes[-period:])
    std = np.std(closes[-period:], ddof=1)
    return float(sma + std_mult * std), float(sma - std_mult * std), float(sma)


def _stochastic(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    k_period: int = 14,
    d_period: int = 3,
) -> tuple[float, float]:
    """
    Stochastic oscillator %K and %D.

    %K = (Close - Lowest Low) / (Highest High - Lowest Low) * 100
    %D = SMA of the last `d_period` %K values (computed over rolling windows).
    """
    # We need at least k_period + d_period - 1 bars for a proper %D
    n_needed = k_period + d_period - 1
    if len(closes) < n_needed:
        # Fall back to simple %K = %D
        highest = np.max(highs[-k_period:])
        lowest = np.min(lows[-k_period:])
        current = closes[-1]
        if highest == lowest:
            return 50.0, 50.0
        k = ((current - lowest) / (highest - lowest)) * 100.0
        return float(k), float(k)

    # Compute %K for the last d_period windows to average into %D
    k_values = []
    for offset in range(d_period):
        # offset=0 is current bar, offset=1 is one bar back, etc.
        end_idx = len(closes) - offset
        start_idx = end_idx - k_period
        window_high = np.max(highs[start_idx:end_idx])
        window_low = np.min(lows[start_idx:end_idx])
        window_close = closes[end_idx - 1]

        if window_high == window_low:
            k_values.append(50.0)
        else:
            k_values.append(((window_close - window_low) / (window_high - window_low)) * 100.0)

    k = k_values[0]  # current %K
    d = float(np.mean(k_values))  # %D = SMA of last d_period %K values
    return float(k), d


def _adx(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    period: int = 14,
) -> float:
    """
    Average Directional Index — measures trend strength (not direction).

    ADX > 25 = trending, ADX < 20 = range-bound/choppy.
    Uses Wilder's smoothing (same as ATR/RSI).

    Steps:
        1. Compute +DM / -DM (directional movement)
        2. Smooth +DM, -DM, and TR with Wilder's method
        3. +DI = 100 * smoothed(+DM) / smoothed(TR)
        4. -DI = 100 * smoothed(-DM) / smoothed(TR)
        5. DX = 100 * abs(+DI - -DI) / (+DI + -DI)
        6. ADX = Wilder's smooth of DX series
    """
    n = len(highs)
    if n < period + 1:
        return 0.0

    # Step 1: +DM, -DM, TR for each bar
    plus_dm = np.zeros(n - 1)
    minus_dm = np.zeros(n - 1)
    tr = np.zeros(n - 1)

    for i in range(1, n):
        up_move = highs[i] - highs[i - 1]
        down_move = lows[i - 1] - lows[i]

        if up_move > down_move and up_move > 0:
            plus_dm[i - 1] = up_move
        if down_move > up_move and down_move > 0:
            minus_dm[i - 1] = down_move

        tr[i - 1] = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )

    if len(tr) < period:
        return 0.0

    # Step 2: Wilder's smoothing — seed with SMA, then exponential
    smooth_plus_dm = np.mean(plus_dm[:period])
    smooth_minus_dm = np.mean(minus_dm[:period])
    smooth_tr = np.mean(tr[:period])

    dx_values = []

    for i in range(period, len(tr)):
        smooth_plus_dm = (smooth_plus_dm * (period - 1) + plus_dm[i]) / period
        smooth_minus_dm = (smooth_minus_dm * (period - 1) + minus_dm[i]) / period
        smooth_tr = (smooth_tr * (period - 1) + tr[i]) / period

        # Step 3-4: DI values
        if smooth_tr == 0:
            continue
        plus_di = 100.0 * smooth_plus_dm / smooth_tr
        minus_di = 100.0 * smooth_minus_dm / smooth_tr

        # Step 5: DX
        di_sum = plus_di + minus_di
        if di_sum == 0:
            dx_values.append(0.0)
        else:
            dx_values.append(100.0 * abs(plus_di - minus_di) / di_sum)

    if len(dx_values) < period:
        return float(np.mean(dx_values)) if dx_values else 0.0

    # Step 6: ADX = Wilder's smooth of DX
    adx = np.mean(dx_values[:period])
    for i in range(period, len(dx_values)):
        adx = (adx * (period - 1) + dx_values[i]) / period

    return float(adx)


def _hurst_exponent(closes: np.ndarray, max_lag: int = 20) -> float:
    """
    Hurst exponent via Rescaled Range (R/S) analysis.

    H < 0.5 → mean-reverting
    H = 0.5 → random walk
    H > 0.5 → trending (persistent)

    Clamped to [0, 1]. Returns 0.5 (random walk) on error.
    """
    n = len(closes)
    if n < max_lag * 2:
        return 0.5  # insufficient data

    # Log returns (more stable than raw prices)
    returns = np.diff(np.log(closes))
    if len(returns) < max_lag * 2:
        return 0.5

    lags = range(2, max_lag + 1)
    rs_values = []

    for lag in lags:
        # Split into non-overlapping chunks of size `lag`
        n_chunks = len(returns) // lag
        if n_chunks < 1:
            continue

        rs_for_lag = []
        for chunk_idx in range(n_chunks):
            chunk = returns[chunk_idx * lag : (chunk_idx + 1) * lag]
            mean_chunk = np.mean(chunk)
            cumdev = np.cumsum(chunk - mean_chunk)
            R = np.max(cumdev) - np.min(cumdev)
            S = np.std(chunk, ddof=1)
            if S > 0:
                rs_for_lag.append(R / S)

        if rs_for_lag:
            rs_values.append((lag, np.mean(rs_for_lag)))

    if len(rs_values) < 3:
        return 0.5

    # Linear regression of log(R/S) vs log(lag) → slope = H
    log_lags = np.array([np.log(x[0]) for x in rs_values])
    log_rs = np.array([np.log(x[1]) for x in rs_values])

    # Simple OLS: H = slope of best fit
    n_pts = len(log_lags)
    sum_x = np.sum(log_lags)
    sum_y = np.sum(log_rs)
    sum_xy = np.sum(log_lags * log_rs)
    sum_x2 = np.sum(log_lags**2)

    denom = n_pts * sum_x2 - sum_x**2
    if denom == 0:
        return 0.5

    H = (n_pts * sum_xy - sum_x * sum_y) / denom

    # Clamp to [0, 1]
    return float(max(0.0, min(1.0, H)))
