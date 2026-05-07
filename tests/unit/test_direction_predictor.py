"""Tests for engines.index_reaction.direction_predictor.

Covers each individual signal vote function, the combined predictor,
strategy selection from a decision, and thesis-invalidation logic for
the pivot watcher. Includes the 5/6 (bullish/high) and 5/7 (bullish/low
that flipped to bearish) historical scenarios as integration tests.
"""

from __future__ import annotations

import pytest

from engines.index_reaction.direction_predictor import (
    DirectionDecision,
    DirectionPredictorInputs,
    DirectionPredictorWeights,
    _gamma_context_vote,
    _live_trend_vote,
    _morning_bias_vote,
    _premarket_gap_vote,
    _vix_change_vote,
    is_thesis_invalidated,
    predict_direction,
    select_strategy_from_decision,
    serialize_decision,
)

# ---------------------------------------------------------------------------
# Individual signal votes
# ---------------------------------------------------------------------------


def test_morning_bias_vote_bullish_high():
    assert _morning_bias_vote("bullish", "high") == pytest.approx(1.0)


def test_morning_bias_vote_bearish_medium():
    assert _morning_bias_vote("bearish", "medium") == pytest.approx(-0.6)


def test_morning_bias_vote_low_conviction_dampened():
    assert _morning_bias_vote("bullish", "low") == pytest.approx(0.3)


def test_morning_bias_vote_neutral_returns_zero():
    assert _morning_bias_vote("neutral", "high") == 0.0


def test_morning_bias_vote_missing_or_invalid_confidence_zero():
    for conf in (None, "", "missing", "stale", "invalid", "garbage"):
        assert _morning_bias_vote("bullish", conf) == 0.0, f"failed at {conf!r}"


def test_premarket_gap_vote_saturates_at_one_pct():
    assert _premarket_gap_vote(0.012) == pytest.approx(1.0)
    assert _premarket_gap_vote(-0.020) == pytest.approx(-1.0)


def test_premarket_gap_vote_below_threshold_returns_zero():
    """Sub-30bp gap is noise."""
    assert _premarket_gap_vote(0.001) == 0.0
    assert _premarket_gap_vote(-0.0029) == 0.0


def test_premarket_gap_vote_linear_in_band():
    """50bp gap should be partial-vote, not full saturation."""
    # 50bp = 0.005, threshold range [0.003, 0.010] = 0.007 wide
    # fraction = (0.005 - 0.003) / 0.007 ≈ 0.286
    assert _premarket_gap_vote(0.005) == pytest.approx(0.286, abs=0.01)


def test_premarket_gap_vote_handles_none():
    assert _premarket_gap_vote(None) == 0.0


def test_live_trend_vote_full_magnitude():
    assert _live_trend_vote("bullish") == 1.0
    assert _live_trend_vote("bearish") == -1.0
    assert _live_trend_vote("neutral") == 0.0
    assert _live_trend_vote(None) == 0.0


def test_gamma_context_vote_inside_flip_zone_returns_zero():
    """Within 10bp of flip → no signal."""
    assert _gamma_context_vote(0.0005) == 0.0
    assert _gamma_context_vote(-0.0009) == 0.0


def test_gamma_context_vote_saturates_at_50bp():
    assert _gamma_context_vote(0.005) == pytest.approx(1.0)
    assert _gamma_context_vote(-0.010) == pytest.approx(-1.0)


def test_gamma_context_vote_handles_none():
    assert _gamma_context_vote(None) == 0.0


def test_vix_change_vote_inverse_to_market():
    """VIX up = SPY bearish (negative vote)."""
    assert _vix_change_vote(0.05) == pytest.approx(-1.0)
    assert _vix_change_vote(-0.05) == pytest.approx(1.0)


def test_vix_change_vote_below_threshold_zero():
    """Sub-50bp VIX change is noise."""
    assert _vix_change_vote(0.003) == 0.0
    assert _vix_change_vote(-0.004) == 0.0


def test_vix_change_vote_handles_none():
    assert _vix_change_vote(None) == 0.0


# ---------------------------------------------------------------------------
# Combined predictor
# ---------------------------------------------------------------------------


def test_predict_direction_neutral_when_all_signals_missing():
    inputs = DirectionPredictorInputs()
    decision = predict_direction(inputs)
    assert decision.direction == "neutral"
    assert decision.confidence == 0.0
    assert decision.score == 0.0


def test_predict_direction_strong_bullish_signals_align():
    """All five signals point bullish at full magnitude → score = sum of weights = 1.0."""
    inputs = DirectionPredictorInputs(
        morning_direction="bullish",
        morning_confidence="high",
        morning_score=3.0,
        premarket_gap_pct=0.015,
        live_trend="bullish",
        gamma_distance_signed_pct=0.010,
        vix_change_pct=-0.06,
    )
    decision = predict_direction(inputs)
    assert decision.direction == "bullish"
    assert decision.confidence == pytest.approx(1.0, abs=0.01)
    assert decision.score == pytest.approx(1.0, abs=0.01)


def test_predict_direction_5_7_scenario_morning_says_bullish_live_says_bearish():
    """The 2026-05-07 case: morning was bullish/low, but the tape went bearish.

    The predictor should resolve closer to neutral or weak-bearish — definitely
    NOT match the morning's bullish call as-is. This is the structural fix for
    today's failure mode.

    Expected weighted score:
      morning bullish/low: +0.3 * 0.25 = +0.075
      premarket gap +0.0019 (close to threshold): ~0.0
      live_trend bearish: -1.0 * 0.30 = -0.30
      gamma neutral (no flip detected): 0.0
      vix slightly down (~-0.5%): ~0.05 * 0.10 ≈ 0.005

      Total ≈ -0.22 → neutral threshold 0.15 → bearish (just barely)
    """
    inputs = DirectionPredictorInputs(
        morning_direction="bullish",
        morning_confidence="low",
        morning_score=1.13,
        premarket_gap_pct=0.0019,  # very small premarket gap
        live_trend="bearish",  # tape clearly opposing morning
        gamma_distance_signed_pct=None,  # flip uncertain
        vix_change_pct=-0.005,  # VIX slightly down (just at threshold)
    )
    decision = predict_direction(inputs)
    # Morning's bullish/low contribution is overwhelmed by live_trend bearish:
    assert (
        decision.direction == "bearish"
    ), f"expected bearish given live_trend dominance, got {decision.direction} (score={decision.score})"


def test_predict_direction_5_6_scenario_bullish_high_with_aligned_live():
    """The 2026-05-06 case: morning bullish/high (score=3.10), live still
    bullish-ish. Predictor should resolve strongly bullish."""
    inputs = DirectionPredictorInputs(
        morning_direction="bullish",
        morning_confidence="high",
        morning_score=3.10,
        premarket_gap_pct=0.0098,  # premarket SPY +0.98%
        live_trend="neutral",  # live not yet decided
        gamma_distance_signed_pct=None,
        vix_change_pct=None,
    )
    decision = predict_direction(inputs)
    assert decision.direction == "bullish"
    # morning_bias.high (1.0 * 0.25 = 0.25) + premarket_gap (~0.93 * 0.20 = 0.186)
    # = ~0.44, well above neutral threshold
    assert decision.confidence > 0.30


def test_predict_direction_neutral_threshold_correctly_buckets_borderline():
    """Score just above threshold → directional. Just below → neutral."""
    # Single weak signal: live_trend bullish gives 1.0 * 0.30 = 0.30
    # That's > 0.15 threshold → directional
    inputs = DirectionPredictorInputs(live_trend="bullish")
    decision = predict_direction(inputs)
    assert decision.direction == "bullish"
    assert decision.score == pytest.approx(0.30, abs=0.01)

    # Just morning_bias=low → 0.3 * 0.25 = 0.075 < 0.15 → neutral
    inputs = DirectionPredictorInputs(morning_direction="bullish", morning_confidence="low")
    decision = predict_direction(inputs)
    assert decision.direction == "neutral"


def test_predict_direction_drivers_attribute_each_signal():
    inputs = DirectionPredictorInputs(
        morning_direction="bullish",
        morning_confidence="high",
        live_trend="bullish",
    )
    decision = predict_direction(inputs)
    drivers = dict(decision.drivers)
    assert "morning_bias" in drivers
    assert "live_trend" in drivers
    assert drivers["morning_bias"] == pytest.approx(0.25)  # 1.0 * 0.25
    assert drivers["live_trend"] == pytest.approx(0.30)  # 1.0 * 0.30


def test_weights_sum_to_one_in_default():
    w = DirectionPredictorWeights()
    total = w.morning_bias + w.premarket_gap + w.live_trend + w.gamma_context + w.vix_change
    assert total == pytest.approx(
        1.0, abs=1e-6
    ), f"default weights must sum to 1.0 for score to be in [-1, +1]; got {total}"


# ---------------------------------------------------------------------------
# Strategy selection
# ---------------------------------------------------------------------------


def test_select_strategy_high_conviction_bullish_routes_to_bull_put():
    decision = DirectionDecision(direction="bullish", confidence=0.7, score=0.7)
    assert select_strategy_from_decision(decision) == "bull_put_spread"


def test_select_strategy_high_conviction_bearish_routes_to_bear_call():
    decision = DirectionDecision(direction="bearish", confidence=0.65, score=-0.65)
    assert select_strategy_from_decision(decision) == "bear_call_spread"


def test_select_strategy_low_conviction_directional_routes_to_corridor():
    """Below the high_conviction_threshold, default to corridor."""
    decision = DirectionDecision(direction="bullish", confidence=0.30, score=0.30)
    assert select_strategy_from_decision(decision) == "iron_corridor"


def test_select_strategy_neutral_routes_to_corridor():
    decision = DirectionDecision(direction="neutral", confidence=0.10, score=0.05)
    assert select_strategy_from_decision(decision) == "iron_corridor"


# ---------------------------------------------------------------------------
# Pivot / thesis invalidation
# ---------------------------------------------------------------------------


def test_thesis_invalidated_bull_put_pivots_on_bearish_reversal():
    """Holding a bull put spread, market flips to high-conviction bearish → pivot."""
    new_decision = DirectionDecision(direction="bearish", confidence=0.65, score=-0.65)
    assert (
        is_thesis_invalidated(entry_strategy="bull_put_spread", current_decision=new_decision)
        is True
    )


def test_thesis_invalidated_bull_put_does_not_pivot_on_low_conviction_bearish():
    """Bear call below threshold → don't ping-pong out of a winning position."""
    new_decision = DirectionDecision(direction="bearish", confidence=0.30, score=-0.30)
    assert (
        is_thesis_invalidated(entry_strategy="bull_put_spread", current_decision=new_decision)
        is False
    )


def test_thesis_invalidated_bear_call_pivots_on_bullish_reversal():
    new_decision = DirectionDecision(direction="bullish", confidence=0.70, score=0.70)
    assert (
        is_thesis_invalidated(entry_strategy="bear_call_spread", current_decision=new_decision)
        is True
    )


def test_thesis_invalidated_iron_corridor_never_pivots():
    """Corridor uses range_failure_exit; pivot watcher must not double-fire."""
    for d in ("bullish", "bearish"):
        new_decision = DirectionDecision(direction=d, confidence=0.90, score=0.90)
        assert (
            is_thesis_invalidated(entry_strategy="iron_corridor", current_decision=new_decision)
            is False
        ), f"corridor wrongly pivoted on {d}"


def test_thesis_invalidated_neutral_never_pivots():
    """Even on the directional positions, neutral doesn't trigger pivot."""
    new_decision = DirectionDecision(direction="neutral", confidence=0.10, score=0.10)
    assert (
        is_thesis_invalidated(entry_strategy="bull_put_spread", current_decision=new_decision)
        is False
    )
    assert (
        is_thesis_invalidated(entry_strategy="bear_call_spread", current_decision=new_decision)
        is False
    )


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def test_serialize_decision_produces_stable_dict():
    decision = DirectionDecision(
        direction="bullish",
        confidence=0.7,
        score=0.7,
        drivers=(("morning_bias", 0.25), ("live_trend", 0.30)),
    )
    out = serialize_decision(decision)
    assert out["direction"] == "bullish"
    assert out["confidence"] == 0.7
    assert out["score"] == 0.7
    assert out["drivers"] == {"morning_bias": 0.25, "live_trend": 0.30}
