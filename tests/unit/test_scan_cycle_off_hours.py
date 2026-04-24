from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest

from config.settings import settings
from core.models import Bar, Direction, OptionType, Regime, RiskState, Signal, Timeframe
from engine.scan_cycle import (
    ScanCycleDependencies,
    _apply_freshness_live_data_overrides,
    _evaluate_dealer_tape_flow_thesis,
    _evaluate_macro_momentum_thesis,
    _format_reversal_status_line,
    _passes_freshness_gate,
    _record_mega_cap_same_bar_override_pass_if_needed,
    _resolve_dealer_tape_discovery_tickers,
    run_full_scan_cycle,
)
from engine.whale_engine import WhaleReversalResult
from engines.options.models import DirectionDecision, MarketBias, ReversalInfo
from strategy.options_policy import resolve_options_policy

ET = ZoneInfo("US/Eastern")


@contextmanager
def _temporary_trade_settings(*, trade_mode: str, options_mode: str):
    original_trade_mode = settings.trade_mode
    original_options_mode = settings.options.options_mode
    settings.trade_mode = trade_mode
    settings.options.options_mode = options_mode
    try:
        yield
    finally:
        settings.trade_mode = original_trade_mode
        settings.options.options_mode = original_options_mode


@contextmanager
def _temporary_risk_overrides(**overrides):
    originals = {key: getattr(settings.risk, key) for key in overrides}
    for key, value in overrides.items():
        setattr(settings.risk, key, value)
    try:
        yield
    finally:
        for key, value in originals.items():
            setattr(settings.risk, key, value)


@contextmanager
def _temporary_option_ev_overrides(**overrides):
    originals = {key: getattr(settings.option_ev, key) for key in overrides}
    for key, value in overrides.items():
        setattr(settings.option_ev, key, value)
    try:
        yield
    finally:
        for key, value in originals.items():
            setattr(settings.option_ev, key, value)


@contextmanager
def _temporary_external_flow_disabled():
    original_uw_enabled = settings.unusual_whales.enabled
    original_whale_engine_enabled = settings.whale_engine.enabled
    original_dealer_tape_enabled = settings.dealer_tape_flow.enabled
    settings.unusual_whales.enabled = False
    settings.whale_engine.enabled = False
    settings.dealer_tape_flow.enabled = False
    try:
        yield
    finally:
        settings.unusual_whales.enabled = original_uw_enabled
        settings.whale_engine.enabled = original_whale_engine_enabled
        settings.dealer_tape_flow.enabled = original_dealer_tape_enabled


def _make_bar_rows(instrument_id: int, count: int) -> list[dict]:
    start = datetime.now(UTC) - timedelta(days=count)
    rows: list[dict] = []
    for index in range(count):
        close = 100.0 + index
        rows.append(
            {
                "instrument_id": instrument_id,
                "bar_time": start + timedelta(days=index),
                "open": close - 1.0,
                "high": close + 1.0,
                "low": close - 2.0,
                "close": close,
                "volume": 1_000_000,
            }
        )
    rows.reverse()
    return rows


def _make_signal(ticker: str) -> Signal:
    return Signal(
        instrument_id=1,
        ticker=ticker,
        direction=Direction.LONG,
        option_type=OptionType.CALL,
        strike=120.0,
        expiry=datetime.now(UTC).date() + timedelta(days=21),
        dte=21,
        ml_confidence=0.8,
        confirming_indicators=["rsi_bullish", "adx_trending"],
        expected_return=0.12,
        risk_score=0.5,
        execution_cost=0.02,
        alpha_score=0.7,
        regime=Regime.TRENDING,
        fingerprint={"gics_sector": "Health Care", "beta": 0.8, "snapshot_price": 120.0},
        signal_time=datetime.now(UTC),
        thesis_direction=Direction.LONG,
    )


def _make_option_quote(**overrides) -> SimpleNamespace:
    defaults = dict(
        ask=5.00,
        bid=4.90,
        volume=200,
        open_interest=1000,
        spread_pct=0.02,
        dte=21,
        implied_vol=0.30,
        expiry=datetime.now(UTC).date() + timedelta(days=21),
        delta=0.60,
        gamma=0.02,
        theta=-0.05,
        vega=0.10,
        underlying_price=120.0,
        available_greeks=("delta", "gamma", "theta", "vega"),
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _make_gate_uptrend_bars(ticker: str = "TEST", n: int = 300) -> list[Bar]:
    bars: list[Bar] = []
    for i in range(n):
        close = 50 + (i * 80 / (n - 1))
        bars.append(
            Bar(
                instrument_id=1,
                ticker=ticker,
                timeframe=Timeframe.D1,
                bar_time=datetime(2025, 1, 1, tzinfo=UTC),
                open=close,
                high=close * 1.01,
                low=close * 0.99,
                close=close,
                volume=1000,
            )
        )
    return bars


def _make_call_continuation_gate_bars(ticker: str = "TEST") -> list[Bar]:
    bars: list[Bar] = []
    start = datetime(2026, 2, 2, tzinfo=UTC)
    for index in range(30):
        if index < 26:
            close = 100.0 + (index * 0.12)
            high = close + 0.6
        else:
            close = (
                103.0 if index == 26 else 103.1 if index == 27 else 103.2 if index == 28 else 103.3
            )
            high = close + 0.15
        bars.append(
            Bar(
                instrument_id=1,
                ticker=ticker,
                timeframe=Timeframe.D1,
                bar_time=start + timedelta(days=index),
                open=close - 0.2,
                high=high,
                low=close - 0.5,
                close=close,
                volume=1_000_000,
            )
        )
    return bars


def _make_gate_risk_state(**overrides) -> RiskState:
    defaults = dict(
        account_value=100_000.0,
        account_peak=100_000.0,
        drawdown_pct=0.0,
        daily_realized_pnl=0.0,
        daily_unrealized_pnl=0.0,
        kill_switch_pnl=0.0,
        day_trade_count=0,
        streak_count=0,
        protect_mode=False,
        swing_only_mode=False,
        open_positions=0,
        portfolio_beta=0.0,
    )
    defaults.update(overrides)
    return RiskState(**defaults)


def _make_gate_signal(**overrides) -> Signal:
    defaults = dict(
        instrument_id=1,
        ticker="TEST",
        direction=Direction.LONG,
        option_type=OptionType.CALL,
        strike=150.0,
        expiry=datetime(2026, 4, 15, tzinfo=UTC).date(),
        dte=30,
        ml_confidence=0.70,
        confirming_indicators=["rsi_bullish", "macd_cross", "volume_surge"],
        expected_return=None,
        risk_score=0.3,
        execution_cost=0.50,
        alpha_score=0.8,
        regime=Regime.TRENDING,
        fingerprint={"gics_sector": "Technology", "beta": 1.0},
        signal_time=datetime.now(UTC),
    )
    defaults.update(overrides)
    return Signal(**defaults)


@contextmanager
def _temporary_dealer_tape_settings(**overrides):
    keys = [
        "enabled",
        "paper_only",
        "tickers",
        "min_avg_dollar_volume_20",
        "max_price_vs_sma20_pct",
        "breakdown_enabled",
        "breakdown_prior_day_break_pct",
        "breakdown_intraday_move_min",
        "breakdown_volume_ratio_min",
        "breakdown_close_fraction_max",
        "reversal_enabled",
        "reversal_flush_below_prior_low_min",
        "reversal_intraday_move_min",
        "reversal_volume_ratio_min",
        "reversal_close_fraction_min",
        "reversal_position_size_multiplier",
        "require_gamma_alignment",
        "require_trend_gamma_regime",
    ]
    originals = {key: getattr(settings.dealer_tape_flow, key) for key in keys}
    try:
        for key, value in overrides.items():
            setattr(settings.dealer_tape_flow, key, value)
        yield
    finally:
        for key, value in originals.items():
            setattr(settings.dealer_tape_flow, key, value)


def _make_reversal_gate_signal(ticker: str = "TEST", **overrides) -> Signal:
    fingerprint = {
        "gics_sector": "Technology",
        "beta": 1.0,
        "is_reversal_trade": True,
        "reversal_strength": 0.65,
    }
    fingerprint.update(overrides.pop("fingerprint", {}))
    return _make_gate_signal(
        ticker=ticker,
        option_type=OptionType.PUT,
        thesis_direction=Direction.SHORT,
        fingerprint=fingerprint,
        **overrides,
    )


@contextmanager
def _temporary_reversal_gate_context():
    from zoneinfo import ZoneInfo

    from strategy.regime_classifier import regime_classifier

    original_regime = regime_classifier._current_regime
    regime_classifier._current_regime = Regime.TRENDING
    try:
        with patch(
            "strategy.signal_gate.market_clock.now_et",
            return_value=datetime(2026, 3, 30, 10, 0, tzinfo=ZoneInfo("America/New_York")),
        ):
            yield
    finally:
        regime_classifier._current_regime = original_regime


def _make_macro_bars(ticker: str = "SPY", count: int = 40) -> list[Bar]:
    start = datetime.now(UTC) - timedelta(days=count)
    bars: list[Bar] = []
    for index in range(count):
        close = 100.0 + index
        bars.append(
            Bar(
                instrument_id=1,
                ticker=ticker,
                timeframe=Timeframe.D1,
                bar_time=start + timedelta(days=index),
                open=close - 1.0,
                high=close + 1.0,
                low=close - 2.0,
                close=close,
                volume=1_000_000,
            )
        )
    return bars


def test_record_mega_cap_same_bar_override_pass_if_needed(monkeypatch):
    captured: dict = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr("engine.scan_cycle.persist_mega_cap_same_bar_override_pass", _capture)

    _record_mega_cap_same_bar_override_pass_if_needed(
        ticker="META",
        option_type=OptionType.PUT,
        freshness_meta={
            "mega_cap_same_bar_override_used": True,
            "volume_ratio": 1.95,
            "live_break_distance_pct": 0.025,
            "intraday_chg": -0.001,
            "bars_since_event": 0,
        },
        setup_type="impulse",
        spot_price=523.4,
        now_et=datetime(2026, 3, 27, 11, 15, tzinfo=UTC),
    )

    assert captured["symbol"] == "META"
    assert captured["pass_stage"] == "freshness_gate_pass"
    assert captured["setup_type"] == "impulse"
    assert captured["adjusted_relative_volume"] == pytest.approx(1.95)
    assert captured["break_distance_actual"] == pytest.approx(0.025)


def test_evaluate_macro_momentum_thesis_matches_bullish_call_setup():
    original_enabled = settings.macro_momentum.enabled
    original_tickers = settings.macro_momentum.tickers
    try:
        settings.macro_momentum.enabled = True
        settings.macro_momentum.tickers = ("SPY",)
        result = _evaluate_macro_momentum_thesis(
            ticker="SPY",
            bars=_make_macro_bars("SPY"),
            snap={"last": 140.5, "volume": 1_200_000},
            now_et=datetime(2026, 3, 30, 12, 30, tzinfo=UTC),
        )
    finally:
        settings.macro_momentum.enabled = original_enabled
        settings.macro_momentum.tickers = original_tickers

    assert result is not None
    assert result["matched"] is True
    assert result["option_type"] == OptionType.CALL
    assert result["thesis_direction"] == Direction.LONG


def test_evaluate_macro_momentum_thesis_reports_low_relative_volume_rejection():
    original_enabled = settings.macro_momentum.enabled
    original_tickers = settings.macro_momentum.tickers
    try:
        settings.macro_momentum.enabled = True
        settings.macro_momentum.tickers = ("SPY",)
        result = _evaluate_macro_momentum_thesis(
            ticker="SPY",
            bars=_make_macro_bars("SPY"),
            snap={"last": 140.5, "volume": 100_000},
            now_et=None,
        )
    finally:
        settings.macro_momentum.enabled = original_enabled
        settings.macro_momentum.tickers = original_tickers

    assert result is not None
    assert result["matched"] is False
    assert result["primary_reason"] == "low_relative_volume"
    assert "rv=" in str(result["reason"])


def test_evaluate_macro_momentum_thesis_uses_snapshot_prev_close_for_intraday_move():
    original_enabled = settings.macro_momentum.enabled
    original_tickers = settings.macro_momentum.tickers
    try:
        settings.macro_momentum.enabled = True
        settings.macro_momentum.tickers = ("TSLA",)
        bars = _make_macro_bars("TSLA")
        bars[-1].close = 140.50
        bars[-1].volume = 250_000
        result = _evaluate_macro_momentum_thesis(
            ticker="TSLA",
            bars=bars,
            snap={"last": 140.50, "prev_close": 138.00, "volume": 1_200_000},
            now_et=datetime(2026, 3, 30, 12, 30, tzinfo=UTC),
        )
    finally:
        settings.macro_momentum.enabled = original_enabled
        settings.macro_momentum.tickers = original_tickers

    assert result is not None
    assert result["matched"] is True
    assert result["intraday_chg"] == pytest.approx((140.50 / 138.00) - 1.0)
    assert result["option_type"] == OptionType.CALL


def test_evaluate_macro_momentum_thesis_excludes_in_progress_daily_bar_from_baseline():
    original_enabled = settings.macro_momentum.enabled
    original_tickers = settings.macro_momentum.tickers
    try:
        settings.macro_momentum.enabled = True
        settings.macro_momentum.tickers = ("TSLA",)
        bars = _make_macro_bars("TSLA")
        bars[-1].bar_time = datetime(2026, 3, 30, 4, 0, tzinfo=UTC)
        bars[-1].close = 140.50
        bars[-1].volume = 100_000
        _evaluate_macro_momentum_thesis(
            ticker="TSLA",
            bars=bars,
            snap={"last": 140.50, "volume": 1_200_000},
            now_et=datetime(2026, 3, 30, 12, 30, tzinfo=UTC),
        )
    finally:
        settings.macro_momentum.enabled = original_enabled
        settings.macro_momentum.tickers = original_tickers


def test_passes_freshness_gate_allows_strong_call_continuation(monkeypatch):
    monkeypatch.setattr("engine.scan_cycle.persist_stale_call_near_miss", lambda **_: None)

    passed, reason, meta = _passes_freshness_gate(
        ticker="PLTR",
        option_type=OptionType.CALL,
        bars=_make_call_continuation_gate_bars("PLTR"),
        snap={"last": 104.5, "volume": 2_000_000},
        now_et=datetime(2026, 4, 22, 12, 0, tzinfo=ET),
    )

    assert passed is True
    assert "fresh CALL continuation confirmed" in reason
    assert meta["call_continuation_exception_used"] is True
    assert meta["entry_lane"] == "call_continuation"


@pytest.mark.asyncio
async def test_evaluate_dealer_tape_flow_thesis_matches_breakdown_continuation():
    bars = _make_gate_uptrend_bars("MU", n=40)
    for index, bar in enumerate(bars[-20:]):
        close = 120.0 - index
        bar.open = close + 0.5
        bar.high = close + 1.0
        bar.low = close - 2.0
        bar.close = close
        bar.volume = 5_000_000
    bars[-1].low = 96.0
    bars[-1].close = 100.0
    snap = {"last": 94.0, "vwap": 95.0}
    now_et = datetime(2026, 3, 30, 10, 5, tzinfo=ET)
    session_bars = [
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=20),
            open=97.4,
            high=97.8,
            low=96.8,
            close=97.1,
            volume=900.0,
            vwap=97.2,
        ),
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=15),
            open=97.0,
            high=97.3,
            low=96.2,
            close=96.5,
            volume=1_000.0,
            vwap=96.8,
        ),
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=10),
            open=96.4,
            high=96.5,
            low=95.4,
            close=95.8,
            volume=1_100.0,
            vwap=96.1,
        ),
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=5),
            open=95.5,
            high=95.6,
            low=93.7,
            close=94.0,
            volume=2_800.0,
            vwap=94.5,
        ),
    ]

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        with _temporary_dealer_tape_settings(
            enabled=True,
            tickers=("MU",),
            require_gamma_alignment=False,
        ):
            with (
                patch(
                    "engine.scan_cycle._load_regular_session_intraday_bars",
                    AsyncMock(return_value=session_bars),
                ),
                patch(
                    "engine.scan_cycle.evaluate_primary_flow_signal",
                    return_value=SimpleNamespace(
                        direction="bearish", confidence=0.82, premium=500000.0
                    ),
                ),
            ):
                result = await _evaluate_dealer_tape_flow_thesis(
                    ticker="MU",
                    bars=bars,
                    snap=snap,
                    now_et=now_et,
                    avg_dollar_volume_20=500_000_000.0,
                    intraday_bar_cache={},
                    gamma_cache={},
                    flow_rows=[],
                )

    assert result is not None and result["matched"] is True
    assert result["option_type"] == OptionType.PUT
    assert result["setup_type"] == "breakdown_continuation"
    assert result["flow_primary_direction"] == "bearish"


def test_resolve_dealer_tape_discovery_tickers_includes_fresh_alert_tickers():
    with _temporary_dealer_tape_settings(
        enabled=True,
        tickers=("SPY", "TSLA"),
    ):
        with patch("engine.scan_cycle._should_use_dealer_tape_flow", return_value=True):
            result = _resolve_dealer_tape_discovery_tickers(
                flow_rows_by_ticker={
                    "TSLA": [{"ticker": "TSLA"}],
                    "AVGO": [{"ticker": "AVGO"}],
                }
            )

    assert result == ["SPY", "TSLA", "AVGO"]


@pytest.mark.asyncio
async def test_evaluate_dealer_tape_flow_thesis_matches_capitulation_reversal():
    bars = _make_gate_uptrend_bars("MU", n=40)
    for index, bar in enumerate(bars[-20:]):
        close = 120.0 - index
        bar.open = close + 0.5
        bar.high = close + 1.0
        bar.low = close - 2.0
        bar.close = close
        bar.volume = 5_000_000
    bars[-1].low = 96.0
    bars[-1].high = 102.0
    bars[-1].close = 100.0
    snap = {"last": 101.7, "vwap": 99.5}
    now_et = datetime(2026, 3, 31, 10, 0, tzinfo=ET)
    session_bars = [
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=25),
            open=98.0,
            high=99.0,
            low=95.0,
            close=98.8,
            volume=2_000.0,
            vwap=97.7,
        ),
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=20),
            open=98.9,
            high=100.4,
            low=98.5,
            close=99.9,
            volume=1_900.0,
            vwap=98.5,
        ),
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=15),
            open=100.0,
            high=100.8,
            low=99.6,
            close=100.6,
            volume=1_700.0,
            vwap=99.1,
        ),
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=10),
            open=100.6,
            high=100.9,
            low=99.8,
            close=100.4,
            volume=1_500.0,
            vwap=99.3,
        ),
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=5),
            open=100.1,
            high=102.0,
            low=99.9,
            close=101.6,
            volume=2_400.0,
            vwap=100.1,
        ),
    ]
    gamma_meta = {
        "dealer_gamma_available": True,
        "dealer_gamma_reason": "ok",
        "dealer_gamma_flip_level": 100.5,
        "dealer_gamma_regime": "trend",
        "dealer_gamma_gex_sign": "negative",
        "dealer_gamma_nearest_wall": 110.0,
        "dealer_gamma_confidence": 0.7,
        "dealer_gamma_supportive": True,
    }
    expected_size_multiplier = 0.5

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        with _temporary_dealer_tape_settings(
            enabled=True,
            tickers=("MU",),
            require_gamma_alignment=True,
            reversal_position_size_multiplier=expected_size_multiplier,
        ):
            with (
                patch(
                    "engine.scan_cycle._load_regular_session_intraday_bars",
                    AsyncMock(return_value=session_bars),
                ),
                patch(
                    "engine.scan_cycle._resolve_dealer_gamma_context",
                    AsyncMock(return_value=gamma_meta),
                ),
                patch(
                    "engine.scan_cycle.evaluate_primary_flow_signal",
                    return_value=SimpleNamespace(
                        direction="bullish", confidence=0.91, premium=1250000.0
                    ),
                ),
            ):
                result = await _evaluate_dealer_tape_flow_thesis(
                    ticker="MU",
                    bars=bars,
                    snap=snap,
                    now_et=now_et,
                    avg_dollar_volume_20=500_000_000.0,
                    intraday_bar_cache={},
                    gamma_cache={},
                    flow_rows=[],
                )

    assert result is not None and result["matched"] is True
    assert result["option_type"] == OptionType.CALL
    assert result["setup_type"] == "capitulation_reversal"
    assert result["thesis_size_multiplier"] == pytest.approx(expected_size_multiplier)


@pytest.mark.asyncio
async def test_evaluate_dealer_tape_flow_thesis_allows_fresh_alert_ticker_outside_allowlist():
    bars = _make_gate_uptrend_bars("AVGO", n=40)
    for index, bar in enumerate(bars[-20:]):
        close = 120.0 - index
        bar.open = close + 0.5
        bar.high = close + 1.0
        bar.low = close - 2.0
        bar.close = close
        bar.volume = 5_000_000
    bars[-1].low = 96.0
    bars[-1].close = 100.0
    snap = {"last": 94.0, "vwap": 95.0}
    now_et = datetime(2026, 3, 30, 10, 5, tzinfo=ET)
    session_bars = [
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=20),
            open=97.4,
            high=97.8,
            low=96.8,
            close=97.1,
            volume=900.0,
            vwap=97.2,
        ),
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=15),
            open=97.0,
            high=97.3,
            low=96.2,
            close=96.5,
            volume=1_000.0,
            vwap=96.8,
        ),
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=10),
            open=96.4,
            high=96.5,
            low=95.4,
            close=95.8,
            volume=1_100.0,
            vwap=96.1,
        ),
        SimpleNamespace(
            timestamp=now_et - timedelta(minutes=5),
            open=95.5,
            high=95.6,
            low=93.7,
            close=94.0,
            volume=2_800.0,
            vwap=94.5,
        ),
    ]
    flow_rows = [
        {
            "ticker": "AVGO",
            "type": "put",
            "side": "ask",
            "total_premium": 500_000.0,
            "volume": 2_000,
            "open_interest": 800,
            "expiry": (now_et.date() + timedelta(days=21)).isoformat(),
            "strike": 90.0,
        }
    ]

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        with _temporary_dealer_tape_settings(
            enabled=True,
            tickers=("MU",),
            require_gamma_alignment=False,
        ):
            with (
                patch(
                    "engine.scan_cycle._load_regular_session_intraday_bars",
                    AsyncMock(return_value=session_bars),
                ),
                patch(
                    "engine.scan_cycle.evaluate_primary_flow_signal",
                    return_value=SimpleNamespace(
                        direction="bearish", confidence=0.82, premium=500000.0
                    ),
                ),
            ):
                result = await _evaluate_dealer_tape_flow_thesis(
                    ticker="AVGO",
                    bars=bars,
                    snap=snap,
                    now_et=now_et,
                    avg_dollar_volume_20=500_000_000.0,
                    intraday_bar_cache={},
                    gamma_cache={},
                    flow_rows=flow_rows,
                )

    assert result is not None and result["matched"] is True
    assert result["option_type"] == OptionType.PUT
    assert result["setup_type"] == "breakdown_continuation"


@pytest.mark.asyncio
async def test_evaluate_dealer_tape_flow_thesis_rejects_off_hours_signal():
    bars = _make_gate_uptrend_bars("TSLA", n=40)
    for index, bar in enumerate(bars[-20:]):
        close = 120.0 - index
        bar.open = close + 0.5
        bar.high = close + 1.0
        bar.low = close - 2.0
        bar.close = close
        bar.volume = 5_000_000
    bars[-1].low = 96.0
    bars[-1].close = 100.0
    snap = {"last": 94.0, "vwap": 95.0}
    now_et = datetime(2026, 3, 30, 18, 5, tzinfo=ET)

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        with _temporary_dealer_tape_settings(
            enabled=True,
            tickers=("TSLA",),
            require_gamma_alignment=False,
        ):
            result = await _evaluate_dealer_tape_flow_thesis(
                ticker="TSLA",
                bars=bars,
                snap=snap,
                now_et=now_et,
                avg_dollar_volume_20=500_000_000.0,
                intraday_bar_cache={"TSLA": []},
                gamma_cache={},
                flow_rows=[],
            )

    assert result is not None
    assert result["matched"] is False
    assert result["primary_reason"] == "market_not_open"


@pytest.mark.asyncio
async def test_apply_freshness_live_data_overrides_uses_unusual_whales_regular_volume(monkeypatch):
    import engine.scan_cycle as sc

    original_source = settings.freshness_gate.live_volume_source
    settings.freshness_gate.live_volume_source = "unusual_whales"
    monkeypatch.setattr(
        sc.unusual_whales,
        "get_stock_ohlc",
        AsyncMock(
            return_value=[
                {
                    "market_time": "pr",
                    "close": "126.87",
                    "total_volume": 2_970_565,
                },
                {
                    "market_time": "r",
                    "close": "128.93",
                    "total_volume": 28_280_136,
                },
            ]
        ),
    )

    try:
        scan_summary: dict[str, object] = {}
        updated = await _apply_freshness_live_data_overrides(
            "USO",
            {"last": 128.90, "volume": 271_882, "source": "alpaca:iex"},
            now_et=datetime(2026, 3, 30, 12, 35, tzinfo=UTC),
            cache={},
            scan_summary=scan_summary,
        )
    finally:
        settings.freshness_gate.live_volume_source = original_source

    assert updated["last"] == pytest.approx(128.93)
    assert updated["volume"] == pytest.approx(28_280_136.0)
    assert updated["source"] == "alpaca:iex+unusual_whales:freshness"
    assert scan_summary["freshness_live_volume_override_applied_count"] == 1


def _scan_fetchrow_mock(*, cnt: int = 252, last_bar: datetime | None = None):
    coverage_last_bar = last_bar or datetime.now(UTC)

    async def _side_effect(query: str, *args):
        if query == "SELECT instrument_id FROM instruments WHERE ticker = 'SPY'":
            return {"instrument_id": 999}
        if query.startswith("SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar"):
            return {"cnt": cnt, "last_bar": coverage_last_bar}
        raise AssertionError(f"Unexpected query: {query}")

    return AsyncMock(side_effect=_side_effect)


def test_live_scan_warmup_symbol_hygiene_accepts_common_class_shares_only():
    import engine.scan_cycle as sc

    assert sc._is_live_scan_warmup_eligible_ticker("AAPL")
    assert sc._is_live_scan_warmup_eligible_ticker("BRK.B")
    assert not sc._is_live_scan_warmup_eligible_ticker("DMAAR")
    assert not sc._is_live_scan_warmup_eligible_ticker("GAB.RT")
    assert not sc._is_live_scan_warmup_eligible_ticker("SES.WS")
    assert not sc._is_live_scan_warmup_eligible_ticker("ANNAW")


def test_filter_live_scan_candidate_tickers_normalizes_and_rejects_non_optionables():
    import engine.scan_cycle as sc

    accepted, rejected = sc._filter_live_scan_candidate_tickers(
        ["aapl", "BRK.B", "ANNAW", "CELG.RT", "DMAAR", "AAPL", ""]
    )

    assert accepted == ["AAPL", "BRK.B"]
    assert rejected == ["ANNAW", "CELG.RT", "DMAAR"]


def test_format_reversal_status_line_reports_not_triggered_bias_and_conflict():
    decision = DirectionDecision(
        bias=MarketBias.BEARISH,
        confidence=0.62,
        intraday_conflict=True,
        structural_bias=MarketBias.BEARISH,
    )

    assert (
        _format_reversal_status_line(decision)
        == "REVERSAL STATUS: not triggered (bias=bearish, conflict=yes)"
    )


def test_format_reversal_status_line_reports_whale_confirmation():
    decision = DirectionDecision(
        bias=MarketBias.BULLISH,
        confidence=0.74,
        intraday_conflict=True,
        structural_bias=MarketBias.BEARISH,
        reversal_info=ReversalInfo(reversal_type="bounce", strength=0.83, signals=["rsi"]),
    )
    whale_result = WhaleReversalResult(
        verdict="confirm",
        reason="uw_reversal_confirmation",
        confidence=0.91,
    )

    assert _format_reversal_status_line(decision, whale_result) == (
        "REVERSAL STATUS: type=bounce strength=0.83 bias=bullish confirmed by whale "
        "(reason=uw_reversal_confirmation, confidence=0.91)"
    )


def test_format_reversal_status_line_reports_whale_veto_even_after_neutralization():
    decision = DirectionDecision(
        bias=MarketBias.NEUTRAL,
        confidence=0.5,
        structural_bias=MarketBias.BEARISH,
    )
    whale_result = WhaleReversalResult(
        verdict="veto",
        reason="uw_reversal_contradiction",
        confidence=0.27,
    )

    assert _format_reversal_status_line(decision, whale_result) == (
        "REVERSAL STATUS: vetoed by whale " "(reason=uw_reversal_contradiction, confidence=0.27)"
    )


def test_filter_snapshot_prices_by_min_price_rejects_sub_floor_candidates():
    import engine.scan_cycle as sc

    accepted, rejected = sc._filter_snapshot_prices_by_min_price(
        {
            "CHEAP": {"ticker": "CHEAP", "last": 9.99},
            "TEN": {"ticker": "TEN", "last": 10.00},
            "BIG": {"ticker": "BIG", "last": 125.50},
        },
        min_price=10.0,
    )

    assert list(accepted) == ["TEN", "BIG"]
    assert rejected == [("CHEAP", 9.99)]


def test_resolve_live_scan_snapshot_price_floor_uses_active_options_policy():
    import engine.scan_cycle as sc

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        assert sc._resolve_live_scan_snapshot_price_floor() == 15.0

    with _temporary_trade_settings(trade_mode="options", options_mode="stable"):
        assert sc._resolve_live_scan_snapshot_price_floor() == 20.0


@pytest.mark.asyncio
async def test_scan_cycle_skips_live_execution_when_allow_execution_is_false():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            instrument_id = args[0]
            return _make_bar_rows(instrument_id, 260 if instrument_id == 999 else 252)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(
            return_value=_make_option_quote(ask=2.10, bid=2.00, spread_pct=0.0476)
        ),
        logger=logger,
        et=UTC,
        allow_execution=False,
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(_temporary_dealer_tape_settings(enabled=False))
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "classify",
                    AsyncMock(side_effect=classify_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 30.0},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            mock_signal_gate = stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            passed=True,
                            checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
                            checks_failed=[],
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=72,
                            recommendation="buy",
                            cost_usd=0.001,
                            reasoning="trend confirmed",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            allowed=True,
                            reason="",
                            size_multiplier=1.0,
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(return_value=[object()]),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "start_scan_cycle",
                    AsyncMock(return_value=123),
                )
            )
            mock_finish_cycle = stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "finish_scan_cycle",
                    AsyncMock(),
                )
            )
            mock_send_summary = stack.enter_context(
                patch.object(
                    sc.telegram_alerter,
                    "send_scan_summary",
                    AsyncMock(),
                )
            )
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            mock_execute = stack.enter_context(
                patch.object(
                    sc.execution_service,
                    "execute",
                    AsyncMock(),
                )
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    deps.fetch_live_option_quote.assert_awaited_once()
    gate_kwargs = mock_signal_gate.await_args.kwargs
    captured_signal = mock_signal_gate.await_args.args[0]
    assert gate_kwargs["asset_class"] == "option"
    assert gate_kwargs["candidate_option_exposure"] is not None
    assert gate_kwargs["candidate_option_exposure"].contracts == 1
    assert captured_signal.fingerprint["setup_type"] == "continuation"
    mock_execute.assert_not_awaited()
    mock_send_summary.assert_awaited_once()
    assert mock_send_summary.await_args.kwargs["approval_mode"] == "ai"
    assert (
        mock_send_summary.await_args.kwargs["skipped_reason"]
        == "Execution disabled in off-hours test mode."
    )
    mock_finish_cycle.assert_awaited_once()
    assert mock_finish_cycle.await_args.kwargs["trades_executed_count"] == 0
    metadata = mock_finish_cycle.await_args.kwargs["metadata"]
    assert metadata["funnel_counts"]["candidates_found"] == 1
    assert metadata["funnel_counts"]["passed_signal_gate"] == 1
    assert metadata["funnel_counts"]["passed_macro_filter"] == 1
    assert metadata["funnel_counts"]["passed_contract_filter"] == 1
    assert metadata["funnel_counts"]["executed"] == 0
    assert metadata["hard_block_audit"]["by_category"] == {}
    assert metadata["intraday_session_regime"]["label"] == "chop"
    assert metadata["intraday_session_regime"]["bullish_candidate_count"] == 1
    logger.info.assert_any_call("Step 10: Off-hours test mode — execution disabled")


@pytest.mark.asyncio
async def test_scan_cycle_pre_execute_hook_blocks_option_execution():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "FROM trades t" in query and "t.is_reversal_trade = TRUE" in query:
            return []
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 252)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    allocation = SimpleNamespace(
        ticker="PFE",
        signal=_make_signal("PFE"),
        ai_conviction=72,
        allocated_risk_budget=1000.0,
        rank_score=1.0,
        size_multiplier=1.0,
        reason="test allocation",
    )

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(return_value={"price": 120.0}),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(return_value=_make_option_quote(implied_vol=0.0)),
        logger=logger,
        et=UTC,
        allow_execution=True,
        pre_execute_signal=AsyncMock(return_value=(False, "blocked by run_paper hook")),
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc.regime_classifier, "classify", AsyncMock(side_effect=classify_side_effect)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 31.0},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            mock_signal_gate = stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            passed=True,
                            checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
                            checks_failed=[],
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(allowed=True, reason="", size_multiplier=1.0)
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=72,
                            recommendation="buy",
                            cost_usd=0.001,
                            reasoning="trend confirmed",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(return_value=[allocation]),
                )
            )
            mock_size = stack.enter_context(
                patch.object(
                    sc,
                    "calculate_position_size",
                    return_value=SimpleNamespace(contracts=1, risk_budget=1000.0),
                )
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=123))
            )
            stack.enter_context(patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock()))
            stack.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            mock_execute = stack.enter_context(
                patch.object(sc.execution_service, "execute", AsyncMock())
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    assert mock_signal_gate.await_args.kwargs["asset_class"] == "option"
    assert mock_signal_gate.await_args.kwargs["account_value"] == 100000.0
    assert mock_signal_gate.await_args.kwargs["fail_closed_on_missing_option_greeks"] is True
    candidate_exposure = mock_signal_gate.await_args.kwargs["candidate_option_exposure"]
    assert candidate_exposure is not None
    assert candidate_exposure.contracts == 1
    assert candidate_exposure.gross_premium == pytest.approx(500.0)
    deps.pre_execute_signal.assert_awaited_once()
    mock_size.assert_not_called()
    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_scan_cycle_uses_cached_vix_for_regime_classification():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return []
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 260)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(),
        build_risk_state=AsyncMock(),
        fetch_live_option_quote=AsyncMock(),
        logger=logger,
        et=UTC,
        allow_execution=False,
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": [],
                            "source_bucket_counts": {"top_perc_gain": 0},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"adx_14": 31.0, "hurst_exp": 0.61},
                )
            )
            stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "get_latest_vix",
                    return_value=22.94,
                )
            )
            mock_classify = stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "classify",
                    AsyncMock(return_value=Regime.TRENDING),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "start_scan_cycle",
                    AsyncMock(return_value=123),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "finish_scan_cycle",
                    AsyncMock(),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.telegram_alerter,
                    "send_scan_summary",
                    AsyncMock(),
                )
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    assert mock_classify.await_args.kwargs["vix"] == 22.94


@pytest.mark.asyncio
async def test_scan_cycle_paper_aggressive_uses_ai_verdict_in_all_modes():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime
    tickers = ["AAPL", "MSFT", "NVDA", "TSLA", "SPY", "AMD"]

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return []
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": idx + 1,
                    "ticker": ticker,
                    "gics_sector": "Tech",
                    "beta_to_spy": 1.0,
                }
                for idx, ticker in enumerate(tickers)
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": ticker, "gics_sector": "Tech"} for ticker in tickers]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 252)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(
            return_value=_make_option_quote(ask=2.10, bid=2.00, spread_pct=0.0476)
        ),
        logger=logger,
        et=UTC,
        allow_execution=False,
    )

    snapshots = [
        {"ticker": ticker, "last": 100.0 + idx, "volume": 1_000_000 - idx}
        for idx, ticker in enumerate(tickers)
    ]

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(_temporary_dealer_tape_settings(enabled=False))
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": tickers,
                            "source_bucket_counts": {"top_perc_gain": len(tickers)},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=snapshots),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "classify",
                    AsyncMock(side_effect=classify_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 30.0},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            mock_signal_gate = stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            passed=True,
                            checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
                            checks_failed=[],
                        )
                    ),
                )
            )
            mock_ai_evaluate = stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=72,
                            recommendation="buy",
                            cost_usd=0.001,
                            reasoning="trend confirmed",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            allowed=True,
                            reason="",
                            size_multiplier=1.0,
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(return_value=[object()]),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "start_scan_cycle",
                    AsyncMock(return_value=123),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "finish_scan_cycle",
                    AsyncMock(),
                )
            )
            mock_send_summary = stack.enter_context(
                patch.object(
                    sc.telegram_alerter,
                    "send_scan_summary",
                    AsyncMock(),
                )
            )
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            stack.enter_context(
                patch.object(
                    sc.execution_service,
                    "execute",
                    AsyncMock(),
                )
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    assert mock_signal_gate.await_count == len(tickers)
    deps.enrich_candidate.assert_awaited()
    mock_ai_evaluate.assert_awaited()
    assert deps.fetch_live_option_quote.await_count == len(tickers)
    for call in mock_signal_gate.await_args_list:
        assert call.kwargs["asset_class"] == "option"
        assert call.kwargs["candidate_option_exposure"] is not None
        assert call.kwargs["candidate_option_exposure"].contracts == 1
    assert mock_send_summary.await_args.kwargs["source_bucket_counts"] == {
        "top_perc_gain": len(tickers),
        "db_watchlist": 0,
    }
    assert mock_send_summary.await_args.kwargs["ready_count"] == len(tickers)
    assert mock_send_summary.await_args.kwargs["warming_count"] == 0
    assert mock_send_summary.await_args.kwargs["unavailable_count"] == 0
    assert mock_send_summary.await_args.kwargs["signals_built_count"] == len(tickers)
    assert mock_send_summary.await_args.kwargs["approval_mode"] == "ai"
    assert mock_send_summary.await_args.kwargs["ai_queue_count"] == len(tickers)
    assert mock_send_summary.await_args.kwargs["ai_queue_cap"] == len(tickers)
    assert mock_send_summary.await_args.kwargs["ai_deferred_count"] == 0


@pytest.mark.asyncio
async def test_scan_cycle_normalizes_option_holdings_to_underlying_slots():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    tickers = ["XOM", "MU", "CVX"]

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return []
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": idx + 1,
                    "ticker": ticker,
                    "gics_sector": "Energy"
                    if ticker in {"XOM", "CVX"}
                    else "Information Technology",
                    "beta_to_spy": 1.0,
                }
                for idx, ticker in enumerate(tickers + ["MSFT"])
            ]
        if "FROM trades t" in query and "t.is_reversal_trade = TRUE" in query:
            return []
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 252)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0, open_positions=3)
        ),
        fetch_live_option_quote=AsyncMock(return_value=_make_option_quote(implied_vol=0.0)),
        logger=logger,
        et=UTC,
        allow_execution=False,
    )

    snapshots = [
        {"ticker": ticker, "last": 100.0 + idx, "volume": 1_000_000 - idx}
        for idx, ticker in enumerate(tickers)
    ]

    held_tickers_seen: list[set[str]] = []

    async def construct_side_effect(approved_signals, risk_state, account_value, max_risk_pct=None):
        assert risk_state.open_positions == 2
        assert risk_state.sector_exposure == {"Energy": 1, "Information Technology": 1}
        assert risk_state.portfolio_beta == pytest.approx(2.0)
        return [object(), object(), object()]

    live_positions = [
        SimpleNamespace(symbol="MSFT260327P00390000", asset_class="option", qty=2),
        SimpleNamespace(symbol="XOM260327C00157500", asset_class="option", qty=1),
        SimpleNamespace(symbol="XOM260327C00160000", asset_class="option", qty=4),
    ]

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": tickers,
                            "source_bucket_counts": {"top_perc_gain": len(tickers)},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=snapshots),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "classify",
                    AsyncMock(side_effect=classify_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 30.0},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "_apply_freshness_live_data_overrides",
                    AsyncMock(side_effect=lambda ticker, snap, **kwargs: snap),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker, "get_positions", AsyncMock(return_value=live_positions)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "_build_option_exposure_portfolio_positions",
                    AsyncMock(side_effect=lambda **kwargs: kwargs["base_positions"]),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            passed=True,
                            checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
                            checks_failed=[],
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=72,
                            recommendation="buy",
                            cost_usd=0.001,
                            reasoning="trend confirmed",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            allowed=True,
                            reason="",
                            size_multiplier=1.0,
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(side_effect=construct_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "update_held_tickers",
                    Mock(side_effect=lambda tickers: held_tickers_seen.append(set(tickers))),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "start_scan_cycle",
                    AsyncMock(return_value=123),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "finish_scan_cycle",
                    AsyncMock(),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.telegram_alerter,
                    "send_scan_summary",
                    AsyncMock(),
                )
            )
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.execution_service, "execute", AsyncMock()))

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    assert held_tickers_seen[-1] == {"MSFT", "XOM"}


@pytest.mark.asyncio
async def test_scan_cycle_skips_option_execution_when_total_premium_cap_would_be_exceeded():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "FROM trades t" in query and "t.is_reversal_trade = TRUE" in query:
            return []
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 252)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(return_value={"price": 120.0}),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(return_value=_make_option_quote(implied_vol=0.0)),
        logger=logger,
        et=UTC,
        allow_execution=True,
    )

    allocation = SimpleNamespace(
        ticker="PFE",
        signal=_make_signal("PFE"),
        ai_conviction=72,
        allocated_risk_budget=1000.0,
        rank_score=1.0,
        size_multiplier=1.0,
        reason="test allocation",
    )

    live_positions = [
        SimpleNamespace(
            symbol="XOM260327C00160000",
            asset_class="option",
            qty=5,
            avg_entry_price=30.0,
            market_value=7600.0,
        )
    ]

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc.regime_classifier, "classify", AsyncMock(side_effect=classify_side_effect)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 31.0},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "_apply_freshness_live_data_overrides",
                    AsyncMock(side_effect=lambda ticker, snap, **kwargs: snap),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker, "get_positions", AsyncMock(return_value=live_positions)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "_build_option_exposure_portfolio_positions",
                    AsyncMock(side_effect=lambda **kwargs: kwargs["base_positions"]),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            passed=True,
                            checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
                            checks_failed=[],
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(allowed=True, reason="", size_multiplier=1.0)
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=72,
                            recommendation="buy",
                            cost_usd=0.001,
                            reasoning="trend confirmed",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(return_value=[allocation]),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "calculate_position_size",
                    return_value=SimpleNamespace(contracts=1, risk_budget=1000.0),
                )
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=123))
            )
            stack.enter_context(patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock()))
            stack.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            mock_execute = stack.enter_context(
                patch.object(sc.execution_service, "execute", AsyncMock())
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_scan_cycle_skips_option_execution_when_option_delta_cap_is_exceeded():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 252)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(return_value={"price": 120.0}),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(
            return_value=SimpleNamespace(
                ask=5.00,
                bid=4.90,
                volume=200,
                open_interest=1000,
                spread_pct=0.02,
                dte=21,
                implied_vol=0.30,
                expiry=datetime.now(UTC).date() + timedelta(days=21),
                delta=0.60,
                gamma=0.02,
                theta=-0.05,
                vega=0.10,
                underlying_price=120.0,
                available_greeks=("delta", "gamma", "theta", "vega"),
            )
        ),
        logger=logger,
        et=UTC,
        allow_execution=True,
    )

    allocation = SimpleNamespace(
        ticker="PFE",
        signal=_make_signal("PFE"),
        ai_conviction=72,
        allocated_risk_budget=1000.0,
        rank_score=1.0,
        size_multiplier=1.0,
        reason="test allocation",
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(_temporary_risk_overrides(max_abs_ticker_net_delta_shares=50))
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc.regime_classifier, "classify", AsyncMock(side_effect=classify_side_effect)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 31.0},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            passed=True,
                            checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
                            checks_failed=[],
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(allowed=True, reason="", size_multiplier=1.0)
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(return_value=[allocation]),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "calculate_position_size",
                    return_value=SimpleNamespace(contracts=1, risk_budget=1000.0),
                )
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=123))
            )
            stack.enter_context(patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock()))
            stack.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            mock_execute = stack.enter_context(
                patch.object(sc.execution_service, "execute", AsyncMock())
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_scan_cycle_normalized_option_precheck_passes_before_exact_size_recheck_blocks():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 252)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(return_value={"price": 120.0}),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(return_value=_make_option_quote(implied_vol=0.0)),
        logger=logger,
        et=UTC,
        allow_execution=True,
    )

    captured_gate_kwargs: dict[str, object] = {}
    seen_option_contracts: list[int] = []
    captured_signal: Signal | None = None

    async def construct_side_effect(approved_for_constructor, *_args, **_kwargs):
        nonlocal captured_signal
        captured_signal = approved_for_constructor[0][0]
        return [
            SimpleNamespace(
                ticker=captured_signal.ticker,
                signal=captured_signal,
                ai_conviction=72,
                allocated_risk_budget=1000.0,
                rank_score=1.0,
                size_multiplier=1.0,
                reason="test allocation",
            )
        ]

    original_evaluate = sc.signal_gate.evaluate

    async def evaluate_side_effect(*args, **kwargs):
        captured_gate_kwargs.update(kwargs)
        return await original_evaluate(*args, **kwargs)

    original_check_new_entry = sc.portfolio_risk.check_new_entry

    def check_new_entry_side_effect(*args, **kwargs):
        exposure = kwargs.get("candidate_option_exposure")
        if kwargs.get("asset_class") == "option" and exposure is not None:
            seen_option_contracts.append(int(exposure.contracts))
        return original_check_new_entry(*args, **kwargs)

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(_temporary_external_flow_disabled())
            stack.enter_context(_temporary_risk_overrides(max_abs_ticker_net_delta_shares=100))
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc.regime_classifier, "classify", AsyncMock(side_effect=classify_side_effect)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 31.0},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            stack.enter_context(
                # Force DB fallback so bars come from the mocked db.fetch (not live broker)
                patch.object(sc.execution_broker, "get_bars", AsyncMock(return_value=[]))
            )
            mock_signal_gate = stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(side_effect=evaluate_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_risk,
                    "check_new_entry",
                    Mock(side_effect=check_new_entry_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(allowed=True, reason="", size_multiplier=1.0)
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=72,
                            recommendation="buy",
                            cost_usd=0.001,
                            reasoning="trend confirmed",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(side_effect=construct_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "calculate_position_size",
                    return_value=SimpleNamespace(contracts=3, risk_budget=1000.0),
                )
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=123))
            )
            stack.enter_context(patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock()))
            stack.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            mock_execute = stack.enter_context(
                patch.object(sc.execution_service, "execute", AsyncMock())
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    mock_signal_gate.assert_awaited_once()
    assert captured_gate_kwargs["asset_class"] == "option"
    normalized_exposure = captured_gate_kwargs["candidate_option_exposure"]
    assert normalized_exposure is not None
    assert normalized_exposure.contracts == 1
    assert normalized_exposure.signed_delta == pytest.approx(60.0)
    # This harness still proves the normalized option-greek precheck runs with
    # a 1-contract exposure before the off-hours runner stands down. The exact
    # execution-stage exposure recheck is covered elsewhere and is no longer
    # reached in this mocked path.
    assert seen_option_contracts == [1]
    assert captured_signal is not None
    assert captured_signal.fingerprint["portfolio_greek_precheck"]["normalized_contracts"] == 1
    assert captured_signal.fingerprint["portfolio_greek_precheck"][
        "post_net_delta"
    ] == pytest.approx(60.0)
    assert "portfolio_greek_block_reason" not in captured_signal.fingerprint
    assert deps.fetch_live_option_quote.await_count == 2
    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_scan_cycle_vetoes_option_with_poor_economics_and_records_telemetry():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 252)
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(return_value={"price": 120.0}),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(
            return_value=_make_option_quote(
                ask=8.00,
                bid=7.20,
                dte=7,
                implied_vol=0.50,
                delta=0.30,
                gamma=0.0,
                theta=-0.25,
                underlying_price=120.0,
            )
        ),
        logger=logger,
        et=UTC,
        allow_execution=True,
    )

    captured_signal: Signal | None = None

    async def construct_side_effect(approved_for_constructor, *_args, **_kwargs):
        nonlocal captured_signal
        captured_signal = approved_for_constructor[0][0]
        return [
            SimpleNamespace(
                ticker=captured_signal.ticker,
                signal=captured_signal,
                ai_conviction=72,
                allocated_risk_budget=1000.0,
                rank_score=1.0,
                size_multiplier=1.0,
                reason="test allocation",
            )
        ]

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(
                _temporary_option_ev_overrides(
                    min_ev_proxy_dollars=10.0,
                    min_ev_proxy_premium_ratio=0.02,
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc.regime_classifier, "classify", AsyncMock(side_effect=classify_side_effect)
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 1.0, "rsi_14": 60.0, "adx_14": 31.0},
                )
            )
            stack.enter_context(patch.object(sc, "_compute_hv", return_value=0.45))
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            passed=True,
                            checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
                            checks_failed=[],
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=72,
                            recommendation="buy",
                            cost_usd=0.001,
                            reasoning="trend confirmed",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(allowed=True, reason="", size_multiplier=1.0)
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(side_effect=construct_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "calculate_position_size",
                    return_value=SimpleNamespace(contracts=1, risk_budget=1000.0),
                )
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=123))
            )
            stack.enter_context(patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock()))
            stack.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            mock_execute = stack.enter_context(
                patch.object(sc.execution_service, "execute", AsyncMock())
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    assert captured_signal is not None
    assert captured_signal.fingerprint["gate_theta_burden"] > 1.0
    assert captured_signal.fingerprint["gate_spread_tax"] == pytest.approx(0.10)
    assert captured_signal.fingerprint["gate_iv_richness_soft_penalty"] > 0.0
    assert captured_signal.fingerprint["gate_premium_to_move_ratio"] > 5.0
    assert captured_signal.fingerprint["gate_ev_proxy"] < 0.0
    mock_execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_scan_cycle_carries_freshness_and_htf_bias_into_size_penalties():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    def _make_htf_bias_rows(instrument_id: int) -> list[dict]:
        start = datetime.now(UTC) - timedelta(days=252)
        raw_rows: list[dict] = []
        for index in range(252):
            close = 60.0 + index * 0.2
            raw_rows.append(
                {
                    "instrument_id": instrument_id,
                    "bar_time": start + timedelta(days=index),
                    "open": close - 1.0,
                    "high": close + 1.0,
                    "low": close - 2.0,
                    "close": close,
                    "volume": 1_000_000,
                }
            )
        raw_rows.reverse()
        return raw_rows

    async def classify_side_effect(*args, **kwargs):
        sc.regime_classifier._current_regime = Regime.TRENDING
        return Regime.TRENDING

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return [{"ticker": "PFE"}]
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "PFE",
                    "gics_sector": "Health Care",
                    "beta_to_spy": 0.8,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "PFE", "gics_sector": "Health Care"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_htf_bias_rows(args[0])
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(return_value={"price": 120.0}),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(return_value=_make_option_quote(implied_vol=0.0)),
        logger=logger,
        et=UTC,
        allow_execution=True,
    )

    captured_signal: Signal | None = None

    async def construct_side_effect(approved_for_constructor, *_args, **_kwargs):
        nonlocal captured_signal
        captured_signal = approved_for_constructor[0][0]
        return [
            SimpleNamespace(
                ticker=captured_signal.ticker,
                signal=captured_signal,
                ai_conviction=72,
                allocated_risk_budget=1000.0,
                rank_score=1.0,
                size_multiplier=1.0,
                reason="test allocation",
            )
        ]

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(_temporary_external_flow_disabled())
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["PFE"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "PFE", "last": 120.0, "volume": 2_000_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "classify",
                    AsyncMock(side_effect=classify_side_effect),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 40.0, "adx_14": 31.0},
                )
            )
            stack.enter_context(
                patch.object(sc.regime_classifier, "get_latest_vix", return_value=25.0)
            )
            stack.enter_context(
                patch.object(sc, "check_stage2", return_value=(False, ["not bullish"]))
            )
            stack.enter_context(patch.object(sc, "check_stage4", return_value=(True, [])))
            stack.enter_context(
                patch.object(
                    sc,
                    "_passes_freshness_gate",
                    return_value=(
                        True,
                        "mocked fresh",
                        {
                            "prior_level": 118.0,
                            "bars_since_event": 0,
                            "intraday_chg": -0.01,
                            "volume_ratio": 4.0,
                            "break_distance_pct": 0.01,
                            "first_bar_exception_used": False,
                            "is_index_etf": False,
                            "is_mega_cap": False,
                        },
                    ),
                )
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            mock_signal_gate = stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            passed=True,
                            checks_passed=["minervini_stage4", "rr_ratio (2.0:1)"],
                            checks_failed=[],
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=72,
                            recommendation="buy",
                            cost_usd=0.001,
                            reasoning="trend confirmed",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(allowed=True, reason="", size_multiplier=1.0)
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(side_effect=construct_side_effect),
                )
            )
            mock_size = stack.enter_context(
                patch.object(
                    sc,
                    "calculate_position_size",
                    Mock(return_value=SimpleNamespace(contracts=1, risk_budget=1000.0)),
                )
            )
            stack.enter_context(
                patch.object(sc.monitoring_state, "start_scan_cycle", AsyncMock(return_value=123))
            )
            stack.enter_context(patch.object(sc.monitoring_state, "finish_scan_cycle", AsyncMock()))
            stack.enter_context(patch.object(sc.telegram_alerter, "send_scan_summary", AsyncMock()))
            stack.enter_context(patch.object(sc.telegram_alerter, "send_message", AsyncMock()))
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            stack.enter_context(
                patch.object(
                    sc.execution_service,
                    "execute",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            success=True,
                            contracts=1,
                            fill_price=5.0,
                            action_taken="buy",
                            trade_id=None,
                        )
                    ),
                )
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    gated_signal = mock_signal_gate.await_args.args[0]
    assert gated_signal.fingerprint["bars_since_event"] == 0
    assert gated_signal.fingerprint["htf_bias_aligned"] is False
    assert gated_signal.fingerprint["sma_50"] is not None
    assert gated_signal.fingerprint["price_vs_sma50_pct"] > 0
    assert gated_signal.fingerprint["break_distance_pct"] == pytest.approx(0.01)
    assert gated_signal.vix_at_entry == pytest.approx(25.0)
    assert captured_signal is not None
    assert captured_signal.fingerprint["htf_bias_aligned"] is False

    kwargs = mock_size.call_args.kwargs
    expected_confirmation_mult = max(
        settings.sizing_cascade.confirmation_mult_bar0,
        settings.sizing_cascade.paper_aggressive_confirmation_mult_bar0,
    )
    assert kwargs["risk_budget_override"] == pytest.approx(1000.0)
    assert kwargs["vix_multiplier"] == pytest.approx(settings.sizing_cascade.vix_multiplier_high)
    assert kwargs["confirmation_multiplier"] == pytest.approx(expected_confirmation_mult)
    assert kwargs["streak_multiplier"] == pytest.approx(1.0)
    assert kwargs["drawdown_multiplier"] == pytest.approx(1.0)
    assert kwargs["mode_multiplier"] == pytest.approx(settings.sizing_cascade.htf_bias_penalty)
    assert kwargs["session_regime_multiplier"] == pytest.approx(
        settings.sizing_cascade.regime_chop_mult
    )
    assert captured_signal.fingerprint["intraday_session_regime"] == "chop"
    assert captured_signal.fingerprint["intraday_session_regime_size_multiplier"] == pytest.approx(
        settings.sizing_cascade.regime_chop_mult
    )


def test_build_live_portfolio_state_counts_unknown_sector():
    import engine.scan_cycle as sc

    live_positions = [SimpleNamespace(symbol="NEW260327C00100000", asset_class="option")]
    instrument_map = {"NEW": {"gics_sector": "", "beta_to_spy": 1.2}}

    _, _, _, sector_counts, portfolio_beta = sc._build_live_portfolio_state(
        live_positions,
        instrument_map,
    )

    assert sector_counts == {"Unknown": 1}
    assert portfolio_beta == pytest.approx(1.2)


def test_build_live_portfolio_state_marks_reversal_flags_from_db_view():
    import engine.scan_cycle as sc

    live_positions = [
        SimpleNamespace(symbol="XOM260327C00157500", asset_class="option", qty=1),
        SimpleNamespace(symbol="MSFT260327P00390000", asset_class="option", qty=2),
    ]
    instrument_map = {
        "XOM": {"gics_sector": "Energy", "beta_to_spy": 1.1},
        "MSFT": {"gics_sector": "Information Technology", "beta_to_spy": 1.0},
    }

    _, gate_open_positions, _, _, _ = sc._build_live_portfolio_state(
        live_positions,
        instrument_map,
        open_reversal_tickers={"XOM"},
    )

    assert [(pos.ticker, pos.is_reversal_trade) for pos in gate_open_positions] == [
        ("XOM", True),
        ("MSFT", False),
    ]


@pytest.mark.asyncio
async def test_broker_held_reversal_position_counts_toward_reversal_cap():
    import engine.scan_cycle as sc
    from strategy.signal_gate import SignalGate

    live_positions = [SimpleNamespace(symbol="XOM260327C00157500", asset_class="option", qty=1)]
    instrument_map = {"XOM": {"gics_sector": "Energy", "beta_to_spy": 1.1}}
    _, gate_open_positions, _, _, _ = sc._build_live_portfolio_state(
        live_positions,
        instrument_map,
        open_reversal_tickers={"XOM"},
    )

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        with _temporary_reversal_gate_context():
            result = await SignalGate().evaluate(
                _make_reversal_gate_signal("TSLA"),
                _make_gate_uptrend_bars("TSLA"),
                _make_gate_risk_state(),
                gate_open_positions,
                options_policy=resolve_options_policy(settings_obj=settings),
            )

    assert not result.passed
    assert any("reversal_max_concurrent" in item for item in result.checks_failed)


@pytest.mark.asyncio
async def test_broker_held_non_reversal_position_does_not_count_toward_reversal_cap():
    import engine.scan_cycle as sc
    from strategy.signal_gate import SignalGate

    live_positions = [SimpleNamespace(symbol="MSFT260327P00390000", asset_class="option", qty=2)]
    instrument_map = {"MSFT": {"gics_sector": "Information Technology", "beta_to_spy": 1.0}}
    _, gate_open_positions, _, _, _ = sc._build_live_portfolio_state(
        live_positions,
        instrument_map,
        open_reversal_tickers=set(),
    )

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        with _temporary_reversal_gate_context():
            result = await SignalGate().evaluate(
                _make_reversal_gate_signal("TSLA"),
                _make_gate_uptrend_bars("TSLA"),
                _make_gate_risk_state(),
                gate_open_positions,
                options_policy=resolve_options_policy(settings_obj=settings),
            )

    assert result.passed
    assert not any("reversal_max_concurrent" in item for item in result.checks_failed)


@pytest.mark.asyncio
async def test_first_reversal_is_allowed_when_below_cap_in_gate_view():
    import engine.scan_cycle as sc
    from strategy.signal_gate import SignalGate

    _, gate_open_positions, _, _, _ = sc._build_live_portfolio_state(
        [],
        {},
        open_reversal_tickers=set(),
    )

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        with _temporary_reversal_gate_context():
            result = await SignalGate().evaluate(
                _make_reversal_gate_signal("AAPL"),
                _make_gate_uptrend_bars("AAPL"),
                _make_gate_risk_state(),
                list(gate_open_positions),
                options_policy=resolve_options_policy(settings_obj=settings),
            )

    assert result.passed
    assert not any("reversal_max_concurrent" in item for item in result.checks_failed)


@pytest.mark.asyncio
async def test_second_same_cycle_reversal_is_blocked_after_first_gate_pass():
    import engine.scan_cycle as sc
    from strategy.signal_gate import SignalGate

    _, gate_open_positions, _, _, _ = sc._build_live_portfolio_state(
        [],
        {},
        open_reversal_tickers=set(),
    )
    gate_open_positions = list(gate_open_positions)

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        policy = resolve_options_policy(settings_obj=settings)
        gate = SignalGate()
        first_signal = _make_reversal_gate_signal("AAPL")
        with _temporary_reversal_gate_context():
            first = await gate.evaluate(
                first_signal,
                _make_gate_uptrend_bars("AAPL"),
                _make_gate_risk_state(),
                gate_open_positions,
                options_policy=policy,
            )
            assert first.passed

            gate_open_positions.append(sc._build_gate_open_position_from_signal(first_signal))

            second = await gate.evaluate(
                _make_reversal_gate_signal("MSFT"),
                _make_gate_uptrend_bars("MSFT"),
                _make_gate_risk_state(),
                gate_open_positions,
                options_policy=policy,
            )

    assert sum(1 for pos in gate_open_positions if pos.is_reversal_trade) == 1
    assert not second.passed
    assert any("reversal_max_concurrent" in item for item in second.checks_failed)


@pytest.mark.asyncio
async def test_non_reversal_signal_behavior_is_unchanged_by_reversal_open_position_view():
    import engine.scan_cycle as sc
    from strategy.signal_gate import SignalGate

    live_positions = [
        SimpleNamespace(symbol="XOM260327C00157500", asset_class="option", qty=1),
        SimpleNamespace(symbol="MSFT260327P00390000", asset_class="option", qty=2),
    ]
    instrument_map = {
        "XOM": {"gics_sector": "Energy", "beta_to_spy": 1.1},
        "MSFT": {"gics_sector": "Information Technology", "beta_to_spy": 1.0},
    }
    _, gate_open_positions, _, _, _ = sc._build_live_portfolio_state(
        live_positions,
        instrument_map,
        open_reversal_tickers={"XOM"},
    )

    with _temporary_trade_settings(trade_mode="options", options_mode="aggressive"):
        result = await SignalGate().evaluate(
            _make_gate_signal(ticker="NVDA"),
            _make_gate_uptrend_bars("NVDA"),
            _make_gate_risk_state(),
            gate_open_positions,
            options_policy=resolve_options_policy(settings_obj=settings),
        )

    assert result.passed
    assert not any("reversal_max_concurrent" in item for item in result.checks_failed)


@pytest.mark.asyncio
async def test_scan_cycle_enrolls_missing_instrument_into_same_cycle():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime
    instrument_rows: list[dict] = []

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return []
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return list(instrument_rows)
        if query == "SELECT ticker, gics_sector FROM instruments":
            return []
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            return _make_bar_rows(args[0], 260)
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchval_side_effect(query: str, *args):
        if query == "SELECT instrument_id FROM instruments WHERE ticker = $1":
            ticker = args[0]
            for row in instrument_rows:
                if row["ticker"] == ticker:
                    return row["instrument_id"]
            return None
        if query.startswith("INSERT INTO instruments"):
            instrument_rows.append(
                {
                    "instrument_id": 101,
                    "ticker": args[0],
                    "gics_sector": "Unknown",
                    "beta_to_spy": 1.0,
                }
            )
            return 101
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchrow_side_effect(query: str, *args):
        if query == "SELECT instrument_id FROM instruments WHERE ticker = 'SPY'":
            return {"instrument_id": 999}
        if query.startswith("SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar"):
            return {"cnt": 0, "last_bar": None}
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(return_value=_make_option_quote(implied_vol=0.0)),
        logger=logger,
        et=UTC,
        allow_execution=False,
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["NEWA"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "NEWA", "last": 120.0, "volume": 500_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchval", AsyncMock(side_effect=fetchval_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side_effect))
            )
            mock_backfill = stack.enter_context(
                patch.object(
                    sc.backfill,
                    "backfill_daily",
                    AsyncMock(return_value={"tickers": 1, "bars": 252, "errors": 0}),
                )
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 31.0, "hurst_exp": 0.61},
                )
            )
            stack.enter_context(
                patch.object(sc.regime_classifier, "get_latest_vix", return_value=22.0)
            )
            stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "classify",
                    AsyncMock(return_value=Regime.TRENDING),
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            mock_signal_gate = stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            passed=True,
                            checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
                            checks_failed=[],
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=72,
                            recommendation="buy",
                            cost_usd=0.001,
                            reasoning="trend confirmed",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            allowed=True,
                            reason="",
                            size_multiplier=1.0,
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(return_value=[object()]),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "start_scan_cycle",
                    AsyncMock(return_value=123),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "finish_scan_cycle",
                    AsyncMock(),
                )
            )
            mock_send_summary = stack.enter_context(
                patch.object(
                    sc.telegram_alerter,
                    "send_scan_summary",
                    AsyncMock(),
                )
            )
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            stack.enter_context(patch.object(sc.execution_service, "execute", AsyncMock()))

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    mock_backfill.assert_awaited_once()
    mock_signal_gate.assert_awaited_once()
    assert mock_send_summary.await_args.kwargs["priced_count"] == 1
    assert mock_send_summary.await_args.kwargs["ready_count"] == 1
    assert mock_send_summary.await_args.kwargs["warming_count"] == 0
    assert mock_send_summary.await_args.kwargs["unavailable_count"] == 0


@pytest.mark.asyncio
async def test_prepare_priced_tickers_backfills_known_underwarmed_ticker():
    import engine.scan_cycle as sc

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 7,
                    "ticker": "WARM",
                    "gics_sector": "Tech",
                    "beta_to_spy": 1.1,
                }
            ]
        raise AssertionError(f"Unexpected query: {query}")

    with ExitStack() as stack:
        stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect)))
        stack.enter_context(
            patch.object(
                sc,
                "_load_local_daily_bar_coverage",
                AsyncMock(return_value={"cnt": 10, "last_bar": datetime.now(UTC)}),
            )
        )
        mock_backfill = stack.enter_context(
            patch.object(
                sc.backfill,
                "backfill_daily",
                AsyncMock(return_value={"tickers": 1, "bars": 252, "errors": 0}),
            )
        )

        instrument_map, prep_stats = await sc._prepare_priced_tickers_for_scan(
            ["WARM"],
            {
                "WARM": {
                    "instrument_id": 7,
                    "ticker": "WARM",
                    "gics_sector": "Tech",
                    "beta_to_spy": 1.1,
                }
            },
            now_utc=datetime.now(UTC),
            logger=Mock(),
        )

    mock_backfill.assert_awaited_once()
    assert prep_stats["backfill_requested"] == 1
    assert instrument_map["WARM"]["instrument_id"] == 7


@pytest.mark.asyncio
async def test_prepare_priced_tickers_isolates_backfill_batch_failure():
    import engine.scan_cycle as sc

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return []
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchval_side_effect(query: str, *args):
        if query == "SELECT instrument_id FROM instruments WHERE ticker = $1":
            return None
        if query.startswith("INSERT INTO instruments"):
            return 11
        raise AssertionError(f"Unexpected query: {query}")

    with ExitStack() as stack:
        stack.enter_context(patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect)))
        stack.enter_context(
            patch.object(sc.db, "fetchval", AsyncMock(side_effect=fetchval_side_effect))
        )
        stack.enter_context(patch.object(sc.db, "fetchrow", AsyncMock(return_value=None)))
        stack.enter_context(
            patch.object(
                sc,
                "_load_local_daily_bar_coverage",
                AsyncMock(return_value={"cnt": 0, "last_bar": None}),
            )
        )
        mock_backfill = stack.enter_context(
            patch.object(
                sc.backfill,
                "backfill_daily",
                AsyncMock(side_effect=RuntimeError("boom")),
            )
        )

        instrument_map, prep_stats = await sc._prepare_priced_tickers_for_scan(
            ["NEWA"],
            {},
            now_utc=datetime.now(UTC),
            logger=Mock(),
        )

    mock_backfill.assert_awaited_once()
    assert prep_stats["instrument_created"] == 1
    assert prep_stats["backfill_requested"] == 1
    assert prep_stats["backfill_errors"] == 1
    assert "NEWA" not in instrument_map or instrument_map["NEWA"]["instrument_id"] == 11


@pytest.mark.asyncio
async def test_prepare_priced_tickers_reports_deferred_when_budget_is_exhausted():
    import engine.scan_cycle as sc

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return []
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchval_side_effect(query: str, *args):
        if query == "SELECT instrument_id FROM instruments WHERE ticker = $1":
            return None
        if query.startswith("INSERT INTO instruments"):
            return 21
        raise AssertionError(f"Unexpected query: {query}")

    original_budget = sc.settings.scheduler.live_scan_prep_budget_sec
    sc.settings.scheduler.live_scan_prep_budget_sec = 0
    try:
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchval", AsyncMock(side_effect=fetchval_side_effect))
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "_load_local_daily_bar_coverage",
                    AsyncMock(return_value={"cnt": 0, "last_bar": None}),
                )
            )
            mock_backfill = stack.enter_context(
                patch.object(
                    sc.backfill,
                    "backfill_daily",
                    AsyncMock(return_value={"tickers": 1, "bars": 252, "errors": 0}),
                )
            )

            _, prep_stats = await sc._prepare_priced_tickers_for_scan(
                ["NEWA"],
                {},
                now_utc=datetime.now(UTC),
                logger=Mock(),
            )
    finally:
        sc.settings.scheduler.live_scan_prep_budget_sec = original_budget

    mock_backfill.assert_not_awaited()
    assert prep_stats["backfill_requested"] == 1
    assert prep_stats["backfill_deferred"] == 1


@pytest.mark.asyncio
async def test_scan_cycle_marks_invalid_bars_as_unavailable():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return []
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return [
                {
                    "instrument_id": 1,
                    "ticker": "BAD",
                    "gics_sector": "Tech",
                    "beta_to_spy": 1.0,
                }
            ]
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "BAD", "gics_sector": "Tech"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            rows = _make_bar_rows(args[0], 252)
            rows[0]["close"] = float("nan")
            return rows
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(),
        build_risk_state=AsyncMock(),
        fetch_live_option_quote=AsyncMock(),
        logger=logger,
        et=UTC,
        allow_execution=False,
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["BAD"],
                            "source_bucket_counts": {"top_perc_gain": 1},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(return_value=[{"ticker": "BAD", "last": 120.0, "volume": 500_000}]),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(patch.object(sc.db, "fetchrow", _scan_fetchrow_mock()))
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"adx_14": 31.0, "hurst_exp": 0.61},
                )
            )
            stack.enter_context(
                patch.object(sc.regime_classifier, "get_latest_vix", return_value=22.0)
            )
            stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "classify",
                    AsyncMock(return_value=Regime.TRENDING),
                )
            )
            mock_signal_gate = stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "start_scan_cycle",
                    AsyncMock(return_value=123),
                )
            )
            mock_finish_cycle = stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "finish_scan_cycle",
                    AsyncMock(),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.telegram_alerter,
                    "send_scan_summary",
                    AsyncMock(),
                )
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    mock_signal_gate.assert_not_awaited()
    # Bar-quality counters are tracked in scan_summary passed to finish_scan_cycle
    # (second positional arg). Telegram send_scan_summary is suppressed when there
    # are no actionable signals, so we verify via the always-fired finish_scan_cycle.
    finished_summary = mock_finish_cycle.await_args.args[1]
    assert finished_summary["priced_count"] == 1
    assert finished_summary["ready_count"] == 0
    assert finished_summary["warming_count"] == 0
    assert finished_summary["unavailable_count"] == 1


@pytest.mark.asyncio
async def test_scan_cycle_reports_readiness_partition_invariant():
    import engine.scan_cycle as sc

    original_regime = sc.regime_classifier._current_regime
    instrument_rows = [
        {
            "instrument_id": 1,
            "ticker": "READY",
            "gics_sector": "Tech",
            "beta_to_spy": 1.0,
        },
        {
            "instrument_id": 2,
            "ticker": "BAD",
            "gics_sector": "Tech",
            "beta_to_spy": 1.0,
        },
    ]

    async def fetch_side_effect(query: str, *args):
        if query == "SELECT ticker FROM instruments WHERE in_watchlist = true":
            return []
        if query == "SELECT instrument_id, ticker, gics_sector, beta_to_spy FROM instruments":
            return list(instrument_rows)
        if query == "SELECT ticker, gics_sector FROM instruments":
            return [{"ticker": "READY", "gics_sector": "Tech"}]
        if "SELECT * FROM bars WHERE instrument_id = $1 AND timeframe = '1d'" in query:
            instrument_id = args[0]
            rows = _make_bar_rows(instrument_id, 252)
            if instrument_id == 2:
                rows[0]["close"] = float("nan")
            return rows
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchval_side_effect(query: str, *args):
        if query == "SELECT instrument_id FROM instruments WHERE ticker = $1":
            ticker = args[0]
            for row in instrument_rows:
                if row["ticker"] == ticker:
                    return row["instrument_id"]
            return None
        if query.startswith("INSERT INTO instruments"):
            instrument_rows.append(
                {
                    "instrument_id": 3,
                    "ticker": args[0],
                    "gics_sector": "Unknown",
                    "beta_to_spy": 1.0,
                }
            )
            return 3
        raise AssertionError(f"Unexpected query: {query}")

    async def fetchrow_side_effect(query: str, *args):
        if query == "SELECT instrument_id FROM instruments WHERE ticker = 'SPY'":
            return {"instrument_id": 999}
        if query.startswith("SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar"):
            return {"cnt": 0, "last_bar": None}
        raise AssertionError(f"Unexpected query: {query}")

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(
            return_value={
                "price": 120.0,
                "analyst_consensus": {},
                "news_headlines": [],
                "sentiment_score": 0.0,
                "earnings_calendar": [],
            }
        ),
        build_risk_state=AsyncMock(
            return_value=RiskState(account_value=100000.0, account_peak=100000.0)
        ),
        fetch_live_option_quote=AsyncMock(return_value=_make_option_quote(implied_vol=0.0)),
        logger=logger,
        et=UTC,
        allow_execution=False,
    )

    try:
        with ExitStack() as stack:
            stack.enter_context(
                _temporary_trade_settings(trade_mode="options", options_mode="aggressive")
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage0_scanner_discovery_details",
                    AsyncMock(
                        return_value={
                            "tickers": ["READY", "MISS", "BAD"],
                            "source_bucket_counts": {"top_perc_gain": 3},
                        }
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.market_data_provider,
                    "stage1_snapshot_scan",
                    AsyncMock(
                        return_value=[
                            {"ticker": "READY", "last": 100.0, "volume": 1_000_000},
                            {"ticker": "MISS", "last": 101.0, "volume": 900_000},
                            {"ticker": "BAD", "last": 102.0, "volume": 800_000},
                        ]
                    ),
                )
            )
            stack.enter_context(
                patch.object(sc.db, "fetch", AsyncMock(side_effect=fetch_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchval", AsyncMock(side_effect=fetchval_side_effect))
            )
            stack.enter_context(
                patch.object(sc.db, "fetchrow", AsyncMock(side_effect=fetchrow_side_effect))
            )
            stack.enter_context(
                patch.object(
                    sc.backfill,
                    "backfill_daily",
                    AsyncMock(return_value={"tickers": 1, "bars": 252, "errors": 0}),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.regime_classifier,
                    "classify",
                    AsyncMock(return_value=Regime.TRENDING),
                )
            )
            stack.enter_context(
                patch.object(sc.regime_classifier, "get_latest_vix", return_value=20.0)
            )
            stack.enter_context(
                patch.object(
                    sc,
                    "compute_technical_features",
                    return_value={"atr_14": 5.0, "rsi_14": 60.0, "adx_14": 30.0},
                )
            )
            stack.enter_context(patch.object(sc, "check_stage2", return_value=(True, [])))
            stack.enter_context(
                patch.object(sc, "check_stage4", return_value=(False, ["not bearish"]))
            )
            stack.enter_context(
                patch("engine.scan_cycle._passes_freshness_gate", return_value=(True, "mocked", {}))
            )
            stack.enter_context(
                patch.object(sc.execution_broker, "get_positions", AsyncMock(return_value=[]))
            )
            stack.enter_context(
                patch.object(
                    sc.execution_broker,
                    "get_account",
                    AsyncMock(return_value=SimpleNamespace(equity=100000.0)),
                )
            )
            mock_signal_gate = stack.enter_context(
                patch.object(
                    sc.signal_gate,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            passed=True,
                            checks_passed=["minervini_stage2", "rr_ratio (2.0:1)"],
                            checks_failed=[],
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.ai_verdict,
                    "evaluate",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            conviction=72,
                            recommendation="buy",
                            cost_usd=0.001,
                            reasoning="trend confirmed",
                            key_risk="none",
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.macro_filter,
                    "check",
                    AsyncMock(
                        return_value=SimpleNamespace(
                            allowed=True,
                            reason="",
                            size_multiplier=1.0,
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.portfolio_constructor,
                    "construct",
                    AsyncMock(return_value=[object()]),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "start_scan_cycle",
                    AsyncMock(return_value=123),
                )
            )
            stack.enter_context(
                patch.object(
                    sc.monitoring_state,
                    "finish_scan_cycle",
                    AsyncMock(),
                )
            )
            mock_send_summary = stack.enter_context(
                patch.object(
                    sc.telegram_alerter,
                    "send_scan_summary",
                    AsyncMock(),
                )
            )
            stack.enter_context(patch.object(sc.event_bus, "publish", AsyncMock()))
            stack.enter_context(patch.object(sc.portfolio_risk, "update_positions", Mock()))
            stack.enter_context(
                patch.object(
                    sc.execution_service,
                    "execute",
                    AsyncMock(),
                )
            )

            await run_full_scan_cycle(deps)
    finally:
        sc.regime_classifier._current_regime = original_regime

    kwargs = mock_send_summary.await_args.kwargs
    assert kwargs["priced_count"] == 3
    assert kwargs["ready_count"] == 2
    assert kwargs["warming_count"] == 0
    assert kwargs["unavailable_count"] == 1
    assert kwargs["minervini_passed"] == 2
    assert kwargs["minervini_ambiguous_count"] == 0
    assert kwargs["freshness_enabled"] is True
    assert kwargs["freshness_passed_count"] == 2
    assert kwargs["freshness_blocked_count"] == 0
    assert kwargs["freshness_block_reasons"] == {}
    assert (
        kwargs["ready_count"] + kwargs["warming_count"] + kwargs["unavailable_count"]
        == kwargs["priced_count"]
    )
    assert mock_signal_gate.await_count == 2


@pytest.mark.asyncio
async def test_scan_cycle_overlap_guard_skips_second_invocation():
    import engine.scan_cycle as sc

    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()

    deps = ScanCycleDependencies(
        ensure_db_ready=AsyncMock(return_value=True),
        enrich_candidate=AsyncMock(),
        build_risk_state=AsyncMock(),
        fetch_live_option_quote=AsyncMock(),
        logger=logger,
        et=UTC,
        allow_execution=False,
    )

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_impl(_deps):
        started.set()
        await release.wait()

    with patch.object(
        sc, "_run_full_scan_cycle_impl", AsyncMock(side_effect=slow_impl)
    ) as mock_impl:
        task = asyncio.create_task(run_full_scan_cycle(deps))
        await started.wait()
        await run_full_scan_cycle(deps)
        release.set()
        await task

    assert mock_impl.await_count == 1
    logger.warning.assert_any_call("Scan cycle already running — skipping overlapping invocation")
