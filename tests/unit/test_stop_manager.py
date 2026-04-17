"""Tests for execution/stop_manager.py — dual ATR + premium decay stops."""

import pytest

from core.models import Direction, StopType
from execution.stop_manager import StopManager, compute_atr_stop


class TestATRStopComputation:
    def test_long_stop_below_entry(self):
        stop = compute_atr_stop(150.0, atr=3.0, direction=Direction.LONG, multiplier=2.0)
        assert stop == pytest.approx(144.0)  # 150 - 2*3

    def test_short_stop_above_entry(self):
        stop = compute_atr_stop(150.0, atr=3.0, direction=Direction.SHORT, multiplier=2.0)
        assert stop == pytest.approx(156.0)  # 150 + 2*3

    def test_wider_multiplier(self):
        stop = compute_atr_stop(100.0, atr=2.0, direction=Direction.LONG, multiplier=3.0)
        assert stop == pytest.approx(94.0)  # 100 - 3*2


class TestStopRegistration:
    def test_register_creates_stops(self):
        sm = StopManager()
        stop = sm.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        assert stop.atr_stop_price == pytest.approx(144.0)
        assert stop.entry_premium == 5.00
        assert sm.active_count == 1

    def test_remove_stops(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        sm.remove_stops(1)
        assert sm.active_count == 0
        assert sm.get_stop(1) is None


class TestATRStopTrigger:
    def test_long_atr_triggered(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        # Price drops below stop (144.0)
        result = sm.check_stops(1, current_underlying=143.0, current_premium=4.00)
        assert result == StopType.ATR

    def test_long_atr_not_triggered(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        result = sm.check_stops(1, current_underlying=148.0, current_premium=4.50)
        assert result is None

    def test_short_atr_triggered(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.SHORT,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        # Price rises above stop (156.0)
        result = sm.check_stops(1, current_underlying=157.0, current_premium=4.00)
        assert result == StopType.ATR


class TestPremiumDecayTrigger:
    def test_40pct_decay_triggers(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        # Premium drops 42% (5.00 → 2.90), underlying still above ATR stop
        result = sm.check_stops(1, current_underlying=148.0, current_premium=2.90)
        assert result == StopType.PREMIUM_DECAY

    def test_19pct_decay_doesnt_trigger(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        # Premium drops 18% (5.00 → 4.10), below the 20% threshold
        result = sm.check_stops(1, current_underlying=148.0, current_premium=4.10)
        assert result is None

    def test_zero_entry_premium_safe(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=0.0,
        )
        result = sm.check_stops(1, current_underlying=148.0, current_premium=0.0)
        assert result is None  # shouldn't crash

    def test_short_option_adverse_premium_move_triggers(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.SHORT,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        result = sm.check_stops(1, current_underlying=148.0, current_premium=7.10)
        assert result == StopType.PREMIUM_DECAY


class TestATRPriorityOverPremium:
    def test_atr_fires_first(self):
        """When both stops trigger simultaneously, ATR is checked first."""
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        # Both trigger: underlying at 140 (below 144 ATR stop),
        # premium at 2.50 (50% decay, above 40% threshold)
        result = sm.check_stops(1, current_underlying=140.0, current_premium=2.50)
        assert result == StopType.ATR  # ATR checked first


class TestTrailingStop:
    def test_trailing_raises_long_stop(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        initial_stop = sm.get_stop(1).atr_stop_price  # 144.0

        # Price moves to 160 — trailing stop should move up
        sm.update_trailing(1, current_underlying=160.0)
        new_stop = sm.get_stop(1).atr_stop_price
        assert new_stop > initial_stop
        assert new_stop == pytest.approx(154.0)  # 160 - 2*3

    def test_trailing_never_lowers_long_stop(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.LONG,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        sm.update_trailing(1, current_underlying=160.0)
        high_stop = sm.get_stop(1).atr_stop_price

        # Price drops — stop should NOT move down
        sm.update_trailing(1, current_underlying=155.0)
        assert sm.get_stop(1).atr_stop_price == high_stop

    def test_trailing_lowers_short_stop(self):
        sm = StopManager()
        sm.register_stop(
            trade_id=1,
            direction=Direction.SHORT,
            entry_underlying=150.0,
            atr=3.0,
            entry_premium=5.00,
        )
        initial_stop = sm.get_stop(1).atr_stop_price  # 156.0

        # Price drops to 140 — trailing stop should tighten down
        sm.update_trailing(1, current_underlying=140.0)
        new_stop = sm.get_stop(1).atr_stop_price
        assert new_stop < initial_stop
        assert new_stop == pytest.approx(146.0)  # 140 + 2*3


class TestUnknownTradeId:
    def test_check_unknown_trade(self):
        sm = StopManager()
        result = sm.check_stops(999, 150.0, 5.0)
        assert result is None

    def test_trailing_unknown_trade(self):
        sm = StopManager()
        sm.update_trailing(999, 150.0)  # should not crash
