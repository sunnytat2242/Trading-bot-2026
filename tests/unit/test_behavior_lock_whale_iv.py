"""Phase 1 behavior-lock tests — whale engine reversal flow, normal whale filter flow,
reversal-vs-normal branch semantics, and IV/HV contract rejection.

These tests exist to catch semantic drift during refactoring.  They deliberately
assert structured outputs (allow, reason, score_adjust, trade_score, verdict,
confidence, context fields) rather than just booleans.

Coverage targets not already exercised by existing test files:
  * Exact trade_score formula output for aligned CALL flow
  * All four WhaleFilterResult fields for contradictory PUT flow
  * WhaleEngine.evaluate_signal() reversal-bypass branch
  * WhaleEngine.evaluate_signal() normal-trade branch
  * Missing-optional-source context proceeds to a verdict (not blocked)
  * Missing-core-source context returns incomplete_reversal_whale_data
  * Full structured context assertions for confirm/veto verdicts
  * _iv_is_too_expensive() helper: threshold lock, boundary, hv_zero bypass
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

from config.settings import settings
from engine.scan_cycle import _MAX_IV_OVER_HV, _iv_is_too_expensive
from engine.whale_engine import whale_engine
from engines.options.models import (
    DirectionDecision,
    FilterThresholds,
    MarketBias,
    ReversalInfo,
)
from strategy.whale_filter import evaluate_whale_filter

# ---------------------------------------------------------------------------
# Shared helpers (self-contained in this file — no cross-test-file imports)
# ---------------------------------------------------------------------------


def _valid_whale_data(**overrides) -> dict[str, object]:
    """Baseline whale-data row that passes every is_valid_flow() check."""
    data: dict[str, object] = {
        "ncp_net": 30_000_000.0,  # > 25M → contributes to strong_flow
        "npp_zscore": 1.8,  # > 1.5 → with ncp_net > threshold → strong_flow
        "uwd_direction": "bullish",
        "flow_structure": "one_sided",
        "volume": 1_500,
        "open_interest": 1_000,  # vol 1500 > oi 1000 × 1.2 = 1200 → opening signal
        "side": "ask",
        "is_multileg": False,
    }
    data.update(overrides)
    return data


def _reversal_decision(bias: MarketBias) -> DirectionDecision:
    reversal_type = "bounce" if bias == MarketBias.BULLISH else "fade"
    structural_bias = MarketBias.BEARISH if bias == MarketBias.BULLISH else MarketBias.BULLISH
    return DirectionDecision(
        bias=bias,
        confidence=0.82,
        reasons=["intraday conflict"],
        intraday_conflict=True,
        structural_bias=structural_bias,
        reversal_info=ReversalInfo(reversal_type=reversal_type, strength=0.82, signals=["spy"]),
        vix_level=19.4,
    )


def _tide_rows(*net_premiums: float) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index, net_premium in enumerate(net_premiums, start=1):
        rows.append(
            {
                "net_call_premium": max(net_premium, 0.0),
                "net_put_premium": min(net_premium, 0.0),
                "timestamp": f"2026-03-30T09:{index:02d}:00Z",
            }
        )
    return rows


def _greek_rows(pairs: list[tuple[float, float]]) -> list[dict[str, object]]:
    return [
        {
            "call_gamma": gamma if gamma > 0 else 0.0,
            "put_gamma": gamma if gamma < 0 else 0.0,
            "call_charm": charm if charm > 0 else 0.0,
            "put_charm": charm if charm < 0 else 0.0,
        }
        for gamma, charm in pairs
    ]


def _strike_rows(
    pairs: list[tuple[float, float]],
    *,
    price: float = 100.0,
) -> list[dict[str, object]]:
    return [
        {
            "price": price,
            "strike": price + (i - 1) * 1.0,
            "call_gamma_oi": g if g > 0 else 0.0,
            "put_gamma_oi": g if g < 0 else 0.0,
            "call_charm_oi": c if c > 0 else 0.0,
            "put_charm_oi": c if c < 0 else 0.0,
        }
        for i, (g, c) in enumerate(pairs)
    ]


@contextmanager
def _reversal_settings(**overrides):
    originals = {k: getattr(settings.whale_engine, k) for k in overrides}
    for k, v in overrides.items():
        setattr(settings.whale_engine, k, v)
    try:
        yield
    finally:
        for k, v in originals.items():
            setattr(settings.whale_engine, k, v)


def _all_bullish_context() -> dict[str, object]:
    return {
        "market_tide": _tide_rows(4_000_000.0, 5_000_000.0),
        "spy_tide": _tide_rows(2_000_000.0, 2_200_000.0),
        "qqq_tide": _tide_rows(1_000_000.0, 1_100_000.0),
        "spx_greek": _greek_rows([(8.0, 6.0), (10.0, 7.0)]),
        "spy_greek": _greek_rows([(5.0, 4.0), (6.0, 5.0)]),
        "qqq_greek": _greek_rows([(3.0, 2.0), (4.0, 3.0)]),
        "spx_strike": _strike_rows([(4.0, 3.0), (5.0, 4.0), (3.0, 2.0)]),
        "spy_strike": _strike_rows([(2.0, 1.5), (3.0, 2.0), (2.5, 1.8)]),
    }


def _all_bearish_context() -> dict[str, object]:
    return {
        "market_tide": _tide_rows(-4_000_000.0, -5_000_000.0),
        "spy_tide": _tide_rows(-2_000_000.0, -2_300_000.0),
        "qqq_tide": _tide_rows(-1_500_000.0, -1_600_000.0),
        "spx_greek": _greek_rows([(-8.0, -6.0), (-10.0, -7.0)]),
        "spy_greek": _greek_rows([(-5.0, -4.0), (-6.0, -5.0)]),
        "qqq_greek": _greek_rows([(-3.0, -2.0), (-4.0, -3.0)]),
        "spx_strike": _strike_rows([(-4.0, -3.0), (-5.0, -4.0), (-3.0, -2.0)]),
        "spy_strike": _strike_rows([(-2.0, -1.5), (-3.0, -2.0), (-2.5, -1.8)]),
    }


_LOOSE_REVERSAL_SETTINGS = dict(
    enabled=True,
    reversal_strictness_mode="loose",
    reversal_confidence_enabled=True,
    reversal_min_tide_alignment_votes=2,
    reversal_required_tide_samples=2,
    reversal_tide_min_directional_share=0.10,
    reversal_exposure_significance_ratio=0.75,
)


# ===========================================================================
# Section 1: Whale filter — locked structured output
# ===========================================================================


def test_call_aligned_bullish_flow_exact_trade_score():
    """CALL + bullish uwd + strong one-sided flow: lock all four result fields.

    trade_score formula walk-through (npp_zscore=1.8, bullish, one_sided, strong):
      base          = 20
      zscore term   = min(30, round((1.8-0.8) * 18)) = 18
      one_sided     = +10
      aligned       = +25
      aligned+strong= +15
      total         = 88
    """
    result = evaluate_whale_filter(
        SimpleNamespace(direction="CALL"),
        _valid_whale_data(uwd_direction="bullish"),
    )

    assert result.allow is True
    assert result.reason == "flow_ok"
    assert result.score_adjust == 5  # npp_zscore >= 1.0, CALL+bullish
    assert result.trade_score == 88


def test_put_contradictory_bullish_flow_all_fields():
    """PUT + bullish uwd + strong flow is blocked; all four fields must be zero/False."""
    result = evaluate_whale_filter(
        SimpleNamespace(direction="PUT"),
        _valid_whale_data(uwd_direction="bullish"),
    )

    assert result.allow is False
    assert result.reason == "flow_contradiction"
    assert result.score_adjust == 0
    assert result.trade_score == 0


def test_call_aligned_put_bearish_symmetry():
    """Symmetric counterpart: PUT + bearish uwd → allow, score_adjust=5, trade_score=88."""
    result = evaluate_whale_filter(
        SimpleNamespace(direction="PUT"),
        _valid_whale_data(uwd_direction="bearish"),
    )

    assert result.allow is True
    assert result.reason == "flow_ok"
    assert result.score_adjust == 5
    assert result.trade_score == 88


def test_missing_whale_data_none_all_fields():
    """whale_data=None → no_whale_data passthrough with all fields zeroed."""
    result = evaluate_whale_filter(SimpleNamespace(direction="CALL"), None)

    assert result.allow is True
    assert result.reason == "no_whale_data"
    assert result.score_adjust == 0
    assert result.trade_score == 0


# ===========================================================================
# Section 2: WhaleEngine.evaluate_signal — reversal-vs-normal branch
# ===========================================================================


def test_evaluate_signal_reversal_bypasses_filter():
    """is_reversal_trade=True → normal whale filter is skipped entirely.

    We feed contradictory whale data (CALL + bearish) that would block a
    normal trade.  The reversal bypass must override that and return allow=True.
    """
    sig = SimpleNamespace(
        fingerprint={"is_reversal_trade": True},
        option_type=None,
        direction="CALL",
    )
    contradictory_enrichment = {"whale_data": _valid_whale_data(uwd_direction="bearish")}

    result = whale_engine.evaluate_signal(sig, contradictory_enrichment)

    assert result.allow is True
    assert result.reason == "reversal_bypass"
    assert result.score_adjust == 0
    # trade_score defaults to 0 for WhaleFilterResult when bypass fires
    assert result.trade_score == 0


def test_evaluate_signal_normal_trade_applies_filter():
    """is_reversal_trade=False → normal whale filter IS applied.

    Same contradictory data as above must produce a block.
    """
    sig = SimpleNamespace(
        fingerprint={"is_reversal_trade": False},
        option_type=None,
        direction="CALL",
    )
    contradictory_enrichment = {"whale_data": _valid_whale_data(uwd_direction="bearish")}

    result = whale_engine.evaluate_signal(sig, contradictory_enrichment)

    assert result.allow is False
    assert result.reason == "flow_contradiction"


def test_evaluate_signal_empty_enrichment_passes_through():
    """Enrichment dict with no whale_data key → no_whale_data passthrough."""
    sig = SimpleNamespace(
        fingerprint={"is_reversal_trade": False},
        option_type=None,
        direction="CALL",
    )

    result = whale_engine.evaluate_signal(sig, {})

    assert result.allow is True
    assert result.reason == "no_whale_data"
    assert result.score_adjust == 0
    assert result.trade_score == 0


# ===========================================================================
# Section 3: Reversal evaluation — missing source handling
# ===========================================================================


def test_reversal_missing_optional_source_proceeds_to_verdict():
    """qqq_greek absent from context _meta as optional-only → NOT blocked.

    The guard in evaluate_reversal only blocks when missing_core_sources or
    failed_sources are non-empty.  A missing optional source must fall through
    to a real verdict.
    """
    context = _all_bullish_context()
    # Simulate qqq_greek being absent at the meta level
    context["_meta"] = {
        "requested_date": "",
        "failed_sources": [],
        "missing_core_sources": [],  # ← no core source missing
        "missing_optional_sources": ["qqq_greek"],  # ← optional absent
        "available_sources": [
            "market_tide",
            "spy_tide",
            "qqq_tide",
            "spx_greek",
            "spy_greek",
            "spx_strike",
            "spy_strike",
        ],
    }

    with _reversal_settings(**_LOOSE_REVERSAL_SETTINGS):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    # Must NOT be blocked by incomplete data — must reach a real verdict
    assert result.reason != "incomplete_reversal_whale_data"
    assert result.verdict in {"confirm", "veto", "neutral"}


def test_reversal_missing_core_source_returns_incomplete_neutral():
    """A missing core source (spy_greek) must gate the evaluation to neutral."""
    context = _all_bullish_context()
    context["_meta"] = {
        "requested_date": "",
        "failed_sources": [],
        "missing_core_sources": ["spy_greek"],  # ← core source missing
        "missing_optional_sources": [],
        "available_sources": [
            "market_tide",
            "spy_tide",
            "qqq_tide",
            "spx_greek",
            "spx_strike",
            "spy_strike",
        ],
    }

    with _reversal_settings(**_LOOSE_REVERSAL_SETTINGS):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == "neutral"
    assert result.reason == "incomplete_reversal_whale_data"
    assert "missing_core_sources" in result.context
    assert "spy_greek" in result.context["missing_core_sources"]


def test_reversal_failed_source_returns_incomplete_neutral():
    """A failed (exception) source must gate the evaluation to neutral."""
    context = _all_bullish_context()
    context["_meta"] = {
        "requested_date": "",
        "failed_sources": ["spx_greek"],  # ← API error
        "missing_core_sources": [],
        "missing_optional_sources": [],
        "available_sources": [],
    }

    with _reversal_settings(**_LOOSE_REVERSAL_SETTINGS):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == "neutral"
    assert result.reason == "incomplete_reversal_whale_data"
    assert "spx_greek" in result.context["failed_sources"]


# ===========================================================================
# Section 4: Reversal evaluation — full structured output lock
# ===========================================================================


def test_reversal_confirm_full_structured_output():
    """All-bullish context for a bullish CALL reversal: lock every output field."""
    context = _all_bullish_context()

    with _reversal_settings(**_LOOSE_REVERSAL_SETTINGS):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == "confirm"
    assert result.reason == "uw_reversal_confirmation"
    assert isinstance(result.confidence, float)
    assert result.confidence > 0.0
    assert result.context["strictness_mode"] == "loose"
    assert result.context["supportive_tides"] >= 2
    assert result.context["contradictory_tides"] == 0
    assert result.context["supportive_category_hits"] >= 2
    assert result.context["contradictory_category_hits"] == 0


def test_reversal_veto_full_structured_output():
    """All-bearish context for a bullish CALL reversal: lock every output field."""
    context = _all_bearish_context()

    with _reversal_settings(**_LOOSE_REVERSAL_SETTINGS):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == "veto"
    assert result.reason == "uw_reversal_contradiction"
    assert isinstance(result.confidence, float)
    assert result.confidence > 0.0
    assert result.context["contradictory_tides"] >= 2
    assert result.context["supportive_tides"] == 0
    assert result.context["contradictory_category_hits"] >= 2
    assert result.context["supportive_category_hits"] == 0


def test_reversal_neutral_context_is_not_neutralized():
    """Neither confirms nor veto should be returned for a balanced context reversal."""
    context = {
        "market_tide": _tide_rows(4_000_000.0, -5_000_000.0),
        "spy_tide": _tide_rows(1_000_000.0, -1_100_000.0),
        "qqq_tide": _tide_rows(500_000.0, -400_000.0),
        "spx_greek": _greek_rows([(0.2, -0.1), (0.1, 0.1)]),
        "spy_greek": _greek_rows([(-0.2, 0.1), (0.1, 0.1)]),
        "spx_strike": _strike_rows([(0.1, 0.0), (-0.1, 0.0), (0.0, 0.0)]),
        "spy_strike": _strike_rows([(0.0, 0.1), (0.0, -0.1), (0.0, 0.0)]),
    }

    with _reversal_settings(**_LOOSE_REVERSAL_SETTINGS):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BEARISH),
            context,
        )

    assert result.verdict == "neutral"
    assert result.reason == "uw_reversal_neutral"
    # Structured context fields are still populated for telemetry
    assert "strictness_mode" in result.context
    assert "supportive_tides" in result.context
    assert "contradictory_tides" in result.context


# ===========================================================================
# Section 5: IV/HV rejection — helper and threshold lock
# ===========================================================================


def test_max_iv_over_hv_constant_matches_filter_thresholds_default():
    """_MAX_IV_OVER_HV must equal FilterThresholds().max_iv_over_hv (1.5).

    If someone changes FilterThresholds.max_iv_over_hv, this test will fail,
    flagging that _MAX_IV_OVER_HV (initialised at module load) is stale.
    """
    assert FilterThresholds().max_iv_over_hv == 1.5
    assert _MAX_IV_OVER_HV == FilterThresholds().max_iv_over_hv
    assert _MAX_IV_OVER_HV == 1.5


def test_iv_is_too_expensive_rejects_when_iv_exceeds_threshold():
    """IV = 0.31 with HV20 = 0.20 → 0.31 > 0.30 (1.5× HV20) → True."""
    assert _iv_is_too_expensive(0.31, 0.20) is True


def test_iv_is_too_expensive_allows_exactly_at_boundary():
    """IV exactly at 1.5× HV20 is NOT over the threshold (strict >)."""
    assert _iv_is_too_expensive(0.30, 0.20) is False


def test_iv_is_too_expensive_allows_iv_below_threshold():
    """IV = 0.25 with HV20 = 0.20 → 0.25 < 0.30 → False."""
    assert _iv_is_too_expensive(0.25, 0.20) is False


def test_iv_is_too_expensive_bypasses_when_hv_is_zero():
    """hv_20 == 0 → insufficient history → check is bypassed (returns False)."""
    assert _iv_is_too_expensive(0.99, 0.0) is False


def test_iv_is_too_expensive_rejects_clear_overpriced_case():
    """IV = 0.60 with HV20 = 0.20 → 3× HV20 → well above threshold."""
    assert _iv_is_too_expensive(0.60, 0.20) is True


def test_iv_is_too_expensive_preflight_path_semantics():
    """Verify the exact comparison used in both preflight and execution paths.

    The inline guard was: ``hv_20 > 0 and quote_iv > hv_20 * _MAX_IV_OVER_HV``
    This test locks the semantic equivalence of the extracted helper.
    """
    hv_20 = 0.22
    threshold = hv_20 * _MAX_IV_OVER_HV  # 0.22 × 1.5 = 0.33

    # Anything above the threshold → reject
    assert _iv_is_too_expensive(threshold + 0.001, hv_20) is True
    # Anything at or below → allow
    assert _iv_is_too_expensive(threshold, hv_20) is False
    assert _iv_is_too_expensive(threshold - 0.001, hv_20) is False


def test_iv_is_too_expensive_execution_path_bypass_when_hv_zero():
    """Both paths bypass the IV check when hv_20 is zero.

    hv_20 == 0 means the signal was built without enough price history to
    compute 20-day HV.  The check is intentionally silenced in this case
    (``if hv_20 > 0 and ...``).
    """
    # Extreme IV with zero HV → still returns False (bypass)
    assert _iv_is_too_expensive(5.00, 0.0) is False
