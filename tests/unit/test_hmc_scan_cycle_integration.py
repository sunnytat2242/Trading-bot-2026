"""
Integration tests for HMC admission lane wired into _passes_freshness_gate.

These tests verify the boundary between scan_cycle and the HMC evaluator:
the gate must fall through to existing terminal rejects when HMC is disabled
or rejects, and must admit with the expected entry_lane label when HMC admits.

The HMC evaluator's internal logic is covered exhaustively in
tests/unit/test_hmc_evaluator.py. This file focuses on the wiring contract.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from config.settings import settings
from core.models import Bar, OptionType, Timeframe
from engine.scan_cycle import _passes_freshness_gate

ET = ZoneInfo("US/Eastern")


def _make_bar(
    close: float,
    *,
    low: float | None = None,
    high: float | None = None,
    volume: int = 1_000_000,
) -> Bar:
    return Bar(
        instrument_id=0,
        ticker="AMD",
        timeframe=Timeframe.D1,
        bar_time=datetime.now(UTC),
        open=close,
        high=high if high is not None else close + 1.0,
        low=low if low is not None else close - 1.0,
        close=close,
        volume=volume,
    )


def _stale_call_setup_bars(*, n: int = 60) -> list[Bar]:
    """60 bars where prior_high20 ≈ 100 and last 4 closes are all 99 (no fresh break).

    With snap_last around 99.2 and volume 30x avg, this hits the late_after_breakout
    path through the existing freshness gate. HMC then has a chance to admit.
    """
    bars = [_make_bar(99.0, low=98.0, high=100.0, volume=1_000_000) for _ in range(n)]
    # Ensure prior_high20 (highs[-21:-1]) has at least one bar at 100.0
    return bars


def _snap(last: float | None = 99.2, volume: int = 30_000_000) -> dict:
    return {"last": last, "ticker": "AMD", "volume": volume}


# ---------------------------------------------------------------------------
# Wiring contract
# ---------------------------------------------------------------------------


def test_hmc_disabled_preserves_existing_late_after_breakout_reject(monkeypatch):
    """Regression: with hmc.enabled=False, the gate's terminal reject is unchanged.

    No `entry_lane` containing 'hmc_' should appear in meta when disabled.
    """
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_enabled", False)
    bars = _stale_call_setup_bars()
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(),
        session_regime_label="chop",
    )
    assert passed is False
    assert "late_after_breakout" in reason
    assert "hmc_" not in str(meta.get("entry_lane", ""))


def test_hmc_enabled_shadow_records_but_does_not_admit(monkeypatch):
    """I10 wiring: shadow_mode=True records hmc_shadow_admit but gate still rejects."""
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_enabled", True)
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_shadow_mode", True)
    bars = _stale_call_setup_bars()
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(),
        session_regime_label="chop",
    )
    assert passed is False
    assert "late_after_breakout" in reason  # existing reason preserved on fall-through
    # Tier should be recorded for shadow telemetry even though admit suppressed
    assert meta.get("hmc_shadow_admit") in {"tier1", "tier2"}


def test_hmc_enabled_live_qualifying_call_admits(monkeypatch):
    """Live admission path: HMC admits a stale extreme-RV CALL with the expected lane."""
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_enabled", True)
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_shadow_mode", False)
    bars = _stale_call_setup_bars()
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(),
        session_regime_label="chop",
    )
    assert passed is True, reason
    assert meta.get("entry_lane", "").startswith("hmc_")
    # Sizing multiplier propagated for downstream consumption
    assert meta.get("hmc_size_multiplier") == pytest.approx(0.5)


def test_hmc_enabled_but_below_tier_falls_through_to_existing_reject(monkeypatch):
    """When HMC rejects (e.g., volume below tier-1), the existing reject reason wins."""
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_enabled", True)
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_shadow_mode", False)
    bars = _stale_call_setup_bars()
    # snap volume of 1M with avg 1M → RV ≈ 1.0x (way below tier-1)
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(volume=1_000_000),
        session_regime_label="chop",
    )
    assert passed is False
    assert "late_after_breakout" in reason
    # Must NOT mark this as an HMC entry
    assert not str(meta.get("entry_lane", "")).startswith("hmc_")


def test_hmc_does_not_change_fresh_breakout_path(monkeypatch):
    """Regression: a candidate that already passes via fresh-breakout must NOT be re-routed."""
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_enabled", True)
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_shadow_mode", False)
    # Bars where the LAST close clears prior_high20 → fresh breakout
    bars = [_make_bar(99.0, low=98.0, high=100.0) for _ in range(59)]
    bars.append(_make_bar(101.5, low=99.5, high=102.0))  # fresh break
    passed, reason, meta = _passes_freshness_gate(
        "AMD",
        OptionType.CALL,
        bars,
        _snap(last=101.6, volume=2_000_000),
    )
    assert passed is True
    # Should NOT label as HMC — fresh-breakout path took it
    assert not str(meta.get("entry_lane", "")).startswith("hmc_")
