"""Tests for strategy/minervini_filter.py — Stage 2/4 trend templates."""

import pytest
from datetime import datetime, timezone
from core.models import Bar, Timeframe
from strategy.minervini_filter import check_stage2, check_stage4, MIN_BARS, _sma


def _make_bars(closes: list[float]) -> list[Bar]:
    """Create minimal Bar objects from a list of close prices."""
    return [
        Bar(
            instrument_id=1, ticker="TEST", timeframe=Timeframe.D1,
            bar_time=datetime(2025, 1, 1, tzinfo=timezone.utc),
            open=c, high=c * 1.01, low=c * 0.99, close=c, volume=1000,
        )
        for c in closes
    ]


class TestSMA:
    def test_basic(self):
        assert _sma([1, 2, 3, 4, 5], 3) == pytest.approx(4.0)

    def test_insufficient_data(self):
        assert _sma([1, 2], 5) is None

    def test_exact_length(self):
        assert _sma([10, 20, 30], 3) == pytest.approx(20.0)


class TestStage2:
    def test_insufficient_bars(self):
        bars = _make_bars([100] * 100)
        passed, failures = check_stage2(bars)
        assert not passed
        assert "insufficient bars" in failures[0]

    def test_strong_uptrend_passes(self):
        """Construct a clean Stage 2 uptrend."""
        # Start at 50, end at 130 — steady uptrend over 300 bars
        closes = [50 + (i * 80 / 299) for i in range(300)]
        bars = _make_bars(closes)
        passed, failures = check_stage2(bars)
        assert passed, f"Should pass Stage 2 but got: {failures}"

    def test_flat_market_fails(self):
        """Flat price should fail MA stack and 30% above low checks."""
        closes = [100.0] * 300
        bars = _make_bars(closes)
        passed, failures = check_stage2(bars)
        assert not passed

    def test_downtrend_fails(self):
        """Price declining should fail Stage 2."""
        closes = [130 - (i * 80 / 299) for i in range(300)]
        bars = _make_bars(closes)
        passed, failures = check_stage2(bars)
        assert not passed

    def test_price_below_ma50_fails(self):
        """Uptrend that recently broke below 50 MA should fail."""
        # Uptrend for 280 bars, then sharp drop for 20 bars
        closes = [50 + (i * 80 / 279) for i in range(280)]
        closes += [closes[-1] * 0.90] * 20  # 10% drop
        bars = _make_bars(closes)
        passed, failures = check_stage2(bars)
        assert not passed
        # Should catch price below 50 MA
        assert any("50 MA" in f for f in failures)


class TestStage4:
    def test_insufficient_bars(self):
        bars = _make_bars([100] * 100)
        passed, failures = check_stage4(bars)
        assert not passed

    def test_strong_downtrend_passes(self):
        """Construct a clean Stage 4 downtrend."""
        # Start at 130, end at 50 — steady downtrend
        closes = [130 - (i * 80 / 299) for i in range(300)]
        bars = _make_bars(closes)
        passed, failures = check_stage4(bars)
        assert passed, f"Should pass Stage 4 but got: {failures}"

    def test_uptrend_fails_stage4(self):
        """Uptrend should fail Stage 4."""
        closes = [50 + (i * 80 / 299) for i in range(300)]
        bars = _make_bars(closes)
        passed, failures = check_stage4(bars)
        assert not passed

    def test_flat_market_fails_stage4(self):
        closes = [100.0] * 300
        bars = _make_bars(closes)
        passed, failures = check_stage4(bars)
        assert not passed
