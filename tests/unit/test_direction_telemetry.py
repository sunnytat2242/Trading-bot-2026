"""Tests for engines.index_reaction.direction_telemetry."""

from __future__ import annotations

import csv
from datetime import UTC, datetime
from pathlib import Path

from engines.index_reaction.direction_predictor import (
    DirectionDecision,
    DirectionPredictorInputs,
)
from engines.index_reaction.direction_telemetry import (
    append_predictor_telemetry_row,
    telemetry_columns,
)


def _sample_inputs() -> DirectionPredictorInputs:
    return DirectionPredictorInputs(
        morning_direction="bullish",
        morning_confidence="low",
        morning_score=1.13,
        premarket_gap_pct=0.0019,
        live_trend="bearish",
        gamma_distance_signed_pct=None,
        vix_change_pct=-0.005,
    )


def _sample_decision() -> DirectionDecision:
    return DirectionDecision(
        direction="bearish",
        confidence=0.27,
        score=-0.27,
        drivers=(
            ("morning_bias", 0.075),
            ("premarket_gap", 0.0),
            ("live_trend", -0.30),
            ("gamma_context", 0.0),
            ("vix_change", 0.005),
        ),
    )


def test_telemetry_writes_header_then_row(tmp_path: Path):
    csv_path = tmp_path / "subdir" / "telemetry.csv"  # parent dir doesn't exist yet
    append_predictor_telemetry_row(
        path=csv_path,
        ts=datetime(2026, 5, 7, 14, 30, tzinfo=UTC),
        symbol="SPY",
        spot_price=735.88,
        inputs=_sample_inputs(),
        decision=_sample_decision(),
        selected_strategy="iron_corridor",
        router_admitted=False,
    )
    assert csv_path.exists()
    with csv_path.open() as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "SPY"
    assert row["spot_price"] == "735.88"
    assert row["predicted_direction"] == "bearish"
    assert row["selected_strategy"] == "iron_corridor"
    assert row["router_admitted"] == "false"


def test_telemetry_appends_to_existing_file(tmp_path: Path):
    csv_path = tmp_path / "telemetry.csv"
    for i in range(3):
        append_predictor_telemetry_row(
            path=csv_path,
            ts=datetime(2026, 5, 7, 14, 30 + i, tzinfo=UTC),
            symbol="SPY",
            spot_price=735.88 + i,
            inputs=_sample_inputs(),
            decision=_sample_decision(),
            selected_strategy="iron_corridor",
            router_admitted=False,
        )
    with csv_path.open() as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 3
    # All three rows have the right schema; no header in the middle
    for r in rows:
        assert "symbol" in r
        assert r["symbol"] == "SPY"


def test_telemetry_handles_none_values_gracefully(tmp_path: Path):
    """All-None inputs (initial morning before briefing exists)."""
    inputs = DirectionPredictorInputs()
    decision = DirectionDecision(direction="neutral", confidence=0.0, score=0.0)
    csv_path = tmp_path / "telemetry.csv"
    append_predictor_telemetry_row(
        path=csv_path,
        ts=datetime(2026, 5, 7, 13, 0, tzinfo=UTC),
        symbol="SPY",
        spot_price=720.0,
        inputs=inputs,
        decision=decision,
        selected_strategy="iron_corridor",
        router_admitted=False,
    )
    with csv_path.open() as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    row = rows[0]
    # Empty fields when input was None
    assert row["morning_score"] == ""
    assert row["premarket_gap_pct"] == ""
    assert row["live_trend"] == ""
    assert row["gamma_distance_signed"] == ""
    # But the decision is still written
    assert row["predicted_direction"] == "neutral"


def test_telemetry_records_pivot_signal(tmp_path: Path):
    csv_path = tmp_path / "telemetry.csv"
    append_predictor_telemetry_row(
        path=csv_path,
        ts=datetime(2026, 5, 7, 14, 30, tzinfo=UTC),
        symbol="SPY",
        spot_price=735.88,
        inputs=_sample_inputs(),
        decision=_sample_decision(),
        selected_strategy="iron_corridor",
        router_admitted=False,
        open_position_strategy="bull_put_spread",
        pivot_signal=True,
    )
    with csv_path.open() as fh:
        row = next(csv.DictReader(fh))
    assert row["open_position_strategy"] == "bull_put_spread"
    assert row["pivot_signal"] == "true"


def test_telemetry_write_failure_does_not_raise(monkeypatch, caplog):
    """If CSV write fails (e.g. read-only filesystem), telemetry must not
    block the trading pipeline."""
    bogus_path = "/nonexistent/readonly/dir/cannot/write/here.csv"
    # Should not raise
    append_predictor_telemetry_row(
        path=bogus_path,
        ts=datetime(2026, 5, 7, 14, 30, tzinfo=UTC),
        symbol="SPY",
        spot_price=735.88,
        inputs=_sample_inputs(),
        decision=_sample_decision(),
        selected_strategy="iron_corridor",
        router_admitted=False,
    )


def test_telemetry_columns_frozen_schema():
    """Schema is part of the contract; reordering breaks downstream consumers."""
    cols = telemetry_columns()
    # Spot-check a few critical columns at fixed positions
    assert cols[0] == "ts"
    assert cols[1] == "symbol"
    assert "predicted_direction" in cols
    assert "selected_strategy" in cols
    assert "pivot_signal" in cols
    assert len(cols) == 22  # adjust if/when columns are appended (never reordered)
