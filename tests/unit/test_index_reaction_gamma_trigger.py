from __future__ import annotations

from datetime import UTC, datetime, timedelta

from config.settings import IndexReactionConfig
from data.brokers.base import BrokerBar, BrokerSnapshot
from engines.index_reaction.gamma_regime import classify_gamma_regime
from engines.index_reaction.models import PriceZone, SessionPositioningSnapshot
from engines.index_reaction.trigger_engine import evaluate_index_entry_trigger


def _bar(close: float, volume: int, minutes_ago: int) -> BrokerBar:
    ts = datetime.now(UTC) - timedelta(minutes=minutes_ago)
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


def test_evaluate_index_entry_trigger_returns_call_entry():
    cfg = IndexReactionConfig(
        allow_trading_without_gamma=False,
        confirmation_bars=2,
        volume_confirm_multiple=1.5,
        breakout_max_distance_pct=0.01,
        late_entry_block_pct=0.02,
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
