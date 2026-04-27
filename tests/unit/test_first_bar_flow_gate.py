"""Unit tests for the first_bar_wide_spread_no_flow contract filter.

Verifies that first-bar breakout entries with wide spreads and no institutional
flow are blocked, while all other combinations proceed normally.
"""

from __future__ import annotations

from engine.scan_cycle import _first_bar_wide_spread_no_flow

# ---------------------------------------------------------------------------
# Block cases (all three conditions met)
# ---------------------------------------------------------------------------


def test_blocks_when_first_bar_wide_spread_no_flow():
    fingerprint = {"first_bar_exception_used": True, "flow_detected": False}
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.09) is True


def test_blocks_at_exact_spread_threshold_boundary():
    fingerprint = {"first_bar_exception_used": True, "flow_detected": False}
    # 0.08 is exactly the threshold — must EXCEED it to block (strict >)
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.081) is True
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.08) is False


# ---------------------------------------------------------------------------
# Pass cases — any one condition missing allows the trade
# ---------------------------------------------------------------------------


def test_passes_when_flow_qualifies():
    fingerprint = {"first_bar_exception_used": True, "flow_detected": True, "flow_qualified": True}
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.12) is False


def test_blocks_soxx_like_rejected_flow_wide_spread_first_bar():
    # SOXX 2026-04-24: flow_detected=True but flow_rejected_low_quality, spread ~8.5%.
    # Rejected flow must not count as institutional backing — gate must fire.
    fingerprint = {"first_bar_exception_used": True, "flow_detected": True, "flow_qualified": False}
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.085) is True


def test_blocks_rejected_flow_gap_extension_wide_spread():
    # Same invariant via gap_extension lane instead of first_bar flag.
    fingerprint = {
        "entry_lane": "gap_extension",
        "gap_extension_classified": True,
        "flow_detected": True,
        "flow_qualified": False,
    }
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.10) is True


def test_passes_when_not_first_bar_exception():
    fingerprint = {"first_bar_exception_used": False, "flow_detected": False}
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.12) is False


def test_blocks_gap_extension_with_wide_spread_no_flow():
    fingerprint = {
        "entry_lane": "gap_extension",
        "gap_extension_classified": True,
        "flow_detected": False,
    }
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.30) is True


def test_passes_when_spread_is_narrow():
    fingerprint = {"first_bar_exception_used": True, "flow_detected": False}
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.07) is False


def test_passes_when_spread_is_exactly_zero():
    fingerprint = {"first_bar_exception_used": True, "flow_detected": False}
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.0) is False


# ---------------------------------------------------------------------------
# Defaults — missing fingerprint keys default to safe pass
# ---------------------------------------------------------------------------


def test_passes_with_empty_fingerprint():
    # Missing keys should default to not-first-bar, not-flow → passes
    assert _first_bar_wide_spread_no_flow({}, 0.15) is False


def test_passes_when_first_bar_key_absent():
    fingerprint = {"flow_detected": False}
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.12) is False


def test_passes_when_flow_key_absent():
    # Absent flow_detected defaults to False (no flow), but without first_bar → still passes
    fingerprint = {"first_bar_exception_used": False}
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.12) is False


def test_blocks_when_flow_key_absent_and_first_bar_used_wide_spread():
    # flow_detected absent → defaults to False (no flow) → should block if other two hold
    fingerprint = {"first_bar_exception_used": True}
    assert _first_bar_wide_spread_no_flow(fingerprint, 0.09) is True
