from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from engines.index_reaction.corridor_engine import (
    IndexCorridorPolicy,
    build_index_iron_corridor_plan,
    build_iron_corridor_candidate,
    diagnose_iron_corridor_candidate_failure,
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


def test_diagnose_iron_corridor_candidate_failure_reports_credit_floor_shortfall():
    plan = build_index_iron_corridor_plan(
        symbol="SPY",
        price=710.23,
        positioning=SessionPositioningSnapshot(
            symbol="SPY",
            created_at=datetime(2026, 4, 22, 17, 11, tzinfo=UTC),
            valid_until=datetime(2026, 4, 22, 20, 0, tzinfo=UTC),
            state="compression",
            confidence=0.55,
            pressure_score=0.0,
            bullish_flow_score=6.0,
            bearish_flow_score=6.0,
            support_zones=(
                PriceZone(
                    level=707.18,
                    strength=0.8,
                    score=5.0,
                    hit_count=3,
                    kind="support",
                    dominant_bias="bullish",
                ),
            ),
            resistance_zones=(
                PriceZone(
                    level=712.67,
                    strength=0.82,
                    score=5.1,
                    hit_count=3,
                    kind="resistance",
                    dominant_bias="bearish",
                ),
            ),
        ),
        gamma=GammaRegimeSnapshot(
            symbol="SPY",
            as_of=datetime(2026, 4, 22, 17, 11, tzinfo=UTC),
            flip_level=709.0,
            price=710.23,
            distance_from_flip_pct=0.001,
            gex_sign="positive",
            gex_magnitude=3.0,
            nearest_wall=713.0,
            nearest_wall_distance_pct=0.004,
            regime="range",
            confidence=0.55,
            provider="file",
        ),
        as_of=datetime(2026, 4, 22, 17, 11, tzinfo=UTC),
        policy=IndexCorridorPolicy(
            execution_symbol="SPY",
            wing_width_points=5.0,
            min_credit=0.25,
        ),
    )[0]

    assert plan is not None

    chain = [
        OptionChainQuote(
            option_symbol="SPY260422P00707000",
            right="PUT",
            strike=707.0,
            expiry=date(2026, 4, 22),
            bid=0.20,
            ask=0.21,
            delta=-0.20,
        ),
        OptionChainQuote(
            option_symbol="SPY260422P00702000",
            right="PUT",
            strike=702.0,
            expiry=date(2026, 4, 22),
            bid=0.06,
            ask=0.07,
            delta=-0.15,
        ),
        OptionChainQuote(
            option_symbol="SPY260422C00713000",
            right="CALL",
            strike=713.0,
            expiry=date(2026, 4, 22),
            bid=0.03,
            ask=0.04,
            delta=0.20,
        ),
        OptionChainQuote(
            option_symbol="SPY260422C00714000",
            right="CALL",
            strike=714.0,
            expiry=date(2026, 4, 22),
            bid=0.05,
            ask=0.06,
            delta=0.18,
        ),
        OptionChainQuote(
            option_symbol="SPY260422C00718000",
            right="CALL",
            strike=718.0,
            expiry=date(2026, 4, 22),
            bid=0.03,
            ask=0.04,
            delta=0.12,
        ),
        OptionChainQuote(
            option_symbol="SPY260422C00719000",
            right="CALL",
            strike=719.0,
            expiry=date(2026, 4, 22),
            bid=0.03,
            ask=0.04,
            delta=0.10,
        ),
    ]

    diag = diagnose_iron_corridor_candidate_failure(
        plan=plan,
        chain=chain,
        snapshot_time=datetime(2026, 4, 22, 17, 11, tzinfo=UTC),
        policy=IndexCorridorPolicy(
            execution_symbol="SPY",
            wing_width_points=5.0,
            min_credit=0.25,
        ),
    )

    assert diag["reason"] == "all candidate corridors below credit floor"
    assert diag["combos_considered"] > 0
    assert diag["combos_above_credit_floor"] == 0
    assert diag["best_credit"] == pytest.approx(0.14)


def test_build_iron_corridor_candidate_prefers_better_balanced_neutral_structure():
    plan = build_index_iron_corridor_plan(
        symbol="SPY",
        price=710.0,
        positioning=SessionPositioningSnapshot(
            symbol="SPY",
            created_at=datetime(2026, 4, 13, 13, 30, tzinfo=UTC),
            valid_until=datetime(2026, 4, 13, 20, 0, tzinfo=UTC),
            state="compression",
            confidence=0.70,
            pressure_score=0.0,
            bullish_flow_score=5.5,
            bearish_flow_score=5.4,
            support_zones=(
                PriceZone(
                    level=700.0,
                    strength=0.82,
                    score=5.0,
                    hit_count=3,
                    kind="support",
                    dominant_bias="bullish",
                ),
            ),
            resistance_zones=(
                PriceZone(
                    level=710.0,
                    strength=0.81,
                    score=5.0,
                    hit_count=3,
                    kind="resistance",
                    dominant_bias="bearish",
                ),
            ),
        ),
        gamma=GammaRegimeSnapshot(
            symbol="SPY",
            as_of=datetime(2026, 4, 13, 13, 30, tzinfo=UTC),
            flip_level=709.5,
            price=710.0,
            distance_from_flip_pct=0.0007,
            gex_sign="positive",
            gex_magnitude=2.5,
            nearest_wall=712.0,
            nearest_wall_distance_pct=0.0028,
            regime="range",
            confidence=0.60,
            provider="file",
        ),
        as_of=datetime(2026, 4, 13, 13, 30, tzinfo=UTC),
        policy=IndexCorridorPolicy(
            execution_symbol="SPY",
            wing_width_points=5.0,
            min_credit=0.25,
            min_neutral_side_credit_share=0.20,
        ),
    )[0]

    assert plan is not None
    assert plan.directional_bias == "neutral"

    chain = [
        _chain_quote(right="PUT", strike=700.0, bid=0.14, ask=0.15),
        _chain_quote(right="PUT", strike=699.0, bid=0.34, ask=0.35),
        _chain_quote(right="PUT", strike=695.0, bid=0.06, ask=0.07),
        _chain_quote(right="PUT", strike=694.0, bid=0.09, ask=0.10),
        _chain_quote(right="CALL", strike=712.0, bid=0.72, ask=0.73),
        _chain_quote(right="CALL", strike=713.0, bid=0.40, ask=0.41),
        _chain_quote(right="CALL", strike=717.0, bid=0.07, ask=0.08),
        _chain_quote(right="CALL", strike=718.0, bid=0.04, ask=0.05),
    ]

    candidate = build_iron_corridor_candidate(
        plan=plan,
        chain=chain,
        snapshot_time=datetime(2026, 4, 13, 13, 30, tzinfo=UTC),
        policy=IndexCorridorPolicy(
            execution_symbol="SPY",
            wing_width_points=5.0,
            min_credit=0.25,
            min_neutral_side_credit_share=0.20,
        ),
    )

    short_put = next(leg for leg in candidate.legs if leg.leg_id == "short_put")
    short_call = next(leg for leg in candidate.legs if leg.leg_id == "short_call")
    long_put = next(leg for leg in candidate.legs if leg.leg_id == "long_put")
    long_call = next(leg for leg in candidate.legs if leg.leg_id == "long_call")
    put_credit = short_put.bid - long_put.ask
    call_credit = short_call.bid - long_call.ask

    assert short_put.strike == pytest.approx(699.0)
    assert short_call.strike == pytest.approx(712.0)
    assert candidate.entry_net_credit == pytest.approx(0.88)
    assert (put_credit / candidate.entry_net_credit) >= 0.20 - 1e-6
    assert (call_credit / candidate.entry_net_credit) <= 0.80 + 1e-6


def test_build_iron_corridor_candidate_rejects_one_sided_neutral_credit_profile():
    plan = build_index_iron_corridor_plan(
        symbol="SPY",
        price=710.0,
        positioning=SessionPositioningSnapshot(
            symbol="SPY",
            created_at=datetime(2026, 4, 13, 13, 30, tzinfo=UTC),
            valid_until=datetime(2026, 4, 13, 20, 0, tzinfo=UTC),
            state="compression",
            confidence=0.68,
            pressure_score=0.0,
            bullish_flow_score=5.3,
            bearish_flow_score=5.3,
            support_zones=(
                PriceZone(
                    level=700.0,
                    strength=0.80,
                    score=5.0,
                    hit_count=3,
                    kind="support",
                    dominant_bias="bullish",
                ),
            ),
            resistance_zones=(
                PriceZone(
                    level=710.0,
                    strength=0.80,
                    score=5.0,
                    hit_count=3,
                    kind="resistance",
                    dominant_bias="bearish",
                ),
            ),
        ),
        gamma=GammaRegimeSnapshot(
            symbol="SPY",
            as_of=datetime(2026, 4, 13, 13, 30, tzinfo=UTC),
            flip_level=709.5,
            price=710.0,
            distance_from_flip_pct=0.0007,
            gex_sign="positive",
            gex_magnitude=2.5,
            nearest_wall=712.0,
            nearest_wall_distance_pct=0.0028,
            regime="range",
            confidence=0.60,
            provider="file",
        ),
        as_of=datetime(2026, 4, 13, 13, 30, tzinfo=UTC),
        policy=IndexCorridorPolicy(
            execution_symbol="SPY",
            wing_width_points=5.0,
            min_credit=0.25,
            min_neutral_side_credit_share=0.20,
        ),
    )[0]

    assert plan is not None

    chain = [
        _chain_quote(right="PUT", strike=700.0, bid=0.14, ask=0.15),
        _chain_quote(right="PUT", strike=695.0, bid=0.06, ask=0.07),
        _chain_quote(right="CALL", strike=712.0, bid=0.72, ask=0.73),
        _chain_quote(right="CALL", strike=717.0, bid=0.07, ask=0.08),
    ]

    with pytest.raises(
        ValueError,
        match="no balanced neutral iron corridor found outside projected range",
    ):
        build_iron_corridor_candidate(
            plan=plan,
            chain=chain,
            snapshot_time=datetime(2026, 4, 13, 13, 30, tzinfo=UTC),
            policy=IndexCorridorPolicy(
                execution_symbol="SPY",
                wing_width_points=5.0,
                min_credit=0.25,
                min_neutral_side_credit_share=0.20,
            ),
        )

    diag = diagnose_iron_corridor_candidate_failure(
        plan=plan,
        chain=chain,
        snapshot_time=datetime(2026, 4, 13, 13, 30, tzinfo=UTC),
        policy=IndexCorridorPolicy(
            execution_symbol="SPY",
            wing_width_points=5.0,
            min_credit=0.25,
            min_neutral_side_credit_share=0.20,
        ),
    )

    assert diag["reason"] == "all neutral candidate corridors too one-sided"
    assert diag["combos_above_credit_floor"] == 1
    assert diag["combos_meeting_balance_rule"] == 0


# Reproduces the 2026-05-04 SPY corridor: spot 720.50, projected range
# 719.05–721.47, gamma=trend, neutral bias. The pre-fix builder picked
# short_put 719 / short_call 722 (each $1.50 from spot) and the trade
# stopped out for -$1,425 within ~90 minutes. With min_short_strike_buffer_points=1.5
# the builder should skip 719/722 and pick the next pair (718/723 here)
# which sits 2.5 points from spot on each side.
def _spy_chain_quote_0504(*, right: str, strike: float, bid: float, ask: float) -> OptionChainQuote:
    return OptionChainQuote(
        option_symbol=f"SPY260504{right[0]}{int(strike * 1000):08d}",
        right=right,
        strike=strike,
        expiry=date(2026, 5, 4),
        bid=bid,
        ask=ask,
        delta=0.20 if right == "CALL" else -0.20,
    )


def _spy_chain_2026_05_04() -> list[OptionChainQuote]:
    return [
        # short_put candidates (≤ projected lower_bound 721)
        _spy_chain_quote_0504(right="PUT", strike=721.0, bid=0.95, ask=1.00),
        _spy_chain_quote_0504(right="PUT", strike=720.0, bid=0.70, ask=0.74),
        _spy_chain_quote_0504(right="PUT", strike=719.0, bid=0.55, ask=0.58),
        _spy_chain_quote_0504(right="PUT", strike=718.0, bid=0.40, ask=0.43),
        _spy_chain_quote_0504(right="PUT", strike=717.0, bid=0.28, ask=0.31),
        _spy_chain_quote_0504(right="PUT", strike=715.0, bid=0.15, ask=0.18),
        _spy_chain_quote_0504(right="PUT", strike=713.0, bid=0.07, ask=0.09),
        # long_put wings 5 pts below each short_put
        _spy_chain_quote_0504(right="PUT", strike=716.0, bid=0.20, ask=0.22),
        _spy_chain_quote_0504(right="PUT", strike=714.0, bid=0.10, ask=0.12),
        _spy_chain_quote_0504(right="PUT", strike=712.0, bid=0.05, ask=0.07),
        # short_call candidates (≥ projected upper_bound 721 — keep 722 in range)
        _spy_chain_quote_0504(right="CALL", strike=722.0, bid=0.44, ask=0.47),
        _spy_chain_quote_0504(right="CALL", strike=723.0, bid=0.30, ask=0.33),
        _spy_chain_quote_0504(right="CALL", strike=724.0, bid=0.20, ask=0.23),
        _spy_chain_quote_0504(right="CALL", strike=725.0, bid=0.13, ask=0.15),
        _spy_chain_quote_0504(right="CALL", strike=727.0, bid=0.05, ask=0.07),
        _spy_chain_quote_0504(right="CALL", strike=728.0, bid=0.03, ask=0.05),
        _spy_chain_quote_0504(right="CALL", strike=730.0, bid=0.02, ask=0.04),
    ]


def _spy_corridor_plan_2026_05_04(
    *,
    policy: IndexCorridorPolicy,
):
    # support/resistance both within $1 of spot — reproduces the live
    # 2026-05-04 case where the projected range collapses to ±1.21pt around
    # spot (the min_buffer_pct floor × trend_width_scale).
    return build_index_iron_corridor_plan(
        symbol="SPY",
        price=720.50,
        positioning=SessionPositioningSnapshot(
            symbol="SPY",
            created_at=datetime(2026, 5, 4, 12, 53, tzinfo=UTC),
            valid_until=datetime(2026, 5, 4, 20, 0, tzinfo=UTC),
            state="compression",
            confidence=0.55,
            pressure_score=0.0,
            bullish_flow_score=4.0,
            bearish_flow_score=4.0,
            support_zones=(
                PriceZone(
                    level=719.85,
                    strength=0.78,
                    score=4.5,
                    hit_count=2,
                    kind="support",
                    dominant_bias="neutral",
                ),
            ),
            resistance_zones=(
                PriceZone(
                    level=720.65,
                    strength=0.78,
                    score=4.5,
                    hit_count=2,
                    kind="resistance",
                    dominant_bias="neutral",
                ),
            ),
        ),
        gamma=GammaRegimeSnapshot(
            symbol="SPY",
            as_of=datetime(2026, 5, 4, 12, 53, tzinfo=UTC),
            flip_level=720.0,
            price=720.50,
            distance_from_flip_pct=0.0007,
            gex_sign="negative",
            gex_magnitude=2.0,
            nearest_wall=722.0,
            nearest_wall_distance_pct=0.002,
            regime="trend",
            confidence=0.56,
            provider="file",
        ),
        as_of=datetime(2026, 5, 4, 12, 53, tzinfo=UTC),
        policy=policy,
    )[0]


def test_build_iron_corridor_candidate_rejects_strikes_inside_min_short_buffer():
    """2026-05-04 SPY repro: with a 1.6-pt buffer floor, the builder must skip
    the 719/722 pair (each $1.50 from spot) and select wider strikes."""
    policy = IndexCorridorPolicy(
        execution_symbol="SPY",
        wing_width_points=5.0,
        min_credit=0.25,
        min_short_strike_buffer_points=1.6,
    )
    plan = _spy_corridor_plan_2026_05_04(policy=policy)
    assert plan is not None

    candidate = build_iron_corridor_candidate(
        plan=plan,
        chain=_spy_chain_2026_05_04(),
        snapshot_time=datetime(2026, 5, 4, 12, 53, tzinfo=UTC),
        policy=policy,
    )

    short_put = next(leg for leg in candidate.legs if leg.leg_id == "short_put")
    short_call = next(leg for leg in candidate.legs if leg.leg_id == "short_call")
    assert (plan.price - short_put.strike) >= 1.6
    assert (short_call.strike - plan.price) >= 1.6
    # The 1.5-pt-buffer 719/722 pair must be rejected; the builder selects a
    # wider pair that scores lower but stays outside the buffer band.
    assert short_put.strike <= 718.0 or short_call.strike >= 723.0


def test_build_iron_corridor_candidate_buffer_zero_keeps_legacy_behavior():
    """A zero buffer must not change strike selection vs the pre-fix builder."""
    policy = IndexCorridorPolicy(
        execution_symbol="SPY",
        wing_width_points=5.0,
        min_credit=0.25,
        min_short_strike_buffer_points=0.0,
    )
    plan = _spy_corridor_plan_2026_05_04(policy=policy)
    assert plan is not None

    candidate = build_iron_corridor_candidate(
        plan=plan,
        chain=_spy_chain_2026_05_04(),
        snapshot_time=datetime(2026, 5, 4, 12, 53, tzinfo=UTC),
        policy=policy,
    )

    short_put = next(leg for leg in candidate.legs if leg.leg_id == "short_put")
    short_call = next(leg for leg in candidate.legs if leg.leg_id == "short_call")
    # Without the buffer, the builder selects the May-4-style 719/722 pair —
    # i.e. each short sits exactly at the 1.5-pt boundary, the threshold a
    # higher buffer would reject.
    assert short_put.strike == 719.0
    assert short_call.strike == 722.0
    closest_buffer = min(plan.price - short_put.strike, short_call.strike - plan.price)
    assert closest_buffer == pytest.approx(1.5)


def test_diagnose_iron_corridor_candidate_failure_reports_short_buffer_rejections():
    """Diagnostic must explain that the buffer gate rejected every combo."""
    # Tighter buffer that no chain candidate satisfies.
    policy = IndexCorridorPolicy(
        execution_symbol="SPY",
        wing_width_points=5.0,
        min_credit=0.25,
        min_short_strike_buffer_points=15.0,
    )
    plan = _spy_corridor_plan_2026_05_04(policy=policy)
    assert plan is not None

    diag = diagnose_iron_corridor_candidate_failure(
        plan=plan,
        chain=_spy_chain_2026_05_04(),
        snapshot_time=datetime(2026, 5, 4, 12, 53, tzinfo=UTC),
        policy=policy,
    )

    assert diag["short_buffer_rejections"] > 0
    assert diag["combos_considered"] == 0
    assert diag["min_short_strike_buffer_points"] == pytest.approx(15.0)
    assert diag["reason"] == "all short strikes within minimum spot buffer"
