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
    # confidence is None when disabled, not 0.0 — avoids "weak signal" misreading in telemetry
    assert result.confidence is None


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
                "strike": 210.0,
                "expiration": "2026-04-17",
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
                "strike": 210.0,
                "expiration": "2026-04-17",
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
        alert_max_age_minutes=0.0,  # disable age filter — row has no timestamp
    ):
        alerts = await whale_engine.collect_unusual_trade_alerts(watchlist_tickers=["AAPL"])

    assert len(alerts) == 1
    assert alerts[0].ticker == "AAPL"
    assert alerts[0].category == "watchlist"
    assert alerts[0].score == 82
    assert alerts[0].strike == 210.0
    assert alerts[0].expiration == "2026-04-17"
    assert "Contract: CALL 210 exp 2026-04-17" in alerts[0].message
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
                "strike": 210.0,
                "expiration": "2026-04-17",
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
        alert_max_age_minutes=0.0,
    ):
        alerts = await whale_engine.collect_unusual_trade_alerts(watchlist_tickers=["AAPL"])

    assert len(alerts) == 1
    assert alerts[0].placed_at == "2026-03-29 09:31:45 ET"
    assert "Placed: 2026-03-29 09:31:45 ET" in alerts[0].message
    assert "Contract: CALL 210 exp 2026-04-17" in alerts[0].message


@pytest.mark.asyncio
async def test_whale_engine_filters_stale_trade_alerts_before_grouping(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    flow_mock = AsyncMock(
        return_value=[
            {
                "ticker": "TSLA",
                "type": "call",
                "timestamp": "2026-03-06T17:50:47Z",
                "total_premium": 10_452_190.0,
                "total_ask_side_prem": 10_452_190.0,
                "total_bid_side_prem": 0.0,
                "volume_oi_ratio": 7.6,
                "all_opening_trades": False,
            },
            {
                "ticker": "TSLA",
                "type": "call",
                "timestamp": "2026-03-30T18:50:47Z",
                "total_premium": 10_200_000.0,
                "total_ask_side_prem": 10_200_000.0,
                "total_bid_side_prem": 0.0,
                "volume_oi_ratio": 2.0,
                "all_opening_trades": True,
            },
        ]
    )
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)
    monkeypatch.setattr(
        "engine.whale_engine._utc_now",
        lambda: datetime(2026, 3, 30, 19, 34, 35, tzinfo=UTC),
    )

    with _temporary_whale_reversal_settings(
        enabled=True,
        alerts_enabled=True,
        index_alerts_enabled=False,
        watchlist_alerts_enabled=True,
        alert_flow_limit=3,
        alert_min_total_premium=10_000_000.0,
        alert_min_score=0,
        alert_max_age_minutes=60.0,
    ):
        alerts = await whale_engine.collect_unusual_trade_alerts(watchlist_tickers=["TSLA"])

    assert len(alerts) == 1
    assert alerts[0].ticker == "TSLA"
    assert alerts[0].total_premium == 10_200_000.0
    assert alerts[0].placed_at == "2026-03-30 14:50:47 ET"
    assert "Opening: yes" in alerts[0].message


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
                "timestamp": "2026-03-30T18:20:00Z",
                "total_premium": 12_000_000.0,
                "total_ask_side_prem": 11_000_000.0,
                "total_bid_side_prem": 1_000_000.0,
                "volume_oi_ratio": 2.0,
                "all_opening_trades": True,
            },
            {
                "ticker": "NVDA",
                "type": "put",
                "timestamp": "2026-03-30T18:25:00Z",
                "total_premium": 14_000_000.0,
                "total_ask_side_prem": 13_000_000.0,
                "total_bid_side_prem": 1_000_000.0,
                "volume_oi_ratio": 1.5,
                "all_opening_trades": True,
            },
        ]
    )
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)
    monkeypatch.setattr(
        "engine.whale_engine._utc_now",
        lambda: datetime(2026, 3, 30, 18, 30, 0, tzinfo=UTC),
    )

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
    assert kwargs["limit"] == 30
    assert kwargs["min_premium"] == 10_000_000.0
    assert kwargs["newer_than"] == "2026-03-30T17:30:00Z"


@pytest.mark.asyncio
async def test_whale_engine_groups_marketwide_rows_by_ticker_before_alerting(monkeypatch):
    monkeypatch.setattr(settings.unusual_whales, "enabled", True)
    flow_mock = AsyncMock(
        return_value=[
            {
                "ticker": "META",
                "type": "call",
                "timestamp": "2026-03-30T18:20:00Z",
                "total_premium": 11_000_000.0,
                "total_ask_side_prem": 10_000_000.0,
                "total_bid_side_prem": 1_000_000.0,
            },
            {
                "ticker": "META",
                "type": "call",
                "timestamp": "2026-03-30T18:22:00Z",
                "total_premium": 16_000_000.0,
                "total_ask_side_prem": 15_000_000.0,
                "total_bid_side_prem": 1_000_000.0,
            },
            {
                "ticker": "QQQ",
                "type": "put",
                "timestamp": "2026-03-30T18:24:00Z",
                "total_premium": 13_000_000.0,
                "total_ask_side_prem": 12_000_000.0,
                "total_bid_side_prem": 1_000_000.0,
            },
        ]
    )
    monkeypatch.setattr("engine.whale_engine.unusual_whales.get_flow_alerts", flow_mock)
    monkeypatch.setattr(
        "engine.whale_engine._utc_now",
        lambda: datetime(2026, 3, 30, 18, 30, 0, tzinfo=UTC),
    )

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


# ---------------------------------------------------------------------------
# Fix 1 — Narrow _REVERSAL_CORE_SOURCES tests
# ---------------------------------------------------------------------------


def test_evaluate_reversal_proceeds_when_qqq_greek_empty_but_core_sources_present():
    """qqq_greek is now optional — missing it must not cause early-exit neutral."""
    context = {
        "market_tide": _tide_rows(4_000_000.0, 5_000_000.0),
        "spy_tide": _tide_rows(2_000_000.0, 2_200_000.0),
        "qqq_tide": _tide_rows(1_000_000.0, 1_100_000.0),
        "spx_greek": _greek_rows([(8.0, 6.0), (10.0, 7.0)]),
        "spy_greek": _greek_rows([(5.0, 4.0), (6.0, 5.0)]),
        # qqq_greek intentionally absent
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

    # Must NOT return neutral/incomplete_reversal_whale_data — qqq_greek is optional
    assert result.verdict != "neutral" or result.reason != "incomplete_reversal_whale_data"
    assert result.verdict in {"confirm", "veto", "neutral"}
    # Specifically this supportive context should confirm
    assert result.verdict == "confirm"


def test_evaluate_reversal_meta_records_missing_optional_sources_when_qqq_greek_absent():
    """_meta.missing_optional_sources is populated when qqq_greek is missing."""
    context = {
        "market_tide": _tide_rows(4_000_000.0, 5_000_000.0),
        "spy_tide": _tide_rows(2_000_000.0, 2_200_000.0),
        "qqq_tide": _tide_rows(1_000_000.0, 1_100_000.0),
        "spx_greek": _greek_rows([(8.0, 6.0), (10.0, 7.0)]),
        "spy_greek": _greek_rows([(5.0, 4.0), (6.0, 5.0)]),
        # qqq_greek intentionally absent
        "spx_strike": _strike_rows([(4.0, 3.0), (5.0, 4.0)]),
        "spy_strike": _strike_rows([(2.0, 1.5), (3.0, 2.0)]),
        "_meta": {
            "failed_sources": [],
            "missing_core_sources": [],
            "missing_optional_sources": ["qqq_greek"],
            "available_sources": [],
        },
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

    # With a properly-populated _meta, the optional missing source is visible
    # but does not block execution
    assert result.verdict == "confirm"


def test_evaluate_reversal_returns_neutral_when_true_core_source_spy_tide_missing():
    """Missing a true core source (spy_tide) must still cause early-exit neutral."""
    context = {
        "market_tide": _tide_rows(4_000_000.0, 5_000_000.0),
        # spy_tide intentionally absent — this IS a core source
        "qqq_tide": _tide_rows(1_000_000.0, 1_100_000.0),
        "spx_greek": _greek_rows([(8.0, 6.0), (10.0, 7.0)]),
        "spy_greek": _greek_rows([(5.0, 4.0), (6.0, 5.0)]),
        "qqq_greek": _greek_rows([(3.0, 2.0), (4.0, 3.0)]),
        "spx_strike": _strike_rows([(4.0, 3.0), (5.0, 4.0)]),
        "spy_strike": _strike_rows([(2.0, 1.5), (3.0, 2.0)]),
        "_meta": {
            "failed_sources": [],
            "missing_core_sources": ["spy_tide"],
            "missing_optional_sources": [],
            "available_sources": [],
        },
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

    assert result.verdict == "neutral"
    assert result.reason == "incomplete_reversal_whale_data"


# ---------------------------------------------------------------------------
# Fix 2 — Spot-wall proximity filtering tests
# ---------------------------------------------------------------------------


def _proximity_strike_rows(
    strike_values: list[float],
    gamma: float = 5.0,
    charm: float = 3.0,
) -> list[dict[str, object]]:
    """Build strike rows without a 'price' field (matches real API shape)."""
    return [
        {
            "strike": strike,
            "call_gamma_oi": gamma,
            "put_gamma_oi": 0.0,
            "call_charm_oi": charm,
            "put_charm_oi": 0.0,
        }
        for strike in strike_values
    ]


def test_classify_spot_wall_direction_filters_by_underlying_price():
    """When underlying_price is passed, only nearby strikes contribute."""
    # Strikes: 440, 450, 460 (within 5% of 450) and 400 (outside 5%)
    rows = _proximity_strike_rows([400.0, 440.0, 450.0, 460.0])
    result = whale_engine._classify_spot_wall_direction(rows, underlying_price=450.0)
    # All four rows have positive gamma — direction should be bullish regardless of filter
    assert result["gamma"] == "bullish"
    assert result["charm"] == "bullish"


def test_classify_spot_wall_direction_uses_all_rows_when_price_is_none():
    """When underlying_price=None, all rows are included (fallback behavior)."""
    rows = _proximity_strike_rows([400.0, 440.0, 450.0, 460.0])
    result = whale_engine._classify_spot_wall_direction(rows, underlying_price=None)
    assert result["gamma"] == "bullish"
    assert result["charm"] == "bullish"


def test_classify_spot_wall_direction_excludes_far_strikes_when_price_given():
    """Only strikes within distance_pct contribute when underlying_price is passed."""
    # 2 rows near 450 with positive gamma, 2 rows at 380/390 with large negative gamma
    rows = [
        {
            "strike": 380.0,
            "call_gamma_oi": 0.0,
            "put_gamma_oi": -100.0,
            "call_charm_oi": 0.0,
            "put_charm_oi": -50.0,
        },
        {
            "strike": 390.0,
            "call_gamma_oi": 0.0,
            "put_gamma_oi": -100.0,
            "call_charm_oi": 0.0,
            "put_charm_oi": -50.0,
        },
        {
            "strike": 448.0,
            "call_gamma_oi": 10.0,
            "put_gamma_oi": 0.0,
            "call_charm_oi": 5.0,
            "put_charm_oi": 0.0,
        },
        {
            "strike": 452.0,
            "call_gamma_oi": 10.0,
            "put_gamma_oi": 0.0,
            "call_charm_oi": 5.0,
            "put_charm_oi": 0.0,
        },
    ]

    with _temporary_whale_reversal_settings(reversal_spot_wall_distance_pct=0.05):
        result = whale_engine._classify_spot_wall_direction(rows, underlying_price=450.0)

    # Only 448 and 452 are within 5% of 450; those are both positive gamma
    assert result["gamma"] == "bullish"
    assert result["charm"] == "bullish"


def test_classify_spot_wall_direction_returns_mixed_on_empty_rows():
    result = whale_engine._classify_spot_wall_direction([], underlying_price=450.0)
    assert result == {"gamma": "mixed", "charm": "mixed"}


# ---------------------------------------------------------------------------
# Fix 3 — Confidence telemetry semantics tests
# ---------------------------------------------------------------------------


def test_reversal_confidence_returns_none_when_disabled():
    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_confidence_enabled=False,
    ):
        result = whale_engine._reversal_confidence(
            supportive_category_hits=3,
            contradictory_category_hits=0,
        )
    assert result is None


def test_reversal_confidence_returns_float_when_enabled():
    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_confidence_enabled=True,
    ):
        result = whale_engine._reversal_confidence(
            supportive_category_hits=3,
            contradictory_category_hits=0,
        )
    assert isinstance(result, float)
    assert result == 1.0


def test_whale_reversal_result_accepts_confidence_none():
    from engine.whale_engine import WhaleReversalResult

    result = WhaleReversalResult(verdict="neutral", reason="test", confidence=None)
    assert result.confidence is None


def test_whale_reversal_result_accepts_confidence_float():
    from engine.whale_engine import WhaleReversalResult

    result = WhaleReversalResult(verdict="confirm", reason="test", confidence=0.75)
    assert result.confidence == 0.75


# ---------------------------------------------------------------------------
# Fix 4 — Consolidated opening-signal tests
# ---------------------------------------------------------------------------


def test_infer_opening_signal_returns_true_for_all_opening_trades():
    from strategy.whale_filter import infer_opening_signal

    assert infer_opening_signal({"all_opening_trades": True}) is True
    assert infer_opening_signal({"all_opening_trades": False}) is False


def test_infer_opening_signal_returns_true_when_vol_greater_oi():
    from strategy.whale_filter import infer_opening_signal

    assert infer_opening_signal({"vol_greater_oi": True}) is True


def test_infer_opening_signal_returns_true_when_size_greater_oi():
    from strategy.whale_filter import infer_opening_signal

    assert infer_opening_signal({"size_greater_oi": True}) is True


def test_infer_opening_signal_returns_true_when_volume_oi_ratio_high():
    from strategy.whale_filter import infer_opening_signal

    assert infer_opening_signal({"volume_oi_ratio": 1.5}) is True
    assert infer_opening_signal({"volume_oi_ratio": 1.2}) is False  # boundary: > 1.2 required


def test_infer_opening_signal_returns_true_when_volume_exceeds_oi_times_1p2():
    from strategy.whale_filter import infer_opening_signal

    assert infer_opening_signal({"volume": 1500, "open_interest": 1000}) is True  # 1500 > 1200
    assert infer_opening_signal({"volume": 1000, "open_interest": 1000}) is False  # 1000 == 1000


def test_infer_opening_signal_returns_false_when_all_signals_absent():
    from strategy.whale_filter import infer_opening_signal

    assert infer_opening_signal({}) is False
    assert infer_opening_signal({"npp_zscore": 2.0}) is False


def test_whale_engine_alert_scoring_uses_same_opening_logic_as_filter():
    """Alert scoring via _opening_signal_from_alert_row delegates to infer_opening_signal."""
    row_with_all_opening = {
        "type": "call",
        "total_premium": 1_000_000.0,
        "all_opening_trades": True,
        "side": "ask",
    }
    row_via_vol_greater_oi = {
        "type": "call",
        "total_premium": 1_000_000.0,
        "vol_greater_oi": True,
        "side": "ask",
    }
    row_no_opening = {
        "type": "call",
        "total_premium": 1_000_000.0,
        "all_opening_trades": False,
        "volume": 100,
        "open_interest": 10_000,
        "side": "ask",
    }

    assert whale_engine._opening_signal_from_alert_row(row_with_all_opening) is True
    assert whale_engine._opening_signal_from_alert_row(row_via_vol_greater_oi) is True
    assert whale_engine._opening_signal_from_alert_row(row_no_opening) is False


# ---------------------------------------------------------------------------
# Fix 5 — Tide consensus tests
# ---------------------------------------------------------------------------


def test_classify_tide_direction_all_bullish():
    rows = _tide_rows(5_000_000.0, 5_000_000.0, 5_000_000.0)
    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_required_tide_samples=3,
        reversal_tide_min_directional_share=0.10,
    ):
        result = whale_engine._classify_tide_direction(rows)
    assert result == "bullish"


def test_classify_tide_direction_leading_mixed_then_bullish_returns_bullish():
    """Prior first-bar anchor bug would return 'mixed' for this input.
    The fixed consensus rule ignores the leading mixed bar."""
    # First bar: balanced (mixed). Bars 2-3: strongly bullish.
    mixed_then_bullish = _tide_rows(0.0, 5_000_000.0, 5_000_000.0)
    # Force 0.0 to produce a "mixed" classification via the directional share threshold
    mixed_then_bullish[0] = {
        "net_call_premium": 0.0,
        "net_put_premium": 0.0,
        "timestamp": mixed_then_bullish[0]["timestamp"],
    }
    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_required_tide_samples=3,
        reversal_tide_min_directional_share=0.10,
    ):
        result = whale_engine._classify_tide_direction(mixed_then_bullish)
    assert result == "bullish"


def test_classify_tide_direction_bearish_then_mixed_returns_bearish():
    rows = _tide_rows(-5_000_000.0, -5_000_000.0, 0.0)
    rows[-1] = {
        "net_call_premium": 0.0,
        "net_put_premium": 0.0,
        "timestamp": rows[-1]["timestamp"],
    }
    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_required_tide_samples=3,
        reversal_tide_min_directional_share=0.10,
    ):
        result = whale_engine._classify_tide_direction(rows)
    assert result == "bearish"


def test_classify_tide_direction_contradictory_returns_mixed():
    rows = _tide_rows(5_000_000.0, -5_000_000.0, 5_000_000.0)
    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_required_tide_samples=3,
        reversal_tide_min_directional_share=0.10,
    ):
        result = whale_engine._classify_tide_direction(rows)
    assert result == "mixed"


def test_classify_tide_direction_all_mixed_returns_mixed():
    rows = [
        {"net_call_premium": 0.0, "net_put_premium": 0.0, "timestamp": f"2026-03-29T09:{i:02d}:00Z"}
        for i in range(1, 4)
    ]
    with _temporary_whale_reversal_settings(
        enabled=True,
        reversal_required_tide_samples=3,
        reversal_tide_min_directional_share=0.10,
    ):
        result = whale_engine._classify_tide_direction(rows)
    assert result == "mixed"
