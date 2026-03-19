from __future__ import annotations

from contextlib import contextmanager

from config.settings import settings
from scripts.run_paper import _should_force_option_exit_for_remaining_dte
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
