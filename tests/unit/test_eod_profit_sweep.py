"""Tests for the EOD profit sweep feature in run_paper.py."""

from __future__ import annotations

from unittest.mock import patch


def test_should_eod_profit_sweep_fires_when_profitable_near_close():
    import scripts.run_paper as rp

    rp._eod_sweep_exited_trade_ids.clear()
    original_enabled = rp.settings.stops.eod_profit_sweep_enabled
    original_minutes = rp.settings.stops.eod_profit_sweep_minutes_before_close
    original_min_gain = rp.settings.stops.eod_profit_sweep_min_gain_pct
    try:
        rp.settings.stops.eod_profit_sweep_enabled = True
        rp.settings.stops.eod_profit_sweep_minutes_before_close = 15
        rp.settings.stops.eod_profit_sweep_min_gain_pct = 0.0

        with patch.object(rp.market_clock, "minutes_until_close", return_value=10):
            assert rp._should_eod_profit_sweep(trade_id=99, unrealized_pnl_pct=0.05) is True

    finally:
        rp.settings.stops.eod_profit_sweep_enabled = original_enabled
        rp.settings.stops.eod_profit_sweep_minutes_before_close = original_minutes
        rp.settings.stops.eod_profit_sweep_min_gain_pct = original_min_gain
        rp._eod_sweep_exited_trade_ids.clear()


def test_should_eod_profit_sweep_skips_when_not_profitable():
    import scripts.run_paper as rp

    rp._eod_sweep_exited_trade_ids.clear()
    original_enabled = rp.settings.stops.eod_profit_sweep_enabled
    original_minutes = rp.settings.stops.eod_profit_sweep_minutes_before_close
    original_min_gain = rp.settings.stops.eod_profit_sweep_min_gain_pct
    try:
        rp.settings.stops.eod_profit_sweep_enabled = True
        rp.settings.stops.eod_profit_sweep_minutes_before_close = 15
        rp.settings.stops.eod_profit_sweep_min_gain_pct = 0.0

        with patch.object(rp.market_clock, "minutes_until_close", return_value=10):
            assert rp._should_eod_profit_sweep(trade_id=99, unrealized_pnl_pct=-0.05) is False

    finally:
        rp.settings.stops.eod_profit_sweep_enabled = original_enabled
        rp.settings.stops.eod_profit_sweep_minutes_before_close = original_minutes
        rp.settings.stops.eod_profit_sweep_min_gain_pct = original_min_gain
        rp._eod_sweep_exited_trade_ids.clear()


def test_should_eod_profit_sweep_skips_when_too_far_from_close():
    import scripts.run_paper as rp

    rp._eod_sweep_exited_trade_ids.clear()
    original_enabled = rp.settings.stops.eod_profit_sweep_enabled
    original_minutes = rp.settings.stops.eod_profit_sweep_minutes_before_close
    original_min_gain = rp.settings.stops.eod_profit_sweep_min_gain_pct
    try:
        rp.settings.stops.eod_profit_sweep_enabled = True
        rp.settings.stops.eod_profit_sweep_minutes_before_close = 15
        rp.settings.stops.eod_profit_sweep_min_gain_pct = 0.0

        with patch.object(rp.market_clock, "minutes_until_close", return_value=60):
            assert rp._should_eod_profit_sweep(trade_id=99, unrealized_pnl_pct=0.10) is False

    finally:
        rp.settings.stops.eod_profit_sweep_enabled = original_enabled
        rp.settings.stops.eod_profit_sweep_minutes_before_close = original_minutes
        rp.settings.stops.eod_profit_sweep_min_gain_pct = original_min_gain
        rp._eod_sweep_exited_trade_ids.clear()


def test_should_eod_profit_sweep_skips_when_disabled():
    import scripts.run_paper as rp

    rp._eod_sweep_exited_trade_ids.clear()
    original_enabled = rp.settings.stops.eod_profit_sweep_enabled
    try:
        rp.settings.stops.eod_profit_sweep_enabled = False

        with patch.object(rp.market_clock, "minutes_until_close", return_value=5):
            assert rp._should_eod_profit_sweep(trade_id=99, unrealized_pnl_pct=0.20) is False

    finally:
        rp.settings.stops.eod_profit_sweep_enabled = original_enabled
        rp._eod_sweep_exited_trade_ids.clear()


def test_should_eod_profit_sweep_skips_already_exited_trade():
    import scripts.run_paper as rp

    rp._eod_sweep_exited_trade_ids.clear()
    original_enabled = rp.settings.stops.eod_profit_sweep_enabled
    original_minutes = rp.settings.stops.eod_profit_sweep_minutes_before_close
    original_min_gain = rp.settings.stops.eod_profit_sweep_min_gain_pct
    try:
        rp.settings.stops.eod_profit_sweep_enabled = True
        rp.settings.stops.eod_profit_sweep_minutes_before_close = 15
        rp.settings.stops.eod_profit_sweep_min_gain_pct = 0.0
        rp._eod_sweep_exited_trade_ids.add(99)

        with patch.object(rp.market_clock, "minutes_until_close", return_value=10):
            assert rp._should_eod_profit_sweep(trade_id=99, unrealized_pnl_pct=0.10) is False

    finally:
        rp.settings.stops.eod_profit_sweep_enabled = original_enabled
        rp.settings.stops.eod_profit_sweep_minutes_before_close = original_minutes
        rp.settings.stops.eod_profit_sweep_min_gain_pct = original_min_gain
        rp._eod_sweep_exited_trade_ids.clear()


def test_should_eod_profit_sweep_respects_min_gain_threshold():
    import scripts.run_paper as rp

    rp._eod_sweep_exited_trade_ids.clear()
    original_enabled = rp.settings.stops.eod_profit_sweep_enabled
    original_minutes = rp.settings.stops.eod_profit_sweep_minutes_before_close
    original_min_gain = rp.settings.stops.eod_profit_sweep_min_gain_pct
    try:
        rp.settings.stops.eod_profit_sweep_enabled = True
        rp.settings.stops.eod_profit_sweep_minutes_before_close = 15
        rp.settings.stops.eod_profit_sweep_min_gain_pct = 0.05

        with patch.object(rp.market_clock, "minutes_until_close", return_value=10):
            assert rp._should_eod_profit_sweep(trade_id=99, unrealized_pnl_pct=0.03) is False
            assert rp._should_eod_profit_sweep(trade_id=99, unrealized_pnl_pct=0.05) is True
            assert rp._should_eod_profit_sweep(trade_id=99, unrealized_pnl_pct=0.10) is True

    finally:
        rp.settings.stops.eod_profit_sweep_enabled = original_enabled
        rp.settings.stops.eod_profit_sweep_minutes_before_close = original_minutes
        rp.settings.stops.eod_profit_sweep_min_gain_pct = original_min_gain
        rp._eod_sweep_exited_trade_ids.clear()


def test_should_eod_profit_sweep_skips_when_market_closed():
    import scripts.run_paper as rp

    rp._eod_sweep_exited_trade_ids.clear()
    original_enabled = rp.settings.stops.eod_profit_sweep_enabled
    try:
        rp.settings.stops.eod_profit_sweep_enabled = True

        with patch.object(rp.market_clock, "minutes_until_close", return_value=-1):
            assert rp._should_eod_profit_sweep(trade_id=99, unrealized_pnl_pct=0.20) is False

    finally:
        rp.settings.stops.eod_profit_sweep_enabled = original_enabled
        rp._eod_sweep_exited_trade_ids.clear()
