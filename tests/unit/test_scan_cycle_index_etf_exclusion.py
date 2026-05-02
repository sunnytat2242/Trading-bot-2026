"""Unit tests for engine.scan_cycle._apply_index_etf_exclusion.

The exclude_index_etfs flag exists because the dedicated index_reaction engine
owns SPY/QQQ/IWM/etc. on its own paper account in *options* mode. In *stock*
mode there is no such handoff and those tickers are valid candidates, so the
helper must short-circuit when trade_mode != "options".
"""

from __future__ import annotations

import pytest

from engine.scan_cycle import _apply_index_etf_exclusion
from engines.options.models import INDEX_ETF_TICKERS


@pytest.fixture
def candidate_list() -> list[str]:
    # Mix of single-name stocks and several index ETFs.
    return ["AAPL", "SPY", "MSFT", "QQQ", "NVDA", "IWM"]


def test_stock_mode_keeps_index_etfs_even_when_flag_is_on(candidate_list):
    remaining, excluded = _apply_index_etf_exclusion(
        candidate_list,
        trade_mode="stocks",
        exclude_index_etfs=True,
    )

    assert remaining == candidate_list
    assert excluded == []
    for etf in ("SPY", "QQQ", "IWM"):
        assert etf in remaining


def test_options_mode_with_flag_off_keeps_index_etfs(candidate_list):
    remaining, excluded = _apply_index_etf_exclusion(
        candidate_list,
        trade_mode="options",
        exclude_index_etfs=False,
    )

    assert remaining == candidate_list
    assert excluded == []


def test_options_mode_with_flag_on_drops_index_etfs(candidate_list):
    remaining, excluded = _apply_index_etf_exclusion(
        candidate_list,
        trade_mode="options",
        exclude_index_etfs=True,
    )

    assert "SPY" not in remaining
    assert "QQQ" not in remaining
    assert "IWM" not in remaining
    assert remaining == ["AAPL", "MSFT", "NVDA"]
    assert sorted(excluded) == ["IWM", "QQQ", "SPY"]


def test_options_mode_with_flag_on_no_index_etfs_present_is_noop():
    inputs = ["AAPL", "MSFT", "NVDA"]
    remaining, excluded = _apply_index_etf_exclusion(
        inputs,
        trade_mode="options",
        exclude_index_etfs=True,
    )

    assert remaining == inputs
    assert excluded == []


def test_index_etf_constant_covers_expected_tickers():
    # Defensive: if INDEX_ETF_TICKERS ever shrinks below the canonical six,
    # the stock-mode bug above re-emerges silently. Pin the membership here.
    for etf in ("SPY", "QQQ", "IWM", "DIA", "VTI", "VOO"):
        assert etf in INDEX_ETF_TICKERS
