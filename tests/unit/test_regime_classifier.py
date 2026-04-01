"""
Unit tests for regime classifier and ADX/Hurst indicators.

Run: pytest tests/unit/test_regime_classifier.py -v
"""

import asyncio
import csv
from contextlib import contextmanager
from unittest.mock import patch

import numpy as np
import pytest

from config.settings import settings
from core.models import Regime
from features.technical import _adx, _hurst_exponent
from strategy.regime_classifier import (
    RegimeClassifier,
    load_cached_vix_history,
    seed_classifier_from_cached_vix,
)


@contextmanager
def _temporary_absolute_vix_settings(**overrides):
    config = settings.regime
    originals = {key: getattr(config, key) for key in overrides}
    try:
        for key, value in overrides.items():
            setattr(config, key, value)
        yield
    finally:
        for key, value in originals.items():
            setattr(config, key, value)


# ================================================================
# ADX tests
# ================================================================


class TestADX:
    def test_trending_data_high_adx(self):
        """Strongly trending data should produce ADX > 25."""
        n = 100
        np.random.seed(42)
        highs = np.array([100 + i * 0.5 + np.random.uniform(0, 0.5) for i in range(n)])
        lows = highs - np.random.uniform(0.3, 0.8, n)
        closes = (highs + lows) / 2
        adx = _adx(highs, lows, closes, 14)
        assert adx > 25, f"ADX should be > 25 for trending data, got {adx}"

    def test_choppy_data_low_adx(self):
        """Choppy/range-bound data should produce ADX < 25."""
        np.random.seed(42)
        closes = 100 + np.random.randn(100) * 2
        highs = closes + np.abs(np.random.randn(100))
        lows = closes - np.abs(np.random.randn(100))
        adx = _adx(highs, lows, closes, 14)
        assert adx < 25, f"ADX should be < 25 for choppy data, got {adx}"

    def test_adx_range(self):
        """ADX should be between 0 and 100."""
        np.random.seed(42)
        closes = np.cumsum(np.random.randn(100)) + 100
        highs = closes + np.abs(np.random.randn(100))
        lows = closes - np.abs(np.random.randn(100))
        adx = _adx(highs, lows, closes, 14)
        assert 0 <= adx <= 100

    def test_insufficient_data(self):
        """Should return 0 with insufficient data."""
        assert _adx(np.array([1, 2]), np.array([0, 1]), np.array([0.5, 1.5]), 14) == 0.0


# ================================================================
# Hurst exponent tests
# ================================================================


class TestHurst:
    def test_hurst_range(self):
        """Hurst should be between 0 and 1."""
        np.random.seed(42)
        data = np.cumsum(np.random.randn(200)) + 100
        h = _hurst_exponent(data, 20)
        assert 0 <= h <= 1

    def test_trending_hurst_above_mean_rev(self):
        """A trending series should have higher Hurst than a mean-reverting one."""
        np.random.seed(42)
        # Trending: cumulative sum of positive-biased random walk
        trend = np.cumsum(0.1 + np.random.randn(200) * 0.5) + 100
        h_trend = _hurst_exponent(trend, 20)

        # Mean-reverting: Ornstein-Uhlenbeck-like process
        mean_rev = np.zeros(200)
        mean_rev[0] = 100
        for i in range(1, 200):
            mean_rev[i] = mean_rev[i - 1] + 0.3 * (100 - mean_rev[i - 1]) + np.random.randn() * 0.5
        h_mr = _hurst_exponent(mean_rev, 20)

        assert h_trend > h_mr, f"Trending Hurst ({h_trend}) should exceed mean-revert ({h_mr})"

    def test_insufficient_data_returns_05(self):
        """Should return 0.5 (random walk) with insufficient data."""
        assert _hurst_exponent(np.array([100, 101, 102]), 20) == 0.5


# ================================================================
# Regime classifier tests
# ================================================================


class TestRegimeClassifier:
    """Test regime classification logic."""

    @pytest.fixture
    def classifier(self):
        rc = RegimeClassifier()
        # Seed with realistic VIX history (mean=18, std=5)
        np.random.seed(42)
        vix_hist = list(np.clip(18 + np.random.randn(252) * 5, 10, 40))
        rc.seed_vix_history(vix_hist)
        return rc

    @pytest.mark.asyncio
    async def test_trending_regime(self, classifier):
        r = await classifier.classify(adx=30, hurst=0.6, vix=18)
        assert r == Regime.TRENDING

    @pytest.mark.asyncio
    async def test_mean_reversion_regime(self, classifier):
        r = await classifier.classify(adx=15, hurst=0.35, vix=17)
        assert r == Regime.MEAN_REVERSION

    @pytest.mark.asyncio
    async def test_crisis_via_vix(self, classifier):
        """VIX at 90th+ percentile should trigger CRISIS."""
        r = await classifier.classify(adx=20, hurst=0.5, vix=35)
        assert r == Regime.CRISIS

    @pytest.mark.asyncio
    async def test_crisis_via_spy_drop(self, classifier):
        """SPY single-day drop > 3% should trigger CRISIS."""
        r = await classifier.classify(adx=20, hurst=0.5, vix=18, spy_daily_returns=[-0.04])
        assert r == Regime.CRISIS

    @pytest.mark.asyncio
    async def test_high_vol_regime(self, classifier):
        """VIX at 70-89th percentile."""
        # VIX=22 is ~80th percentile of N(18,5) distribution — HIGH_VOL range
        r = await classifier.classify(adx=20, hurst=0.5, vix=22)
        assert r == Regime.HIGH_VOL

    @pytest.mark.asyncio
    async def test_low_vol_regime(self, classifier):
        """VIX below 20th percentile."""
        r = await classifier.classify(adx=18, hurst=0.48, vix=11)
        assert r == Regime.LOW_VOL

    @pytest.mark.asyncio
    async def test_unknown_with_insufficient_vix(self):
        """Should return UNKNOWN without enough VIX history."""
        rc = RegimeClassifier()
        rc.seed_vix_history([15, 16, 17])  # only 3 values
        r = await rc.classify(adx=30, hurst=0.6, vix=18)
        assert r == Regime.UNKNOWN

    @pytest.mark.asyncio
    async def test_crisis_priority_over_trending(self, classifier):
        """CRISIS should override even strong trending signals."""
        r = await classifier.classify(adx=40, hurst=0.7, vix=35)
        assert r == Regime.CRISIS

    def test_crisis_no_trading(self, classifier):
        """CRISIS regime should not allow trading."""
        asyncio.get_event_loop().run_until_complete(classifier.classify(adx=20, hurst=0.5, vix=35))
        assert not classifier.is_trading_allowed()
        assert classifier.get_position_size_multiplier() == 0.0
        assert classifier.get_active_models() == []

    def test_trending_models(self, classifier):
        asyncio.get_event_loop().run_until_complete(classifier.classify(adx=30, hurst=0.6, vix=18))
        models = classifier.get_active_models()
        assert "model_a_momentum" in models
        assert "model_c_options_flow" in models

    def test_trending_full_size(self, classifier):
        asyncio.get_event_loop().run_until_complete(classifier.classify(adx=30, hurst=0.6, vix=18))
        assert classifier.get_position_size_multiplier() == 1.0

    def test_high_vol_reduced_size(self, classifier):
        asyncio.get_event_loop().run_until_complete(classifier.classify(adx=20, hurst=0.5, vix=22))
        assert classifier.get_position_size_multiplier() == 0.5

    def test_status_dict(self, classifier):
        asyncio.get_event_loop().run_until_complete(classifier.classify(adx=30, hurst=0.6, vix=18))
        status = classifier.get_status()
        assert "regime" in status
        assert "active_models" in status
        assert "size_multiplier" in status
        assert "trading_allowed" in status

    def test_seed_vix_history(self):
        rc = RegimeClassifier()
        rc.seed_vix_history([15, 16, 17, 18, 19])
        assert rc.get_status()["vix_history_length"] == 5

    def test_load_cached_vix_history_from_csv(self, tmp_path):
        csv_path = tmp_path / "vix_history.csv"
        with csv_path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["date", "close"])
            writer.writeheader()
            writer.writerow({"date": "2026-03-16", "close": "23.51"})
            writer.writerow({"date": "2026-03-17", "close": "22.37"})
            writer.writerow({"date": "2026-03-18", "close": "22.94"})

        assert load_cached_vix_history(csv_path) == [23.51, 22.37, 22.94]

    def test_load_cached_vix_history_skips_malformed_rows(self, tmp_path):
        csv_path = tmp_path / "vix_history.csv"
        with csv_path.open("w", newline="") as handle:
            handle.write("date,close\n")
            handle.write("2026-03-16,23.51\n")
            handle.write("2026-03-17,not-a-number\n")
            handle.write("2026-03-18,22.94\n")

        assert load_cached_vix_history(csv_path) == [23.51, 22.94]

    def test_seed_classifier_from_cached_vix_returns_latest_close(self, tmp_path):
        csv_path = tmp_path / "vix_history.csv"
        with csv_path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["date", "close"])
            writer.writeheader()
            for day, close in enumerate(range(15, 40), start=1):
                writer.writerow({"date": f"2026-02-{day:02d}", "close": str(close)})

        rc = RegimeClassifier()
        latest = seed_classifier_from_cached_vix(rc, csv_path)

        assert latest == 39.0
        assert rc.get_status()["vix_history_length"] == 25
        assert rc.get_latest_vix() == 39.0

    def test_seed_classifier_from_cached_vix_falls_back_without_csv(self, tmp_path):
        rc = RegimeClassifier()
        latest = seed_classifier_from_cached_vix(rc, tmp_path / "missing.csv")

        assert latest == 20.0
        assert rc.get_status()["vix_history_length"] == 0

    @pytest.mark.asyncio
    async def test_seed_classifier_from_cached_vix_enables_real_classification(self, tmp_path):
        csv_path = tmp_path / "vix_history.csv"
        with csv_path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["date", "close"])
            writer.writeheader()
            for offset, close in enumerate(
                [
                    14.5,
                    15.1,
                    15.8,
                    16.0,
                    16.3,
                    16.7,
                    17.0,
                    17.2,
                    17.5,
                    17.9,
                    18.0,
                    18.2,
                    18.5,
                    18.8,
                    19.0,
                    19.2,
                    19.4,
                    19.6,
                    19.9,
                    20.1,
                    20.3,
                    20.5,
                    20.8,
                    21.0,
                    18.6,
                ],
                start=1,
            ):
                writer.writerow({"date": f"2026-02-{offset:02d}", "close": str(close)})

        rc = RegimeClassifier()
        latest = seed_classifier_from_cached_vix(rc, csv_path)
        regime = await rc.classify(adx=30.0, hurst=0.61, vix=latest)

        assert latest == 18.6
        assert regime != Regime.UNKNOWN
        assert rc.get_position_size_multiplier() > 0.0

    @pytest.mark.asyncio
    async def test_absolute_vix_18_maps_to_normal_bucket(self, classifier):
        with _temporary_absolute_vix_settings(use_absolute_vix_thresholds=True):
            regime = await classifier.classify(adx=30, hurst=0.6, vix=18.0)

        assert regime == Regime.TRENDING
        status = classifier.get_status()
        assert status["vix_bucket"] == "NORMAL"
        assert status["classification_reason"] == "absolute_threshold_adx_hurst_trending"

    @pytest.mark.asyncio
    async def test_absolute_vix_22_maps_to_elevated_bucket(self, classifier):
        with _temporary_absolute_vix_settings(use_absolute_vix_thresholds=True):
            regime = await classifier.classify(adx=30, hurst=0.6, vix=22.0)

        assert regime == Regime.TRENDING
        status = classifier.get_status()
        assert status["vix_bucket"] == "ELEVATED"
        assert status["classification_reason"] == "absolute_threshold_adx_hurst_trending"

    @pytest.mark.asyncio
    async def test_absolute_vix_28_maps_to_stressed_and_high_vol(self, classifier):
        with _temporary_absolute_vix_settings(use_absolute_vix_thresholds=True):
            regime = await classifier.classify(adx=20, hurst=0.5, vix=28.0)

        assert regime == Regime.HIGH_VOL
        status = classifier.get_status()
        assert status["vix_bucket"] == "STRESSED"
        assert classifier.get_position_size_multiplier() == 0.5

    @pytest.mark.asyncio
    async def test_absolute_vix_40_maps_to_crisis(self, classifier):
        with _temporary_absolute_vix_settings(use_absolute_vix_thresholds=True):
            regime = await classifier.classify(adx=20, hurst=0.5, vix=40.0)

        assert regime == Regime.CRISIS
        status = classifier.get_status()
        assert status["vix_bucket"] == "CRISIS"

    @pytest.mark.asyncio
    async def test_absolute_vix_55_maps_to_extreme_crisis(self, classifier):
        with _temporary_absolute_vix_settings(use_absolute_vix_thresholds=True):
            regime = await classifier.classify(adx=20, hurst=0.5, vix=55.0)

        assert regime == Regime.CRISIS
        status = classifier.get_status()
        assert status["vix_bucket"] == "EXTREME_CRISIS"

    @pytest.mark.asyncio
    async def test_absolute_vix_flag_off_preserves_legacy_behavior(self, classifier):
        with _temporary_absolute_vix_settings(use_absolute_vix_thresholds=False):
            regime = await classifier.classify(adx=20, hurst=0.5, vix=28.0)

        assert regime == Regime.CRISIS
        status = classifier.get_status()
        assert status["classification_reason"] == "legacy_percentile"

    @pytest.mark.asyncio
    async def test_absolute_vix_missing_input_falls_back_to_legacy(self):
        rc = RegimeClassifier()
        rc.seed_vix_history(list(range(15, 40)))

        with _temporary_absolute_vix_settings(use_absolute_vix_thresholds=True):
            regime = await rc.classify(adx=20, hurst=0.5, vix=None)

        assert regime == Regime.CRISIS
        status = rc.get_status()
        assert status["classification_reason"] == "legacy_percentile_missing_vix_fallback"

    @pytest.mark.asyncio
    async def test_absolute_vix_28_can_map_to_recovery_bucket_without_changing_regime(
        self, classifier
    ):
        with _temporary_absolute_vix_settings(
            use_absolute_vix_thresholds=True,
            enable_recovery_regime=True,
        ):
            regime = await classifier.classify(adx=20, hurst=0.5, vix=28.0)

        assert regime == Regime.HIGH_VOL
        status = classifier.get_status()
        assert status["vix_bucket"] == "RECOVERY"
        assert status["classification_reason"] == "absolute_threshold_recovery"


# ================================================================
# VIX trend downgrade tests
# ================================================================


class TestVixTrendDowngrade:
    """Test CRISIS → HIGH_VOL downgrade when VIX is declining from recent peak."""

    @pytest.fixture
    def classifier_with_declining_vix(self):
        """Seed with VIX that peaked at 33 then declined to ~28.

        The last 3 daily closes are [33, 31, 29], so current VIX 28
        represents a ~15% decline from the 33 peak.
        The base uses std=6 so VIX=28 lands in the ~92nd percentile
        (inside the 90-95 downgrade band).
        """
        rc = RegimeClassifier()
        np.random.seed(42)
        base = list(np.clip(18 + np.random.randn(249) * 6, 10, 35))
        # Last 3 days: VIX peaked at 33 then declined
        base.extend([33.0, 31.0, 29.0])
        rc.seed_vix_history(base)
        return rc

    @pytest.mark.asyncio
    async def test_declining_vix_downgrades_to_high_vol(self, classifier_with_declining_vix):
        """VIX declining ≥5% from 3-day peak in 90-95th band → HIGH_VOL."""
        rc = classifier_with_declining_vix
        with _temporary_absolute_vix_settings(
            vix_trend_downgrade_enabled=True,
            vix_trend_downgrade_min_decline_pct=5.0,
            vix_trend_downgrade_max_percentile=96.0,
            vix_trend_downgrade_lookback=3,
        ):
            regime = await rc.classify(adx=20, hurst=0.5, vix=28.0)

        assert regime == Regime.HIGH_VOL
        status = rc.get_status()
        assert "vix_trend_downgrade" in status["classification_reason"]

    @pytest.mark.asyncio
    async def test_flat_vix_stays_crisis(self, classifier_with_declining_vix):
        """VIX NOT declining from peak → stays CRISIS."""
        rc = RegimeClassifier()
        np.random.seed(42)
        # Flat VIX at 28 for last 3 days (no decline)
        base = list(np.clip(18 + np.random.randn(249) * 3, 12, 25))
        base.extend([28.0, 28.0, 28.0])
        rc.seed_vix_history(base)

        with _temporary_absolute_vix_settings(
            vix_trend_downgrade_enabled=True,
            vix_trend_downgrade_min_decline_pct=5.0,
            vix_trend_downgrade_max_percentile=95.0,
            vix_trend_downgrade_lookback=3,
        ):
            regime = await rc.classify(adx=20, hurst=0.5, vix=28.0)

        assert regime == Regime.CRISIS

    @pytest.mark.asyncio
    async def test_extreme_percentile_stays_crisis(self, classifier_with_declining_vix):
        """VIX at 96th+ percentile stays CRISIS even if declining."""
        rc = RegimeClassifier()
        np.random.seed(42)
        base = list(np.clip(18 + np.random.randn(249) * 3, 12, 25))
        base.extend([40.0, 38.0, 36.0])
        rc.seed_vix_history(base)

        with _temporary_absolute_vix_settings(
            vix_trend_downgrade_enabled=True,
            vix_trend_downgrade_min_decline_pct=5.0,
            vix_trend_downgrade_max_percentile=95.0,
            vix_trend_downgrade_lookback=3,
        ):
            # VIX=35 after peaking at 40 is declining, but percentile ≈ 99th
            regime = await rc.classify(adx=20, hurst=0.5, vix=35.0)

        assert regime == Regime.CRISIS

    @pytest.mark.asyncio
    async def test_flag_off_preserves_crisis(self, classifier_with_declining_vix):
        """Feature flag off → CRISIS regardless of VIX trend."""
        rc = classifier_with_declining_vix
        with _temporary_absolute_vix_settings(
            vix_trend_downgrade_enabled=False,
        ):
            regime = await rc.classify(adx=20, hurst=0.5, vix=28.0)

        assert regime == Regime.CRISIS

    @pytest.mark.asyncio
    async def test_spy_crash_override_beats_legacy_vix_downgrade(
        self, classifier_with_declining_vix
    ):
        """A >3% SPY down day must remain CRISIS even if VIX is off its peak."""
        rc = classifier_with_declining_vix
        with _temporary_absolute_vix_settings(
            vix_trend_downgrade_enabled=True,
            vix_trend_downgrade_min_decline_pct=5.0,
            vix_trend_downgrade_max_percentile=96.0,
            vix_trend_downgrade_lookback=3,
        ):
            regime = await rc.classify(
                adx=20,
                hurst=0.5,
                vix=28.0,
                spy_daily_returns=[-0.031],
            )

        assert regime == Regime.CRISIS
        status = rc.get_status()
        assert status["classification_reason"].endswith("_spy_drop")

    @pytest.mark.asyncio
    async def test_insufficient_seed_stays_crisis(self):
        """Not enough seed data for trend analysis → CRISIS (fail-closed)."""
        rc = RegimeClassifier()
        # Only 25 values, seed_tail will have ≤10 entries but that's enough.
        # However, if lookback > len(seed_tail) we should fail closed.
        rc.seed_vix_history([20.0] * 23 + [33.0, 28.0])

        with _temporary_absolute_vix_settings(
            vix_trend_downgrade_enabled=True,
            vix_trend_downgrade_min_decline_pct=5.0,
            vix_trend_downgrade_max_percentile=95.0,
            vix_trend_downgrade_lookback=3,
        ):
            regime = await rc.classify(adx=20, hurst=0.5, vix=28.0)

        # 28 is at 100th percentile of this seed → CRISIS, and seed_tail
        # only has 2 valid values for lookback=3 → downgrade blocked
        assert regime == Regime.CRISIS

    @pytest.mark.asyncio
    async def test_absolute_hybrid_crisis_downgrade(self):
        """VIX > 35 (absolute CRISIS bucket) can also be downgraded."""
        rc = RegimeClassifier()
        np.random.seed(42)
        base = list(np.clip(18 + np.random.randn(249) * 3, 12, 25))
        base.extend([42.0, 40.0, 38.0])
        rc.seed_vix_history(base)

        with _temporary_absolute_vix_settings(
            use_absolute_vix_thresholds=True,
            vix_trend_downgrade_enabled=True,
            vix_trend_downgrade_min_decline_pct=5.0,
            vix_trend_downgrade_max_percentile=100.0,  # allow any percentile
            vix_trend_downgrade_lookback=3,
        ):
            # VIX=36 > 35 threshold → CRISIS bucket, but declining from 42
            regime = await rc.classify(adx=20, hurst=0.5, vix=36.0)

        assert regime == Regime.HIGH_VOL
        status = rc.get_status()
        assert "vix_trend_downgrade" in status["classification_reason"]

    def test_vix_trend_allows_downgrade_method(self):
        """Direct unit test of the _vix_trend_allows_downgrade helper."""
        rc = RegimeClassifier()
        rc.seed_vix_history([20, 22, 24, 33, 31, 29])

        with _temporary_absolute_vix_settings(
            vix_trend_downgrade_min_decline_pct=5.0,
            vix_trend_downgrade_lookback=3,
        ):
            # Current 28, peak of last 3 seed values is 33
            # Decline = (33-28)/33 = 15.2% > 5%
            allows, peak, decline = rc._vix_trend_allows_downgrade(28.0)

        assert allows is True
        assert peak == 33.0
        assert decline > 15.0

    def test_vix_trend_blocks_on_rising_vix(self):
        """VIX rising from recent lows should NOT allow downgrade."""
        rc = RegimeClassifier()
        rc.seed_vix_history([20, 22, 24, 25, 26, 27])

        with _temporary_absolute_vix_settings(
            vix_trend_downgrade_min_decline_pct=5.0,
            vix_trend_downgrade_lookback=3,
        ):
            # Current 28, peak of last 3 is 27 → VIX is RISING
            allows, peak, decline = rc._vix_trend_allows_downgrade(28.0)

        assert allows is False

    def test_refresh_vix_history_from_cache_reseeds_tail_and_latest(self, tmp_path):
        csv_path = tmp_path / "vix_history.csv"
        csv_path.write_text(
            "date,close\n" "2026-03-27,31.05\n" "2026-03-30,30.61\n" "2026-03-31,28.57\n"
        )
        rc = RegimeClassifier()
        rc.seed_vix_history([20.0, 21.0, 22.0])

        refreshed = rc.refresh_vix_history_from_cache(csv_path)

        assert refreshed is True
        assert rc.get_latest_vix() == pytest.approx(28.57)
        assert rc._vix_seed_tail[-3:] == [31.05, 30.61, 28.57]

    @pytest.mark.asyncio
    async def test_daily_reset_refreshes_vix_history_from_cache(self, tmp_path):
        rc = RegimeClassifier()
        rc.seed_vix_history([20.0, 21.0, 22.0])
        with patch(
            "strategy.regime_classifier.load_cached_vix_history",
            return_value=[31.05, 30.61, 28.57],
        ):
            await rc.daily_reset()

        assert rc.get_latest_vix() == pytest.approx(28.57)
        assert rc._vix_seed_tail[-3:] == [31.05, 30.61, 28.57]
