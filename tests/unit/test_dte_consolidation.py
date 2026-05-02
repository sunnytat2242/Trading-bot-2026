"""
Regression tests pinning the entry-DTE consolidation (2026-05-01).

Background:
    The bot used to have two settings governing the minimum DTE for new
    options entries:
      1. `OptionsModePolicy.min_dte` (= 14) — read by the contract picker.
      2. `entry_dte_floor.min_dte_for_new_entries` (= 15) — read by a
         post-selection gate in scan_cycle.

    The two disagreed. On 2026-05-01 this caused MU (the day's top-ranked
    candidate) to be skipped: the picker chose a 14-DTE contract that the
    gate then rejected, even though a 21-DTE May 22 contract was sitting
    in the same chain.

    The duplicate setting was deleted; `policy.min_dte` (= 14) is now the
    single source of truth.

These tests pin that consolidation:
  - The deleted module/class/config keys must stay deleted.
  - `policy.min_dte` must remain 14 in both modes.
  - The contract-picker's effective min_dte for a non-reversal signal
    must be 14 — i.e., a 14-DTE contract is admissible at selection time
    with no downstream DTE-floor gate to second-guess it.

If a future change reintroduces a separate DTE floor or moves the policy
floor away from 14 without updating these assertions, the test will fail
and force the author to either consolidate again or write an explicit
note here.
"""

from __future__ import annotations

import importlib.util

from config import settings as settings_module
from config.settings import settings
from core.models import (
    Direction,
    OptionType,
    Regime,
    Signal,
)
from strategy.options_policy import resolve_options_policy

# ── Module hygiene: deleted symbols must stay deleted ─────────────────────


def test_entry_dte_floor_module_is_gone():
    """The duplicate filter module was deleted. Ensure no one re-adds it.

    Uses `importlib.util.find_spec` rather than catching `ModuleNotFoundError`
    on import — a present module with a broken internal import would raise
    the same exception and falsely satisfy the assertion (CodeRabbit
    feedback on PR #33).
    """
    assert importlib.util.find_spec("strategy.entry_dte_floor") is None


def test_entry_dte_floor_config_class_is_gone():
    """The duplicate Pydantic config class was deleted."""
    assert not hasattr(settings_module, "EntryDteFloorConfig")


def test_settings_has_no_entry_dte_floor_attribute():
    """Live settings object must not expose the deleted attribute."""
    assert not hasattr(settings, "entry_dte_floor")


# ── Policy invariant: min_dte stays at 14 (single source of truth) ─────────


def test_aggressive_policy_min_dte_is_14():
    """Aggressive policy is the live default for paper trading."""
    policy = resolve_options_policy(mode="aggressive")
    assert policy.min_dte == 14, (
        f"aggressive policy.min_dte changed to {policy.min_dte}. "
        "If this is intentional (e.g., new audit data justifies it), "
        "update this test and document the rationale in CLAUDE.md. "
        "Do NOT add a separate filter alongside policy.min_dte — that "
        "is what the 2026-05-01 consolidation deleted."
    )


def test_stable_policy_min_dte_is_14():
    policy = resolve_options_policy(mode="stable")
    assert policy.min_dte == 14


def test_aggressive_policy_min_dte_at_or_below_preferred_dte_min():
    """min_dte must not exceed preferred_dte_min — otherwise the contract
    picker's preferred-window logic is unreachable."""
    policy = resolve_options_policy(mode="aggressive")
    assert policy.min_dte <= policy.preferred_dte_min


# ── Behavioral pin: 14-DTE contracts are admissible at selection ──────────


def _build_test_signal() -> Signal:
    """Minimal non-reversal CALL signal — no fingerprint flags that would
    redirect through the reversal DTE window."""
    from datetime import date, datetime

    return Signal(
        instrument_id=1,
        ticker="MU",
        direction=Direction.LONG,
        option_type=OptionType.CALL,
        strike=550.0,
        expiry=date(2026, 5, 15),
        dte=14,
        ml_confidence=0.0,
        confirming_indicators=["minervini_stage2"],
        expected_return=None,
        risk_score=0.0,
        execution_cost=0.0,
        alpha_score=0.0,
        regime=Regime.LOW_VOL,
        fingerprint={},
        signal_time=datetime.now(),
    )


def test_resolve_signal_option_window_admits_14_dte():
    """The contract picker's effective min_dte for a typical non-reversal
    signal must be 14. If this drifts up to 15+, the picker will silently
    skip 14-DTE chain entries — the exact behavior the 2026-05-01
    consolidation eliminated."""
    from scripts.run_paper import _resolve_signal_option_window

    signal = _build_test_signal()
    target_delta, min_dte, max_dte, preferred_min, preferred_max = _resolve_signal_option_window(
        signal
    )

    assert min_dte == 14, (
        f"Contract picker effective min_dte = {min_dte}, expected 14. "
        "A value above 14 means a 14-DTE contract in the live chain "
        "will be invisible to the picker — restoring the MU 2026-05-01 "
        "skip behavior. Update policy.min_dte (single source of truth) "
        "rather than introducing a parallel filter."
    )
    # Note: `preferred_min/max` may be narrower than `min_dte/max_dte` after
    # setup-type inference (e.g. preferred_min=18 for a continuation setup).
    # That only changes rank scoring inside the admitted set — 14-DTE
    # contracts remain admissible because `_passes_base_filters` uses the
    # hard `min_dte` bound. We assert max_dte is sane just to catch a future
    # accidental `max_dte < min_dte` flip.
    assert max_dte >= min_dte
