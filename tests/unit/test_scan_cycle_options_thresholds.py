from __future__ import annotations

from contextlib import contextmanager

import pytest

pytestmark = pytest.mark.skip(reason="Legacy scan_cycle path retired from run_paper runtime")

from config.settings import settings
from core.models import OptionType
from engine.scan_cycle import (
    _extract_confirming_indicators,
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


def test_extract_confirming_indicators_uses_legacy_presence_logic_for_stocks():
    indicators = _extract_confirming_indicators(
        {
            "rsi_14": 42.0,
            "macd_histogram": -0.5,
            "adx_14": 26.0,
            "volume_surge": False,
        },
        option_type=None,
        trade_mode="stocks",
    )

    assert indicators == ["rsi_14", "macd_histogram", "adx_14", "volume_surge"]


def test_extract_confirming_indicators_uses_bearish_values_for_option_puts():
    indicators = _extract_confirming_indicators(
        {
            "rsi_14": 41.0,
            "macd_histogram": -0.3,
            "adx_14": 28.0,
            "volume_surge": True,
        },
        option_type=OptionType.PUT,
        trade_mode="options",
    )

    assert indicators == ["rsi_bearish", "macd_bearish", "adx_trending", "volume_surge"]


def test_extract_confirming_indicators_uses_bullish_values_for_option_calls():
    indicators = _extract_confirming_indicators(
        {
            "rsi_14": 61.0,
            "macd_histogram": 0.4,
            "adx_14": 31.0,
            "volume_surge": True,
        },
        option_type=OptionType.CALL,
        trade_mode="options",
    )

    assert indicators == ["rsi_bullish", "macd_bullish", "adx_trending", "volume_surge"]
