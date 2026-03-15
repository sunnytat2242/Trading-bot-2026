"""
Unit tests for core models and event bus.

Run: pytest tests/unit/test_core.py -v
"""

import asyncio
import pytest
from datetime import datetime, date, timezone

from core.models import (
    Bar, OptionQuote, RiskState, Timeframe, Direction, OptionType, Regime
)
from core.events import EventBus, EventType
from core.clock import MarketClock


# ================================================================
# Model tests
# ================================================================

class TestOptionQuote:
    def test_spread_calculation(self):
        quote = OptionQuote(
            instrument_id=1, ticker="AAPL",
            snapshot_time=datetime.now(timezone.utc),
            expiry=date(2026, 4, 17), strike=200.0,
            option_type=OptionType.CALL,
            bid=2.00, ask=2.20, mid=2.10,
        )
        assert quote.spread == pytest.approx(0.20)
        assert quote.spread_pct == pytest.approx(0.20 / 2.10, rel=1e-3)

    def test_liquidity_filter_passes(self):
        quote = OptionQuote(
            instrument_id=1, ticker="AAPL",
            snapshot_time=datetime.now(timezone.utc),
            expiry=date(2026, 4, 17), strike=200.0,
            option_type=OptionType.CALL,
            bid=2.00, ask=2.10, mid=2.05,
            volume=500, open_interest=1000,
        )
        assert quote.passes_liquidity_filter() is True

    def test_liquidity_filter_fails_spread(self):
        quote = OptionQuote(
            instrument_id=1, ticker="AAPL",
            snapshot_time=datetime.now(timezone.utc),
            expiry=date(2026, 4, 17), strike=200.0,
            option_type=OptionType.CALL,
            bid=1.50, ask=2.50, mid=2.00,
            volume=500, open_interest=1000,
        )
        # Spread = $1.00, spread_pct = 50% → fails
        assert quote.passes_liquidity_filter() is False

    def test_liquidity_filter_fails_oi(self):
        quote = OptionQuote(
            instrument_id=1, ticker="AAPL",
            snapshot_time=datetime.now(timezone.utc),
            expiry=date(2026, 4, 17), strike=200.0,
            option_type=OptionType.CALL,
            bid=2.00, ask=2.10, mid=2.05,
            volume=500, open_interest=100,  # below 500 minimum
        )
        assert quote.passes_liquidity_filter() is False


class TestRiskState:
    def test_streak_scaling_losses(self):
        state = RiskState(streak_count=-2)
        assert state.size_multiplier_streak == 0.75

        state.streak_count = -3
        assert state.size_multiplier_streak == 0.50

        state.streak_count = -4
        assert state.size_multiplier_streak == 0.25

    def test_streak_scaling_wins(self):
        state = RiskState(streak_count=5)
        assert state.size_multiplier_streak == 1.25

    def test_drawdown_overrides_streak(self):
        """Drawdown ladder always wins (Rule 7 tiebreaker)."""
        state = RiskState(streak_count=5, drawdown_pct=8.0)
        # Streak says 1.25, drawdown says 0.50 — drawdown wins
        assert state.effective_size_multiplier == 0.50

    def test_drawdown_pause(self):
        state = RiskState(drawdown_pct=10.0)
        assert state.effective_size_multiplier == 0

    def test_drawdown_full_stop(self):
        state = RiskState(drawdown_pct=15.0)
        assert state.effective_size_multiplier == -1


# ================================================================
# Event bus tests
# ================================================================

class TestEventBus:
    @pytest.mark.asyncio
    async def test_publish_subscribe(self):
        bus = EventBus()
        received = []

        async def handler(data):
            received.append(data)

        bus.subscribe(EventType.FILL_RECEIVED, handler)
        await bus.publish(EventType.FILL_RECEIVED, {"test": True})

        assert len(received) == 1
        assert received[0]["test"] is True

    @pytest.mark.asyncio
    async def test_multiple_subscribers(self):
        bus = EventBus()
        results = []

        async def handler_a(data):
            results.append("a")

        async def handler_b(data):
            results.append("b")

        bus.subscribe(EventType.FILL_RECEIVED, handler_a)
        bus.subscribe(EventType.FILL_RECEIVED, handler_b)
        await bus.publish(EventType.FILL_RECEIVED, {})

        assert "a" in results
        assert "b" in results

    @pytest.mark.asyncio
    async def test_error_isolation(self):
        """One bad handler should not block others."""
        bus = EventBus()
        results = []

        async def bad_handler(data):
            raise ValueError("intentional error")

        async def good_handler(data):
            results.append("success")

        bus.subscribe(EventType.FILL_RECEIVED, bad_handler)
        bus.subscribe(EventType.FILL_RECEIVED, good_handler)
        await bus.publish(EventType.FILL_RECEIVED, {})

        # Good handler should still have fired
        assert "success" in results

    @pytest.mark.asyncio
    async def test_no_subscribers(self):
        """Publishing with no subscribers should not raise."""
        bus = EventBus()
        await bus.publish(EventType.REGIME_CHANGED, {})  # no error


# ================================================================
# Market clock tests
# ================================================================

class TestMarketClock:
    def test_weekday_is_not_weekend(self):
        clock = MarketClock()
        # Monday
        assert clock.is_weekend(date(2026, 3, 16)) is False

    def test_saturday_is_weekend(self):
        clock = MarketClock()
        assert clock.is_weekend(date(2026, 3, 14)) is True

    def test_holiday_detection(self):
        clock = MarketClock()
        # Christmas 2026
        assert clock.is_holiday(date(2026, 12, 25)) is True
        # Regular day
        assert clock.is_holiday(date(2026, 3, 16)) is False

    def test_trading_day(self):
        clock = MarketClock()
        # Monday, not a holiday
        assert clock.is_trading_day(date(2026, 3, 16)) is True
        # Saturday
        assert clock.is_trading_day(date(2026, 3, 14)) is False

    def test_next_trading_day(self):
        clock = MarketClock()
        # Friday → Monday
        assert clock.next_trading_day(date(2026, 3, 13)) == date(2026, 3, 16)

    def test_rolling_trading_days(self):
        clock = MarketClock()
        # 5 trading days back from Monday
        result = clock.rolling_trading_days(5, date(2026, 3, 16))
        assert clock.is_trading_day(result)
