from __future__ import annotations

from datetime import UTC, date, datetime

from engines.index_reaction.models import GammaRegimeSnapshot, PriceZone, SessionPositioningSnapshot
from scripts.export_index_reaction_trigger_evaluations import _make_row
from scripts.run_index_reaction_structure_replay import MarketOverlayState


def _overlay() -> MarketOverlayState:
    return MarketOverlayState(
        trade_date=date(2026, 4, 2),
        vix_close=27.0,
        vix_percentile=82.0,
        vix_bucket="HIGH_VOL",
        realized_vol_ratio=1.4,
        realized_vol_state="expanded",
    )


def _gamma(regime: str = "trend") -> GammaRegimeSnapshot:
    return GammaRegimeSnapshot(
        symbol="SPY",
        as_of=datetime(2026, 4, 2, 15, 0, tzinfo=UTC),
        flip_level=650.0,
        price=652.0,
        distance_from_flip_pct=0.003,
        gex_sign="negative",
        gex_magnitude=2.5,
        nearest_wall=655.0,
        nearest_wall_distance_pct=0.004,
        regime=regime,
        confidence=0.7,
        provider="file",
    )


def _snapshot(state: str = "bullish_pressure") -> SessionPositioningSnapshot:
    return SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 4, 2, 15, 30, tzinfo=UTC),
        valid_until=datetime(2026, 4, 2, 20, 0, tzinfo=UTC),
        state=state,
        confidence=0.8,
        pressure_score=4.0,
        bullish_flow_score=6.0,
        bearish_flow_score=1.0,
        support_zones=(
            PriceZone(
                level=648.0,
                strength=0.5,
                score=4.0,
                hit_count=1,
                kind="support",
                dominant_bias="bullish",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=652.5,
                strength=0.6,
                score=5.0,
                hit_count=1,
                kind="resistance",
                dominant_bias="bullish",
            ),
        ),
        market_tide_bias="supportive",
        expiration_profile={"0_3d": 2},
        source_flow_count=3,
        source_rows_considered=5,
        invalid_strike_flow_count=1,
        low_score_flow_count=1,
        actionable_flow_count=2,
        bullish_flow_count=2,
        bearish_flow_count=0,
        mixed_flow_count=1,
        context_only_flow_count=1,
        likely_closing_flow_count=1,
        directional_confidence_profile={"high": 1, "context_only": 1},
        opening_confidence_profile={"opening_confirmed": 1, "likely_closing": 1},
        usage_mode_profile={"ranking_tiebreak_only": 1, "display_only": 1},
        actionability_blocker_profile={"directional_context_only": 1},
        invalidation_reason="test",
    )


def test_make_row_marks_baseline_pass_for_trend_aligned_near_zone():
    row = _make_row(
        symbol="SPY",
        snapshot_day=date(2026, 4, 2),
        snapshot=_snapshot(),
        gamma=_gamma(),
        overlay=_overlay(),
        direction="up",
        option_type="call",
        entry_price=652.6,
        exit_date=date(2026, 4, 3),
        exit_price=654.0,
        max_distance_pct=0.01,
    )

    assert row.gamma_available is True
    assert row.gamma_trend_ok is True
    assert row.flow_aligned is True
    assert row.has_reference_zone is True
    assert row.distance_ok is True
    assert row.passes_baseline is True
    assert row.gate_failures == ()
    assert row.zone_distance_bucket in {"0.00-0.10%", "0.10-0.25%"}


def test_make_row_tracks_gate_failures_for_nontrend_misaligned_case():
    row = _make_row(
        symbol="SPY",
        snapshot_day=date(2026, 4, 2),
        snapshot=_snapshot(state="neutral"),
        gamma=_gamma(regime="pin"),
        overlay=_overlay(),
        direction="down",
        option_type="put",
        entry_price=640.0,
        exit_date=date(2026, 4, 3),
        exit_price=638.0,
        max_distance_pct=0.001,
    )

    assert row.gamma_trend_ok is False
    assert row.flow_aligned is False
    assert row.state_ok is False
    assert row.distance_ok is False
    assert row.passes_baseline is False
    assert "gamma_not_trend" in row.gate_failures
    assert "flow_misaligned" in row.gate_failures
    assert "state_ineligible" in row.gate_failures
    assert "distance_too_wide" in row.gate_failures
    assert row.passes_no_gamma_gate is False
