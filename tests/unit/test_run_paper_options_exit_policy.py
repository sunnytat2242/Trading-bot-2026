from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from config.settings import settings
from core.models import Direction
from scripts.run_paper import (
    _check_option_profit_targets,
    _option_peak_premiums,
    _profit_targets_hit,
    _resolve_trade_thesis_direction,
    _should_force_option_exit_for_remaining_dte,
    _should_force_stale_option_quote_exit,
)
from strategy.options_policy import resolve_options_policy


@contextmanager
def _temporary_trade_settings(*, trade_mode: str, options_mode: str):
    original_trade_mode = settings.trade_mode
    original_options_mode = settings.options.options_mode
    settings.trade_mode = trade_mode
    settings.options.options_mode = options_mode
    try:
        yield
    finally:
        settings.trade_mode = original_trade_mode
        settings.options.options_mode = original_options_mode


def test_aggressive_mode_exits_when_remaining_dte_drops_below_five():
    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        should_exit = _should_force_option_exit_for_remaining_dte(remaining_dte=4)

    assert should_exit is True


def test_stable_mode_exits_when_remaining_dte_drops_below_seven():
    with _temporary_trade_settings(trade_mode="options", options_mode="stable"):
        should_exit = _should_force_option_exit_for_remaining_dte(remaining_dte=6)

    assert should_exit is True


def test_aggressive_mode_holds_when_remaining_dte_is_still_above_floor():
    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        should_exit = _should_force_option_exit_for_remaining_dte(remaining_dte=6)

    assert should_exit is False


def test_stocks_mode_ignores_option_remaining_dte_rule():
    with _temporary_trade_settings(trade_mode="stocks", options_mode="stable"):
        should_exit = _should_force_option_exit_for_remaining_dte(remaining_dte=1)

    assert should_exit is False


def test_explicit_policy_can_override_active_mode_for_remaining_dte():
    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        should_exit = _should_force_option_exit_for_remaining_dte(
            remaining_dte=6,
            options_policy=resolve_options_policy("stable"),
        )

    assert should_exit is True


def test_stale_quote_exit_holds_long_option_above_aggressive_threshold():
    trade_row = {"direction": "long"}
    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        should_exit = _should_force_stale_option_quote_exit(
            trade_row=trade_row,
            miss_count=3,
            remaining_dte=8,
        )

    assert should_exit is False


def test_stale_quote_exit_forces_short_option_near_expiry():
    trade_row = {"direction": "short"}
    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        should_exit = _should_force_stale_option_quote_exit(
            trade_row=trade_row,
            miss_count=3,
            remaining_dte=7,
        )

    assert should_exit is True


def test_resolve_trade_thesis_direction_maps_long_put_to_bearish_underlying():
    trade_row = {"direction": "long", "option_type": "put"}

    direction = _resolve_trade_thesis_direction(trade_row)

    assert direction.name == "SHORT"


def test_resolve_trade_thesis_direction_keeps_long_call_bullish():
    trade_row = {"direction": "long", "option_type": "call"}

    direction = _resolve_trade_thesis_direction(trade_row)

    assert direction.name == "LONG"


@pytest.mark.asyncio
async def test_aggressive_profit_trim_triggers_at_fifteen_percent(monkeypatch):
    import scripts.run_paper as rp

    stop = type(
        "Stop",
        (),
        {
            "entry_premium": 2.00,
            "direction": Direction.LONG,
        },
    )()

    exit_trade = AsyncMock(return_value=True)
    monkeypatch.setattr(rp, "_exit_trade", exit_trade)
    _profit_targets_hit.clear()
    _option_peak_premiums.clear()

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        await _check_option_profit_targets(
            trade_id=101,
            stop=stop,
            current_premium=2.31,
            remaining_contracts=4,
        )

    exit_trade.assert_awaited_once_with(101, 4, "premium_profit_full_exit", is_partial=False)


@pytest.mark.asyncio
async def test_stable_profit_trim_does_not_trigger_at_fifteen_percent(monkeypatch):
    import scripts.run_paper as rp

    stop = type(
        "Stop",
        (),
        {
            "entry_premium": 2.00,
            "direction": Direction.LONG,
        },
    )()

    exit_trade = AsyncMock(return_value=True)
    monkeypatch.setattr(rp, "_exit_trade", exit_trade)
    _profit_targets_hit.clear()
    _option_peak_premiums.clear()

    with _temporary_trade_settings(trade_mode="options", options_mode="stable"):
        await _check_option_profit_targets(
            trade_id=102,
            stop=stop,
            current_premium=2.30,
            remaining_contracts=4,
        )

    exit_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_aggressive_first_profit_hit_fully_exits_and_cleans_up(monkeypatch):
    import scripts.run_paper as rp

    stop = type(
        "Stop",
        (),
        {
            "entry_premium": 2.00,
            "direction": Direction.LONG,
        },
    )()

    exit_trade = AsyncMock(return_value=True)
    remove_stop = Mock()
    remove_pyramid = Mock()
    monkeypatch.setattr(rp, "_exit_trade", exit_trade)
    monkeypatch.setattr(rp.stop_manager, "remove_stops", remove_stop)
    monkeypatch.setattr(rp.pyramid_manager, "remove", remove_pyramid)
    _profit_targets_hit.clear()
    _option_peak_premiums.clear()

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        await _check_option_profit_targets(
            trade_id=103,
            stop=stop,
            current_premium=2.31,
            remaining_contracts=4,
        )

    exit_trade.assert_awaited_once_with(103, 4, "premium_profit_full_exit", is_partial=False)
    remove_stop.assert_called_once_with(103)
    remove_pyramid.assert_called_once_with(103)
    assert 103 not in _profit_targets_hit
    assert 103 not in _option_peak_premiums


@pytest.mark.asyncio
async def test_stable_mode_does_not_apply_post_trim_giveback_exit(monkeypatch):
    import scripts.run_paper as rp

    stop = type(
        "Stop",
        (),
        {
            "entry_premium": 2.00,
            "direction": Direction.LONG,
        },
    )()

    exit_trade = AsyncMock(return_value=True)
    monkeypatch.setattr(rp, "_exit_trade", exit_trade)
    _profit_targets_hit.clear()
    _option_peak_premiums.clear()
    _profit_targets_hit[104] = {"opt_first_trim"}
    _option_peak_premiums[104] = 2.50

    with _temporary_trade_settings(trade_mode="options", options_mode="stable"):
        await _check_option_profit_targets(
            trade_id=104,
            stop=stop,
            current_premium=2.20,
            remaining_contracts=3,
        )

    exit_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_aggressive_low_dte_still_fully_exits_at_first_profit_hit(monkeypatch):
    import scripts.run_paper as rp

    stop = type(
        "Stop",
        (),
        {
            "entry_premium": 2.00,
            "direction": Direction.LONG,
        },
    )()

    exit_trade = AsyncMock(return_value=True)
    monkeypatch.setattr(rp, "_exit_trade", exit_trade)
    monkeypatch.setattr(rp.stop_manager, "remove_stops", Mock())
    monkeypatch.setattr(rp.pyramid_manager, "remove", Mock())
    _profit_targets_hit.clear()
    _option_peak_premiums.clear()

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        await _check_option_profit_targets(
            trade_id=105,
            stop=stop,
            current_premium=2.31,
            remaining_contracts=4,
            remaining_dte=7,
        )

    exit_trade.assert_awaited_once_with(105, 4, "premium_profit_full_exit", is_partial=False)


@pytest.mark.asyncio
async def test_aggressive_high_dte_still_fully_exits_at_first_profit_hit(monkeypatch):
    import scripts.run_paper as rp

    stop = type(
        "Stop",
        (),
        {
            "entry_premium": 2.00,
            "direction": Direction.LONG,
        },
    )()

    exit_trade = AsyncMock(return_value=True)
    monkeypatch.setattr(rp, "_exit_trade", exit_trade)
    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        await _check_option_profit_targets(
            trade_id=106,
            stop=stop,
            current_premium=2.36,
            remaining_contracts=4,
            remaining_dte=10,
        )

    exit_trade.assert_awaited_once_with(106, 4, "premium_profit_full_exit", is_partial=False)


@pytest.mark.asyncio
async def test_aggressive_higher_gain_still_exits_on_first_profit_rule(monkeypatch):
    import scripts.run_paper as rp

    stop = type(
        "Stop",
        (),
        {
            "entry_premium": 2.00,
            "direction": Direction.LONG,
        },
    )()

    exit_trade = AsyncMock(return_value=True)
    monkeypatch.setattr(rp, "_exit_trade", exit_trade)
    _profit_targets_hit.clear()
    _option_peak_premiums.clear()

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        await _check_option_profit_targets(
            trade_id=107,
            stop=stop,
            current_premium=2.70,
            remaining_contracts=4,
        )

    exit_trade.assert_awaited_once_with(107, 4, "premium_profit_full_exit", is_partial=False)


@pytest.mark.asyncio
async def test_stable_second_trim_does_not_trigger_at_thirty_five_percent(monkeypatch):
    import scripts.run_paper as rp

    stop = type(
        "Stop",
        (),
        {
            "entry_premium": 2.00,
            "direction": Direction.LONG,
        },
    )()

    exit_trade = AsyncMock(return_value=True)
    monkeypatch.setattr(rp, "_exit_trade", exit_trade)
    _profit_targets_hit.clear()
    _option_peak_premiums.clear()

    with _temporary_trade_settings(trade_mode="options", options_mode="stable"):
        await _check_option_profit_targets(
            trade_id=108,
            stop=stop,
            current_premium=2.70,
            remaining_contracts=4,
        )

    exit_trade.assert_not_awaited()


@pytest.mark.asyncio
async def test_aggressive_single_contract_fully_exits_at_fifteen_percent(monkeypatch):
    import scripts.run_paper as rp

    stop = type(
        "Stop",
        (),
        {
            "entry_premium": 2.00,
            "direction": Direction.LONG,
        },
    )()

    exit_trade = AsyncMock(return_value=True)
    remove_stop = Mock()
    remove_pyramid = Mock()
    monkeypatch.setattr(rp, "_exit_trade", exit_trade)
    monkeypatch.setattr(rp.stop_manager, "remove_stops", remove_stop)
    monkeypatch.setattr(rp.pyramid_manager, "remove", remove_pyramid)
    _profit_targets_hit.clear()
    _option_peak_premiums.clear()

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        await _check_option_profit_targets(
            trade_id=109,
            stop=stop,
            current_premium=2.31,
            remaining_contracts=1,
        )

    exit_trade.assert_awaited_once_with(109, 1, "premium_profit_full_exit", is_partial=False)
    remove_stop.assert_called_once_with(109)
    remove_pyramid.assert_called_once_with(109)
