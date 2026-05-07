"""Tests for the high-conviction directional alignment branch in the corridor
bias guard.

Reproduces the 2026-05-06 SPY corridor failure mode: morning artifact reported
bullish/high (score=3.1), corridor was built 50/50 (put_share=0.50, call_share=
0.50), the existing bias_guard branches passed it through, SPY rallied and the
trade lost -$713. Counterpart trade on 2026-05-05 — bullish/high (score=2.44)
with put_share=0.6379 (correctly tilted) — must continue to pass.
"""

from __future__ import annotations

from engines.index_reaction.runtime import _high_conviction_alignment_block_reason

_THRESHOLD = 0.55  # corridor_directional_max_opposing_side_credit_share default


def test_block_balanced_bullish_high_conviction():
    """The 2026-05-06 case: bullish/high morning, 50/50 split → BLOCK."""
    reason = _high_conviction_alignment_block_reason(
        enabled=True,
        morning_direction="bullish",
        morning_confidence="high",
        live_bias="neutral",
        put_share=0.50,
        call_share=0.50,
        aligned_share_floor=_THRESHOLD,
    )
    assert reason == "unaligned_corridor_against_high_conviction_bullish_bias"


def test_pass_aligned_bullish_high_conviction():
    """The 2026-05-05 case: bullish/high morning, put_share=0.638 → PASS.

    The aligned tilt (puts > 0.55) means the corridor reflects the morning
    thesis; the gate must not reject this construction.
    """
    reason = _high_conviction_alignment_block_reason(
        enabled=True,
        morning_direction="bullish",
        morning_confidence="high",
        live_bias="neutral",
        put_share=0.6379,
        call_share=0.3621,
        aligned_share_floor=_THRESHOLD,
    )
    assert reason is None


def test_block_balanced_bearish_high_conviction():
    """Symmetric case: bearish/high morning with 50/50 split → BLOCK."""
    reason = _high_conviction_alignment_block_reason(
        enabled=True,
        morning_direction="bearish",
        morning_confidence="high",
        live_bias="neutral",
        put_share=0.50,
        call_share=0.50,
        aligned_share_floor=_THRESHOLD,
    )
    assert reason == "unaligned_corridor_against_high_conviction_bearish_bias"


def test_pass_aligned_bearish_high_conviction():
    """Symmetric pass: bearish/high morning, call_share>=0.55 → PASS."""
    reason = _high_conviction_alignment_block_reason(
        enabled=True,
        morning_direction="bearish",
        morning_confidence="high",
        live_bias="neutral",
        put_share=0.30,
        call_share=0.70,
        aligned_share_floor=_THRESHOLD,
    )
    assert reason is None


def test_pass_when_confidence_below_high():
    """4/30 11:53 case: bullish/low + 50/50 → PASS (this rule does not fire)."""
    for conf in ("low", "medium", "missing", "stale", ""):
        reason = _high_conviction_alignment_block_reason(
            enabled=True,
            morning_direction="bullish",
            morning_confidence=conf,
            live_bias="neutral",
            put_share=0.4875,
            call_share=0.5125,
            aligned_share_floor=_THRESHOLD,
        )
        assert reason is None, f"unexpected block at confidence={conf!r}"


def test_pass_when_morning_neutral():
    """Neutral morning never trips this rule, regardless of corridor balance."""
    reason = _high_conviction_alignment_block_reason(
        enabled=True,
        morning_direction="neutral",
        morning_confidence="high",
        live_bias="neutral",
        put_share=0.50,
        call_share=0.50,
        aligned_share_floor=_THRESHOLD,
    )
    assert reason is None


def test_pass_when_live_trend_opposes_morning():
    """Bullish-high morning but bearish live trend: this rule defers.

    The opposing case is already covered by the existing
    `call_heavy_corridor_against_bullish_bias` check (which fires on the live
    bearish leg). This rule should not double-fire and reject a corridor that
    happens to lean toward the live (opposing) trend.
    """
    reason = _high_conviction_alignment_block_reason(
        enabled=True,
        morning_direction="bullish",
        morning_confidence="high",
        live_bias="bearish",
        put_share=0.40,
        call_share=0.60,
        aligned_share_floor=_THRESHOLD,
    )
    assert reason is None


def test_disabled_flag_short_circuits():
    """`enabled=False` returns None even on the canonical 5/6 inputs."""
    reason = _high_conviction_alignment_block_reason(
        enabled=False,
        morning_direction="bullish",
        morning_confidence="high",
        live_bias="neutral",
        put_share=0.50,
        call_share=0.50,
        aligned_share_floor=_THRESHOLD,
    )
    assert reason is None


def test_threshold_boundary_inclusive_floor():
    """A put_share of exactly 0.55 passes (>=, not >).

    Threshold reuse: `aligned_share_floor` mirrors the existing
    `corridor_directional_max_opposing_side_credit_share=0.55`. The opposed
    check uses `> 0.55` — by symmetry, the aligned floor is `< 0.55` (i.e.
    exactly 0.55 passes).
    """
    reason = _high_conviction_alignment_block_reason(
        enabled=True,
        morning_direction="bullish",
        morning_confidence="high",
        live_bias="neutral",
        put_share=0.55,
        call_share=0.45,
        aligned_share_floor=_THRESHOLD,
    )
    assert reason is None
