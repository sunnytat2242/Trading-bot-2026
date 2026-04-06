from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pandas as pd

from engines.index_reaction.models import PriceZone, SessionPositioningSnapshot
from scripts.run_index_reaction_structure_replay import (
    MarketOverlayState,
    _build_market_overlay_state,
    _candidate_from_snapshot,
    _resolve_vix_bucket,
)


def test_resolve_vix_bucket_uses_existing_regime_thresholds():
    assert _resolve_vix_bucket(vix_close=None, vix_percentile=None) == "UNKNOWN"
    assert _resolve_vix_bucket(vix_close=12.0, vix_percentile=5.0) == "LOW_VOL"
    assert _resolve_vix_bucket(vix_close=22.0, vix_percentile=50.0) == "NORMAL"
    assert _resolve_vix_bucket(vix_close=26.0, vix_percentile=75.0) == "HIGH_VOL"
    assert _resolve_vix_bucket(vix_close=38.0, vix_percentile=92.0) == "CRISIS"


def test_build_market_overlay_state_computes_vix_and_realized_vol_context():
    start = date(2026, 1, 1)
    dates = [start + timedelta(days=idx) for idx in range(40)]
    vix_frame = pd.DataFrame(
        {
            "date": dates,
            "open": [12.0 + (idx * 0.1) for idx in range(40)],
            "high": [12.2 + (idx * 0.1) for idx in range(40)],
            "low": [11.8 + (idx * 0.1) for idx in range(40)],
            "close": [12.0 + (idx * 0.1) for idx in range(40)],
        }
    )
    spy_closes = [
        100.0,
        100.4,
        100.9,
        101.3,
        101.7,
        102.1,
        102.6,
        103.0,
        103.4,
        103.8,
        104.1,
        104.5,
        104.8,
        105.1,
        105.4,
        105.8,
        106.1,
        106.5,
        106.9,
        107.2,
        107.6,
        107.9,
        108.2,
        108.5,
        108.8,
        109.1,
        112.0,
        105.0,
        114.0,
        103.0,
        116.0,
        102.0,
        118.0,
        101.0,
        120.0,
        100.0,
        122.0,
        99.0,
        124.0,
        98.0,
    ]
    spy_frame = pd.DataFrame(
        {
            "date": dates,
            "open": spy_closes,
            "high": [value + 1.0 for value in spy_closes],
            "low": [value - 1.0 for value in spy_closes],
            "close": spy_closes,
        }
    )

    state = _build_market_overlay_state(
        trade_date=dates[-1],
        vix_frame=vix_frame,
        spy_frame=spy_frame,
    )

    assert state.vix_close is not None
    assert state.vix_percentile is not None
    assert state.vix_bucket in {"LOW_VOL", "NORMAL", "HIGH_VOL", "CRISIS"}
    assert state.realized_vol_ratio is not None
    assert state.realized_vol_ratio > 1.0
    assert state.realized_vol_state in {"expanded", "normal"}


def test_candidate_from_snapshot_carries_overlay_and_source_mode():
    snapshot = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
        valid_until=datetime(2026, 4, 1, 20, 0, tzinfo=UTC),
        state="compression",
        confidence=0.4,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        support_zones=(),
        resistance_zones=(
            PriceZone(
                level=510.0,
                strength=0.3,
                score=2.0,
                hit_count=1,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
        market_tide_bias="unavailable",
        expiration_profile={},
        source_flow_count=0,
        source_rows_considered=0,
        bullish_flow_count=0,
        bearish_flow_count=0,
        mixed_flow_count=0,
        context_only_flow_count=0,
        likely_closing_flow_count=0,
        invalidation_reason="fallback",
    )
    overlay = MarketOverlayState(
        trade_date=date(2026, 4, 1),
        vix_close=24.5,
        vix_percentile=72.0,
        vix_bucket="HIGH_VOL",
        realized_vol_ratio=1.7,
        realized_vol_state="expanded",
    )

    candidates = _candidate_from_snapshot(
        symbol="SPY",
        snapshot=snapshot,
        trade_day=date(2026, 4, 1),
        price_row={"open": 509.5, "high": 510.4, "low": 509.1, "close": 510.2},
        gamma=None,
        max_distance_pct=0.01,
        overlay=overlay,
    )

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.flow_source_mode == "fallback_only"
    assert candidate.vix_bucket == "HIGH_VOL"
    assert candidate.realized_vol_state == "expanded"
