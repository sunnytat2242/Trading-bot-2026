"""
DTE floor filter for new options entries.

Rationale: analysis of closed trades in data/analysis/exit_quality_20260418.csv
showed 0 wins across 7 short-DTE (≤14) trades, -$8,042 total. The
fresh + short-DTE intersection is 6 trades, 0 wins, -$7,832 — essentially all
net losses live in this cohort. Blocking new short-DTE entries is the largest
single P&L improvement available without touching win-rate logic.

This module is pure logic — no I/O, no side effects, no imports beyond stdlib.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(slots=True, frozen=True)
class DteFloorResult:
    allowed: bool
    reason: Literal["ok", "below_floor", "orb_bypass", "disabled"]
    contract_dte: int
    floor: int
    notes: str = ""


def check_dte_floor(
    *,
    contract_dte: int,
    floor: int,
    filter_enabled: bool,
    is_orb_entry: bool,
    orb_has_flow_confirmation: bool,
    allow_short_dte_on_orb: bool,
) -> DteFloorResult:
    """
    Pure-logic gate. Returns allowed=True when the contract passes.

    The ORB bypass fires only when ALL of these hold:
      - is_orb_entry (this entry originated from the ORB trigger)
      - orb_has_flow_confirmation (UW flow aligned with direction)
      - allow_short_dte_on_orb (config explicitly permits it)

    The bypass is narrow by design. Most ORB entries still hit the floor
    because allow_short_dte_on_orb defaults to False. Flip that flag
    separately once you have replay data showing ORB short-DTE entries work.
    """
    if not filter_enabled:
        return DteFloorResult(
            allowed=True,
            reason="disabled",
            contract_dte=contract_dte,
            floor=floor,
        )

    if contract_dte >= floor:
        return DteFloorResult(
            allowed=True,
            reason="ok",
            contract_dte=contract_dte,
            floor=floor,
        )

    # Below floor — check ORB bypass
    if is_orb_entry and orb_has_flow_confirmation and allow_short_dte_on_orb:
        return DteFloorResult(
            allowed=True,
            reason="orb_bypass",
            contract_dte=contract_dte,
            floor=floor,
            notes="ORB+flow bypass of DTE floor",
        )

    return DteFloorResult(
        allowed=False,
        reason="below_floor",
        contract_dte=contract_dte,
        floor=floor,
        notes=f"DTE {contract_dte} < floor {floor}",
    )
