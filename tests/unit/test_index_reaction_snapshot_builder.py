from __future__ import annotations

from datetime import UTC, datetime

from config.settings import IndexReactionConfig
from engines.index_reaction.snapshot_builder import (
    build_interest_levels,
    build_session_positioning_snapshot,
)


def _flow_row(
    *,
    ticker: str,
    option_type: str,
    strike: float,
    premium: float,
    side: str,
    volume: int,
    open_interest: int,
    expiration: str = "2026-04-04",
    created_at: str = "2026-03-31T08:15:00Z",
    has_multileg: bool = False,
) -> dict[str, object]:
    return {
        "ticker": ticker,
        "type": option_type,
        "strike": strike,
        "total_premium": premium,
        "side": side,
        "volume": volume,
        "open_interest": open_interest,
        "expiration": expiration,
        "created_at": created_at,
        "has_multileg": has_multileg,
    }


def test_build_session_positioning_snapshot_bullish_pressure():
    cfg = IndexReactionConfig(
        min_flow_premium=5_000_000.0,
        strong_flow_premium=10_000_000.0,
        min_zone_score=2.0,
    )
    snapshot = build_session_positioning_snapshot(
        symbol="SPY",
        underlying_price=510.0,
        flow_rows=[
            _flow_row(
                ticker="SPY",
                option_type="call",
                strike=509,
                premium=12_000_000.0,
                side="ask",
                volume=3000,
                open_interest=1000,
            ),
            _flow_row(
                ticker="SPY",
                option_type="call",
                strike=512,
                premium=11_000_000.0,
                side="ask",
                volume=2600,
                open_interest=900,
            ),
        ],
        as_of=datetime(2026, 3, 31, 13, 30, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.symbol == "SPY"
    assert snapshot.state == "bullish_pressure"
    assert snapshot.bullish_flow_score > snapshot.bearish_flow_score
    assert snapshot.confidence > 0.5
    assert snapshot.support_zones
    assert snapshot.resistance_zones


def test_build_session_positioning_snapshot_detects_compression():
    cfg = IndexReactionConfig(
        min_flow_premium=5_000_000.0,
        strong_flow_premium=10_000_000.0,
        min_zone_score=2.0,
    )
    snapshot = build_session_positioning_snapshot(
        symbol="QQQ",
        underlying_price=440.0,
        flow_rows=[
            _flow_row(
                ticker="QQQ",
                option_type="call",
                strike=442,
                premium=10_000_000.0,
                side="ask",
                volume=2000,
                open_interest=900,
            ),
            _flow_row(
                ticker="QQQ",
                option_type="put",
                strike=438,
                premium=9_500_000.0,
                side="ask",
                volume=2100,
                open_interest=800,
            ),
        ],
        as_of=datetime(2026, 3, 31, 13, 30, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.state == "compression"
    assert snapshot.support_zones
    assert snapshot.resistance_zones
    assert snapshot.source_flow_count == 2
    assert snapshot.bullish_flow_count == 1
    assert snapshot.bearish_flow_count == 1


def test_build_session_positioning_snapshot_aggregates_small_rows_into_actionable_cluster():
    cfg = IndexReactionConfig(
        min_flow_premium=5_000_000.0,
        min_zone_score=2.0,
        snapshot_aggregate_window_minutes=5,
    )
    snapshot = build_session_positioning_snapshot(
        symbol="SPY",
        underlying_price=510.0,
        flow_rows=[
            _flow_row(
                ticker="SPY",
                option_type="call",
                strike=509,
                premium=3_100_000.0,
                side="ask",
                volume=1600,
                open_interest=900,
                created_at="2026-03-31T13:31:00Z",
            ),
            _flow_row(
                ticker="SPY",
                option_type="call",
                strike=509,
                premium=3_200_000.0,
                side="ask",
                volume=1500,
                open_interest=900,
                created_at="2026-03-31T13:34:00Z",
            ),
        ],
        as_of=datetime(2026, 3, 31, 13, 40, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.source_rows_considered == 2
    assert snapshot.low_score_flow_count == 0
    assert snapshot.source_flow_count == 1
    assert snapshot.actionable_flow_count == 1
    assert snapshot.bullish_flow_count == 1
    assert snapshot.state == "bullish_pressure"
    assert snapshot.support_zones


def test_build_session_positioning_snapshot_filters_low_quality_rows():
    cfg = IndexReactionConfig(min_flow_premium=5_000_000.0)
    snapshot = build_session_positioning_snapshot(
        symbol="SPY",
        underlying_price=510.0,
        flow_rows=[
            _flow_row(
                ticker="SPY",
                option_type="call",
                strike=515,
                premium=2_000_000.0,
                side="ask",
                volume=500,
                open_interest=900,
            ),
            _flow_row(
                ticker="SPY",
                option_type="put",
                strike=505,
                premium=6_000_000.0,
                side="ask",
                volume=1800,
                open_interest=700,
                has_multileg=True,
            ),
        ],
        as_of=datetime(2026, 3, 31, 13, 30, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.source_flow_count == 1
    assert snapshot.source_rows_considered == 2
    assert snapshot.low_score_flow_count == 1
    assert snapshot.actionable_flow_count == 0
    assert snapshot.context_only_flow_count == 2
    assert snapshot.directional_confidence_profile["context_only"] == 2
    assert snapshot.actionability_blocker_profile["directional_context_only"] == 1
    assert snapshot.actionability_blocker_profile["multileg_heavy"] == 1
    assert snapshot.support_zones == ()
    assert snapshot.resistance_zones == ()
    assert snapshot.state == "neutral"
    assert snapshot.pressure_score == 0.0


def test_build_session_positioning_snapshot_can_infer_context_zone_from_strong_ask_flow():
    cfg = IndexReactionConfig(
        min_flow_premium=5_000_000.0,
        min_zone_score=2.0,
        snapshot_allow_context_inference=True,
        snapshot_context_min_premium=1_500_000.0,
        snapshot_context_score_multiplier=1.0,
    )
    snapshot = build_session_positioning_snapshot(
        symbol="SPY",
        underlying_price=510.0,
        flow_rows=[
            _flow_row(
                ticker="SPY",
                option_type="call",
                strike=520,
                premium=6_000_000.0,
                side="ask",
                volume=1200,
                open_interest=8_000,
                created_at="2026-03-31T13:31:00Z",
            ),
        ],
        as_of=datetime(2026, 3, 31, 13, 40, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.source_rows_considered == 1
    assert snapshot.actionable_flow_count == 1
    assert snapshot.inferred_actionable_flow_count == 1
    assert snapshot.source_flow_count == 1
    assert snapshot.state == "bullish_pressure"
    assert snapshot.resistance_zones


def test_build_session_positioning_snapshot_dual_channel_keeps_context_but_filters_zone_rows():
    cfg = IndexReactionConfig(
        min_flow_premium=5_000_000.0,
        min_zone_score=2.0,
        snapshot_dual_channel_mode=True,
        snapshot_zone_min_premium=3_000_000.0,
        snapshot_zone_require_ask_aggressive=True,
    )
    snapshot = build_session_positioning_snapshot(
        symbol="SPY",
        underlying_price=510.0,
        flow_rows=[
            _flow_row(
                ticker="SPY",
                option_type="call",
                strike=520,
                premium=6_000_000.0,
                side="ask",
                volume=1200,
                open_interest=500,
                created_at="2026-03-31T13:31:00Z",
            ),
            _flow_row(
                ticker="SPY",
                option_type="put",
                strike=500,
                premium=6_500_000.0,
                side="bid",
                volume=1800,
                open_interest=6_000,
                created_at="2026-03-31T13:32:00Z",
            ),
        ],
        as_of=datetime(2026, 3, 31, 13, 40, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.source_rows_considered == 2
    assert snapshot.source_flow_count == 2
    assert snapshot.actionable_flow_count == 1
    assert snapshot.inferred_actionable_flow_count == 0
    assert snapshot.resistance_zones
    assert snapshot.support_zones == ()


def test_build_session_positioning_snapshot_can_use_spx_context_for_spy():
    cfg = IndexReactionConfig(
        min_flow_premium=5_000_000.0,
        spy_context_symbols=("SPX", "SPXW"),
    )
    snapshot = build_session_positioning_snapshot(
        symbol="SPY",
        source_symbols=("SPY", "SPX"),
        underlying_price=510.0,
        flow_rows=[
            _flow_row(
                ticker="SPX",
                option_type="put",
                strike=5050,
                premium=20_000_000.0,
                side="ask",
                volume=2400,
                open_interest=900,
            ),
        ],
        as_of=datetime(2026, 3, 31, 13, 30, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.source_flow_count == 1
    assert snapshot.bearish_flow_score > 0
    assert snapshot.bearish_flow_count == 1
    assert snapshot.context_only_flow_count == 0
    assert snapshot.support_zones
    assert any(abs(zone.level - 505.0) < 0.25 for zone in snapshot.support_zones)
    assert all(zone.level < 1000 for zone in snapshot.support_zones)


def test_build_session_positioning_snapshot_can_use_spxw_context_for_spy():
    cfg = IndexReactionConfig(
        min_flow_premium=5_000_000.0,
        spy_context_symbols=("SPX", "SPXW"),
    )
    snapshot = build_session_positioning_snapshot(
        symbol="SPY",
        source_symbols=("SPY", "SPXW"),
        underlying_price=640.0,
        flow_rows=[
            {
                "ticker": "SPXW",
                "type": "put",
                "strike": 6400,
                "total_premium": 34_500_000.0,
                "side": "ask",
                "volume": 3635,
                "open_interest": 7249,
                "expiration": "2026-04-04",
                "created_at": "2026-04-01T14:20:00Z",
                "all_opening_trades": True,
            },
        ],
        as_of=datetime(2026, 4, 1, 14, 45, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.source_flow_count == 1
    assert snapshot.bearish_flow_score > 0
    assert snapshot.bearish_flow_count == 1
    assert snapshot.support_zones
    assert any(abs(zone.level - 640.0) < 0.25 for zone in snapshot.support_zones)


def test_build_session_positioning_snapshot_tracks_neutral_context_counts():
    cfg = IndexReactionConfig(
        min_flow_premium=3_000_000.0,
        spy_context_symbols=("SPX", "SPXW"),
    )
    snapshot = build_session_positioning_snapshot(
        symbol="SPY",
        source_symbols=("SPY", "SPX"),
        underlying_price=655.0,
        flow_rows=[
            {
                "ticker": "SPX",
                "type": "put",
                "strike": 6610,
                "total_premium": 3_570_000.0,
                "total_ask_side_prem": 0.0,
                "total_bid_side_prem": 0.0,
                "created_at": "2026-04-01T18:43:27Z",
                "volume": 1893,
                "open_interest": 3342,
                "all_opening_trades": False,
            }
        ],
        as_of=datetime(2026, 4, 1, 19, 0, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.state == "neutral"
    assert snapshot.mixed_flow_count == 1
    assert snapshot.context_only_flow_count == 1
    assert snapshot.likely_closing_flow_count == 1
    assert snapshot.actionable_flow_count == 0
    assert snapshot.directional_confidence_profile["context_only"] == 1
    assert snapshot.usage_mode_profile["display_only"] == 1
    assert snapshot.support_zones == ()
    assert snapshot.resistance_zones == ()


def test_build_session_positioning_snapshot_excludes_context_only_rows_from_zones():
    cfg = IndexReactionConfig(min_flow_premium=3_000_000.0)
    snapshot = build_session_positioning_snapshot(
        symbol="SPY",
        underlying_price=510.0,
        flow_rows=[
            _flow_row(
                ticker="SPY",
                option_type="call",
                strike=515,
                premium=8_000_000.0,
                side="mid",
                volume=300,
                open_interest=1200,
                has_multileg=True,
            ),
            {
                "ticker": "SPY",
                "type": "put",
                "strike": 505,
                "total_premium": 9_000_000.0,
                "side": "ask",
                "volume": 2200,
                "open_interest": 700,
                "expiration": "2026-04-04",
                "created_at": "2026-03-31T14:40:00Z",
                "all_opening_trades": True,
            },
        ],
        as_of=datetime(2026, 3, 31, 15, 0, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.source_flow_count == 2
    assert snapshot.actionable_flow_count == 1
    assert snapshot.context_only_flow_count == 1
    assert snapshot.likely_closing_flow_count == 1
    assert snapshot.actionability_blocker_profile["directional_context_only"] == 1
    assert snapshot.support_zones
    assert snapshot.resistance_zones == ()
    assert snapshot.state == "bearish_pressure"


def test_build_interest_levels_uses_mixed_call_put_flow_as_level_importance():
    cfg = IndexReactionConfig(
        min_flow_premium=5_000_000.0,
        spy_context_symbols=("SPX", "SPXW"),
    )
    levels = build_interest_levels(
        symbol="SPY",
        source_symbols=("SPY",),
        underlying_price=80.0,
        flow_rows=[
            _flow_row(
                ticker="SPY",
                option_type="call",
                strike=80,
                premium=30_000_000.0,
                side="ask",
                volume=3000,
                open_interest=2000,
                expiration="2026-05-01",
                created_at="2026-04-01T13:31:00Z",
            ),
            _flow_row(
                ticker="SPY",
                option_type="put",
                strike=80,
                premium=40_000_000.0,
                side="ask",
                volume=3500,
                open_interest=2200,
                expiration="2026-05-01",
                created_at="2026-04-01T13:33:00Z",
            ),
        ],
        as_of=datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
        config=cfg,
        top_n=5,
    )

    assert len(levels) == 1
    level = levels[0]
    assert level.level_price == 80.0
    assert level.total_premium == 70_000_000.0
    assert level.call_premium == 30_000_000.0
    assert level.put_premium == 40_000_000.0
    assert level.importance_score > 0.0
    assert level.distance_from_spot_pct == 0.0


def test_build_interest_levels_counts_spx_context_and_off_hours_reinforcement():
    cfg = IndexReactionConfig(
        min_flow_premium=5_000_000.0,
        spy_context_symbols=("SPX", "SPXW"),
    )
    levels = build_interest_levels(
        symbol="SPY",
        source_symbols=("SPY", "SPXW"),
        underlying_price=640.0,
        flow_rows=[
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 640,
                "total_premium": 12_000_000.0,
                "side": "ask",
                "volume": 2200,
                "open_interest": 1800,
                "expiration": "2026-04-04",
                "created_at": "2026-04-01T14:05:00Z",
            },
            {
                "ticker": "SPXW",
                "type": "call",
                "strike": 6400,
                "total_premium": 8_000_000.0,
                "side": "ask",
                "volume": 1900,
                "open_interest": 1500,
                "expiration": "2026-04-04",
                "created_at": "2026-04-01T08:20:00Z",
            },
        ],
        as_of=datetime(2026, 4, 1, 15, 0, tzinfo=UTC),
        config=cfg,
        top_n=5,
    )

    assert len(levels) == 1
    level = levels[0]
    assert level.level_price == 640.0
    assert level.source_mix == ("SPXW", "SPY")
    assert level.spx_context_reinforcement > 0.0
    assert level.off_hours_contribution > 0.0
    assert level.total_premium == 20_000_000.0
