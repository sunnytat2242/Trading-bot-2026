from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo

from engines.zero_dte.models import SessionPhase


ET = ZoneInfo("US/Eastern")


@dataclass(frozen=True)
class ZeroDTETimingPolicy:
    opening_observation_start: time = time(9, 30)
    primary_entry_start: time = time(9, 35)
    primary_entry_end: time = time(10, 0)
    secondary_entry_end: time = time(10, 30)
    management_end: time = time(13, 30)
    reduction_end: time = time(14, 30)
    force_flat_end: time = time(15, 0)
    allow_secondary_entries: bool = False


class ZeroDTETimingEngine:
    """Deterministic session-phase mapping for the zero-DTE engine."""

    def __init__(
        self,
        policy: ZeroDTETimingPolicy | None = None,
        *,
        exchange_tz: ZoneInfo = ET,
    ) -> None:
        self.policy = policy or ZeroDTETimingPolicy()
        self.exchange_tz = exchange_tz

    def get_phase(self, ts: datetime) -> SessionPhase:
        local_time = self._local_time(ts)

        if self.policy.opening_observation_start <= local_time < self.policy.primary_entry_start:
            return SessionPhase.OPENING_OBSERVATION
        if self.policy.primary_entry_start <= local_time < self.policy.primary_entry_end:
            return SessionPhase.PRIMARY_ENTRY_WINDOW
        if self.policy.primary_entry_end <= local_time < self.policy.secondary_entry_end:
            return SessionPhase.SECONDARY_ENTRY_WINDOW
        if self.policy.secondary_entry_end <= local_time < self.policy.management_end:
            return SessionPhase.MANAGEMENT_WINDOW
        if self.policy.management_end <= local_time < self.policy.reduction_end:
            return SessionPhase.REDUCTION_WINDOW
        if self.policy.reduction_end <= local_time < self.policy.force_flat_end:
            return SessionPhase.FORCE_FLAT_WINDOW
        return SessionPhase.CLOSED_FOR_NEW_ENTRIES

    def allow_new_entries(self, phase: SessionPhase) -> bool:
        if phase == SessionPhase.PRIMARY_ENTRY_WINDOW:
            return True
        if phase == SessionPhase.SECONDARY_ENTRY_WINDOW:
            return self.policy.allow_secondary_entries
        return False

    def should_force_flat(self, ts: datetime) -> bool:
        return self.get_phase(ts) == SessionPhase.FORCE_FLAT_WINDOW

    def _local_time(self, ts: datetime) -> time:
        if ts.tzinfo is None:
            raise ValueError("timestamp must be timezone-aware")
        return ts.astimezone(self.exchange_tz).time()


zero_dte_timing_engine = ZeroDTETimingEngine()
