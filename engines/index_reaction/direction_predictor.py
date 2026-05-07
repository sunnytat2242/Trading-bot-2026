"""Multi-signal direction predictor for the index_reaction strategy.

Pure-function predictor that combines five inputs into a single direction call
({bullish, bearish, neutral} + confidence ∈ [0, 1]):

  1. Morning bias artifact (premarket synthesis: gap + news + UW flow)
  2. Premarket gap pattern (SPY/QQQ/IWM average change)
  3. Live trend bias (recent intraday bar momentum)
  4. Gamma context (price vs flip level — directional pressure indicator)
  5. VIX intraday change (rising = fear up = bearish; falling = bullish)

Each signal contributes a vote in [-1, +1] with a fixed weight; weights are
calibration-style not data-fit (we don't have enough labeled data to train).
The combined score determines direction; |score| determines confidence.

Designed as a pure function over an inputs dataclass so it's trivially
testable. The runtime in `IndexReactionRuntime` constructs the inputs from
its existing snapshots and calls `predict_direction(...)`.

Default weights are conservative:
- Morning bias: 0.25 (we know it's noisy from the audit; 5/7 was bullish→bearish)
- Premarket gap: 0.20
- Live trend bias: 0.30 (most adaptive — reflects what's happening NOW)
- Gamma context: 0.15
- VIX change: 0.10

Confidence thresholds (interpretable in `predictor_router_min_confidence`):
- > 0.65: high conviction (route to directional spread, allow pivots)
- 0.30 - 0.65: medium (route to corridor, no pivots)
- < 0.30: low / neutral (corridor, defensive sizing)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class DirectionPredictorWeights:
    """Calibration-style weights. Sum to 1.0."""

    morning_bias: float = 0.25
    premarket_gap: float = 0.20
    live_trend: float = 0.30
    gamma_context: float = 0.15
    vix_change: float = 0.10


@dataclass(frozen=True, slots=True)
class DirectionPredictorInputs:
    """All inputs the predictor needs. None means signal unavailable.

    The predictor downweights missing signals — it doesn't fail-closed but
    confidence drops as we lose visibility.
    """

    # Morning bias artifact: direction in {bullish, bearish, neutral}, score (any sign).
    # Confidence label in {low, medium, high} maps to a magnitude multiplier.
    morning_direction: str | None = None
    morning_confidence: str | None = None  # "low"/"medium"/"high"
    morning_score: float | None = None  # signed, can be any magnitude

    # Premarket: avg change across SPY/QQQ/IWM in the last hour before open
    # (or whatever interval the morning_bias artifact already computed).
    premarket_gap_pct: float | None = None  # e.g. +0.012 = +1.2%

    # Live trend bias from `IndexReactionRuntime._live_trend_bias`:
    # "bullish"/"bearish"/"neutral" based on recent intraday bars.
    live_trend: str | None = None

    # Gamma context: distance from flip level as fraction of price, signed.
    # Positive = price above flip (bullish dealer pressure).
    # Negative = price below flip (bearish dealer pressure).
    # None when flip level isn't available.
    gamma_distance_signed_pct: float | None = None

    # VIX intraday change as fraction (e.g. -0.03 = VIX down 3% today).
    # Falling VIX = fear receding = bullish for SPY.
    vix_change_pct: float | None = None


@dataclass(frozen=True, slots=True)
class DirectionDecision:
    direction: str  # "bullish" / "bearish" / "neutral"
    confidence: float  # 0.0 - 1.0
    score: float  # signed, ~[-1, +1]
    drivers: tuple[tuple[str, float], ...] = field(default_factory=tuple)
    """Per-signal contributions for telemetry/debugging:
       e.g. (("morning_bias", +0.25), ("live_trend", -0.15), ...)"""


_CONFIDENCE_TO_MULTIPLIER = {
    "high": 1.0,
    "medium": 0.6,
    "low": 0.3,
    "missing": 0.0,
    "stale": 0.0,
    "invalid": 0.0,
    "": 0.0,
    None: 0.0,
}


def _morning_bias_vote(
    direction: str | None,
    confidence: str | None,
) -> float:
    if direction not in {"bullish", "bearish"}:
        return 0.0
    base = 1.0 if direction == "bullish" else -1.0
    multiplier = _CONFIDENCE_TO_MULTIPLIER.get(str(confidence or "").strip().lower(), 0.0)
    return base * multiplier


def _premarket_gap_vote(gap_pct: float | None) -> float:
    """Map premarket gap to vote:
    - >= +0.5%: bullish (+1)
    - <= -0.5%: bearish (-1)
    - linear in between, with full saturation at ±1% gap
    """
    if gap_pct is None:
        return 0.0
    full_threshold = 0.010  # ±1% saturates the vote
    half_threshold = 0.003  # below 30bp doesn't vote at all
    abs_gap = abs(gap_pct)
    if abs_gap < half_threshold:
        return 0.0
    sign = 1.0 if gap_pct > 0 else -1.0
    if abs_gap >= full_threshold:
        return sign
    # Linear in [half_threshold, full_threshold]
    fraction = (abs_gap - half_threshold) / (full_threshold - half_threshold)
    return sign * fraction


def _live_trend_vote(live_trend: str | None) -> float:
    """Live trend bias is binary: bullish / bearish / neutral. Treated as a
    full-magnitude vote because it reflects what's happening *now*."""
    if live_trend == "bullish":
        return 1.0
    if live_trend == "bearish":
        return -1.0
    return 0.0


def _gamma_context_vote(gamma_distance_signed_pct: float | None) -> float:
    """Gamma context is a softer signal — dealer positioning indicates
    pressure, not certain direction. Saturates at ±0.5% from flip."""
    if gamma_distance_signed_pct is None:
        return 0.0
    saturation = 0.005  # 50bp from flip is fully directional
    if abs(gamma_distance_signed_pct) <= 0.001:
        # Within 10bp of flip — too close to call, near-zero contribution
        return 0.0
    if gamma_distance_signed_pct >= saturation:
        return 1.0
    if gamma_distance_signed_pct <= -saturation:
        return -1.0
    return gamma_distance_signed_pct / saturation


def _vix_change_vote(vix_change_pct: float | None) -> float:
    """Falling VIX = bullish; rising VIX = bearish.
    Saturates at ±5% intraday move (which is large for VIX intraday).
    """
    if vix_change_pct is None:
        return 0.0
    full_threshold = 0.05  # ±5% intraday VIX move saturates
    if abs(vix_change_pct) < 0.005:  # below 0.5% is noise
        return 0.0
    sign = -1.0 if vix_change_pct > 0 else 1.0  # inverse: VIX up → SPY bearish
    fraction = min(abs(vix_change_pct) / full_threshold, 1.0)
    return sign * fraction


def predict_direction(
    inputs: DirectionPredictorInputs,
    weights: DirectionPredictorWeights | None = None,
    *,
    neutral_threshold: float = 0.15,
) -> DirectionDecision:
    """Combine signals into a single direction decision.

    `neutral_threshold` is the absolute score below which we report neutral.
    Default 0.15 means roughly "two weak signals must agree" before we'd
    take a directional call. Weighted signals each have unit max magnitude;
    the combined score lives in [-1, +1] (sum of weights = 1.0).
    """
    w = weights or DirectionPredictorWeights()

    votes: list[tuple[str, float, float]] = [
        (
            "morning_bias",
            w.morning_bias,
            _morning_bias_vote(inputs.morning_direction, inputs.morning_confidence),
        ),
        ("premarket_gap", w.premarket_gap, _premarket_gap_vote(inputs.premarket_gap_pct)),
        ("live_trend", w.live_trend, _live_trend_vote(inputs.live_trend)),
        (
            "gamma_context",
            w.gamma_context,
            _gamma_context_vote(inputs.gamma_distance_signed_pct),
        ),
        ("vix_change", w.vix_change, _vix_change_vote(inputs.vix_change_pct)),
    ]

    score = sum(weight * vote for _name, weight, vote in votes)
    drivers = tuple((name, round(weight * vote, 4)) for name, weight, vote in votes)

    if score > neutral_threshold:
        direction = "bullish"
    elif score < -neutral_threshold:
        direction = "bearish"
    else:
        direction = "neutral"

    confidence = round(min(abs(score), 1.0), 4)

    return DirectionDecision(
        direction=direction,
        confidence=confidence,
        score=round(score, 4),
        drivers=drivers,
    )


def select_strategy_from_decision(
    decision: DirectionDecision,
    *,
    high_conviction_threshold: float = 0.50,
) -> str:
    """Map a direction decision to a strategy name.

    Returns one of:
        "bull_put_spread"  — bullish + high conviction
        "bear_call_spread" — bearish + high conviction
        "iron_corridor"    — neutral or low-conviction directional

    The threshold separates "directional spread territory" from "corridor
    territory." Below the threshold we default to the lower-variance
    corridor strategy that doesn't require directional accuracy.
    """
    if decision.direction == "bullish" and decision.confidence >= high_conviction_threshold:
        return "bull_put_spread"
    if decision.direction == "bearish" and decision.confidence >= high_conviction_threshold:
        return "bear_call_spread"
    return "iron_corridor"


def is_thesis_invalidated(
    *,
    entry_strategy: str,
    current_decision: DirectionDecision,
    pivot_threshold: float = 0.50,
) -> bool:
    """True if the current direction call materially contradicts the
    strategy we're holding.

    Used by the pivot watcher to decide whether to close an open position
    early (before the standard 1.5x stop). Conservative by design:
    pivot_threshold matches the entry threshold so we only pivot when the
    market has flipped to a CONFIDENT opposing call.

    - Holding bull_put_spread (we bet bullish): pivot if direction == bearish
      AND confidence >= pivot_threshold
    - Holding bear_call_spread (we bet bearish): pivot if direction == bullish
      AND confidence >= pivot_threshold
    - Holding iron_corridor (we bet neutral): pivot if direction is now
      directional with conviction (handled by existing range_failure_exit
      path; this function returns False for corridor to avoid double-firing)
    """
    if entry_strategy == "bull_put_spread":
        return (
            current_decision.direction == "bearish"
            and current_decision.confidence >= pivot_threshold
        )
    if entry_strategy == "bear_call_spread":
        return (
            current_decision.direction == "bullish"
            and current_decision.confidence >= pivot_threshold
        )
    return False


def serialize_decision(decision: DirectionDecision) -> dict[str, Any]:
    """Compact dict for logging/CSV. Stable schema."""
    return {
        "direction": decision.direction,
        "confidence": decision.confidence,
        "score": decision.score,
        "drivers": dict(decision.drivers),
    }
