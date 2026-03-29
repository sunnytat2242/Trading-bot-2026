from __future__ import annotations

from contextlib import contextmanager

from config.settings import settings
from engine.whale_engine import whale_engine
from engines.options.models import DirectionDecision, MarketBias, ReversalInfo


@contextmanager
def _temporary_whale_reversal_settings(**overrides):
    originals = {key: getattr(settings.whale_engine, key) for key in overrides}
    for key, value in overrides.items():
        setattr(settings.whale_engine, key, value)
    try:
        yield
    finally:
        for key, value in originals.items():
            setattr(settings.whale_engine, key, value)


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
                "timestamp": f"2026-03-29T09:{index:02d}:00Z",
            }
        )
    return rows


def _greek_rows(pairs: list[tuple[float, float]]) -> list[dict[str, object]]:
    return [
        {
            "call_gamma": gamma_value if gamma_value > 0 else 0.0,
            "put_gamma": gamma_value if gamma_value < 0 else 0.0,
            "call_charm": charm_value if charm_value > 0 else 0.0,
            "put_charm": charm_value if charm_value < 0 else 0.0,
        }
        for gamma_value, charm_value in pairs
    ]


def _strike_rows(
    pairs: list[tuple[float, float]],
    *,
    price: float = 100.0,
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index, (gamma_value, charm_value) in enumerate(pairs):
        rows.append(
            {
                "price": price,
                "strike": price + (index - 1) * 1.0,
                "call_gamma_oi": gamma_value if gamma_value > 0 else 0.0,
                "put_gamma_oi": gamma_value if gamma_value < 0 else 0.0,
                "call_charm_oi": charm_value if charm_value > 0 else 0.0,
                "put_charm_oi": charm_value if charm_value < 0 else 0.0,
            }
        )
    return rows


def test_whale_engine_confirms_bullish_reversal_with_supportive_context():
    context = {
        "market_tide": _tide_rows(4_000_000.0, 5_000_000.0),
        "spy_tide": _tide_rows(2_000_000.0, 2_200_000.0),
        "qqq_tide": _tide_rows(1_000_000.0, 1_100_000.0),
        "spx_greek": _greek_rows([(8.0, 6.0), (10.0, 7.0)]),
        "spy_greek": _greek_rows([(5.0, 4.0), (6.0, 5.0)]),
        "spx_strike": _strike_rows([(4.0, 3.0), (5.0, 4.0), (3.0, 2.0)]),
        "spy_strike": _strike_rows([(2.0, 1.5), (3.0, 2.0), (2.5, 1.8)]),
    }

    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_strictness_mode="loose",
        reversal_min_tide_alignment_votes=2,
        reversal_required_tide_samples=2,
        reversal_tide_min_directional_share=0.10,
        reversal_exposure_significance_ratio=0.75,
    ):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == "confirm"
    assert result.reason == "uw_reversal_confirmation"
    assert result.confidence > 0.0
    assert result.context["strictness_mode"] == "loose"
    assert result.context["supportive_tides"] >= 2


def test_whale_engine_vetoes_bullish_reversal_with_bearish_context():
    context = {
        "market_tide": _tide_rows(-4_000_000.0, -5_000_000.0),
        "spy_tide": _tide_rows(-2_000_000.0, -2_300_000.0),
        "qqq_tide": _tide_rows(-1_500_000.0, -1_600_000.0),
        "spx_greek": _greek_rows([(-8.0, -6.0), (-10.0, -7.0)]),
        "spy_greek": _greek_rows([(-5.0, -4.0), (-6.0, -5.0)]),
        "spx_strike": _strike_rows([(-4.0, -3.0), (-5.0, -4.0), (-3.0, -2.0)]),
        "spy_strike": _strike_rows([(-2.0, -1.5), (-3.0, -2.0), (-2.5, -1.8)]),
    }

    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_strictness_mode="loose",
        reversal_min_tide_alignment_votes=2,
        reversal_required_tide_samples=2,
        reversal_tide_min_directional_share=0.10,
        reversal_exposure_significance_ratio=0.75,
    ):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == "veto"
    assert result.reason == "uw_reversal_contradiction"
    assert result.confidence > 0.0
    assert result.context["contradictory_tides"] >= 2


def test_whale_engine_returns_neutral_on_mixed_reversal_context():
    context = {
        "market_tide": _tide_rows(4_000_000.0, -5_000_000.0),
        "spy_tide": _tide_rows(1_000_000.0, -1_100_000.0),
        "qqq_tide": _tide_rows(500_000.0, -400_000.0),
        "spx_greek": _greek_rows([(0.2, -0.1), (0.1, 0.1)]),
        "spy_greek": _greek_rows([(-0.2, 0.1), (0.1, 0.1)]),
        "spx_strike": _strike_rows([(0.1, 0.0), (-0.1, 0.0), (0.0, 0.0)]),
        "spy_strike": _strike_rows([(0.0, 0.1), (0.0, -0.1), (0.0, 0.0)]),
    }

    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_strictness_mode="loose",
        reversal_min_tide_alignment_votes=2,
        reversal_required_tide_samples=2,
        reversal_tide_min_directional_share=0.10,
        reversal_exposure_significance_ratio=0.75,
    ):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BEARISH),
            context,
        )

    assert result.verdict == "neutral"
    assert result.reason == "uw_reversal_neutral"


def test_whale_engine_loose_mode_relaxes_veto_requirement():
    context = {
        "market_tide": _tide_rows(-4_000_000.0, -5_000_000.0),
        "spy_tide": _tide_rows(-2_000_000.0, -2_300_000.0),
        "qqq_tide": _tide_rows(0.0, 0.0),
        "spx_greek": _greek_rows([(-8.0, 0.0), (-10.0, 0.0)]),
        "spy_greek": _greek_rows([(-5.0, 0.0), (-6.0, 0.0)]),
        "spx_strike": _strike_rows([(-4.0, 0.0), (-5.0, 0.0), (-3.0, 0.0)]),
        "spy_strike": _strike_rows([(-2.0, 0.0), (-3.0, 0.0), (-2.5, 0.0)]),
    }

    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_strictness_mode="loose",
        reversal_min_tide_alignment_votes=2,
        reversal_required_tide_samples=2,
        reversal_tide_min_directional_share=0.10,
        reversal_exposure_significance_ratio=0.75,
    ):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == "veto"
    assert result.context["contradictory_category_hits"] == 2


def test_whale_engine_balanced_mode_keeps_same_context_neutral():
    context = {
        "market_tide": _tide_rows(-4_000_000.0, -5_000_000.0),
        "spy_tide": _tide_rows(-2_000_000.0, -2_300_000.0),
        "qqq_tide": _tide_rows(0.0, 0.0),
        "spx_greek": _greek_rows([(-8.0, 0.0), (-10.0, 0.0)]),
        "spy_greek": _greek_rows([(-5.0, 0.0), (-6.0, 0.0)]),
        "spx_strike": _strike_rows([(-4.0, 0.0), (-5.0, 0.0), (-3.0, 0.0)]),
        "spy_strike": _strike_rows([(-2.0, 0.0), (-3.0, 0.0), (-2.5, 0.0)]),
    }

    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_strictness_mode="balanced",
        reversal_min_tide_alignment_votes=2,
        reversal_required_tide_samples=2,
        reversal_tide_min_directional_share=0.10,
        reversal_exposure_significance_ratio=0.75,
    ):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == "neutral"
    assert result.context["strictness_mode"] == "balanced"


def test_whale_engine_can_disable_confidence_scoring():
    context = {
        "market_tide": _tide_rows(4_000_000.0, 5_000_000.0),
        "spy_tide": _tide_rows(2_000_000.0, 2_200_000.0),
        "qqq_tide": _tide_rows(1_000_000.0, 1_100_000.0),
        "spx_greek": _greek_rows([(8.0, 6.0), (10.0, 7.0)]),
        "spy_greek": _greek_rows([(5.0, 4.0), (6.0, 5.0)]),
        "spx_strike": _strike_rows([(4.0, 3.0), (5.0, 4.0), (3.0, 2.0)]),
        "spy_strike": _strike_rows([(2.0, 1.5), (3.0, 2.0), (2.5, 1.8)]),
    }

    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_strictness_mode="loose",
        reversal_confidence_enabled=False,
        reversal_min_tide_alignment_votes=2,
        reversal_required_tide_samples=2,
        reversal_tide_min_directional_share=0.10,
        reversal_exposure_significance_ratio=0.75,
    ):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == "confirm"
    assert result.confidence == 0.0


def test_whale_engine_neutralize_reversal_decision_removes_override():
    decision = _reversal_decision(MarketBias.BEARISH)

    neutralized = whale_engine.neutralize_reversal_decision(
        decision,
        reason="uw_reversal_contradiction",
    )

    assert neutralized is not None
    assert neutralized.bias == MarketBias.NEUTRAL
    assert neutralized.is_reversal is False
    assert "uw_reversal_contradiction" in neutralized.reasons
