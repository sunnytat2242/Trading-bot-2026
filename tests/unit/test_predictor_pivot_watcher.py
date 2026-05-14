"""Tests for the predictor pivot watcher in IndexReactionRuntime.

Tests `_check_predictor_pivot` decision logic by stubbing the runtime's
side-effects (predictor, bar fetching, gamma) so we can drive the inputs
deterministically. The wiring into `_monitor_open_corridor_position` is
exercised via direct calls to `_check_predictor_pivot` here; an end-to-end
integration test of the close+reopen flow would require the broker layer.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from config.settings import IndexReactionConfig
from engines.index_reaction.direction_predictor import (
    DirectionDecision as PredictorDecision,
)
from engines.index_reaction.direction_predictor import (
    DirectionPredictorInputs,
)
from engines.index_reaction.runtime import IndexReactionRuntime
from engines.zero_dte.models import StrategyType


def _make_runtime(
    *,
    pivot_enabled: bool = True,
    pivot_threshold: float = 0.50,
    pivot_min_hold_seconds: int = 300,
    max_pivots_per_day: int = 1,
) -> IndexReactionRuntime:
    """Build a minimal IndexReactionRuntime with mocked deps for unit tests."""
    config = IndexReactionConfig(
        direction_predictor_pivot_enabled=pivot_enabled,
        direction_predictor_pivot_threshold=pivot_threshold,
        direction_predictor_pivot_min_hold_seconds=pivot_min_hold_seconds,
        direction_predictor_max_pivots_per_day=max_pivots_per_day,
    )
    runtime = IndexReactionRuntime.__new__(IndexReactionRuntime)
    runtime.config = config
    runtime._predictor_pivot_count_by_symbol = {}
    # Stub everything _check_predictor_pivot calls
    runtime._candidate_trade_source_symbol = lambda candidate_data, fallback_symbol: (
        str((candidate_data or {}).get("source_symbol") or fallback_symbol or "SPY")
    )
    runtime._fetch_recent_bars = AsyncMock(return_value=[])
    runtime._gamma_provider = MagicMock()
    runtime._gamma_provider.get_snapshot = AsyncMock(return_value=None)
    runtime._broker = AsyncMock()
    runtime._broker.get_bars = AsyncMock(return_value=[])
    runtime._vix_change_cache = None
    runtime._vix_change_cache_at = None
    return runtime


def _opened_at(seconds_ago: float, *, now: datetime) -> datetime:
    return now - timedelta(seconds=seconds_ago)


def _candidate_data(strategy: StrategyType, source: str = "SPY") -> dict[str, Any]:
    return {
        "strategy": strategy.value,
        "source_symbol": source,
        "symbol": "SPY",
    }


@pytest.mark.asyncio
async def test_pivot_disabled_returns_none(monkeypatch):
    """When the flag is off, the watcher always returns None."""
    runtime = _make_runtime(pivot_enabled=False)
    runtime._run_direction_predictor = MagicMock()  # never called
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    decision = await runtime._check_predictor_pivot(
        position_row={
            "symbol": "SPY",
            "opened_at": _opened_at(600, now=now).isoformat(),
        },
        candidate_data=_candidate_data(StrategyType.PUT_CREDIT_SPREAD_0DTE),
        now_utc=now,
    )
    assert decision is None
    runtime._run_direction_predictor.assert_not_called()


@pytest.mark.asyncio
async def test_pivot_skipped_for_non_directional_strategy():
    """Iron corridor should not be pivoted by this watcher; range_failure
    handles its case separately."""
    runtime = _make_runtime()
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    decision = await runtime._check_predictor_pivot(
        position_row={"symbol": "SPY", "opened_at": _opened_at(600, now=now).isoformat()},
        candidate_data=_candidate_data(StrategyType.IRON_CONDOR_0DTE),
        now_utc=now,
    )
    assert decision is None


@pytest.mark.asyncio
async def test_pivot_skipped_when_min_hold_not_elapsed():
    runtime = _make_runtime(pivot_min_hold_seconds=300)
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    runtime._run_direction_predictor = MagicMock()  # must NOT be called
    decision = await runtime._check_predictor_pivot(
        position_row={
            "symbol": "SPY",
            "opened_at": _opened_at(60, now=now).isoformat(),  # 60s < 300s floor
        },
        candidate_data=_candidate_data(StrategyType.PUT_CREDIT_SPREAD_0DTE),
        now_utc=now,
    )
    assert decision is None
    runtime._run_direction_predictor.assert_not_called()


@pytest.mark.asyncio
async def test_pivot_skipped_when_max_pivots_reached():
    runtime = _make_runtime(max_pivots_per_day=1)
    runtime._predictor_pivot_count_by_symbol["SPY"] = 1  # already pivoted today
    runtime._run_direction_predictor = MagicMock()  # must NOT be called
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    decision = await runtime._check_predictor_pivot(
        position_row={"symbol": "SPY", "opened_at": _opened_at(600, now=now).isoformat()},
        candidate_data=_candidate_data(StrategyType.PUT_CREDIT_SPREAD_0DTE),
        now_utc=now,
    )
    assert decision is None
    runtime._run_direction_predictor.assert_not_called()


@pytest.mark.asyncio
async def test_pivot_fires_on_bull_put_with_high_conviction_bearish_predictor():
    """The canonical case: holding bull_put_spread, predictor flips to
    bearish at confidence >= pivot_threshold → exit decision returned."""
    runtime = _make_runtime(pivot_threshold=0.50)
    bearish_decision = PredictorDecision(direction="bearish", confidence=0.65, score=-0.65)
    runtime._run_direction_predictor = MagicMock(
        return_value=(bearish_decision, DirectionPredictorInputs())
    )
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    decision = await runtime._check_predictor_pivot(
        position_row={"symbol": "SPY", "opened_at": _opened_at(600, now=now).isoformat()},
        candidate_data=_candidate_data(StrategyType.PUT_CREDIT_SPREAD_0DTE),
        now_utc=now,
    )
    assert decision is not None
    assert decision.action.value == "force_flat"
    assert "predictor_pivot" in decision.reason_codes
    assert any("entry_strategy=bull_put_spread" in r for r in decision.reason_codes)
    assert any("new_direction=bearish" in r for r in decision.reason_codes)


@pytest.mark.asyncio
async def test_pivot_fires_on_bear_call_with_high_conviction_bullish_predictor():
    """Symmetric: holding bear_call_spread, predictor flips bullish → pivot."""
    runtime = _make_runtime(pivot_threshold=0.50)
    bullish_decision = PredictorDecision(direction="bullish", confidence=0.70, score=0.70)
    runtime._run_direction_predictor = MagicMock(
        return_value=(bullish_decision, DirectionPredictorInputs())
    )
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    decision = await runtime._check_predictor_pivot(
        position_row={"symbol": "SPY", "opened_at": _opened_at(600, now=now).isoformat()},
        candidate_data=_candidate_data(StrategyType.CALL_CREDIT_SPREAD_0DTE),
        now_utc=now,
    )
    assert decision is not None
    assert decision.action.value == "force_flat"
    assert any("entry_strategy=bear_call_spread" in r for r in decision.reason_codes)


@pytest.mark.asyncio
async def test_pivot_does_not_fire_below_confidence_threshold():
    """Predictor flipped but confidence too low → don't ping-pong."""
    runtime = _make_runtime(pivot_threshold=0.50)
    weak_decision = PredictorDecision(direction="bearish", confidence=0.30, score=-0.30)
    runtime._run_direction_predictor = MagicMock(
        return_value=(weak_decision, DirectionPredictorInputs())
    )
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    decision = await runtime._check_predictor_pivot(
        position_row={"symbol": "SPY", "opened_at": _opened_at(600, now=now).isoformat()},
        candidate_data=_candidate_data(StrategyType.PUT_CREDIT_SPREAD_0DTE),
        now_utc=now,
    )
    assert decision is None


@pytest.mark.asyncio
async def test_pivot_does_not_fire_when_predictor_agrees_with_position():
    """Holding bull_put, predictor still says bullish → keep the position."""
    runtime = _make_runtime(pivot_threshold=0.50)
    aligned_decision = PredictorDecision(direction="bullish", confidence=0.70, score=0.70)
    runtime._run_direction_predictor = MagicMock(
        return_value=(aligned_decision, DirectionPredictorInputs())
    )
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    decision = await runtime._check_predictor_pivot(
        position_row={"symbol": "SPY", "opened_at": _opened_at(600, now=now).isoformat()},
        candidate_data=_candidate_data(StrategyType.PUT_CREDIT_SPREAD_0DTE),
        now_utc=now,
    )
    assert decision is None


@pytest.mark.asyncio
async def test_pivot_does_not_fire_when_predictor_neutral():
    """Predictor lost conviction (no longer directional) → hold position."""
    runtime = _make_runtime(pivot_threshold=0.50)
    neutral_decision = PredictorDecision(direction="neutral", confidence=0.10, score=0.10)
    runtime._run_direction_predictor = MagicMock(
        return_value=(neutral_decision, DirectionPredictorInputs())
    )
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    decision = await runtime._check_predictor_pivot(
        position_row={"symbol": "SPY", "opened_at": _opened_at(600, now=now).isoformat()},
        candidate_data=_candidate_data(StrategyType.PUT_CREDIT_SPREAD_0DTE),
        now_utc=now,
    )
    assert decision is None


@pytest.mark.asyncio
async def test_pivot_handles_naive_opened_at_timestamp():
    """opened_at without tzinfo should be treated as UTC, not raise."""
    runtime = _make_runtime(pivot_min_hold_seconds=300)
    bearish = PredictorDecision(direction="bearish", confidence=0.65, score=-0.65)
    runtime._run_direction_predictor = MagicMock(return_value=(bearish, DirectionPredictorInputs()))
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    naive_opened = now.replace(tzinfo=None) - timedelta(seconds=600)
    decision = await runtime._check_predictor_pivot(
        position_row={"symbol": "SPY", "opened_at": naive_opened.isoformat()},
        candidate_data=_candidate_data(StrategyType.PUT_CREDIT_SPREAD_0DTE),
        now_utc=now,
    )
    assert decision is not None  # opened 600s ago > 300s floor → pivot fires


@pytest.mark.asyncio
async def test_pivot_fail_open_on_bad_opened_at():
    """Garbage opened_at value should not block the pivot (fail open)."""
    runtime = _make_runtime()
    bearish = PredictorDecision(direction="bearish", confidence=0.65, score=-0.65)
    runtime._run_direction_predictor = MagicMock(return_value=(bearish, DirectionPredictorInputs()))
    now = datetime(2026, 5, 7, 14, 30, tzinfo=UTC)
    decision = await runtime._check_predictor_pivot(
        position_row={"symbol": "SPY", "opened_at": "not-a-timestamp"},
        candidate_data=_candidate_data(StrategyType.PUT_CREDIT_SPREAD_0DTE),
        now_utc=now,
    )
    assert decision is not None
