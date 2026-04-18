from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from scripts.analyze_exit_quality import _compute_excursion_metrics


def _bar(ts: datetime, *, high: float, low: float) -> SimpleNamespace:
    return SimpleNamespace(timestamp=ts, high=high, low=low)


def test_compute_excursion_metrics_skips_partial_boundary_bars():
    entry_time = datetime(2026, 4, 18, 14, 2, tzinfo=UTC)
    exit_time = datetime(2026, 4, 18, 14, 17, tzinfo=UTC)
    bars = [
        _bar(datetime(2026, 4, 18, 14, 0, tzinfo=UTC), high=1.80, low=0.60),
        _bar(datetime(2026, 4, 18, 14, 5, tzinfo=UTC), high=1.20, low=0.95),
        _bar(datetime(2026, 4, 18, 14, 10, tzinfo=UTC), high=1.35, low=0.90),
        _bar(datetime(2026, 4, 18, 14, 15, tzinfo=UTC), high=1.90, low=0.50),
    ]

    peak_gain_pct, peak_gain_reached_at, minutes_to_peak, trough_loss_pct = (
        _compute_excursion_metrics(
            bars,
            entry_price=1.0,
            entry_time=entry_time,
            exit_time=exit_time,
        )
    )

    assert peak_gain_pct == pytest.approx(0.35)
    assert peak_gain_reached_at == datetime(2026, 4, 18, 14, 10, tzinfo=UTC)
    assert minutes_to_peak == 8.0
    assert trough_loss_pct == pytest.approx(-0.10)


def test_compute_excursion_metrics_returns_none_when_only_partial_bars_exist():
    entry_time = datetime(2026, 4, 18, 14, 2, tzinfo=UTC)
    exit_time = datetime(2026, 4, 18, 14, 4, tzinfo=UTC)
    bars = [
        _bar(datetime(2026, 4, 18, 14, 0, tzinfo=UTC), high=1.80, low=0.60),
    ]

    peak_gain_pct, peak_gain_reached_at, minutes_to_peak, trough_loss_pct = (
        _compute_excursion_metrics(
            bars,
            entry_price=1.0,
            entry_time=entry_time,
            exit_time=exit_time,
        )
    )

    assert peak_gain_pct is None
    assert peak_gain_reached_at is None
    assert minutes_to_peak is None
    assert trough_loss_pct is None
