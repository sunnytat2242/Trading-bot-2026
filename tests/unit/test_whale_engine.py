from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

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


def _stock_ohlc_rows(
    volumes: list[int],
    closes: list[float],
    *,
    market_time: str = "r",
    start_time: str = "2026-03-29T13:30:00+00:00",
) -> list[dict[str, object]]:
    start_dt = datetime.fromisoformat(start_time)
    rows: list[dict[str, object]] = []
    previous_close = closes[0]
    total_volume = 0
    for index, (volume, close) in enumerate(zip(volumes, closes, strict=True)):
        bar_start = start_dt + timedelta(minutes=index)
        bar_end = bar_start + timedelta(minutes=1)
        total_volume += volume
        open_price = previous_close
        high_price = max(open_price, close)
        low_price = min(open_price, close)
        rows.append(
            {
                "open": f"{open_price:.4f}",
                "high": f"{high_price:.4f}",
                "low": f"{low_price:.4f}",
                "close": f"{close:.4f}",
                "volume": volume,
                "market_time": market_time,
                "start_time": bar_start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "end_time": bar_end.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "total_volume": total_volume,
            }
        )
        previous_close = close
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


@pytest.mark.parametrize(
    ("mode", "expected_verdict"),
    [
        ("loose", "confirm"),
        ("balanced", "neutral"),
        ("strict", "neutral"),
    ],
)
def test_whale_engine_reversal_strictness_controls_contradictory_gamma_tolerance(
    mode: str,
    expected_verdict: str,
):
    context = {
        "market_tide": _tide_rows(4_000_000.0, 5_000_000.0),
        "spy_tide": _tide_rows(2_000_000.0, 2_200_000.0),
        "qqq_tide": _tide_rows(0.0, 0.0),
        "spx_greek": _greek_rows([(-8.0, 0.0), (-10.0, 0.0)]),
        "spy_greek": _greek_rows([(0.0, 4.0), (0.0, 5.0)]),
        "spx_strike": _strike_rows([(4.0, 0.0), (5.0, 0.0), (3.0, 0.0)]),
        "spy_strike": _strike_rows([(0.0, 0.0), (0.0, 0.0), (0.0, 0.0)]),
    }

    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_strictness_mode=mode,
        reversal_min_tide_alignment_votes=2,
        reversal_required_tide_samples=2,
        reversal_tide_min_directional_share=0.10,
        reversal_exposure_significance_ratio=0.75,
    ):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == expected_verdict
    assert result.context["contradictory_gamma"] == 1
    assert result.context["strictness_mode"] == mode


def test_whale_engine_records_strictness_mode_in_context_for_all_verdicts():
    confirm_context = {
        "market_tide": _tide_rows(4_000_000.0, 5_000_000.0),
        "spy_tide": _tide_rows(2_000_000.0, 2_200_000.0),
        "qqq_tide": _tide_rows(1_000_000.0, 1_100_000.0),
        "spx_greek": _greek_rows([(8.0, 6.0), (10.0, 7.0)]),
        "spy_greek": _greek_rows([(5.0, 4.0), (6.0, 5.0)]),
        "spx_strike": _strike_rows([(4.0, 3.0), (5.0, 4.0), (3.0, 2.0)]),
        "spy_strike": _strike_rows([(2.0, 1.5), (3.0, 2.0), (2.5, 1.8)]),
    }
    veto_context = {
        "market_tide": _tide_rows(-4_000_000.0, -5_000_000.0),
        "spy_tide": _tide_rows(-2_000_000.0, -2_300_000.0),
        "qqq_tide": _tide_rows(-1_500_000.0, -1_600_000.0),
        "spx_greek": _greek_rows([(-8.0, -6.0), (-10.0, -7.0)]),
        "spy_greek": _greek_rows([(-5.0, -4.0), (-6.0, -5.0)]),
        "spx_strike": _strike_rows([(-4.0, -3.0), (-5.0, -4.0), (-3.0, -2.0)]),
        "spy_strike": _strike_rows([(-2.0, -1.5), (-3.0, -2.0), (-2.5, -1.8)]),
    }
    neutral_context = {
        "market_tide": _tide_rows(4_000_000.0, -5_000_000.0),
        "spy_tide": _tide_rows(1_000_000.0, -1_100_000.0),
        "qqq_tide": _tide_rows(500_000.0, -400_000.0),
        "spx_greek": _greek_rows([(0.2, -0.1), (0.1, 0.1)]),
        "spy_greek": _greek_rows([(-0.2, 0.1), (0.1, 0.1)]),
        "spx_strike": _strike_rows([(0.1, 0.0), (-0.1, 0.0), (0.0, 0.0)]),
        "spy_strike": _strike_rows([(0.0, 0.1), (0.0, -0.1), (0.0, 0.0)]),
    }

    with _temporary_whale_reversal_settings(enabled=True, reversal_strictness_mode="loose"):
        confirm_result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            confirm_context,
        )
        veto_result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            veto_context,
        )
        neutral_result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BEARISH),
            neutral_context,
        )

    assert confirm_result.context["strictness_mode"] == "loose"
    assert veto_result.context["strictness_mode"] == "loose"
    assert neutral_result.context["strictness_mode"] == "loose"


@pytest.mark.asyncio
async def test_whale_engine_fetch_reversal_context_includes_qqq_greek(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_market_tide",
        AsyncMock(return_value=[{"net_call_premium": 1.0, "net_put_premium": 0.0}]),
    )
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_etf_tide",
        AsyncMock(return_value=[{"net_call_premium": 1.0, "net_put_premium": 0.0}]),
    )
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_greek_exposure",
        AsyncMock(return_value=[{"call_gamma": 1.0, "put_gamma": 0.0}]),
    )
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_spot_exposures_by_strike",
        AsyncMock(return_value=[{"price": 100.0, "strike": 100.0, "call_gamma_oi": 1.0}]),
    )

    with _temporary_whale_reversal_settings(enabled=True, reversal_enabled=True):
        context = await whale_engine.fetch_reversal_context()

    assert context is not None
    assert "qqq_greek" in context
    assert isinstance(context["qqq_greek"], list)


@pytest.mark.asyncio
async def test_whale_engine_fetch_reversal_context_includes_stock_volume_when_enabled(
    monkeypatch,
):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_market_tide",
        AsyncMock(return_value=[{"net_call_premium": 1.0, "net_put_premium": 0.0}]),
    )
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_etf_tide",
        AsyncMock(return_value=[{"net_call_premium": 1.0, "net_put_premium": 0.0}]),
    )
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_greek_exposure",
        AsyncMock(return_value=[{"call_gamma": 1.0, "put_gamma": 0.0}]),
    )
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_spot_exposures_by_strike",
        AsyncMock(return_value=[{"price": 100.0, "strike": 100.0, "call_gamma_oi": 1.0}]),
    )
    stock_ohlc_mock = AsyncMock(return_value=_stock_ohlc_rows([100] * 40, [100.0] * 40))
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_stock_ohlc", stock_ohlc_mock)

    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_enabled=True,
        reversal_stock_volume_enabled=True,
    ):
        context = await whale_engine.fetch_reversal_context()

    assert context is not None
    assert "spy_stock_volume" in context
    assert "qqq_stock_volume" in context
    assert stock_ohlc_mock.await_count == 2


@pytest.mark.asyncio
async def test_whale_engine_fetch_reversal_context_marks_partial_failures(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_market_tide",
        AsyncMock(return_value=[{"net_call_premium": 1.0, "net_put_premium": 0.0}]),
    )
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_etf_tide",
        AsyncMock(return_value=[{"net_call_premium": 1.0, "net_put_premium": 0.0}]),
    )
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_greek_exposure",
        AsyncMock(
            side_effect=[
                [{"call_gamma": 1.0, "put_gamma": 0.0}],
                RuntimeError("boom"),
                [{"call_gamma": 1.0, "put_gamma": 0.0}],
            ]
        ),
    )
    monkeypatch.setattr(
        "engine.whale_engine.unusual_whales.get_spot_exposures_by_strike",
        AsyncMock(return_value=[{"price": 100.0, "strike": 100.0, "call_gamma_oi": 1.0}]),
    )

    with _temporary_whale_reversal_settings(enabled=True, reversal_enabled=True):
        context = await whale_engine.fetch_reversal_context()
        result = whale_engine.evaluate_reversal(_reversal_decision(MarketBias.BULLISH), context)

    assert context is not None
    assert "spy_greek" in context["_meta"]["failed_sources"]
    assert result.verdict == "neutral"
    assert result.reason == "incomplete_reversal_whale_data"


def test_whale_engine_qqq_greek_counts_toward_gamma_and_charm_votes():
    context = {
        "market_tide": _tide_rows(4_000_000.0, 5_000_000.0),
        "spy_tide": _tide_rows(2_000_000.0, 2_200_000.0),
        "qqq_tide": _tide_rows(0.0, 0.0),
        "spx_greek": _greek_rows([(0.0, 0.0), (0.0, 0.0)]),
        "spy_greek": _greek_rows([(0.0, 0.0), (0.0, 0.0)]),
        "qqq_greek": _greek_rows([(6.0, 4.0), (7.0, 5.0)]),
        "spx_strike": _strike_rows([(0.0, 0.0), (0.0, 0.0), (0.0, 0.0)]),
        "spy_strike": _strike_rows([(0.0, 0.0), (0.0, 0.0), (0.0, 0.0)]),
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

    assert result.verdict == "confirm"
    assert result.context["qqq_greek"]["gamma"] == "bullish"
    assert result.context["qqq_greek"]["charm"] == "bullish"
    assert result.context["supportive_gamma"] == 1
    assert result.context["supportive_charm"] == 1


def test_whale_engine_stock_volume_falls_back_to_latest_complete_session():
    regular_rows = _stock_ohlc_rows(
        [120_000] * 30 + [600_000, 650_000, 700_000, 720_000, 750_000],
        [650.0] * 30 + [650.4, 650.8, 651.1, 651.6, 652.0],
        market_time="r",
    )
    postmarket_rows = _stock_ohlc_rows(
        [5_000, 6_000],
        [652.1, 652.2],
        market_time="po",
        start_time="2026-03-29T20:00:00+00:00",
    )

    signal = whale_engine._classify_stock_volume_signal(
        regular_rows + postmarket_rows,
        recent_bars=5,
        baseline_bars=30,
        min_ratio=3.0,
        min_move_pct=0.10,
    )

    assert signal["session"] == "r"
    assert signal["direction"] == "bullish"


def test_whale_engine_stock_volume_can_confirm_reversal_when_enabled():
    context = {
        "market_tide": _tide_rows(4_000_000.0, 5_000_000.0),
        "spy_tide": _tide_rows(2_000_000.0, 2_200_000.0),
        "qqq_tide": _tide_rows(0.0, 0.0),
        "spx_greek": _greek_rows([(0.0, 0.0), (0.0, 0.0)]),
        "spy_greek": _greek_rows([(0.0, 0.0), (0.0, 0.0)]),
        "qqq_greek": _greek_rows([(0.0, 0.0), (0.0, 0.0)]),
        "spx_strike": _strike_rows([(0.0, 0.0), (0.0, 0.0), (0.0, 0.0)]),
        "spy_strike": _strike_rows([(0.0, 0.0), (0.0, 0.0), (0.0, 0.0)]),
        "spy_stock_volume": _stock_ohlc_rows(
            [100] * 30 + [500, 520, 540, 560, 580],
            [100.0] * 30 + [100.2, 100.4, 100.7, 101.0, 101.4],
        ),
        "qqq_stock_volume": _stock_ohlc_rows(
            [100] * 30 + [480, 500, 520, 540, 560],
            [200.0] * 30 + [200.3, 200.6, 200.9, 201.2, 201.6],
        ),
    }

    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_enabled=True,
        reversal_stock_volume_enabled=True,
        reversal_strictness_mode="loose",
        reversal_min_tide_alignment_votes=2,
        reversal_required_tide_samples=2,
        reversal_tide_min_directional_share=0.10,
        reversal_exposure_significance_ratio=0.75,
        reversal_stock_volume_recent_bars=5,
        reversal_stock_volume_baseline_bars=30,
        reversal_stock_volume_min_ratio=2.0,
        reversal_stock_volume_min_move_pct=0.10,
    ):
        result = whale_engine.evaluate_reversal(
            _reversal_decision(MarketBias.BULLISH),
            context,
        )

    assert result.verdict == "confirm"
    assert result.context["supportive_stock_volume"] == 2
    assert result.context["spy_stock_volume"]["direction"] == "bullish"
    assert result.context["qqq_stock_volume"]["direction"] == "bullish"


@pytest.mark.asyncio
async def test_whale_engine_collects_watchlist_unusual_trade_alerts(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(
        whale_engine,
        "_score_unusual_trade_alert",
        lambda row: (
            82,
            {
                "total_premium": 850_000.0,
                "side": "ask",
                "direction_hint": "bullish",
                "option_type": "call",
                "opening_signal": True,
                "is_multileg": False,
                "volume_oi_ratio": 2.1,
            },
        ),
    )
    flow_mock = AsyncMock(
        return_value=[
            {
                "ticker": "AAPL",
                "type": "call",
                "total_premium": 850_000.0,
                "total_ask_side_prem": 800_000.0,
                "total_bid_side_prem": 50_000.0,
            }
        ]
    )
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)

    with _temporary_whale_reversal_settings(
        enabled=True,
        alerts_enabled=True,
        index_alerts_enabled=False,
        watchlist_alerts_enabled=True,
        alert_flow_limit=3,
        alert_min_total_premium=250_000.0,
        alert_min_score=50,
    ):
        alerts = await whale_engine.collect_unusual_trade_alerts(watchlist_tickers=["AAPL"])

    assert len(alerts) == 1
    assert alerts[0].ticker == "AAPL"
    assert alerts[0].category == "watchlist"
    assert alerts[0].score == 82
    assert "UW Unusual Flow" in alerts[0].message
    flow_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_whale_engine_alert_message_uses_trade_timestamp(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    flow_mock = AsyncMock(
        return_value=[
            {
                "ticker": "AAPL",
                "type": "call",
                "timestamp": "2026-03-29T13:31:45Z",
                "total_premium": 12_500_000.0,
                "total_ask_side_prem": 12_000_000.0,
                "total_bid_side_prem": 500_000.0,
                "volume_oi_ratio": 2.2,
                "all_opening_trades": True,
            }
        ]
    )
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)

    with _temporary_whale_reversal_settings(
        enabled=True,
        alerts_enabled=True,
        index_alerts_enabled=False,
        watchlist_alerts_enabled=True,
        alert_flow_limit=3,
        alert_min_total_premium=10_000_000.0,
        alert_min_score=0,
    ):
        alerts = await whale_engine.collect_unusual_trade_alerts(watchlist_tickers=["AAPL"])

    assert len(alerts) == 1
    assert alerts[0].placed_at == "2026-03-29 09:31:45 ET"
    assert "Placed: 2026-03-29 09:31:45 ET" in alerts[0].message


@pytest.mark.asyncio
async def test_whale_engine_alerts_respect_master_toggle(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    flow_mock = AsyncMock(return_value=[{"total_premium": 900_000.0}])
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)

    with _temporary_whale_reversal_settings(
        enabled=False,
        alerts_enabled=True,
        index_alerts_enabled=True,
    ):
        alerts = await whale_engine.collect_unusual_trade_alerts(watchlist_tickers=["AAPL"])

    assert alerts == []
    flow_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_whale_engine_uses_single_marketwide_call_for_index_and_watchlist_alerts(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    flow_mock = AsyncMock(
        return_value=[
            {
                "ticker": "SPY",
                "type": "call",
                "total_premium": 12_000_000.0,
                "total_ask_side_prem": 11_000_000.0,
                "total_bid_side_prem": 1_000_000.0,
                "volume_oi_ratio": 2.0,
                "all_opening_trades": True,
            },
            {
                "ticker": "NVDA",
                "type": "put",
                "total_premium": 14_000_000.0,
                "total_ask_side_prem": 13_000_000.0,
                "total_bid_side_prem": 1_000_000.0,
                "volume_oi_ratio": 1.5,
                "all_opening_trades": True,
            },
        ]
    )
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)

    with _temporary_whale_reversal_settings(
        enabled=True,
        alerts_enabled=True,
        index_alerts_enabled=True,
        watchlist_alerts_enabled=True,
        alert_flow_limit=5,
        alert_min_total_premium=10_000_000.0,
        alert_min_score=0,
    ):
        alerts = await whale_engine.collect_unusual_trade_alerts(
            watchlist_tickers=["NVDA", "META"],
        )

    assert {alert.ticker for alert in alerts} == {"SPY", "NVDA"}
    assert flow_mock.await_count == 1
    _, kwargs = flow_mock.await_args
    assert kwargs["limit"] == 25
    assert kwargs["min_premium"] == 10_000_000.0


@pytest.mark.asyncio
async def test_whale_engine_groups_marketwide_rows_by_ticker_before_alerting(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    flow_mock = AsyncMock(
        return_value=[
            {
                "ticker": "META",
                "type": "call",
                "total_premium": 11_000_000.0,
                "total_ask_side_prem": 10_000_000.0,
                "total_bid_side_prem": 1_000_000.0,
            },
            {
                "ticker": "META",
                "type": "call",
                "total_premium": 16_000_000.0,
                "total_ask_side_prem": 15_000_000.0,
                "total_bid_side_prem": 1_000_000.0,
            },
            {
                "ticker": "QQQ",
                "type": "put",
                "total_premium": 13_000_000.0,
                "total_ask_side_prem": 12_000_000.0,
                "total_bid_side_prem": 1_000_000.0,
            },
        ]
    )
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)

    with _temporary_whale_reversal_settings(
        enabled=True,
        alerts_enabled=True,
        index_alerts_enabled=True,
        watchlist_alerts_enabled=True,
        alert_flow_limit=3,
        alert_min_total_premium=10_000_000.0,
        alert_min_score=0,
    ):
        alerts = await whale_engine.collect_unusual_trade_alerts(
            watchlist_tickers=["META"],
        )

    assert len(alerts) == 2
    meta_alert = next(alert for alert in alerts if alert.ticker == "META")
    qqq_alert = next(alert for alert in alerts if alert.ticker == "QQQ")
    assert meta_alert.category == "watchlist"
    assert qqq_alert.category == "index"
    assert meta_alert.total_premium == 16_000_000.0


@pytest.mark.asyncio
async def test_whale_engine_collects_unusual_index_volume_alerts(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)

    def _rows_for_ticker(ticker: str, *_args, **_kwargs):
        if ticker == "SPY":
            return _stock_ohlc_rows(
                [120_000] * 30 + [600_000, 650_000, 700_000, 720_000, 750_000],
                [650.0] * 30 + [650.4, 650.8, 651.1, 651.6, 652.0],
                market_time="r",
            )
        return _stock_ohlc_rows(
            [80_000] * 35,
            [300.0] * 35,
            market_time="r",
        )

    stock_ohlc_mock = AsyncMock(side_effect=_rows_for_ticker)
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_stock_ohlc", stock_ohlc_mock)

    with _temporary_whale_reversal_settings(
        enabled=True,
        index_volume_alerts_enabled=True,
        index_volume_alert_recent_bars=5,
        index_volume_alert_baseline_bars=30,
        index_volume_alert_min_ratio=3.0,
        index_volume_alert_min_total_volume=1_000_000,
    ):
        alerts = await whale_engine.collect_unusual_index_volume_alerts()

    assert len(alerts) == 1
    assert alerts[0].ticker == "SPY"
    assert alerts[0].direction_hint == "bullish"
    assert alerts[0].volume_ratio > 3.0
    assert "UW Index Volume" in alerts[0].message
    assert stock_ohlc_mock.await_count == 4


@pytest.mark.asyncio
async def test_whale_engine_index_volume_alerts_require_real_price_move(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)

    def _rows_for_ticker(_ticker: str, *_args, **_kwargs):
        return _stock_ohlc_rows(
            [120_000] * 30 + [600_000, 650_000, 700_000, 720_000, 750_000],
            [650.0] * 35,
            market_time="r",
        )

    stock_ohlc_mock = AsyncMock(side_effect=_rows_for_ticker)
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_stock_ohlc", stock_ohlc_mock)

    with _temporary_whale_reversal_settings(
        enabled=True,
        index_volume_alerts_enabled=True,
        index_volume_alert_recent_bars=5,
        index_volume_alert_baseline_bars=30,
        index_volume_alert_min_ratio=3.0,
        index_volume_alert_min_move_pct=0.10,
        index_volume_alert_min_total_volume=1_000_000,
    ):
        alerts = await whale_engine.collect_unusual_index_volume_alerts()

    assert alerts == []


def test_whale_engine_resolves_paper_size_boost_for_scored_stock_trade(monkeypatch):
    original_mode = settings.mode
    monkeypatch.setattr(settings, "mode", "paper")

    try:
        with _temporary_whale_reversal_settings(
            enabled=True,
            paper_size_boost_enabled=True,
            paper_size_boost_min_score=60,
            paper_size_boost_aggressiveness=1.50,
        ):
            multiplier = whale_engine.resolve_paper_size_boost_multiplier(
                ticker="AAPL",
                is_reversal_trade=False,
                whale_trade_score=90,
            )
    finally:
        monkeypatch.setattr(settings, "mode", original_mode)

    assert multiplier > 1.0


def test_whale_engine_size_boost_skips_reversals_and_index_etfs(monkeypatch):
    original_mode = settings.mode
    monkeypatch.setattr(settings, "mode", "paper")

    try:
        with _temporary_whale_reversal_settings(
            enabled=True,
            paper_size_boost_enabled=True,
            paper_size_boost_min_score=60,
            paper_size_boost_aggressiveness=1.00,
        ):
            reversal_multiplier = whale_engine.resolve_paper_size_boost_multiplier(
                ticker="AAPL",
                is_reversal_trade=True,
                whale_trade_score=95,
            )
            index_multiplier = whale_engine.resolve_paper_size_boost_multiplier(
                ticker="SPY",
                is_reversal_trade=False,
                whale_trade_score=95,
            )
    finally:
        monkeypatch.setattr(settings, "mode", original_mode)

    assert reversal_multiplier == 1.0
    assert index_multiplier == 1.0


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
