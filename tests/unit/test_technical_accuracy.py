"""
Indicator accuracy tests — validate our implementations against reference library (ta).

These tests catch the class of bugs found in the code review:
- MACD signal line was a placeholder (macd_line * 0.9)
- RSI used simple average instead of Wilder's smoothing
- Stochastic %D was just %K
- Bollinger used population std instead of sample std

Each test:
1. Generates deterministic price data (seeded random walk)
2. Computes indicators with BOTH our code and the `ta` reference library
3. Asserts values match within tolerance

Run: pytest tests/unit/test_technical_accuracy.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# Ensure project root on path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

pytest.importorskip("ta")

# ── Reference library imports ──
from datetime import UTC

from ta.momentum import RSIIndicator
from ta.trend import MACD, EMAIndicator
from ta.volatility import AverageTrueRange, BollingerBands

from features.technical import (
    _atr,
    _bollinger_bands,
    _ema,
    _ema_series,
    _macd,
    _rsi,
    _stochastic,
    wilder_rsi14,
)

# ── Deterministic test data ──────────────────────────────────


def _make_price_data(n: int = 300, seed: int = 42) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Generate deterministic OHLC data via seeded random walk.
    Returns (highs, lows, closes) as numpy arrays.
    """
    rng = np.random.RandomState(seed)
    # Random walk for close prices starting at 150
    returns = rng.normal(0.0005, 0.015, n)
    closes = 150.0 * np.cumprod(1 + returns)

    # Synthetic highs/lows around closes
    spreads = rng.uniform(0.005, 0.02, n)
    highs = closes * (1 + spreads)
    lows = closes * (1 - spreads)

    return highs, lows, closes


HIGHS, LOWS, CLOSES = _make_price_data(300)
DF = pd.DataFrame({"high": HIGHS, "low": LOWS, "close": CLOSES})


# ================================================================
# EMA tests
# ================================================================


class TestEMA:
    """Validate EMA against ta library's EMAIndicator."""

    @pytest.mark.parametrize("period", [9, 21, 50, 200])
    def test_ema_matches_reference(self, period):
        ref = EMAIndicator(pd.Series(CLOSES), window=period)
        ref_values = ref.ema_indicator().dropna()
        our_value = _ema(CLOSES, period)

        # Compare latest value
        assert ref_values.iloc[-1] == pytest.approx(
            our_value, rel=1e-6
        ), f"EMA({period}) mismatch: ours={our_value:.6f}, ref={ref_values.iloc[-1]:.6f}"

    def test_ema_series_matches_reference(self):
        period = 12
        ref = EMAIndicator(pd.Series(CLOSES), window=period)
        ref_series = ref.ema_indicator().values
        our_series = _ema_series(CLOSES, period)

        # After warmup, values should match closely
        # ta library uses a different initialization so we compare from bar 50 onward
        # where initialization effects have decayed
        for i in range(50, len(CLOSES)):
            if not np.isnan(ref_series[i]):
                assert (
                    ref_series[i] == pytest.approx(our_series[i], rel=1e-4)
                ), f"EMA series mismatch at bar {i}: ours={our_series[i]:.6f}, ref={ref_series[i]:.6f}"


# ================================================================
# RSI tests
# ================================================================


class TestRSI:
    """Validate RSI uses Wilder's smoothing, not simple average."""

    def test_rsi_matches_reference(self):
        """Our RSI(14) should match ta library's RSI(14) which uses Wilder's."""
        ref = RSIIndicator(pd.Series(CLOSES), window=14)
        ref_value = ref.rsi().iloc[-1]
        our_value = _rsi(CLOSES, 14)

        assert ref_value == pytest.approx(
            our_value, abs=0.5
        ), f"RSI(14) mismatch: ours={our_value:.2f}, ref={ref_value:.2f}"

    def test_rsi_not_simple_average(self):
        """
        Verify our RSI differs from a naive simple-average RSI.
        This is the exact bug we caught — if these are equal, Wilder's isn't applied.
        """
        deltas = np.diff(CLOSES)
        gains = np.where(deltas > 0, deltas, 0.0)
        losses = np.where(deltas < 0, -deltas, 0.0)

        # Naive simple average (the old broken implementation)
        simple_avg_gain = np.mean(gains[-14:])
        simple_avg_loss = np.mean(losses[-14:])
        if simple_avg_loss == 0:
            naive_rsi = 100.0
        else:
            rs = simple_avg_gain / simple_avg_loss
            naive_rsi = 100.0 - (100.0 / (1.0 + rs))

        our_rsi = _rsi(CLOSES, 14)

        # With 300 bars of data, Wilder's smoothing should give a
        # meaningfully different result than simple average of last 14
        assert (
            abs(our_rsi - naive_rsi) > 1.0
        ), f"RSI appears to use simple average! ours={our_rsi:.2f}, naive={naive_rsi:.2f}"

    def test_rsi_bounds(self):
        """RSI must always be between 0 and 100."""
        assert 0 <= _rsi(CLOSES, 14) <= 100

    def test_rsi_monotonic_up_approaches_100(self):
        """Monotonically increasing prices should push RSI toward 100."""
        rising = np.linspace(100, 200, 50)
        assert _rsi(rising, 14) > 90

    def test_rsi_monotonic_down_approaches_0(self):
        """Monotonically decreasing prices should push RSI toward 0."""
        falling = np.linspace(200, 100, 50)
        assert _rsi(falling, 14) < 10


# ================================================================
# MACD tests
# ================================================================


class TestMACD:
    """Validate MACD line, signal line, and histogram."""

    def test_macd_matches_reference(self):
        """MACD values should match ta library."""
        ref = MACD(pd.Series(CLOSES), window_fast=12, window_slow=26, window_sign=9)
        ref_macd = ref.macd().iloc[-1]
        ref_signal = ref.macd_signal().iloc[-1]
        ref_hist = ref.macd_diff().iloc[-1]

        our_macd, our_signal, our_hist = _macd(CLOSES, 12, 26, 9)

        assert ref_macd == pytest.approx(
            our_macd, rel=1e-4
        ), f"MACD line mismatch: ours={our_macd:.6f}, ref={ref_macd:.6f}"
        assert ref_signal == pytest.approx(
            our_signal, rel=1e-3
        ), f"Signal line mismatch: ours={our_signal:.6f}, ref={ref_signal:.6f}"
        assert ref_hist == pytest.approx(
            our_hist, abs=0.05
        ), f"Histogram mismatch: ours={our_hist:.6f}, ref={ref_hist:.6f}"

    def test_signal_not_placeholder(self):
        """
        Signal line must NOT be macd_line * 0.9 (the old placeholder).
        This is the exact bug we caught.
        """
        macd_line, signal_line, _ = _macd(CLOSES, 12, 26, 9)
        placeholder = macd_line * 0.9

        assert abs(signal_line - placeholder) > 0.001 or abs(macd_line) < 0.001, (
            f"Signal line appears to be a placeholder! signal={signal_line:.6f}, "
            f"macd*0.9={placeholder:.6f}"
        )

    def test_histogram_is_difference(self):
        """Histogram must equal MACD line - Signal line."""
        macd_line, signal_line, histogram = _macd(CLOSES, 12, 26, 9)
        assert histogram == pytest.approx(macd_line - signal_line, abs=1e-10)


# ================================================================
# ATR tests
# ================================================================


class TestATR:
    """Validate ATR uses Wilder's smoothing."""

    def test_atr_matches_reference(self):
        """ATR(14) should match ta library."""
        ref = AverageTrueRange(
            high=pd.Series(HIGHS),
            low=pd.Series(LOWS),
            close=pd.Series(CLOSES),
            window=14,
        )
        ref_value = ref.average_true_range().iloc[-1]
        our_value = _atr(HIGHS, LOWS, CLOSES, 14)

        assert ref_value == pytest.approx(
            our_value, rel=0.02
        ), f"ATR(14) mismatch: ours={our_value:.6f}, ref={ref_value:.6f}"

    def test_atr_positive(self):
        """ATR must always be positive."""
        assert _atr(HIGHS, LOWS, CLOSES, 14) > 0

    def test_atr_minimum_data(self):
        """ATR with < 2 bars should return 0."""
        assert _atr(HIGHS[:1], LOWS[:1], CLOSES[:1], 14) == 0.0


# ================================================================
# Bollinger Bands tests
# ================================================================


class TestBollingerBands:
    """Validate Bollinger Bands use sample std (ddof=1)."""

    def test_bollinger_matches_reference(self):
        """Bollinger Bands should match ta library."""
        ref = BollingerBands(pd.Series(CLOSES), window=20, window_dev=2)
        ref_upper = ref.bollinger_hband().iloc[-1]
        ref_lower = ref.bollinger_lband().iloc[-1]
        ref_mid = ref.bollinger_mavg().iloc[-1]

        our_upper, our_lower, our_mid = _bollinger_bands(CLOSES, 20, 2)

        assert ref_mid == pytest.approx(
            our_mid, rel=1e-6
        ), f"BB middle mismatch: ours={our_mid:.6f}, ref={ref_mid:.6f}"
        # ta library may use ddof=0 or ddof=1 — we verify our bands are close
        assert ref_upper == pytest.approx(
            our_upper, rel=0.01
        ), f"BB upper mismatch: ours={our_upper:.6f}, ref={ref_upper:.6f}"
        assert ref_lower == pytest.approx(
            our_lower, rel=0.01
        ), f"BB lower mismatch: ours={our_lower:.6f}, ref={ref_lower:.6f}"

    def test_bollinger_uses_sample_std(self):
        """Verify we use ddof=1 (sample std), not ddof=0 (population std)."""
        period = 20
        window = CLOSES[-period:]
        sma = np.mean(window)

        pop_std = np.std(window, ddof=0)
        sample_std = np.std(window, ddof=1)

        upper, lower, mid = _bollinger_bands(CLOSES, period, 2)

        expected_upper_sample = sma + 2 * sample_std
        expected_upper_pop = sma + 2 * pop_std

        assert upper == pytest.approx(
            expected_upper_sample, rel=1e-10
        ), "Bollinger using population std instead of sample std!"
        # Also verify it's NOT the population version (unless they're identical, which is rare)
        if abs(sample_std - pop_std) > 1e-10:
            assert upper != pytest.approx(
                expected_upper_pop, rel=1e-10
            ), "Bollinger appears to use population std (ddof=0)"

    def test_bollinger_symmetry(self):
        """Upper and lower bands should be symmetric around the middle."""
        upper, lower, mid = _bollinger_bands(CLOSES, 20, 2)
        assert (upper - mid) == pytest.approx(mid - lower, rel=1e-10)


# ================================================================
# Stochastic tests
# ================================================================


class TestStochastic:
    """Validate Stochastic %K and %D."""

    def test_stochastic_k_formula(self):
        """
        %K = (Close - Lowest Low) / (Highest High - Lowest Low) * 100.
        Verify against manual calculation.
        """
        k_period = 14
        highest = np.max(HIGHS[-k_period:])
        lowest = np.min(LOWS[-k_period:])
        current = CLOSES[-1]
        expected_k = ((current - lowest) / (highest - lowest)) * 100.0

        our_k, _ = _stochastic(HIGHS, LOWS, CLOSES, k_period, 3)
        assert our_k == pytest.approx(expected_k, rel=1e-10)

    def test_stochastic_d_is_not_k(self):
        """
        %D must NOT equal %K (the old placeholder bug).
        With real data they should differ because %D is SMA of rolling %K values.
        """
        k, d = _stochastic(HIGHS, LOWS, CLOSES, 14, 3)
        # They CAN be equal in degenerate cases, but with 300 bars of random walk
        # it's essentially impossible
        assert k != pytest.approx(
            d, abs=0.01
        ), f"Stochastic %D appears to just equal %K! k={k:.4f}, d={d:.4f}"

    def test_stochastic_d_is_sma_of_k(self):
        """Verify %D = SMA of the last d_period %K values."""
        k_period, d_period = 14, 3

        # Manually compute %K for last 3 bars
        k_values = []
        for offset in range(d_period):
            end_idx = len(CLOSES) - offset
            start_idx = end_idx - k_period
            highest = np.max(HIGHS[start_idx:end_idx])
            lowest = np.min(LOWS[start_idx:end_idx])
            close = CLOSES[end_idx - 1]
            k_values.append(((close - lowest) / (highest - lowest)) * 100.0)

        expected_d = np.mean(k_values)
        _, our_d = _stochastic(HIGHS, LOWS, CLOSES, k_period, d_period)

        assert our_d == pytest.approx(
            expected_d, rel=1e-10
        ), f"Stochastic %D mismatch: ours={our_d:.4f}, expected={expected_d:.4f}"

    def test_stochastic_bounds(self):
        """%K and %D must be between 0 and 100."""
        k, d = _stochastic(HIGHS, LOWS, CLOSES, 14, 3)
        assert 0 <= k <= 100
        assert 0 <= d <= 100

    def test_stochastic_at_highest_close(self):
        """If close equals highest high, %K should be 100."""
        n = 20
        highs = np.array([100.0] * n)
        lows = np.array([90.0] * n)
        closes = np.array([95.0] * (n - 1) + [100.0])  # last close = high

        k, _ = _stochastic(highs, lows, closes, 14, 3)
        assert k == 100.0


# ================================================================
# Integration: full feature computation
# ================================================================


class TestFullFeatureComputation:
    """Test compute_technical_features end-to-end with reference checks."""

    def test_feature_count_with_250_bars(self):
        """250 bars should produce all expected features."""
        from datetime import datetime, timedelta

        from core.models import Bar, Timeframe
        from features.technical import compute_technical_features

        bars = []
        base_time = datetime(2025, 1, 1, tzinfo=UTC)
        for i in range(250):
            bars.append(
                Bar(
                    instrument_id=1,
                    ticker="TEST",
                    timeframe=Timeframe.D1,
                    bar_time=base_time + timedelta(days=i),
                    open=float(CLOSES[i]),
                    high=float(HIGHS[i]),
                    low=float(LOWS[i]),
                    close=float(CLOSES[i]),
                    volume=1000000,
                    vwap=float(CLOSES[i] * 0.999),
                )
            )

        features = compute_technical_features(bars)
        assert len(features) >= 20, f"Expected 20+ features, got {len(features)}"

        # Verify key features are present and reasonable
        assert 0 <= features["rsi_14"] <= 100
        assert features["macd_signal"] != features["macd_line"] * 0.9  # not placeholder
        assert (
            features["stochastic_k"] != features["stochastic_d"]
            or abs(features["stochastic_k"] - 50.0) < 0.01
        )
        assert features["atr_14"] > 0


# ================================================================
# wilder_rsi14 — public wrapper / single source of truth
# ================================================================


class TestWilderRsi14:
    """wilder_rsi14 is the canonical RSI for the trading engine.

    Key contracts:
    - identical math to _rsi(arr, 14) for inputs ≥ 29 bars
    - 29-bar guard: < 29 closes → 50.0
    - accepts both list[float] and np.ndarray
    - matches DirectionEngine._rsi14 output for all inputs
    """

    def test_returns_neutral_on_insufficient_bars(self):
        assert wilder_rsi14([100.0] * 28) == 50.0

    def test_returns_neutral_on_exactly_28_bars(self):
        assert wilder_rsi14(list(range(1, 29))) == 50.0

    def test_returns_real_value_on_exactly_29_bars(self):
        closes = [float(100 - i) for i in range(29)]  # strictly falling
        result = wilder_rsi14(closes)
        assert result != 50.0
        assert 0.0 <= result <= 100.0

    def test_bounds_always_0_to_100(self):
        assert 0.0 <= wilder_rsi14(list(CLOSES)) <= 100.0

    def test_strictly_rising_approaches_100(self):
        rising = [float(i) for i in range(1, 50)]
        assert wilder_rsi14(rising) == pytest.approx(100.0)

    def test_strictly_falling_approaches_0(self):
        falling = [float(50 - i) for i in range(50)]
        assert wilder_rsi14(falling) < 5.0

    def test_accepts_list(self):
        closes_list = list(CLOSES)
        result = wilder_rsi14(closes_list)
        assert 0.0 <= result <= 100.0

    def test_accepts_ndarray(self):
        result = wilder_rsi14(CLOSES)
        assert 0.0 <= result <= 100.0

    def test_list_and_ndarray_produce_same_result(self):
        closes_list = list(CLOSES)
        assert wilder_rsi14(closes_list) == pytest.approx(wilder_rsi14(CLOSES))

    def test_matches_internal_rsi_for_sufficient_bars(self):
        """wilder_rsi14 must produce identical output to _rsi(arr, 14) for ≥29 bars."""
        arr = CLOSES  # 300 bars
        assert wilder_rsi14(arr) == pytest.approx(_rsi(arr, 14))

    def test_direction_engine_rsi14_matches_wilder_rsi14(self):
        """DirectionEngine._rsi14 must produce identical output — it now delegates here."""
        from engines.options.direction import DirectionEngine

        closes_list = list(CLOSES)
        assert DirectionEngine._rsi14(closes_list) == pytest.approx(wilder_rsi14(closes_list))

    def test_direction_engine_rsi14_neutral_guard(self):
        """DirectionEngine._rsi14 still returns 50.0 for < 29 bars (via delegation)."""
        from engines.options.direction import DirectionEngine

        assert DirectionEngine._rsi14([100.0] * 28) == 50.0

    def test_wilder_rsi14_matches_reference_library(self):
        """wilder_rsi14 must agree with ta.RSIIndicator (Wilder's method) within tolerance."""
        ref = RSIIndicator(pd.Series(CLOSES), window=14)
        ref_value = ref.rsi().iloc[-1]
        our_value = wilder_rsi14(CLOSES)
        assert ref_value == pytest.approx(
            our_value, abs=0.5
        ), f"wilder_rsi14 vs ta: ours={our_value:.2f}, ref={ref_value:.2f}"
