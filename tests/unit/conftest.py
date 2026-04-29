"""
Unit-test-only fixtures that should not apply to integration tests.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from config.settings import settings
from data.execution import execution_broker


@pytest.fixture(autouse=True)
def _hermetic_shadow_telemetry(monkeypatch, tmp_path):
    """Redirect shadow-CSV telemetry to per-test tmp paths.

    Without this, every unit test that exercises `_passes_freshness_gate` or
    `_try_hmc_admission` appends rows to the shared `logs/hmc_shadow.csv` and
    `logs/rv_bypass_shadow.csv` files, polluting the production shadow dataset.
    """
    monkeypatch.setattr(
        settings.freshness_gate,
        "high_momentum_continuation_telemetry_path",
        str(tmp_path / "hmc_shadow.csv"),
    )
    monkeypatch.setattr(
        settings.freshness_gate,
        "rv_bypass_telemetry_path",
        str(tmp_path / "rv_bypass_shadow.csv"),
    )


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
