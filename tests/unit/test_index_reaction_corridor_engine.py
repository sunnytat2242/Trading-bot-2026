from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from engines.index_reaction.corridor_engine import (
    IndexCorridorPolicy,
    build_index_iron_corridor_plan,
    build_iron_corridor_candidate,
    explain_index_corridor_range,
)
from engines.index_reaction.models import GammaRegimeSnapshot, PriceZone, SessionPositioningSnapshot
from engines.zero_dte.models import OptionChainQuote


def _positioning_snapshot(*, state: str = "bullish_pressure") -> SessionPositioningSnapshot:
    return SessionPositioningSnapshot(
        symbol="SPX",
        created_at=datetime(2026, 4, 13, 14, 0, tzinfo=UTC),
        valid_until=datetime(2026, 4, 13, 20, 0, tzinfo=UTC),
        state=state,
        confidence=0.82,
        pressure_score=5.5
        if state == "bullish_pressure"
        else -5.5
        if state == "bearish_pressure"
        else 0.5,
        bullish_flow_score=8.0 if state != "bearish_pressure" else 2.0,
        bearish_flow_score=2.0 if state != "bearish_pressure" else 8.0,
        support_zones=(
            PriceZone(
                level=4985.0,
                strength=0.88,
                score=6.2,
                hit_count=3,
                kind="support",
                dominant_bias="bullish",
            ),
        ),
        resistance_zones=(
            PriceZone(
                level=5030.0,
                strength=0.84,
                score=5.9,
                hit_count=3,
                kind="resistance",
                dominant_bias="bullish" if state != "bearish_pressure" else "bearish",
            ),
        ),
        market_tide_bias="bullish_alignment"
        if state != "bearish_pressure"
        else "bearish_alignment",
    )


def _gamma_snapshot(*, regime: str = "trend", price: float = 5005.0) -> GammaRegimeSnapshot:
    return GammaRegimeSnapshot(
        symbol="SPX",
        as_of=datetime(2026, 4, 13, 14, 1, tzinfo=UTC),
        flip_level=4998.0,
        price=price,
        distance_from_flip_pct=0.0014,
        gex_sign="negative",
        gex_magnitude=2.4,
        nearest_wall=5035.0,
        nearest_wall_distance_pct=0.006,
        regime=regime,
        confidence=0.79,
        provider="file",
    )


def _chain_quote(*, right: str, strike: float, bid: float, ask: float) -> OptionChainQuote:
    return OptionChainQuote(
        option_symbol=f"SPXW260413{right[0]}{int(strike * 1000):08d}",
        right=right,
        strike=strike,
        expiry=date(2026, 4, 13),
        bid=bid,
        ask=ask,
        delta=0.20 if right == "CALL" else -0.20,
    )


def test_explain_index_corridor_range_builds_bullish_skewed_spx_range():
    estimate, reasons = explain_index_corridor_range(
        symbol="SPX",
        price=5005.0,
        positioning=_positioning_snapshot(state="bullish_pressure"),
        gamma=_gamma_snapshot(regime="trend", price=5005.0),
        as_of=datetime(2026, 4, 13, 14, 5, tzinfo=UTC),
        policy=IndexCorridorPolicy(execution_symbol="SPX", wing_width_points=20.0),
    )

    assert estimate is not None
    assert estimate.directional_bias == "bullish"
    assert estimate.lower_bound < estimate.price < estimate.upper_bound
    assert estimate.upside_buffer > estimate.downside_buffer
    assert estimate.support_reference == pytest.approx(4985.0)
    assert estimate.resistance_reference == pytest.approx(5030.0)
    assert estimate.confidence > 0.65
    assert "gamma_regime=trend" in reasons


def test_explain_index_corridor_range_blocks_unstable_gamma_regime():
    estimate, reasons = explain_index_corridor_range(
        symbol="SPX",
        price=5005.0,
        positioning=_positioning_snapshot(state="compression"),
        gamma=_gamma_snapshot(regime="unstable", price=5005.0),
        as_of=datetime(2026, 4, 13, 14, 5, tzinfo=UTC),
    )

    assert estimate is None
    assert reasons == ["gamma_regime=unstable"]


def test_build_iron_corridor_candidate_uses_projected_bounds_for_short_strikes():
    plan, reasons = build_index_iron_corridor_plan(
        symbol="SPX",
        price=5005.0,
        positioning=_positioning_snapshot(state="bullish_pressure"),
        gamma=_gamma_snapshot(regime="trend", price=5005.0),
        as_of=datetime(2026, 4, 13, 14, 5, tzinfo=UTC),
        policy=IndexCorridorPolicy(
            execution_symbol="SPX",
            wing_width_points=15.0,
            min_credit=1.0,
        ),
    )

    assert plan is not None
    assert "directional_bias=bullish" in reasons

    chain = [
        _chain_quote(right="PUT", strike=4995.0, bid=4.60, ask=4.90),
        _chain_quote(right="PUT", strike=4985.0, bid=3.90, ask=4.10),
        _chain_quote(right="PUT", strike=4970.0, bid=2.30, ask=2.50),
        _chain_quote(right="PUT", strike=4955.0, bid=1.10, ask=1.20),
        _chain_quote(right="CALL", strike=5025.0, bid=4.50, ask=4.80),
        _chain_quote(right="CALL", strike=5035.0, bid=3.70, ask=3.90),
        _chain_quote(right="CALL", strike=5050.0, bid=2.40, ask=2.60),
        _chain_quote(right="CALL", strike=5065.0, bid=1.20, ask=1.35),
    ]

    candidate = build_iron_corridor_candidate(
        plan=plan,
        chain=chain,
        snapshot_time=datetime(2026, 4, 13, 14, 5, tzinfo=UTC),
    )

    short_put = next(leg for leg in candidate.legs if leg.leg_id == "short_put")
    short_call = next(leg for leg in candidate.legs if leg.leg_id == "short_call")
    long_put = next(leg for leg in candidate.legs if leg.leg_id == "long_put")
    long_call = next(leg for leg in candidate.legs if leg.leg_id == "long_call")

    assert short_put.strike <= plan.lower_bound
    assert short_call.strike >= plan.upper_bound
    assert long_put.strike < short_put.strike
    assert long_call.strike > short_call.strike
    assert candidate.entry_net_credit >= plan.target_credit_floor
    assert "short_strikes_outside_projected_range" in candidate.reason_codes


def test_build_index_iron_corridor_plan_can_scale_spy_levels_to_spx_execution_space():
    plan, _ = build_index_iron_corridor_plan(
        symbol="SPY",
        price=500.5,
        positioning=SessionPositioningSnapshot(
            symbol="SPY",
            created_at=datetime(2026, 4, 13, 14, 0, tzinfo=UTC),
            valid_until=datetime(2026, 4, 13, 20, 0, tzinfo=UTC),
            state="compression",
            confidence=0.76,
            pressure_score=0.0,
            bullish_flow_score=6.0,
            bearish_flow_score=5.8,
            support_zones=(
                PriceZone(
                    level=498.5,
                    strength=0.80,
                    score=5.0,
                    hit_count=3,
                    kind="support",
                    dominant_bias="bullish",
                ),
            ),
            resistance_zones=(
                PriceZone(
                    level=503.0,
                    strength=0.82,
                    score=5.1,
                    hit_count=3,
                    kind="resistance",
                    dominant_bias="bearish",
                ),
            ),
        ),
        gamma=_gamma_snapshot(regime="trend", price=500.5),
        as_of=datetime(2026, 4, 13, 14, 5, tzinfo=UTC),
        policy=IndexCorridorPolicy(
            execution_symbol="SPX",
            execution_price_multiplier=10.0,
            wing_width_points=20.0,
            min_credit=1.0,
        ),
    )

    assert plan is not None
    assert plan.execution_symbol == "SPX"
    assert plan.price > 5000.0
    assert plan.lower_bound > 4900.0
    assert plan.upper_bound > plan.lower_bound
    assert plan.support_reference == pytest.approx(4985.0)
    assert plan.resistance_reference == pytest.approx(5030.0)
