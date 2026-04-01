from __future__ import annotations

from contextlib import contextmanager

from config.settings import settings
from engine.scan_cycle import _use_mechanical_paper_aggressive_approval
from strategy.options_policy import resolve_options_policy


@contextmanager
def _temporary_runtime_settings(
    *,
    mode: str,
    trade_mode: str,
    options_mode: str,
    paper_aggressive_mechanical_approval_enabled: bool,
):
    original_mode = settings.mode
    original_trade_mode = settings.trade_mode
    original_options_mode = settings.options.options_mode
    original_flag = settings.ai_verdict.paper_aggressive_mechanical_approval_enabled
    settings.mode = mode
    settings.trade_mode = trade_mode
    settings.options.options_mode = options_mode
    settings.ai_verdict.paper_aggressive_mechanical_approval_enabled = (
        paper_aggressive_mechanical_approval_enabled
    )
    try:
        yield
    finally:
        settings.mode = original_mode
        settings.trade_mode = original_trade_mode
        settings.options.options_mode = original_options_mode
        settings.ai_verdict.paper_aggressive_mechanical_approval_enabled = original_flag


def test_mechanical_paper_approval_disabled_by_default():
    with _temporary_runtime_settings(
        mode="paper",
        trade_mode="options",
        options_mode="aggressive",
        paper_aggressive_mechanical_approval_enabled=False,
    ):
        assert _use_mechanical_paper_aggressive_approval(resolve_options_policy()) is False


def test_mechanical_paper_approval_requires_paper_aggressive_options_and_flag():
    with _temporary_runtime_settings(
        mode="paper",
        trade_mode="options",
        options_mode="aggressive",
        paper_aggressive_mechanical_approval_enabled=True,
    ):
        assert _use_mechanical_paper_aggressive_approval(resolve_options_policy()) is True


def test_mechanical_paper_approval_stays_off_for_stable_mode():
    with _temporary_runtime_settings(
        mode="paper",
        trade_mode="options",
        options_mode="stable",
        paper_aggressive_mechanical_approval_enabled=True,
    ):
        assert _use_mechanical_paper_aggressive_approval(resolve_options_policy()) is False
