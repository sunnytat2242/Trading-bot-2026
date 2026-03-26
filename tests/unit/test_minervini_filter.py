"""Tests for strategy/minervini_filter.py — Stage 2/4 trend templates."""

from datetime import UTC, datetime

import pytest

from core.models import Bar, Timeframe
from strategy.minervini_filter import _sma, check_stage2, check_stage4


def _make_bars(closes: list[float]) -> list[Bar]:
    """Create minimal Bar objects from a list of close prices."""
    return [
        Bar(
            instrument_id=1,
            ticker="TEST",
            timeframe=Timeframe.D1,
            bar_time=datetime(2025, 1, 1, tzinfo=UTC),
            open=c,
            high=c * 1.01,
            low=c * 0.99,
            close=c,
            volume=1000,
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


class TestMA200SlopeTolerance:
    """
    Functional tests for the 0.5%/month 200 MA slope tolerance.

    Stage 4 bar layout (300 bars):
      bars[0:48]    = 99   ← outside 252-bar 52-week window
      bars[48:78]   = 200  ← 52-week HIGH anchor (in year window, not in 200-day MA)
      bars[78:100]  = 95   ← bars[-222:-200]: dropped when computing ma200 vs ma200_month_ago
      bars[100:278] = 110  ← shared core (in both MAs)
      bars[278:300] = X    ← bars[-22:]: recently added; controls ma200 slope direction

      ma200_month_ago = mean(bars[78:278])  = (22×95  + 178×110) / 200 = 108.35
      ma200           = mean(bars[100:300]) = (178×110 + 22×X)   / 200
      52-week: low=95, high=200  →  pct_above_low=(X-95)/95, pct_below_high=(200-X)/200

    Stage 2 bar layout (300 bars):
      bars[0:78]    = 50   ← 52-week LOW anchor (30 bars in year window)
      bars[78:100]  = 150  ← bars[-222:-200]: dropped (HIGH, so ma200 will be slightly lower)
      bars[100:278] = 140  ← shared core
      bars[278:300] = Y    ← bars[-22:]: recently added; controls ma200 slope direction

      ma200_month_ago = mean(bars[78:278])  = (22×150 + 178×140) / 200 = 141.1
      ma200           = mean(bars[100:300]) = (178×140 + 22×Y)   / 200
      52-week: low=50, high=150  →  pct_above_low=(Y-50)/50, pct_below_high=(150-Y)/150
    """

    # ── Stage 4 ──────────────────────────────────────────────────────────────

    def test_stage4_passes_when_200ma_rising_within_tolerance(self):
        """200 MA rising ~0.41%/month (< 0.5%) — Stage 4 should pass."""
        # X=99: ma200=(178×110+22×99)/200=(19580+2178)/200=108.79
        # slope = 108.79/108.35 - 1 = +0.41% → within 0.5% → PASS
        # MAs: ma50=(28×110+22×99)/50=105.16, ma150=(128×110+22×99)/150=108.39
        # Inverted stack: 99<105.16<108.39<108.79 ✓
        # 52w: low=95,high=200; pct_above_low=(99-95)/95=4.2%<30% ✓; pct_below=(200-99)/200=50.5%>25% ✓
        closes = [99.0] * 48 + [200.0] * 30 + [95.0] * 22 + [110.0] * 178 + [99.0] * 22
        assert len(closes) == 300
        bars = _make_bars(closes)
        passed, failures = check_stage4(bars)
        assert passed, f"Stage 4 should pass with 0.41% rising 200 MA, got: {failures}"

    def test_stage4_blocked_when_200ma_rising_above_tolerance(self):
        """200 MA rising ~0.61%/month (> 0.5%) — Stage 4 should be blocked."""
        # X=101: ma200=(178×110+22×101)/200=(19580+2222)/200=109.01
        # slope = 109.01/108.35 - 1 = +0.61% → above 0.5% → BLOCKED
        # All other Stage 4 checks pass: inverted stack ✓, 52w ✓
        closes = [99.0] * 48 + [200.0] * 30 + [95.0] * 22 + [110.0] * 178 + [101.0] * 22
        assert len(closes) == 300
        bars = _make_bars(closes)
        passed, failures = check_stage4(bars)
        assert not passed
        assert any("200 MA rising" in f for f in failures)

    # ── Stage 2 ──────────────────────────────────────────────────────────────

    def test_stage2_passes_when_200ma_declining_within_tolerance(self):
        """200 MA declining ~0.39%/month (< 0.5%) — Stage 2 should pass."""
        # Y=145: ma200=(178×140+22×145)/200=(24920+3190)/200=140.55
        # slope = 140.55/141.1 - 1 = -0.39% → within 0.5% → PASS
        # MAs: ma50=(28×140+22×145)/50=142.2, ma150=(128×140+22×145)/150=140.73
        # Proper stack: 145>142.2>140.73>140.55 ✓
        # 52w: low=50,high=150; pct_above_low=190%>30% ✓; pct_below=(150-145)/150=3.3%<25% ✓
        closes = [50.0] * 78 + [150.0] * 22 + [140.0] * 178 + [145.0] * 22
        assert len(closes) == 300
        bars = _make_bars(closes)
        passed, failures = check_stage2(bars)
        assert passed, f"Stage 2 should pass with 0.39% declining 200 MA, got: {failures}"

    def test_stage2_blocked_when_200ma_declining_above_tolerance(self):
        """200 MA declining ~0.62%/month (> 0.5%) — Stage 2 should be blocked."""
        # Y=142: ma200=(178×140+22×142)/200=(24920+3124)/200=140.22
        # slope = 140.22/141.1 - 1 = -0.62% → above tolerance → BLOCKED
        # All other Stage 2 checks still pass (price=142 > all MAs)
        closes = [50.0] * 78 + [150.0] * 22 + [140.0] * 178 + [142.0] * 22
        assert len(closes) == 300
        bars = _make_bars(closes)
        passed, failures = check_stage2(bars)
        assert not passed
        assert any("200 MA declining" in f for f in failures)
