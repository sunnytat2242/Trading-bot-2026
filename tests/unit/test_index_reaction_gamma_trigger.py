from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from config.settings import IndexReactionConfig
from data.brokers.base import BrokerBar, BrokerSnapshot
from engines.index_reaction.gamma_regime import (
    build_gamma_snapshot_from_uw,
    classify_gamma_regime,
    refresh_gamma_snapshot_from_uw,
)
from engines.index_reaction.models import PriceZone, SessionPositioningSnapshot
from engines.index_reaction.trigger_engine import (
    evaluate_index_entry_trigger,
    explain_index_entry_trigger,
)

_TEST_BAR_BASE = datetime(2026, 4, 1, 18, 30, tzinfo=UTC)


def _bar(close: float, volume: int, minutes_ago: int) -> BrokerBar:
    ts = _TEST_BAR_BASE - timedelta(minutes=minutes_ago)
    return BrokerBar(
        symbol="SPY",
        timestamp=ts,
        open=close - 0.2,
        high=close + 0.2,
        low=close - 0.4,
        close=close,
        volume=volume,
    )


def _bar_at(ts: datetime, close: float, volume: int) -> BrokerBar:
    return BrokerBar(
        symbol="SPY",
        timestamp=ts,
        open=close - 0.2,
        high=close + 0.2,
        low=close - 0.4,
        close=close,
        volume=volume,
    )


def test_classify_gamma_regime_negative_is_trend():
    cfg = IndexReactionConfig(gamma_provider="file")
    snapshot = classify_gamma_regime(
        symbol="SPY",
        price=512.0,
        flip_level=510.0,
        gex_sign="negative",
        gex_magnitude=4.0,
        nearest_wall=520.0,
        as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        provider="file",
        config=cfg,
    )

    assert snapshot.regime == "trend"
    assert snapshot.confidence > 0.3


def test_classify_gamma_regime_positive_near_wall_is_pin():
    cfg = IndexReactionConfig(gamma_near_wall_pct=0.01)
    snapshot = classify_gamma_regime(
        symbol="QQQ",
        price=440.0,
        flip_level=430.0,
        gex_sign="positive",
        gex_magnitude=3.0,
        nearest_wall=441.0,
        as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        config=cfg,
    )

    assert snapshot.regime == "pin"


def test_classify_gamma_regime_sanitizes_absurd_reference_levels():
    cfg = IndexReactionConfig(gamma_provider="file")
    snapshot = classify_gamma_regime(
        symbol="SPY",
        price=658.0,
        flip_level=500.0,
        gex_sign="negative",
        gex_magnitude=1.0,
        nearest_wall=500.0,
        as_of=datetime(2026, 4, 6, 14, 0, tzinfo=UTC),
        provider="file",
        config=cfg,
    )

    assert snapshot.regime == "trend"
    assert snapshot.flip_level == 0.0
    assert snapshot.nearest_wall is None
    assert snapshot.distance_from_flip_pct == 0.0


def test_evaluate_index_entry_trigger_returns_call_entry():
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        confirmation_bars=2,
        volume_confirm_multiple=1.5,
        breakout_max_distance_pct=0.01,
        late_entry_block_pct=0.02,
        volume_recent_bars=2,
    )
    positioning = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
        valid_until=datetime(2026, 4, 1, 20, 0, tzinfo=UTC),
        state="bullish_pressure",
        confidence=0.8,
        pressure_score=6.0,
        bullish_flow_score=8.0,
        bearish_flow_score=2.0,
        support_zones=(
            PriceZone(
                level=508.0,
                strength=0.7,
                score=4.0,
                hit_count=2,
                kind="support",
                dominant_bias="bullish",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=510.0,
                strength=0.8,
                score=5.0,
                hit_count=2,
                kind="resistance",
                dominant_bias="bullish",
            ),
        ),
        actionable_flow_count=3,
        bullish_flow_count=2,
        bearish_flow_count=1,
    )
    gamma = classify_gamma_regime(
        symbol="SPY",
        price=510.6,
        flip_level=509.0,
        gex_sign="negative",
        gex_magnitude=5.0,
        nearest_wall=520.0,
        as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        config=cfg,
    )
    snapshot = BrokerSnapshot(symbol="SPY", last=510.6, bid=510.5, ask=510.7, volume=1_500_000)
    decision = evaluate_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=[
            _bar(509.7, 1000, 3),
            _bar(509.8, 1200, 2),
            _bar(510.2, 2200, 1),
            _bar(510.5, 2600, 0),
        ],
        config=cfg,
    )

    assert decision is not None
    assert decision.option_type == "call"
    assert decision.reason == "bullish_breakout_confirmed"


def test_explain_index_entry_trigger_reports_neutral_state_and_volume_block():
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        confirmation_bars=2,
        volume_confirm_multiple=1.5,
        volume_recent_bars=2,
    )
    positioning = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
        valid_until=datetime(2026, 4, 1, 20, 0, tzinfo=UTC),
        state="neutral",
        confidence=0.0,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        support_zones=(
            PriceZone(
                level=610.0,
                strength=0.3,
                score=2.0,
                hit_count=1,
                kind="support",
                dominant_bias="mixed",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=660.0,
                strength=0.7,
                score=5.0,
                hit_count=2,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
    )
    gamma = classify_gamma_regime(
        symbol="SPY",
        price=656.0,
        flip_level=559.0,
        gex_sign="negative",
        gex_magnitude=4.0,
        nearest_wall=565.0,
        as_of=datetime(2026, 3, 31, 21, 30, tzinfo=UTC),
        config=cfg,
    )
    snapshot = BrokerSnapshot(symbol="SPY", last=656.0, bid=655.9, ask=656.1, volume=800_000)
    decision, reasons = explain_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=[
            _bar(655.5, 1000, 3),
            _bar(655.6, 900, 2),
            _bar(655.7, 950, 1),
            _bar(655.8, 1000, 0),
        ],
        config=cfg,
    )

    assert decision is None
    volume_reason = next(
        reason for reason in reasons if reason.startswith("volume_confirm_failed(")
    )
    assert "one_min=1.03x" in volume_reason
    assert "smoothed=0.00x" in volume_reason
    assert "tod=" in volume_reason
    assert "need=1.50x" in volume_reason


def test_neutral_high_vol_snapshot_allows_call_breakout_when_both_sides_exist():
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        allow_neutral_dual_direction_in_trend=True,
        confirmation_bars=2,
        volume_confirm_multiple=1.5,
        breakout_max_distance_pct=0.01,
        late_entry_block_pct=0.02,
        volume_recent_bars=2,
    )
    positioning = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
        valid_until=datetime(2026, 4, 1, 20, 0, tzinfo=UTC),
        state="neutral",
        confidence=0.35,
        pressure_score=2.0,
        bullish_flow_score=4.0,
        bearish_flow_score=2.0,
        support_zones=(
            PriceZone(
                level=508.0,
                strength=0.5,
                score=3.0,
                hit_count=2,
                kind="support",
                dominant_bias="mixed",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=510.0,
                strength=0.6,
                score=3.5,
                hit_count=2,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
        actionable_flow_count=3,
        bullish_flow_count=2,
        bearish_flow_count=1,
    )
    gamma = classify_gamma_regime(
        symbol="SPY",
        price=510.6,
        flip_level=509.0,
        gex_sign="negative",
        gex_magnitude=4.0,
        nearest_wall=520.0,
        as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        config=cfg,
    )
    snapshot = BrokerSnapshot(symbol="SPY", last=510.6, bid=510.5, ask=510.7, volume=1_500_000)
    decision = evaluate_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=[
            _bar(509.7, 1000, 3),
            _bar(509.8, 1200, 2),
            _bar(510.2, 2200, 1),
            _bar(510.5, 2600, 0),
        ],
        config=cfg,
    )

    assert decision is not None
    assert decision.option_type == "call"


def test_volume_gate_ignores_pre_entry_opening_burst():
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        confirmation_bars=2,
        volume_confirm_multiple=1.2,
        volume_recent_bars=3,
        volume_lookback_bars=10,
        entry_start_time="09:45",
        breakout_max_distance_pct=0.01,
        late_entry_block_pct=0.02,
    )
    positioning = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 4, 6, 13, 40, tzinfo=UTC),
        valid_until=datetime(2026, 4, 6, 20, 0, tzinfo=UTC),
        state="compression",
        confidence=0.35,
        pressure_score=2.0,
        bullish_flow_score=4.0,
        bearish_flow_score=1.0,
        support_zones=(
            PriceZone(
                level=655.5,
                strength=0.35,
                score=2.5,
                hit_count=1,
                kind="support",
                dominant_bias="mixed",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=658.0,
                strength=0.35,
                score=2.5,
                hit_count=1,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
        actionable_flow_count=2,
        bullish_flow_count=2,
    )
    gamma = classify_gamma_regime(
        symbol="SPY",
        price=658.2,
        flip_level=655.0,
        gex_sign="negative",
        gex_magnitude=3.0,
        nearest_wall=650.0,
        as_of=datetime(2026, 4, 6, 13, 49, tzinfo=UTC),
        config=cfg,
    )
    snapshot = BrokerSnapshot(symbol="SPY", last=658.2, bid=658.1, ask=658.3, volume=2_000_000)
    bars = [
        _bar_at(datetime(2026, 4, 6, 13, 35, tzinfo=UTC), 656.4, 7000),
        _bar_at(datetime(2026, 4, 6, 13, 36, tzinfo=UTC), 656.6, 6500),
        _bar_at(datetime(2026, 4, 6, 13, 37, tzinfo=UTC), 656.8, 6200),
        _bar_at(datetime(2026, 4, 6, 13, 38, tzinfo=UTC), 657.0, 6000),
        _bar_at(datetime(2026, 4, 6, 13, 39, tzinfo=UTC), 657.2, 5800),
        _bar_at(datetime(2026, 4, 6, 13, 40, tzinfo=UTC), 657.4, 5600),
        _bar_at(datetime(2026, 4, 6, 13, 45, tzinfo=UTC), 657.3, 1800),
        _bar_at(datetime(2026, 4, 6, 13, 46, tzinfo=UTC), 657.6, 1900),
        _bar_at(datetime(2026, 4, 6, 13, 47, tzinfo=UTC), 657.9, 2000),
        _bar_at(datetime(2026, 4, 6, 13, 48, tzinfo=UTC), 658.05, 2200),
        _bar_at(datetime(2026, 4, 6, 13, 49, tzinfo=UTC), 658.15, 2300),
        _bar_at(datetime(2026, 4, 6, 13, 50, tzinfo=UTC), 658.2, 2400),
    ]

    decision, reasons = explain_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=bars,
        config=cfg,
    )

    assert decision is not None
    assert decision.option_type == "call"
    assert "volume_confirm_failed(" not in reasons


def test_volume_gate_rejects_stale_bar_data():
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        confirmation_bars=2,
        volume_confirm_multiple=1.2,
        entry_start_time="09:45",
    )
    positioning = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 4, 6, 13, 40, tzinfo=UTC),
        valid_until=datetime(2026, 4, 6, 20, 0, tzinfo=UTC),
        state="compression",
        confidence=0.35,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        support_zones=(
            PriceZone(
                level=655.5,
                strength=0.35,
                score=2.5,
                hit_count=1,
                kind="support",
                dominant_bias="mixed",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=658.0,
                strength=0.35,
                score=2.5,
                hit_count=1,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
    )
    gamma = classify_gamma_regime(
        symbol="SPY",
        price=658.0,
        flip_level=655.0,
        gex_sign="negative",
        gex_magnitude=3.0,
        nearest_wall=650.0,
        as_of=datetime(2026, 4, 6, 13, 49, tzinfo=UTC),
        config=cfg,
    )
    stale_now = datetime(2026, 4, 6, 13, 55, tzinfo=UTC)
    snapshot = BrokerSnapshot(symbol="SPY", last=658.0, bid=657.9, ask=658.1, volume=2_000_000)
    snapshot.timestamp = stale_now
    bars = [
        _bar_at(datetime(2026, 4, 6, 13, 45, tzinfo=UTC), 657.3, 1800),
        _bar_at(datetime(2026, 4, 6, 13, 46, tzinfo=UTC), 657.6, 1900),
        _bar_at(datetime(2026, 4, 6, 13, 47, tzinfo=UTC), 657.9, 2000),
        _bar_at(datetime(2026, 4, 6, 13, 48, tzinfo=UTC), 658.05, 2200),
        _bar_at(datetime(2026, 4, 6, 13, 49, tzinfo=UTC), 658.15, 2300),
        _bar_at(datetime(2026, 4, 6, 13, 50, tzinfo=UTC), 658.2, 2400),
    ]

    decision, reasons = explain_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=bars,
        config=cfg,
    )

    assert decision is None
    assert reasons == ["bar_data_stale=5.0m"]


def test_neutral_high_vol_snapshot_allows_put_breakdown_when_both_sides_exist():
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        allow_neutral_dual_direction_in_trend=True,
        confirmation_bars=2,
        volume_confirm_multiple=1.5,
        breakout_max_distance_pct=0.01,
        late_entry_block_pct=0.02,
        volume_recent_bars=2,
    )
    positioning = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
        valid_until=datetime(2026, 4, 1, 20, 0, tzinfo=UTC),
        state="neutral",
        confidence=0.35,
        pressure_score=2.0,
        bullish_flow_score=1.0,
        bearish_flow_score=4.0,
        support_zones=(
            PriceZone(
                level=505.0,
                strength=0.6,
                score=3.5,
                hit_count=2,
                kind="support",
                dominant_bias="mixed",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=510.0,
                strength=0.5,
                score=3.0,
                hit_count=2,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
        actionable_flow_count=3,
        bullish_flow_count=1,
        bearish_flow_count=2,
    )
    gamma = classify_gamma_regime(
        symbol="SPY",
        price=504.5,
        flip_level=503.0,
        gex_sign="negative",
        gex_magnitude=4.0,
        nearest_wall=520.0,
        as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        config=cfg,
    )
    snapshot = BrokerSnapshot(symbol="SPY", last=504.5, bid=504.4, ask=504.6, volume=1_500_000)
    decision = evaluate_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=[
            _bar(505.5, 1000, 3),
            _bar(505.2, 1200, 2),
            _bar(504.8, 2200, 1),
            _bar(504.5, 2600, 0),
        ],
        config=cfg,
    )

    assert decision is not None
    assert decision.option_type == "put"
    assert decision.reason == "bearish_breakdown_confirmed"


def test_evaluate_index_entry_trigger_accepts_smoothed_volume_build():
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        confirmation_bars=2,
        volume_confirm_multiple=1.2,
        breakout_max_distance_pct=0.01,
        late_entry_block_pct=0.02,
        volume_recent_bars=3,
    )
    positioning = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 3, 31, 12, 0, tzinfo=UTC),
        valid_until=datetime(2026, 4, 1, 20, 0, tzinfo=UTC),
        state="bullish_pressure",
        confidence=0.7,
        pressure_score=5.0,
        bullish_flow_score=7.0,
        bearish_flow_score=1.0,
        support_zones=(
            PriceZone(
                level=508.0,
                strength=0.6,
                score=3.0,
                hit_count=1,
                kind="support",
                dominant_bias="bullish",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=510.0,
                strength=0.7,
                score=4.0,
                hit_count=1,
                kind="resistance",
                dominant_bias="bullish",
            ),
        ),
        actionable_flow_count=3,
        bullish_flow_count=2,
        bearish_flow_count=1,
    )
    gamma = classify_gamma_regime(
        symbol="SPY",
        price=510.6,
        flip_level=509.0,
        gex_sign="negative",
        gex_magnitude=4.0,
        nearest_wall=520.0,
        as_of=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
        config=cfg,
    )
    snapshot = BrokerSnapshot(symbol="SPY", last=510.6, bid=510.5, ask=510.7, volume=1_300_000)
    decision = evaluate_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=[
            _bar(509.6, 100, 9),
            _bar(509.7, 100, 8),
            _bar(509.8, 100, 7),
            _bar(509.9, 100, 6),
            _bar(510.0, 100, 5),
            _bar(510.1, 150, 4),
            _bar(510.2, 150, 3),
            _bar(510.3, 110, 2),
            _bar(510.4, 110, 1),
            _bar(510.5, 110, 0),
        ],
        config=cfg,
    )

    assert decision is not None
    assert decision.option_type == "call"


def test_evaluate_index_entry_trigger_accepts_time_of_day_normalized_volume_build():
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        confirmation_bars=2,
        volume_confirm_multiple=1.2,
        breakout_max_distance_pct=0.01,
        late_entry_block_pct=0.02,
        volume_recent_bars=3,
        volume_lookback_bars=10,
        entry_start_time="09:45",
    )
    positioning = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 4, 6, 13, 40, tzinfo=UTC),
        valid_until=datetime(2026, 4, 6, 20, 0, tzinfo=UTC),
        state="compression",
        confidence=0.5,
        pressure_score=2.0,
        bullish_flow_score=3.0,
        bearish_flow_score=1.0,
        support_zones=(
            PriceZone(
                level=655.5,
                strength=0.4,
                score=2.5,
                hit_count=1,
                kind="support",
                dominant_bias="mixed",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=658.0,
                strength=0.5,
                score=3.0,
                hit_count=1,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
        actionable_flow_count=2,
        bullish_flow_count=2,
    )
    gamma = classify_gamma_regime(
        symbol="SPY",
        price=658.2,
        flip_level=655.0,
        gex_sign="negative",
        gex_magnitude=3.0,
        nearest_wall=650.0,
        as_of=datetime(2026, 4, 6, 13, 54, tzinfo=UTC),
        config=cfg,
    )
    snapshot = BrokerSnapshot(symbol="SPY", last=658.2, bid=658.1, ask=658.3, volume=2_000_000)
    decision, reasons = explain_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=[
            _bar_at(datetime(2026, 4, 6, 13, 45, tzinfo=UTC), 657.10, 1200),
            _bar_at(datetime(2026, 4, 6, 13, 46, tzinfo=UTC), 657.25, 1250),
            _bar_at(datetime(2026, 4, 6, 13, 47, tzinfo=UTC), 657.45, 1300),
            _bar_at(datetime(2026, 4, 6, 13, 48, tzinfo=UTC), 657.60, 1350),
            _bar_at(datetime(2026, 4, 6, 13, 49, tzinfo=UTC), 657.80, 1400),
            _bar_at(datetime(2026, 4, 6, 13, 50, tzinfo=UTC), 657.95, 1450),
            _bar_at(datetime(2026, 4, 6, 13, 51, tzinfo=UTC), 658.02, 2400),
            _bar_at(datetime(2026, 4, 6, 13, 52, tzinfo=UTC), 658.08, 2500),
            _bar_at(datetime(2026, 4, 6, 13, 53, tzinfo=UTC), 658.14, 2600),
            _bar_at(datetime(2026, 4, 6, 13, 54, tzinfo=UTC), 658.20, 2700),
        ],
        config=cfg,
    )

    assert decision is not None
    assert decision.option_type == "call"
    assert not any(reason.startswith("volume_confirm_failed(") for reason in reasons)


def test_compression_snapshot_without_actionable_flow_is_ineligible():
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        confirmation_bars=2,
        volume_confirm_multiple=1.2,
        breakout_max_distance_pct=0.01,
        late_entry_block_pct=0.02,
        volume_recent_bars=2,
        allow_price_action_fallback=False,
    )
    positioning = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 4, 6, 13, 40, tzinfo=UTC),
        valid_until=datetime(2026, 4, 6, 20, 0, tzinfo=UTC),
        state="compression",
        confidence=0.35,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        support_zones=(
            PriceZone(
                level=655.5,
                strength=0.35,
                score=2.5,
                hit_count=1,
                kind="support",
                dominant_bias="mixed",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=658.0,
                strength=0.35,
                score=2.5,
                hit_count=1,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
    )
    gamma = classify_gamma_regime(
        symbol="SPY",
        price=658.2,
        flip_level=655.0,
        gex_sign="negative",
        gex_magnitude=3.0,
        nearest_wall=650.0,
        as_of=datetime(2026, 4, 6, 13, 54, tzinfo=UTC),
        config=cfg,
    )
    snapshot = BrokerSnapshot(symbol="SPY", last=658.2, bid=658.1, ask=658.3, volume=2_000_000)

    decision, reasons = explain_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=[
            _bar_at(datetime(2026, 4, 6, 13, 45, tzinfo=UTC), 657.10, 900),
            _bar_at(datetime(2026, 4, 6, 13, 46, tzinfo=UTC), 657.25, 950),
            _bar_at(datetime(2026, 4, 6, 13, 47, tzinfo=UTC), 657.45, 1000),
            _bar_at(datetime(2026, 4, 6, 13, 48, tzinfo=UTC), 657.60, 1050),
            _bar_at(datetime(2026, 4, 6, 13, 49, tzinfo=UTC), 657.80, 1100),
            _bar_at(datetime(2026, 4, 6, 13, 50, tzinfo=UTC), 657.95, 1150),
            _bar_at(datetime(2026, 4, 6, 13, 51, tzinfo=UTC), 658.02, 2600),
            _bar_at(datetime(2026, 4, 6, 13, 52, tzinfo=UTC), 658.08, 2700),
            _bar_at(datetime(2026, 4, 6, 13, 53, tzinfo=UTC), 658.14, 2800),
            _bar_at(datetime(2026, 4, 6, 13, 54, tzinfo=UTC), 658.20, 2900),
        ],
        config=cfg,
    )

    assert decision is None
    assert "bullish_state_ineligible=compression" in reasons


def test_compression_without_flow_fires_price_action_fallback():
    """When allow_price_action_fallback=True and gamma=trend, compression + no flow => trade fires."""
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        confirmation_bars=2,
        volume_confirm_multiple=1.2,
        breakout_max_distance_pct=0.01,
        late_entry_block_pct=0.02,
        volume_recent_bars=2,
        allow_price_action_fallback=True,
    )
    positioning = SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 4, 6, 13, 40, tzinfo=UTC),
        valid_until=datetime(2026, 4, 6, 20, 0, tzinfo=UTC),
        state="compression",
        confidence=0.35,
        pressure_score=0.0,
        bullish_flow_score=0.0,
        bearish_flow_score=0.0,
        support_zones=(
            PriceZone(
                level=655.5,
                strength=0.35,
                score=2.5,
                hit_count=1,
                kind="support",
                dominant_bias="mixed",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=658.0,
                strength=0.35,
                score=2.5,
                hit_count=1,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
    )
    gamma = classify_gamma_regime(
        symbol="SPY",
        price=658.2,
        flip_level=655.0,
        gex_sign="negative",
        gex_magnitude=3.0,
        nearest_wall=650.0,
        as_of=datetime(2026, 4, 6, 13, 54, tzinfo=UTC),
        config=cfg,
    )
    snapshot = BrokerSnapshot(symbol="SPY", last=658.2, bid=658.1, ask=658.3, volume=2_000_000)

    decision, reasons = explain_index_entry_trigger(
        positioning=positioning,
        gamma=gamma,
        snapshot=snapshot,
        recent_bars=[
            _bar_at(datetime(2026, 4, 6, 13, 45, tzinfo=UTC), 657.10, 900),
            _bar_at(datetime(2026, 4, 6, 13, 46, tzinfo=UTC), 657.25, 950),
            _bar_at(datetime(2026, 4, 6, 13, 47, tzinfo=UTC), 657.45, 1000),
            _bar_at(datetime(2026, 4, 6, 13, 48, tzinfo=UTC), 657.60, 1050),
            _bar_at(datetime(2026, 4, 6, 13, 49, tzinfo=UTC), 657.80, 1100),
            _bar_at(datetime(2026, 4, 6, 13, 50, tzinfo=UTC), 657.95, 1150),
            _bar_at(datetime(2026, 4, 6, 13, 51, tzinfo=UTC), 658.02, 2600),
            _bar_at(datetime(2026, 4, 6, 13, 52, tzinfo=UTC), 658.08, 2700),
            _bar_at(datetime(2026, 4, 6, 13, 53, tzinfo=UTC), 658.14, 2800),
            _bar_at(datetime(2026, 4, 6, 13, 54, tzinfo=UTC), 658.20, 2900),
        ],
        config=cfg,
    )

    # Fallback fires: price broke above resistance_zone (658.0) with volume surge
    assert (
        decision is not None
    ), f"Expected a trade decision via price-action fallback; reasons={reasons}"


def test_build_gamma_snapshot_from_uw_interpolates_flip_from_strikes():
    snapshot = build_gamma_snapshot_from_uw(
        symbol="SPY",
        greek_rows=[
            {"call_gamma": -12.0, "put_gamma": 2.0},
            {"call_gamma": -11.0, "put_gamma": 2.5},
        ],
        strike_rows=[
            {"strike": 500.0, "call_gamma_oi": -20.0, "put_gamma_oi": 5.0, "price": 510.0},
            {"strike": 510.0, "call_gamma_oi": -5.0, "put_gamma_oi": 1.0, "price": 510.0},
            {"strike": 520.0, "call_gamma_oi": 8.0, "put_gamma_oi": 1.0, "price": 510.0},
        ],
        as_of=datetime(2026, 4, 1, 14, 0, tzinfo=UTC),
    )

    assert snapshot["symbol"] == "SPY"
    assert snapshot["gex_sign"] == "negative"
    assert snapshot["flip_level"] == pytest.approx(513.0769, rel=1e-4)
    assert snapshot["nearest_wall"] == 500.0


@pytest.mark.asyncio
async def test_refresh_gamma_snapshot_from_uw_writes_file(tmp_path: Path):
    class _UwClient:
        async def get_greek_exposure(self, ticker: str, *, timeframe: str | None = None):
            assert timeframe == "2M"
            if ticker == "SPY":
                return [{"call_gamma": -9.0, "put_gamma": 1.0}]
            return [{"call_gamma": 7.0, "put_gamma": 1.0}]

        async def get_spot_exposures_by_strike(self, ticker: str, *, limit: int = 100):
            assert limit == 100
            if ticker == "SPY":
                return [
                    {"strike": 500.0, "call_gamma_oi": -10.0, "put_gamma_oi": 2.0, "price": 510.0},
                    {"strike": 520.0, "call_gamma_oi": 12.0, "put_gamma_oi": 1.0, "price": 510.0},
                ]
            return [
                {"strike": 430.0, "call_gamma_oi": 5.0, "put_gamma_oi": 1.0, "price": 440.0},
                {"strike": 450.0, "call_gamma_oi": -7.0, "put_gamma_oi": 1.0, "price": 440.0},
            ]

    cfg = IndexReactionConfig(
        gamma_provider="file",
        gamma_snapshot_path=str(tmp_path / "gamma_snapshot.json"),
        symbols=("SPY", "QQQ"),
    )

    refreshed = await refresh_gamma_snapshot_from_uw(
        uw_client=_UwClient(),
        symbols=("SPY", "QQQ"),
        config=cfg,
        as_of=datetime(2026, 4, 1, 14, 30, tzinfo=UTC),
    )

    path = Path(refreshed["path"])
    assert path.exists()
    payload = path.read_text(encoding="utf-8")
    assert '"provider": "uw"' in payload
    assert '"SPY"' in payload
    assert '"QQQ"' in payload
