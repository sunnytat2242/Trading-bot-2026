from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from engines.zero_dte.models import SessionPhase
from engines.zero_dte.timing import ZeroDTETimingEngine, ZeroDTETimingPolicy


ET = ZoneInfo("US/Eastern")


def _et_dt(hour: int, minute: int) -> datetime:
    return datetime(2026, 3, 23, hour, minute, tzinfo=ET)


def test_timing_engine_maps_core_session_boundaries():
    engine = ZeroDTETimingEngine()

    assert engine.get_phase(_et_dt(9, 34)) == SessionPhase.OPENING_OBSERVATION
    assert engine.get_phase(_et_dt(9, 35)) == SessionPhase.PRIMARY_ENTRY_WINDOW
    assert engine.get_phase(_et_dt(10, 15)) == SessionPhase.SECONDARY_ENTRY_WINDOW
    assert engine.get_phase(_et_dt(11, 0)) == SessionPhase.MANAGEMENT_WINDOW
    assert engine.get_phase(_et_dt(13, 45)) == SessionPhase.REDUCTION_WINDOW
    assert engine.get_phase(_et_dt(14, 40)) == SessionPhase.FORCE_FLAT_WINDOW
    assert engine.get_phase(_et_dt(15, 1)) == SessionPhase.CLOSED_FOR_NEW_ENTRIES


def test_primary_entries_allowed_and_secondary_entries_disabled_by_default():
    engine = ZeroDTETimingEngine()

    assert engine.allow_new_entries(SessionPhase.PRIMARY_ENTRY_WINDOW) is True
    assert engine.allow_new_entries(SessionPhase.SECONDARY_ENTRY_WINDOW) is False
    assert engine.allow_new_entries(SessionPhase.MANAGEMENT_WINDOW) is False


def test_secondary_entries_can_be_enabled_explicitly():
    engine = ZeroDTETimingEngine(
        policy=ZeroDTETimingPolicy(allow_secondary_entries=True)
    )

    assert engine.allow_new_entries(SessionPhase.SECONDARY_ENTRY_WINDOW) is True


def test_force_flat_and_naive_timestamp_validation():
    engine = ZeroDTETimingEngine()

    assert engine.should_force_flat(_et_dt(14, 40)) is True
    assert engine.should_force_flat(_et_dt(10, 0)) is False

    with pytest.raises(ValueError, match="timezone-aware"):
        engine.get_phase(datetime(2026, 3, 23, 9, 35))
