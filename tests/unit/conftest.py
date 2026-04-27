"""
Unit-test-only fixtures that should not apply to integration tests.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from data.execution import execution_broker


@pytest.fixture(autouse=True)
def _mock_broker_get_bars_for_unit_tests():
    """Return [] from execution_broker.get_bars to force DB fallback in all unit tests.

    Why: _load_local_daily_bars tries live Alpaca first (via execution_broker.get_bars).
    Without a mock, unit tests hit the real Alpaca API on every run — slow, non-deterministic,
    and dependent on network availability. Returning [] triggers the DB fallback, which uses
    the per-test db.fetch mock (returning synthetic bars).

    Tests that need specific broker bars (test_freshness_gate, test_postmortem_fixes)
    override this with their own explicit patch.object calls, which take precedence.
    """
    with patch.object(execution_broker, "get_bars", AsyncMock(return_value=[])):
        yield
