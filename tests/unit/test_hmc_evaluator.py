"""
Unit tests for engine.hmc_evaluator.HMCEvaluator.

The High-Momentum Continuation (HMC) admission lane sits inside the freshness
gate. When a candidate fails the standard 4-bar freshness check AND the
existing RV-bypass paths, the HMC evaluator may still admit it if it presents
an extreme volume signature with intraday alignment, structural integrity,
and adequate liquidity.

Each test maps to a numbered invariant in
docs/hmc_admission_lane_implementation_rules_2026-04-28.md (I1-I12).
Test names encode the invariant they prove.
"""

from __future__ import annotations

import pytest

from config.settings import FreshnessGateConfig
from core.models import OptionType
from engine.hmc_evaluator import HMCContext, HMCEvaluator

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _enabled_cfg(**overrides) -> FreshnessGateConfig:
    """FreshnessGateConfig with HMC enabled and shadow_mode disabled by default.

    Tests that need shadow_mode=True or enabled=False override explicitly.
    """
    base = {
        "high_momentum_continuation_enabled": True,
        "high_momentum_continuation_shadow_mode": False,
        "high_momentum_continuation_max_bars_since_event": 10,
        "high_momentum_continuation_volume_ratio_min": 8.0,
        "high_momentum_continuation_extreme_volume_ratio_min": 25.0,
        "high_momentum_continuation_intraday_alignment_min": 0.001,
        "high_momentum_continuation_live_break_distance_floor": -0.05,
        "high_momentum_continuation_size_multiplier": 0.5,
        "high_momentum_continuation_max_concurrent": 2,
        "high_momentum_continuation_max_per_session": 3,
        "high_momentum_continuation_min_adv20": 50_000_000.0,
    }
    base.update(overrides)
    return FreshnessGateConfig(**base)


def _qualifying_call_ctx(**overrides) -> HMCContext:
    """A context that should admit at Tier-1 by default."""
    base = {
        "ticker": "AMD",
        "option_type": OptionType.CALL,
        "volume_ratio": 12.0,  # > tier1 (8.0)
        "intraday_chg": 0.005,  # > alignment_min (0.001), CALL = positive
        "live_break_distance": -0.01,  # > floor (-0.05), within envelope
        "bars_since_event": 6,  # < max (10)
        "avg_vol_20": 100_000_000.0,  # > min_adv20 (50M)
        "is_index_etf": False,
        "is_reversal_trade": False,
        "flow_qualified": False,
        "session_regime_label": "chop",
        "open_hmc_count": 0,
        "session_hmc_count": 0,
    }
    base.update(overrides)
    return HMCContext(**base)


def _qualifying_put_ctx(**overrides) -> HMCContext:
    base = {
        "ticker": "SOXS",
        "option_type": OptionType.PUT,
        "volume_ratio": 67.0,  # >> tier2
        "intraday_chg": -0.003,  # PUT = negative, > alignment magnitude
        "live_break_distance": -0.01,  # within envelope
        "bars_since_event": 5,
        "avg_vol_20": 100_000_000.0,
        "is_index_etf": False,
        "is_reversal_trade": False,
        "flow_qualified": False,
        "session_regime_label": "chop",
        "open_hmc_count": 0,
        "session_hmc_count": 0,
    }
    base.update(overrides)
    return HMCContext(**base)


# ---------------------------------------------------------------------------
# Reproduction tests (today's rejected candidates should now admit)
# ---------------------------------------------------------------------------


def test_hmc_admits_soxl_class_25x_rv_call_late_continuation():
    """SOXL was rejected on 04-27 with 67x avg RV, +2.2% EOD. HMC should admit."""
    cfg = _enabled_cfg()
    ctx = _qualifying_call_ctx(
        ticker="SOXL",
        volume_ratio=67.0,
        intraday_chg=0.008,
        live_break_distance=-0.005,
        bars_since_event=6,
    )
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is True
    assert decision.tier == "tier2"
    assert "hmc_admit" in decision.reason


def test_hmc_admits_amd_class_10x_rv_call_late_continuation():
    """AMD was rejected on 04-27 with avg RV ~65x. Tier-1 (≥8.0) should admit."""
    cfg = _enabled_cfg()
    ctx = _qualifying_call_ctx(volume_ratio=10.0)  # exactly above tier-1 threshold
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is True
    assert decision.tier == "tier1"


def test_hmc_admits_soxs_class_67x_rv_put_late_breakdown():
    cfg = _enabled_cfg()
    ctx = _qualifying_put_ctx()
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is True
    assert decision.tier == "tier2"


# ---------------------------------------------------------------------------
# Guard-rail tests (one per invariant)
# ---------------------------------------------------------------------------


def test_hmc_disabled_flag_blocks_all_admissions():
    """I1 / I2: enabled=False → never admit, never tier-qualify."""
    cfg = _enabled_cfg(high_momentum_continuation_enabled=False)
    decision = HMCEvaluator(cfg).evaluate(_qualifying_call_ctx())

    assert decision.admit is False
    assert decision.tier is None
    assert decision.reason == "hmc_disabled"


def test_hmc_below_tier1_volume_rejects():
    """I3: volume_ratio below Tier-1 threshold → reject."""
    cfg = _enabled_cfg()
    ctx = _qualifying_call_ctx(volume_ratio=7.9)  # below tier1 (8.0)
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is False
    assert decision.tier is None
    assert "volume" in decision.reason.lower() or "rv" in decision.reason.lower()


def test_hmc_no_intraday_alignment_rejects():
    """I3: intraday move not aligned with thesis direction → reject.

    For CALL, intraday must be >= alignment_min (positive).
    For PUT, intraday must be <= -alignment_min (negative).
    """
    cfg = _enabled_cfg()

    # CALL with intraday near zero (not aligned positive enough)
    call_ctx = _qualifying_call_ctx(intraday_chg=0.0005)  # below 0.001 alignment_min
    call_decision = HMCEvaluator(cfg).evaluate(call_ctx)
    assert call_decision.admit is False
    assert "intraday" in call_decision.reason.lower()

    # PUT with intraday positive (wrong direction)
    put_ctx = _qualifying_put_ctx(intraday_chg=0.005)  # positive — wrong way for PUT
    put_decision = HMCEvaluator(cfg).evaluate(put_ctx)
    assert put_decision.admit is False
    assert "intraday" in put_decision.reason.lower()


def test_hmc_below_min_adv20_rejects():
    """I3: ADV20 below min_adv20 liquidity floor → reject."""
    cfg = _enabled_cfg()
    ctx = _qualifying_call_ctx(avg_vol_20=10_000_000.0)  # below 50M floor
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is False
    assert "adv20" in decision.reason.lower() or "liquidity" in decision.reason.lower()


def test_hmc_index_etf_tier1_volume_rejects_tier2_admits():
    """I4: Index ETFs require Tier-2; Tier-1 alone does not qualify."""
    cfg = _enabled_cfg()

    # Index ETF (SPY), Tier-1 RV → reject
    spy_tier1 = _qualifying_call_ctx(
        ticker="SPY", is_index_etf=True, volume_ratio=10.0
    )  # tier1 (≥8.0) but below tier2 (25.0)
    decision_t1 = HMCEvaluator(cfg).evaluate(spy_tier1)
    assert decision_t1.admit is False
    assert decision_t1.tier is None
    assert "index" in decision_t1.reason.lower() or "tier2" in decision_t1.reason.lower()

    # Index ETF, Tier-2 RV → admit
    spy_tier2 = _qualifying_call_ctx(ticker="SPY", is_index_etf=True, volume_ratio=30.0)
    decision_t2 = HMCEvaluator(cfg).evaluate(spy_tier2)
    assert decision_t2.admit is True
    assert decision_t2.tier == "tier2"


def test_hmc_reversal_trade_skips_evaluator():
    """I5: reversal trades are never admitted by HMC."""
    cfg = _enabled_cfg()
    ctx = _qualifying_call_ctx(is_reversal_trade=True)
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is False
    assert decision.tier is None
    assert "reversal" in decision.reason.lower()


def test_hmc_concurrent_cap_blocks_new_admission():
    """I8: open_hmc_count >= max_concurrent → reject."""
    cfg = _enabled_cfg(high_momentum_continuation_max_concurrent=2)
    ctx = _qualifying_call_ctx(open_hmc_count=2)  # exactly at cap
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is False
    assert "concurrent" in decision.reason.lower() or "cap" in decision.reason.lower()


def test_hmc_per_session_cap_blocks_new_admission():
    """I8: session_hmc_count >= max_per_session → reject."""
    cfg = _enabled_cfg(high_momentum_continuation_max_per_session=3)
    ctx = _qualifying_call_ctx(session_hmc_count=3)
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is False
    assert "session" in decision.reason.lower() or "per_session" in decision.reason.lower()


def test_hmc_stale_event_ceiling_rejects():
    """I9: bars_since_event > max_bars_since_event → reject."""
    cfg = _enabled_cfg(high_momentum_continuation_max_bars_since_event=10)
    ctx = _qualifying_call_ctx(bars_since_event=11)
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is False
    assert "stale" in decision.reason.lower() or "bars" in decision.reason.lower()


def test_hmc_break_distance_below_floor_rejects():
    """I3: live_break_distance below floor → reject (deep recovery, not late-continuation)."""
    cfg = _enabled_cfg()
    ctx = _qualifying_call_ctx(live_break_distance=-0.07)  # below -0.05 floor
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is False
    assert "break" in decision.reason.lower() or "distance" in decision.reason.lower()


def test_hmc_shadow_mode_records_but_does_not_admit_live():
    """I10: shadow_mode=True → admit=False, but tier is set and reason indicates shadow."""
    cfg = _enabled_cfg(high_momentum_continuation_shadow_mode=True)
    ctx = _qualifying_call_ctx(volume_ratio=12.0)  # qualifies tier1
    decision = HMCEvaluator(cfg).evaluate(ctx)

    # Shadow: live admit is suppressed but the qualification was recognized
    assert decision.admit is False
    assert (
        decision.tier == "tier1"
    )  # tier still set so telemetry can record what would have admitted
    assert "shadow" in decision.reason.lower()


def test_hmc_telemetry_populated_on_every_decision():
    """I11: every decision returns a populated telemetry dict.

    The CSV writer is wired at the call site (scan_cycle); the evaluator's
    job is to ensure the dict has the required keys.
    """
    cfg = _enabled_cfg()
    decisions = [
        HMCEvaluator(cfg).evaluate(_qualifying_call_ctx()),  # admit
        HMCEvaluator(cfg).evaluate(_qualifying_call_ctx(volume_ratio=1.0)),  # tier-fail
        HMCEvaluator(cfg).evaluate(_qualifying_call_ctx(is_reversal_trade=True)),  # reversal
        HMCEvaluator(_enabled_cfg(high_momentum_continuation_enabled=False)).evaluate(
            _qualifying_call_ctx()
        ),  # disabled
    ]
    required_keys = {
        "decision",
        "tier",
        "reason",
        "ticker",
        "side",
        "volume_ratio",
        "intraday_chg",
        "live_break_distance",
        "bars_since_event",
        "session_regime",
        "flow_qualified",
    }
    for d in decisions:
        assert required_keys.issubset(set(d.telemetry.keys())), (
            f"telemetry missing keys: {required_keys - set(d.telemetry.keys())}; "
            f"reason={d.reason}"
        )


def test_hmc_missing_context_fails_closed():
    """I12: required field missing → reject with insufficient_context reason."""
    cfg = _enabled_cfg()
    # Dataclass requires all fields, so simulate missing data via sentinel values
    # that the evaluator should treat as missing (e.g., spot price ≤ 0 not relevant
    # here; we use the contract that volume_ratio < 0 is invalid).
    ctx = _qualifying_call_ctx(volume_ratio=-1.0)  # invalid sentinel
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is False
    assert "insufficient" in decision.reason.lower() or "invalid" in decision.reason.lower()


# ---------------------------------------------------------------------------
# Boundary tests
# ---------------------------------------------------------------------------


def test_hmc_volume_ratio_at_tier1_threshold_admits():
    """Boundary: RV exactly at tier-1 threshold admits (>= comparison)."""
    cfg = _enabled_cfg(high_momentum_continuation_volume_ratio_min=8.0)
    ctx = _qualifying_call_ctx(volume_ratio=8.0)
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is True
    assert decision.tier == "tier1"


def test_hmc_volume_ratio_just_below_tier1_rejects():
    """Boundary: RV below tier-1 threshold rejects."""
    cfg = _enabled_cfg(high_momentum_continuation_volume_ratio_min=8.0)
    ctx = _qualifying_call_ctx(volume_ratio=7.99)
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is False


def test_hmc_volume_ratio_at_tier2_threshold_promotes_to_tier2():
    """Boundary: RV at tier-2 threshold sets tier='tier2' (not tier1)."""
    cfg = _enabled_cfg(high_momentum_continuation_extreme_volume_ratio_min=25.0)
    ctx = _qualifying_call_ctx(volume_ratio=25.0)
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is True
    assert decision.tier == "tier2"


def test_hmc_bars_since_event_at_ceiling_admits():
    """Boundary: bars_since_event == max admits (> rejects)."""
    cfg = _enabled_cfg(high_momentum_continuation_max_bars_since_event=10)
    ctx = _qualifying_call_ctx(bars_since_event=10)
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is True


def test_hmc_break_distance_at_floor_admits():
    """Boundary: live_break_distance == floor admits (> rejects)."""
    cfg = _enabled_cfg(high_momentum_continuation_live_break_distance_floor=-0.05)
    ctx = _qualifying_call_ctx(live_break_distance=-0.05)
    decision = HMCEvaluator(cfg).evaluate(ctx)

    assert decision.admit is True


# ---------------------------------------------------------------------------
# Decision dataclass shape
# ---------------------------------------------------------------------------


def test_hmc_decision_dataclass_is_frozen():
    """HMCDecision is immutable to prevent downstream mutation of telemetry."""
    cfg = _enabled_cfg()
    decision = HMCEvaluator(cfg).evaluate(_qualifying_call_ctx())

    with pytest.raises((AttributeError, TypeError, Exception)):
        # frozen=True dataclass raises on field mutation
        decision.admit = False  # type: ignore[misc]


def test_hmc_decision_admit_implies_tier_set():
    """Invariant: admit=True ⇒ tier is not None."""
    cfg = _enabled_cfg()
    decision = HMCEvaluator(cfg).evaluate(_qualifying_call_ctx())

    if decision.admit:
        assert decision.tier in {"tier1", "tier2"}
