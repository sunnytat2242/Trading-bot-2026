"""Unit tests for strategy/entry_dte_floor.py — pure logic, no I/O."""

from __future__ import annotations

from strategy.entry_dte_floor import DteFloorResult, check_dte_floor


def _check(
    *,
    dte: int,
    floor: int = 15,
    enabled: bool = True,
    is_orb: bool = False,
    orb_flow: bool = False,
    allow_orb: bool = False,
) -> DteFloorResult:
    return check_dte_floor(
        contract_dte=dte,
        floor=floor,
        filter_enabled=enabled,
        is_orb_entry=is_orb,
        orb_has_flow_confirmation=orb_flow,
        allow_short_dte_on_orb=allow_orb,
    )


def test_allows_when_filter_disabled():
    result = _check(dte=1, enabled=False)
    assert result.allowed
    assert result.reason == "disabled"
    assert result.contract_dte == 1


def test_allows_dte_at_floor():
    result = _check(dte=15, floor=15)
    assert result.allowed
    assert result.reason == "ok"


def test_allows_dte_above_floor():
    result = _check(dte=30, floor=15)
    assert result.allowed
    assert result.reason == "ok"


def test_blocks_below_floor():
    result = _check(dte=7, floor=15)
    assert not result.allowed
    assert result.reason == "below_floor"
    assert result.contract_dte == 7
    assert result.floor == 15


def test_orb_bypass_when_all_three_conditions_met():
    result = _check(dte=7, is_orb=True, orb_flow=True, allow_orb=True)
    assert result.allowed
    assert result.reason == "orb_bypass"
    assert "bypass" in result.notes.lower()


def test_orb_bypass_requires_flow_confirmation():
    """is_orb=True but flow=False → blocked despite allow_orb=True."""
    result = _check(dte=7, is_orb=True, orb_flow=False, allow_orb=True)
    assert not result.allowed
    assert result.reason == "below_floor"


def test_orb_bypass_requires_config_flag():
    """is_orb=True, flow=True but allow_orb=False (default) → blocked."""
    result = _check(dte=7, is_orb=True, orb_flow=True, allow_orb=False)
    assert not result.allowed
    assert result.reason == "below_floor"


def test_result_carries_context_for_logging():
    """Blocked result exposes contract_dte and floor for near-miss logging."""
    result = _check(dte=3, floor=15)
    assert not result.allowed
    assert result.contract_dte == 3
    assert result.floor == 15
    assert "3" in result.notes
    assert "15" in result.notes


def test_dte_zero_blocked():
    """0-DTE should be blocked by the floor (never passes without bypass)."""
    result = _check(dte=0, floor=15)
    assert not result.allowed
    assert result.reason == "below_floor"


def test_disabled_bypasses_even_dte_zero():
    """When disabled, DTE=0 still passes — filter is a no-op."""
    result = _check(dte=0, floor=15, enabled=False)
    assert result.allowed
    assert result.reason == "disabled"


def test_floor_zero_allows_everything():
    """A floor of 0 effectively disables the DTE constraint even when enabled."""
    result = _check(dte=0, floor=0, enabled=True)
    assert result.allowed
    assert result.reason == "ok"
