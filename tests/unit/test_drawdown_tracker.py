"""Tests for risk/drawdown_tracker.py — HWM and drawdown ladder."""

import pytest
import asyncio
from datetime import datetime, timedelta, timezone
from risk.drawdown_tracker import DrawdownTracker


@pytest.fixture
def tracker():
    return DrawdownTracker()


class TestHighWaterMark:
    def test_initial_peak_set(self, tracker):
        tracker.update(100_000)
        assert tracker.account_peak == 100_000

    def test_peak_increases(self, tracker):
        tracker.update(100_000)
        tracker.update(110_000)
        assert tracker.account_peak == 110_000

    def test_peak_doesnt_decrease(self, tracker):
        tracker.update(100_000)
        tracker.update(90_000)
        assert tracker.account_peak == 100_000

    def test_drawdown_computed(self, tracker):
        tracker.update(100_000)
        dd = tracker.update(95_000)
        assert dd == pytest.approx(5.0)

    def test_no_drawdown_at_peak(self, tracker):
        tracker.update(100_000)
        dd = tracker.update(105_000)
        assert dd == pytest.approx(0.0)

    def test_zero_account_value(self, tracker):
        tracker.update(100_000)
        dd = tracker.update(0)
        # Should return last known drawdown, not crash
        assert dd == tracker.current_drawdown_pct


class TestSizeMultiplier:
    def test_no_drawdown(self, tracker):
        tracker.update(100_000)
        assert tracker.get_size_multiplier() == 1.0

    def test_5pct_drawdown(self, tracker):
        tracker.update(100_000)
        tracker.update(95_000)
        assert tracker.get_size_multiplier() == 0.75

    def test_8pct_drawdown(self, tracker):
        tracker.update(100_000)
        tracker.update(92_000)
        assert tracker.get_size_multiplier() == 0.50

    def test_10pct_drawdown(self, tracker):
        tracker.update(100_000)
        tracker.update(90_000)
        assert tracker.get_size_multiplier() == 0.0

    def test_15pct_drawdown(self, tracker):
        tracker.update(100_000)
        tracker.update(85_000)
        assert tracker.get_size_multiplier() == -1.0


class TestPauseAndStop:
    def test_not_paused_initially(self, tracker):
        assert not tracker.is_paused()

    def test_not_stopped_initially(self, tracker):
        assert not tracker.is_stopped()

    def test_stopped_at_15pct(self, tracker):
        tracker.update(100_000)
        tracker.update(85_000)
        assert tracker.is_stopped()

    def test_can_trade_normal(self, tracker):
        tracker.update(100_000)
        allowed, reason = tracker.can_trade()
        assert allowed

    def test_cannot_trade_stopped(self, tracker):
        tracker.update(100_000)
        tracker.update(85_000)
        allowed, reason = tracker.can_trade()
        assert not allowed
        assert "15%" in reason

    def test_pause_expires(self, tracker):
        tracker.pause_until = datetime.now(timezone.utc) - timedelta(hours=1)
        assert not tracker.is_paused()  # should auto-clear

    def test_pause_active(self, tracker):
        tracker.pause_until = datetime.now(timezone.utc) + timedelta(days=2)
        assert tracker.is_paused()
        allowed, reason = tracker.can_trade()
        assert not allowed


class TestLadderEvents:
    @pytest.mark.asyncio
    async def test_ladder_publishes_event(self, tracker):
        """Verify DRAWDOWN_THRESHOLD_HIT is published on ladder transition."""
        from core.events import event_bus, EventType

        events_received = []

        async def handler(data):
            events_received.append(data)

        event_bus.subscribe(EventType.DRAWDOWN_THRESHOLD_HIT, handler)
        try:
            tracker.update(100_000)
            await tracker.check_ladder(95_000)  # 5% drawdown
            assert len(events_received) == 1
            assert events_received[0]["level"] == "reduce_25"
        finally:
            event_bus.unsubscribe(EventType.DRAWDOWN_THRESHOLD_HIT, handler)

    @pytest.mark.asyncio
    async def test_no_event_on_same_level(self, tracker):
        """No duplicate events when staying at same ladder level."""
        from core.events import event_bus, EventType

        events_received = []

        async def handler(data):
            events_received.append(data)

        event_bus.subscribe(EventType.DRAWDOWN_THRESHOLD_HIT, handler)
        try:
            tracker.update(100_000)
            await tracker.check_ladder(95_000)
            await tracker.check_ladder(94_500)  # still 5% level
            assert len(events_received) == 1  # no duplicate
        finally:
            event_bus.unsubscribe(EventType.DRAWDOWN_THRESHOLD_HIT, handler)
