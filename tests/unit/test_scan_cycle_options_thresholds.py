from __future__ import annotations

from contextlib import contextmanager

from config.settings import settings
from engine.scan_cycle import (
    _resolve_active_ai_conviction_threshold,
    _resolve_active_options_position_size_multiplier,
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


def test_scan_cycle_uses_global_ai_threshold_for_stocks():
    with _temporary_trade_settings(trade_mode="stocks", options_mode="stable"):
        threshold = _resolve_active_ai_conviction_threshold()

    assert threshold == settings.ai_verdict.min_conviction


def test_scan_cycle_uses_options_policy_ai_threshold_for_options_mode():
    with _temporary_trade_settings(trade_mode="options", options_mode="stable"):
        threshold = _resolve_active_ai_conviction_threshold()

    assert threshold == resolve_options_policy("stable").min_ai_conviction


def test_explicit_options_policy_overrides_active_mode_threshold():
    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        threshold = _resolve_active_ai_conviction_threshold(
            resolve_options_policy("stable"),
        )

    assert threshold == resolve_options_policy("stable").min_ai_conviction


def test_scan_cycle_uses_neutral_size_multiplier_for_stocks():
    with _temporary_trade_settings(trade_mode="stocks", options_mode="stable"):
        multiplier = _resolve_active_options_position_size_multiplier()

    assert multiplier == 1.0


def test_scan_cycle_uses_options_policy_size_multiplier_for_options_mode():
    with _temporary_trade_settings(trade_mode="options", options_mode="stable"):
        multiplier = _resolve_active_options_position_size_multiplier()

    assert multiplier == resolve_options_policy("stable").position_size_multiplier
