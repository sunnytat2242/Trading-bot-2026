from __future__ import annotations

from contextlib import contextmanager

from config.settings import settings
from scripts.run_paper import (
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
