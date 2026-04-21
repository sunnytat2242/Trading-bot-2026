from __future__ import annotations

from datetime import UTC, date, datetime

from config.settings import IndexReactionConfig
from data.brokers.base import OptionContract, OptionSnapshot
from engine.range_trend_regime import RangeTrendRegimeSnapshot
from engines.index_reaction.models import GammaRegimeSnapshot, PriceZone, SessionPositioningSnapshot
from engines.index_reaction.range_premium_engine import (
    evaluate_range_premium_trade,
    qualify_range_session,
)


def _positioning_snapshot(*, state: str = "compression") -> SessionPositioningSnapshot:
    return SessionPositioningSnapshot(
        symbol="SPY",
        created_at=datetime(2026, 4, 21, 15, 0, tzinfo=UTC),
        valid_until=datetime(2026, 4, 21, 20, 0, tzinfo=UTC),
        state=state,
        confidence=0.84,
        pressure_score=0.0,
        bullish_flow_score=6.0,
        bearish_flow_score=5.9,
        support_zones=(
            PriceZone(
                level=508.0,
                strength=0.82,
                score=5.0,
                hit_count=3,
                kind="support",
                dominant_bias="mixed",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=512.0,
                strength=0.80,
                score=4.9,
                hit_count=3,
                kind="resistance",
                dominant_bias="mixed",
            ),
        ),
    )


def _gamma_snapshot(*, regime: str = "range", gex_sign: str = "positive") -> GammaRegimeSnapshot:
    return GammaRegimeSnapshot(
        symbol="SPY",
        as_of=datetime(2026, 4, 21, 15, 5, tzinfo=UTC),
        flip_level=509.5,
        price=510.0,
        distance_from_flip_pct=0.001,
        gex_sign=gex_sign,
        gex_magnitude=2.8,
        nearest_wall=512.5,
        nearest_wall_distance_pct=0.004,
        regime=regime,
        confidence=0.78,
        provider="file",
    )


def _session_regime(*, regime: str = "range", range_low: float = 508.0, range_high: float = 512.0):
    return RangeTrendRegimeSnapshot(
        regime=regime,
        range_high=range_high,
        range_low=range_low,
        atr_ratio=0.72 if regime == "range" else 1.25,
        ma_slope=0.0001 if regime == "range" else 0.004,
        support_touches=4 if regime == "range" else 1,
        resistance_touches=4 if regime == "range" else 1,
        structure_flat=regime == "range",
        vol_compressed=regime == "range",
        is_trending=regime == "trend",
        breakout_up=regime == "trend",
        breakout_down=False,
        bar_count=30,
    )


def _snapshot(
    *,
    strike: float,
    right: str,
    bid: float,
    ask: float,
    delta: float,
    volume: int = 500,
    open_interest: int = 1500,
) -> OptionSnapshot:
    contract = OptionContract(
        underlying="SPY",
        contract_id=f"SPY260421{right}{int(strike * 1000):08d}",
        expiry=date(2026, 4, 21),
        strike=strike,
        right=right,
    )
    return OptionSnapshot(
        contract=contract,
        timestamp=datetime(2026, 4, 21, 15, 10, tzinfo=UTC),
        bid=bid,
        ask=ask,
        last=round((bid + ask) / 2.0, 2),
        volume=volume,
        open_interest=open_interest,
        delta=delta,
        gamma=0.02,
        theta=-0.04,
        vega=0.08,
        iv=0.18,
    )


def _clean_chain() -> list[OptionSnapshot]:
    return [
        _snapshot(strike=505.0, right="P", bid=0.90, ask=1.00, delta=-0.18),
        _snapshot(strike=500.0, right="P", bid=0.25, ask=0.30, delta=-0.08),
        _snapshot(strike=515.0, right="C", bid=0.95, ask=1.05, delta=0.19),
        _snapshot(strike=520.0, right="C", bid=0.20, ask=0.25, delta=0.07),
    ]


def _cfg(**overrides) -> IndexReactionConfig:
    defaults = dict(
        range_premium_enabled=True,
        range_premium_paper_only=True,
        range_premium_allowed_symbols=("SPY", "QQQ"),
        range_premium_min_confidence=0.70,
        range_premium_max_breakout_risk=0.35,
        range_premium_min_credit=0.30,
        range_premium_min_credit_to_width_ratio=0.20,
        range_premium_max_spread_width=5.0,
        range_premium_max_bid_ask_width=0.25,
        range_premium_min_open_interest=200,
        range_premium_min_volume=50,
        range_premium_max_position_risk=1000.0,
        range_premium_latest_entry_time="14:30",
        range_premium_require_positive_gamma_for_range=True,
        range_premium_reject_if_gamma_unstable=True,
        range_premium_max_short_delta_abs=0.30,
    )
    defaults.update(overrides)
    return IndexReactionConfig(**defaults)


def test_qualifies_clean_range_session():
    result = qualify_range_session(
        symbol="SPY",
        price=510.0,
        positioning=_positioning_snapshot(),
        session_regime=_session_regime(),
        gamma=_gamma_snapshot(),
        now_utc=datetime(2026, 4, 21, 17, 30, tzinfo=UTC),
        config=_cfg(),
    )

    assert result.range_qualified is True
    assert result.range_confidence >= 0.70
    assert result.range_lower_bound == 508.0
    assert result.range_upper_bound == 512.0


def test_rejects_trend_session():
    result = qualify_range_session(
        symbol="SPY",
        price=510.0,
        positioning=_positioning_snapshot(),
        session_regime=_session_regime(regime="trend"),
        gamma=_gamma_snapshot(),
        now_utc=datetime(2026, 4, 21, 17, 30, tzinfo=UTC),
        config=_cfg(),
    )

    assert result.range_qualified is False
    assert result.range_reject_reason == "session_not_range"


def test_rejects_negative_or_unstable_gamma():
    negative = qualify_range_session(
        symbol="SPY",
        price=510.0,
        positioning=_positioning_snapshot(),
        session_regime=_session_regime(),
        gamma=_gamma_snapshot(regime="range", gex_sign="negative"),
        now_utc=datetime(2026, 4, 21, 17, 30, tzinfo=UTC),
        config=_cfg(),
    )
    unstable = qualify_range_session(
        symbol="SPY",
        price=510.0,
        positioning=_positioning_snapshot(),
        session_regime=_session_regime(),
        gamma=_gamma_snapshot(regime="unstable"),
        now_utc=datetime(2026, 4, 21, 17, 30, tzinfo=UTC),
        config=_cfg(),
    )

    assert negative.range_reject_reason == "gamma_not_range_friendly"
    assert unstable.range_reject_reason == "gamma_unstable"


def test_rejects_when_spot_too_close_to_range_edge():
    result = qualify_range_session(
        symbol="SPY",
        price=511.8,
        positioning=_positioning_snapshot(),
        session_regime=_session_regime(range_low=508.0, range_high=512.0),
        gamma=_gamma_snapshot(),
        now_utc=datetime(2026, 4, 21, 17, 30, tzinfo=UTC),
        config=_cfg(range_premium_min_distance_from_bounds_pct=0.002),
    )

    assert result.range_qualified is False
    assert result.range_reject_reason == "spot_too_close_to_upper_bound"


def test_selects_valid_iron_condor_when_clean_strikes_exist():
    evaluation = evaluate_range_premium_trade(
        symbol="SPY",
        price=510.0,
        positioning=_positioning_snapshot(),
        session_regime=_session_regime(),
        gamma=_gamma_snapshot(),
        raw_chain=_clean_chain(),
        now_utc=datetime(2026, 4, 21, 17, 30, tzinfo=UTC),
        config=_cfg(),
    )

    assert evaluation.qualified is True
    assert evaluation.structure_type == "iron_condor"
    assert evaluation.candidate is not None
    assert evaluation.plan is not None
    assert evaluation.paper_only is True


def test_rejects_when_only_bad_liquidity_exists():
    illiquid_chain = [
        _snapshot(
            strike=505.0, right="P", bid=0.90, ask=1.40, delta=-0.18, volume=5, open_interest=10
        ),
        _snapshot(
            strike=500.0, right="P", bid=0.25, ask=0.70, delta=-0.08, volume=5, open_interest=10
        ),
        _snapshot(
            strike=515.0, right="C", bid=0.95, ask=1.50, delta=0.19, volume=5, open_interest=10
        ),
        _snapshot(
            strike=520.0, right="C", bid=0.20, ask=0.80, delta=0.07, volume=5, open_interest=10
        ),
    ]
    evaluation = evaluate_range_premium_trade(
        symbol="SPY",
        price=510.0,
        positioning=_positioning_snapshot(),
        session_regime=_session_regime(),
        gamma=_gamma_snapshot(),
        raw_chain=illiquid_chain,
        now_utc=datetime(2026, 4, 21, 17, 30, tzinfo=UTC),
        config=_cfg(),
    )

    assert evaluation.qualified is False
    assert evaluation.reject_reason == "liquidity_below_min"


def test_respects_config_flags():
    disabled = evaluate_range_premium_trade(
        symbol="SPY",
        price=510.0,
        positioning=_positioning_snapshot(),
        session_regime=_session_regime(),
        gamma=_gamma_snapshot(),
        raw_chain=_clean_chain(),
        now_utc=datetime(2026, 4, 21, 17, 30, tzinfo=UTC),
        config=_cfg(range_premium_enabled=False),
    )
    blocked_symbol = evaluate_range_premium_trade(
        symbol="IWM",
        price=210.0,
        positioning=_positioning_snapshot(),
        session_regime=_session_regime(),
        gamma=_gamma_snapshot(),
        raw_chain=_clean_chain(),
        now_utc=datetime(2026, 4, 21, 17, 30, tzinfo=UTC),
        config=_cfg(),
    )

    assert disabled.reject_reason == "range_premium_disabled"
    assert blocked_symbol.reject_reason == "symbol_not_allowed"
