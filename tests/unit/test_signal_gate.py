"""Tests for strategy/signal_gate.py — pre-trade checklist."""

from datetime import UTC, date, datetime
from unittest.mock import patch

import pytest

from config.settings import settings
from core.models import (
    Bar,
    Direction,
    OptionType,
    Regime,
    RiskState,
    Signal,
    Timeframe,
)
from strategy.options_policy import resolve_options_policy
from strategy.signal_gate import SignalGate


def _make_uptrend_bars(n=300):
    """Create bars that pass Stage 2 Minervini filter."""
    return [
        Bar(
            instrument_id=1,
            ticker="TEST",
            timeframe=Timeframe.D1,
            bar_time=datetime(2025, 1, 1, tzinfo=UTC),
            open=50 + (i * 80 / (n - 1)),
            high=50 + (i * 80 / (n - 1)) * 1.01,
            low=50 + (i * 80 / (n - 1)) * 0.99,
            close=50 + (i * 80 / (n - 1)),
            volume=1000,
        )
        for i in range(n)
    ]


def _make_signal(**overrides) -> Signal:
    """Create a valid Signal with sensible defaults."""
    defaults = dict(
        instrument_id=1,
        ticker="TEST",
        direction=Direction.LONG,
        option_type=OptionType.CALL,
        strike=150.0,
        expiry=date(2026, 4, 15),
        dte=30,
        ml_confidence=0.70,
        confirming_indicators=["rsi_bullish", "macd_cross", "volume_surge"],
        expected_return=None,  # Phase 2: not yet computable
        risk_score=0.3,
        execution_cost=0.50,
        alpha_score=0.8,
        regime=Regime.TRENDING,
        fingerprint={"gics_sector": "Technology", "beta": 1.0},
        signal_time=datetime.now(UTC),
    )
    defaults.update(overrides)
    return Signal(**defaults)


def _make_risk_state(**overrides) -> RiskState:
    defaults = dict(
        account_value=100_000,
        account_peak=100_000,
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


@pytest.fixture
def gate():
    return SignalGate()


@pytest.fixture
def bars():
    return _make_uptrend_bars()


class TestAllChecksPass:
    @pytest.mark.asyncio
    async def test_valid_signal_passes(self, gate, bars):
        """A fully valid signal should pass all checks."""
        signal = _make_signal()
        risk_state = _make_risk_state()

        result = await gate.evaluate(signal, bars, risk_state, [])
        assert result.passed, f"Expected pass but got: {result.checks_failed}"
        assert len(result.checks_failed) == 0


class TestMinerviniBlock:
    @pytest.mark.asyncio
    async def test_call_in_downtrend_blocked(self, gate):
        """Call signal in a downtrend should fail Minervini Stage 2."""
        downtrend_bars = [
            Bar(
                instrument_id=1,
                ticker="TEST",
                timeframe=Timeframe.D1,
                bar_time=datetime(2025, 1, 1, tzinfo=UTC),
                open=130 - (i * 80 / 299),
                high=130 - (i * 80 / 299) * 0.99,
                low=130 - (i * 80 / 299) * 1.01,
                close=130 - (i * 80 / 299),
                volume=1000,
            )
            for i in range(300)
        ]
        signal = _make_signal(option_type=OptionType.CALL)
        result = await gate.evaluate(signal, downtrend_bars, _make_risk_state(), [])
        assert not result.passed
        assert any("minervini" in f for f in result.checks_failed)


class TestMLConfidence:
    @pytest.mark.asyncio
    async def test_low_confidence_blocked(self, gate, bars):
        signal = _make_signal(ml_confidence=0.40)
        result = await gate.evaluate(signal, bars, _make_risk_state(), [])
        assert not result.passed
        assert any("ml_confidence" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_high_confidence_override(self, gate, bars):
        """80%+ confidence passes regardless."""
        signal = _make_signal(ml_confidence=0.85)
        result = await gate.evaluate(signal, bars, _make_risk_state(), [])
        assert any("high_override" in p for p in result.checks_passed)


class TestConfirmingIndicators:
    @pytest.mark.asyncio
    async def test_default_gate_still_allows_two_confirmations_without_options_policy(
        self, gate, bars
    ):
        signal = _make_signal(confirming_indicators=["rsi_bullish", "macd_cross"])

        result = await gate.evaluate(signal, bars, _make_risk_state(), [])

        assert result.passed, f"Expected default pass but got: {result.checks_failed}"

    @pytest.mark.asyncio
    async def test_insufficient_indicators_blocked(self, gate, bars):
        signal = _make_signal(confirming_indicators=["rsi_only"])
        result = await gate.evaluate(signal, bars, _make_risk_state(), [])
        assert not result.passed
        assert any("confirming_indicators" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_aggressive_options_policy_allows_one_confirmation(self, gate, bars):
        signal = _make_signal(confirming_indicators=["rsi_bullish"])

        result = await gate.evaluate(
            signal,
            bars,
            _make_risk_state(),
            [],
            options_policy=resolve_options_policy("aggressive"),
        )

        assert result.passed, f"Expected aggressive pass but got: {result.checks_failed}"

    @pytest.mark.asyncio
    async def test_aggressive_options_policy_blocks_zero_confirmations(self, gate, bars):
        signal = _make_signal(confirming_indicators=[])

        result = await gate.evaluate(
            signal,
            bars,
            _make_risk_state(),
            [],
            options_policy=resolve_options_policy("aggressive"),
        )

        assert not result.passed
        assert any("confirming_indicators" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_stable_options_policy_blocks_two_confirmations(self, gate, bars):
        signal = _make_signal(confirming_indicators=["rsi_bullish", "macd_cross"])

        result = await gate.evaluate(
            signal,
            bars,
            _make_risk_state(),
            [],
            options_policy=resolve_options_policy("stable"),
        )

        assert not result.passed
        assert any("confirming_indicators" in f for f in result.checks_failed)


class TestKillSwitch:
    @pytest.mark.asyncio
    async def test_kill_switch_blocks(self, gate, bars):
        from risk.kill_switch import kill_switch

        old_triggered = kill_switch.triggered
        try:
            kill_switch.triggered = True
            signal = _make_signal()
            result = await gate.evaluate(signal, bars, _make_risk_state(), [])
            assert not result.passed
            assert any("kill_switch" in f for f in result.checks_failed)
        finally:
            kill_switch.triggered = old_triggered


class TestDrawdown:
    @pytest.mark.asyncio
    async def test_drawdown_stop_blocks(self, gate, bars):
        from risk.drawdown_tracker import drawdown_tracker

        old_peak = drawdown_tracker.account_peak
        old_dd = drawdown_tracker.current_drawdown_pct
        try:
            drawdown_tracker.account_peak = 100_000
            drawdown_tracker.current_drawdown_pct = 16.0  # > 15% = stopped
            signal = _make_signal()
            result = await gate.evaluate(signal, bars, _make_risk_state(), [])
            assert not result.passed
            assert any("drawdown" in f for f in result.checks_failed)
        finally:
            drawdown_tracker.account_peak = old_peak
            drawdown_tracker.current_drawdown_pct = old_dd


class TestPDT:
    @pytest.mark.asyncio
    async def test_pdt_limit_blocks(self, gate, bars):
        risk_state = _make_risk_state(day_trade_count=3, swing_only_mode=False)
        signal = _make_signal()
        result = await gate.evaluate(signal, bars, risk_state, [])
        assert not result.passed
        assert any("pdt" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_pdt_swing_mode_allowed(self, gate, bars):
        """Swing-only mode still allows trades."""
        risk_state = _make_risk_state(day_trade_count=3, swing_only_mode=True)
        signal = _make_signal()
        result = await gate.evaluate(signal, bars, risk_state, [])
        # PDT check should pass (swing mode)
        assert not any("pdt_limit" in f for f in result.checks_failed)


class TestGateResultStructure:
    @pytest.mark.asyncio
    async def test_result_has_all_fields(self, gate, bars):
        signal = _make_signal()
        result = await gate.evaluate(signal, bars, _make_risk_state(), [])
        assert isinstance(result.checks_passed, list)
        assert isinstance(result.checks_failed, list)
        assert isinstance(result.reason, str)


class TestOptionPortfolioRiskIntegration:
    @pytest.mark.asyncio
    async def test_option_signal_blocks_when_exposure_is_missing_fail_closed(self, gate, bars):
        signal = _make_signal()

        result = await gate.evaluate(
            signal,
            bars,
            _make_risk_state(),
            [],
            asset_class="option",
            account_value=100_000.0,
            fail_closed_on_missing_option_greeks=True,
        )

        assert not result.passed
        assert any("portfolio_risk: missing option exposure" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_option_signal_blocks_on_portfolio_delta_cap(self, gate, bars):
        from risk.portfolio_risk import OpenPosition, build_option_exposure, portfolio_risk

        original_positions = list(portfolio_risk.open_positions)
        original_cap = settings.risk.max_abs_portfolio_net_delta_shares
        try:
            settings.risk.max_abs_portfolio_net_delta_shares = 500.0
            portfolio_risk.update_positions(
                [
                    OpenPosition(
                        ticker="SPY",
                        gics_sector="ETF",
                        beta=1.0,
                        contracts=5,
                        asset_class="option",
                        option_exposures=[
                            build_option_exposure(
                                ticker="SPY",
                                expiry=date(2026, 4, 17),
                                contracts=5,
                                entry_price=6.0,
                                underlying_price=520.0,
                                delta=0.80,
                                gamma=0.03,
                                theta=-0.08,
                                vega=0.12,
                            )
                        ],
                    )
                ]
            )
            candidate_exposure = build_option_exposure(
                ticker="QQQ",
                expiry=date(2026, 4, 17),
                contracts=2,
                entry_price=5.0,
                underlying_price=430.0,
                delta=0.60,
                gamma=0.02,
                theta=-0.05,
                vega=0.10,
            )

            signal = _make_signal(
                ticker="QQQ",
                fingerprint={"gics_sector": "ETF", "beta": 1.0},
            )
            result = await gate.evaluate(
                signal,
                bars,
                _make_risk_state(),
                [],
                asset_class="option",
                candidate_option_exposure=candidate_exposure,
                account_value=100_000.0,
                fail_closed_on_missing_option_greeks=True,
            )
        finally:
            settings.risk.max_abs_portfolio_net_delta_shares = original_cap
            portfolio_risk.update_positions(original_positions)

        assert not result.passed
        assert any(
            "portfolio_risk: option exposure: portfolio option net delta" in f
            for f in result.checks_failed
        )
        assert signal.fingerprint["portfolio_greek_block_reason"].startswith("option exposure:")


@pytest.mark.asyncio
async def test_signal_block_event_uses_bearish_thesis_for_long_put(gate):
    downtrend_bars = [
        Bar(
            instrument_id=1,
            ticker="TEST",
            timeframe=Timeframe.D1,
            bar_time=datetime(2025, 1, 1, tzinfo=UTC),
            open=130 - (i * 80 / 299),
            high=130 - (i * 80 / 299) * 0.99,
            low=130 - (i * 80 / 299) * 1.01,
            close=130 - (i * 80 / 299),
            volume=1000,
        )
        for i in range(300)
    ]
    signal = _make_signal(
        direction=Direction.LONG,
        option_type=OptionType.PUT,
        thesis_direction=Direction.SHORT,
        ml_confidence=0.40,
    )
    published: list[tuple[object, dict]] = []

    async def fake_publish(event_type, payload):
        published.append((event_type, payload))
        return None

    with patch("strategy.signal_gate.event_bus.publish", fake_publish):
        result = await gate.evaluate(signal, downtrend_bars, _make_risk_state(), [])

    assert not result.passed
    assert any(payload["direction"] == "short" for _, payload in published)
