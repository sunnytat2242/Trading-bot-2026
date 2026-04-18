"""Integration test: DTE floor filter in the scan cycle execution path.

Confirms that:
  1. With entry_dte_floor.enabled=True and a DTE-7 contract, the cycle blocks
     the entry and records it in contract_blocked with stage="dte_floor".
  2. With entry_dte_floor.enabled=False (default), the same candidate is not
     blocked by the DTE floor (other filters may still apply).

Uses the existing scenario runner so the full execution path is exercised.
The filter is purely config-gated and leaves no production footprint when off.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from config.settings import settings
from engines.options.models import MarketBias
from tests.scenarios.helpers import (
    ScenarioConfig,
    ScenarioTickerConfig,
    bullish_features,
    make_ai_verdict,
    make_direction_decision,
    make_macro_result,
    make_option_quote,
    run_scan_cycle_scenario,
)

ET = ZoneInfo("America/New_York")

# Snapshot time used in all scenarios — must match expiry arithmetic below.
_NOW_ET = datetime(2026, 4, 17, 10, 30, tzinfo=ET)
_SNAPSHOT_UTC = datetime(2026, 4, 17, 14, 30, tzinfo=UTC)
_SNAPSHOT_DATE = _SNAPSHOT_UTC.date()  # 2026-04-17


def _short_dte_quote(dte_days: int = 7):
    """Build an option quote whose DTE will equal dte_days from _SNAPSHOT_DATE."""
    expiry = _SNAPSHOT_DATE + timedelta(days=dte_days)
    return make_option_quote(
        ticker="AAPL",
        expiry=expiry,
        snapshot_time=_SNAPSHOT_UTC,
        implied_vol=0.0,  # keep IV filter out of the way so the DTE floor is exercised
        ask=2.50,
        bid=2.40,
        delta=0.42,
    )


def _base_ticker(*, option_quote) -> ScenarioTickerConfig:
    return ScenarioTickerConfig(
        ticker="AAPL",
        stage2_pass=True,
        stage4_pass=False,
        features=bullish_features(),
        ai_verdict=make_ai_verdict(),
        macro_result=make_macro_result(),
        freshness_override=(True, "mocked freshness pass", {"bars_since_event": 1}),
        option_quote=option_quote,
    )


def _base_config(*, option_quote) -> ScenarioConfig:
    return ScenarioConfig(
        name="dte_floor_test",
        allow_execution=True,
        now_et=_NOW_ET,
        direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
        tickers=(_base_ticker(option_quote=option_quote),),
    )


def _orb_ticker(*, option_quote) -> ScenarioTickerConfig:
    return ScenarioTickerConfig(
        ticker="AAPL",
        stage2_pass=True,
        stage4_pass=False,
        features=bullish_features(),
        ai_verdict=make_ai_verdict(),
        macro_result=make_macro_result(),
        option_quote=option_quote,
    )


def _orb_config(*, option_quote) -> ScenarioConfig:
    return ScenarioConfig(
        name="dte_floor_orb_test",
        allow_execution=True,
        now_et=_NOW_ET,
        direction_decision=make_direction_decision(bias=MarketBias.NEUTRAL),
        tickers=(_orb_ticker(option_quote=option_quote),),
    )


def _mock_orb_trigger():
    return SimpleNamespace(
        triggered=True,
        direction="long",
        orb_high=121.0,
        orb_low=119.0,
        trigger_bar_close=121.5,
        trigger_bar_volume=2_500_000,
        orb_volume_avg=1_200_000,
        volume_ratio=2.08,
        reason="mock orb break",
        reason_code="mock_orb_break",
        trigger_time_et=_NOW_ET,
    )


def _mock_flow_result(*, qualifies: bool, direction: str = "bullish"):
    return SimpleNamespace(
        qualifies=qualifies,
        direction=direction,
        option_type=None,
        flow_detected=qualifies,
        premium=0.0,
        confidence=0.0,
        side="ask",
        strong_premium=False,
        reason_code="mock_flow",
    )


@pytest.mark.asyncio
async def test_dte_floor_blocks_short_dte_when_enabled():
    """DTE-7 contract is rejected and logged when filter is enabled."""
    original_enabled = settings.entry_dte_floor.enabled
    original_floor = settings.entry_dte_floor.min_dte_for_new_entries
    settings.entry_dte_floor.enabled = True
    settings.entry_dte_floor.min_dte_for_new_entries = 15

    try:
        quote = _short_dte_quote(dte_days=7)
        result = await run_scan_cycle_scenario(_base_config(option_quote=quote))
    finally:
        settings.entry_dte_floor.enabled = original_enabled
        settings.entry_dte_floor.min_dte_for_new_entries = original_floor

    blocked = result.scan_summary.get("contract_blocked", [])
    dte_blocks = [item for item in blocked if item.get("reason_code") == "dte_floor"]
    assert dte_blocks, "Expected at least one dte_floor rejection in contract_blocked"
    assert dte_blocks[0]["ticker"] == "AAPL"

    trace = result.trace("AAPL")
    assert trace.final_stage == "dte_floor"
    assert "DTE 7" in (trace.final_rejection_reason or "")


@pytest.mark.asyncio
async def test_dte_floor_passes_when_disabled():
    """DTE-7 contract is NOT blocked by the floor when filter is explicitly disabled."""
    original_enabled = settings.entry_dte_floor.enabled
    settings.entry_dte_floor.enabled = False

    try:
        quote = _short_dte_quote(dte_days=7)
        result = await run_scan_cycle_scenario(_base_config(option_quote=quote))
    finally:
        settings.entry_dte_floor.enabled = original_enabled

    blocked = result.scan_summary.get("contract_blocked", [])
    dte_blocks = [item for item in blocked if item.get("reason_code") == "dte_floor"]
    assert not dte_blocks, "DTE floor must not fire when disabled"


@pytest.mark.asyncio
async def test_dte_floor_passes_dte_at_floor():
    """DTE exactly at the floor (DTE=15) is allowed."""
    original_enabled = settings.entry_dte_floor.enabled
    original_floor = settings.entry_dte_floor.min_dte_for_new_entries
    settings.entry_dte_floor.enabled = True
    settings.entry_dte_floor.min_dte_for_new_entries = 15

    try:
        quote = _short_dte_quote(dte_days=15)
        result = await run_scan_cycle_scenario(_base_config(option_quote=quote))
    finally:
        settings.entry_dte_floor.enabled = original_enabled
        settings.entry_dte_floor.min_dte_for_new_entries = original_floor

    blocked = result.scan_summary.get("contract_blocked", [])
    dte_blocks = [item for item in blocked if item.get("reason_code") == "dte_floor"]
    assert not dte_blocks, "DTE=15 with floor=15 should pass"


@pytest.mark.asyncio
async def test_dte_floor_orb_bypass_requires_actual_flow_alignment():
    import engine.scan_cycle as sc

    original_enabled = settings.entry_dte_floor.enabled
    original_floor = settings.entry_dte_floor.min_dte_for_new_entries
    original_allow_orb = settings.entry_dte_floor.allow_short_dte_on_orb
    original_orb_enabled = settings.intraday_trigger.orb_enabled
    original_require_flow = settings.intraday_trigger.require_flow_confirmation
    settings.entry_dte_floor.enabled = True
    settings.entry_dte_floor.min_dte_for_new_entries = 15
    settings.entry_dte_floor.allow_short_dte_on_orb = True
    settings.intraday_trigger.orb_enabled = True
    settings.intraday_trigger.require_flow_confirmation = False

    try:
        quote = _short_dte_quote(dte_days=7)
        with (
            patch.object(
                sc,
                "_load_regular_session_intraday_bars",
                AsyncMock(return_value=[]),
            ),
            patch.object(sc, "detect_orb_trigger", AsyncMock(return_value=_mock_orb_trigger())),
            patch.object(
                sc,
                "evaluate_primary_flow_signal",
                return_value=_mock_flow_result(qualifies=False),
            ),
        ):
            result = await run_scan_cycle_scenario(_orb_config(option_quote=quote))
    finally:
        settings.entry_dte_floor.enabled = original_enabled
        settings.entry_dte_floor.min_dte_for_new_entries = original_floor
        settings.entry_dte_floor.allow_short_dte_on_orb = original_allow_orb
        settings.intraday_trigger.orb_enabled = original_orb_enabled
        settings.intraday_trigger.require_flow_confirmation = original_require_flow

    blocked = result.scan_summary.get("contract_blocked", [])
    dte_blocks = [item for item in blocked if item.get("reason_code") == "dte_floor"]
    assert dte_blocks, "Unaligned ORB entries must still be blocked by the DTE floor"

    trace = result.trace("AAPL")
    assert trace.signal is not None
    assert trace.signal.fingerprint.get("entry_lane") == "orb_trigger"
    assert trace.signal.fingerprint.get("orb_flow_aligned") is False
    assert trace.final_stage == "dte_floor"


@pytest.mark.asyncio
async def test_dte_floor_orb_bypass_allows_short_dte_when_flow_aligned():
    import engine.scan_cycle as sc

    original_enabled = settings.entry_dte_floor.enabled
    original_floor = settings.entry_dte_floor.min_dte_for_new_entries
    original_allow_orb = settings.entry_dte_floor.allow_short_dte_on_orb
    original_orb_enabled = settings.intraday_trigger.orb_enabled
    original_require_flow = settings.intraday_trigger.require_flow_confirmation
    settings.entry_dte_floor.enabled = True
    settings.entry_dte_floor.min_dte_for_new_entries = 15
    settings.entry_dte_floor.allow_short_dte_on_orb = True
    settings.intraday_trigger.orb_enabled = True
    settings.intraday_trigger.require_flow_confirmation = False

    try:
        quote = _short_dte_quote(dte_days=7)
        with (
            patch.object(
                sc,
                "_load_regular_session_intraday_bars",
                AsyncMock(return_value=[]),
            ),
            patch.object(sc, "detect_orb_trigger", AsyncMock(return_value=_mock_orb_trigger())),
            patch.object(
                sc,
                "evaluate_primary_flow_signal",
                return_value=_mock_flow_result(qualifies=True),
            ),
        ):
            result = await run_scan_cycle_scenario(_orb_config(option_quote=quote))
    finally:
        settings.entry_dte_floor.enabled = original_enabled
        settings.entry_dte_floor.min_dte_for_new_entries = original_floor
        settings.entry_dte_floor.allow_short_dte_on_orb = original_allow_orb
        settings.intraday_trigger.orb_enabled = original_orb_enabled
        settings.intraday_trigger.require_flow_confirmation = original_require_flow

    blocked = result.scan_summary.get("contract_blocked", [])
    dte_blocks = [item for item in blocked if item.get("reason_code") == "dte_floor"]
    assert not dte_blocks, "Flow-aligned ORB entries may bypass the DTE floor when enabled"

    trace = result.trace("AAPL")
    assert trace.signal is not None
    assert trace.signal.fingerprint.get("entry_lane") == "orb_trigger"
    assert trace.signal.fingerprint.get("orb_flow_aligned") is True
