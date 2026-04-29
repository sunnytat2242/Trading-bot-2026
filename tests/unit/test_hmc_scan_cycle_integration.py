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
    """60 bars with a breakout 6 bars back (bse=6) and last 4 closes below the level.

    Layout (positions in bars list):
      [0..n-8]      flat at close=99, high=100, vol=60M
      [n-7]         the breakout bar: close=100.5, high=100.5, vol=60M
      [n-6..n-1]    flat at close=99, high=100, vol=60M

    Yields:
      prior_high20 = max(highs[-21:-1]) = 100.5 (covers the breakout)
      recent_closes = closes[-4:] = [99,99,99,99] — none reach 100.5 (late path)
      bse = 6 (the breakout close at index n-7, 6 bars before bars[-1])
      avg_vol_20 = 60M ≥ HMC ADV20 floor (50M)

    This is enough state for the HMC evaluator to see a real late-continuation
    candidate.
    """
    bars = [_make_bar(99.0, low=98.0, high=100.0, volume=60_000_000) for _ in range(n)]
    # Breakout bar 6 bars before the most recent bar
    bars[-7] = _make_bar(100.5, low=99.5, high=100.5, volume=60_000_000)
    return bars


def _snap(last: float | None = 99.2, volume: int = 600_000_000) -> dict:
    """snap_volume default of 600M with avg_vol_20=60M produces RV ≈ 10x (Tier-1)."""
    return {"last": last, "ticker": "AMD", "volume": volume}


@pytest.fixture(autouse=True)
def _hermetic_hmc_telemetry(monkeypatch, tmp_path):
    """Redirect HMC telemetry to a per-test tmp file so the unit suite stays hermetic.

    Without this, every HMC-enabled test would append to the shared
    `logs/hmc_shadow.csv` (CodeRabbit finding).
    """
    monkeypatch.setattr(
        settings.freshness_gate,
        "high_momentum_continuation_telemetry_path",
        str(tmp_path / "hmc_shadow.csv"),
    )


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
    # Sizing multiplier propagated for downstream consumption (I7).
    # Both keys must be set so the signal-fingerprint copy at scan_cycle:6953
    # picks them up and forwards into calculate_position_size(lane_multiplier=).
    assert meta.get("hmc_size_multiplier") == pytest.approx(0.5)
    assert meta.get("hmc_tier") in {"tier1", "tier2"}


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
    """Regression: a candidate that already passes via fresh-breakout must NOT be re-routed.

    Use ROKU (non-mega-cap, non-index-ETF) so the fresh-breakout path is the
    standard same-bar route, not the mega-cap follow-through route.
    """
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_enabled", True)
    monkeypatch.setattr(settings.freshness_gate, "high_momentum_continuation_shadow_mode", False)
    # Bars where the LAST close clears prior_high20 with a strong same-bar break
    bars = [_make_bar(99.0, low=98.0, high=100.0) for _ in range(59)]
    bars.append(_make_bar(102.5, low=99.5, high=103.0, volume=10_000_000))  # +2.5% break
    passed, reason, meta = _passes_freshness_gate(
        "ROKU",
        OptionType.CALL,
        bars,
        {"last": 102.6, "ticker": "ROKU", "volume": 10_000_000},
    )
    assert passed is True, reason
    # Should NOT label as HMC — fresh-breakout path took it
    assert not str(meta.get("entry_lane", "")).startswith("hmc_")
