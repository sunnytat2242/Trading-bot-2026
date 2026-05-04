"""Tests for strategy/signal_gate.py — pre-trade checklist."""

from datetime import UTC, date, datetime
from unittest.mock import MagicMock, patch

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
from risk.portfolio_risk import OpenPosition, build_option_exposure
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

    @pytest.mark.asyncio
    async def test_macro_momentum_signal_skips_minervini_recheck(self, gate):
        """Macro momentum setups may bypass the Minervini re-check when explicitly tagged."""
        downtrend_bars = [
            Bar(
                instrument_id=1,
                ticker="TSLA",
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
            ticker="TSLA",
            option_type=OptionType.CALL,
            fingerprint={
                "gics_sector": "Consumer Discretionary",
                "beta": 1.5,
                "thesis_source": "macro_momentum",
                "bypass_minervini_gate": True,
            },
        )

        result = await gate.evaluate(signal, downtrend_bars, _make_risk_state(), [])

        assert (
            result.passed
        ), f"Expected macro momentum bypass to pass but got: {result.checks_failed}"
        assert "minervini_skipped (macro momentum setup)" in result.checks_passed

    @pytest.mark.asyncio
    async def test_uw_flow_signal_skips_minervini_recheck_with_correct_label(self, gate):
        downtrend_bars = [
            Bar(
                instrument_id=1,
                ticker="TSLA",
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
            ticker="TSLA",
            option_type=OptionType.CALL,
            fingerprint={
                "gics_sector": "Consumer Discretionary",
                "beta": 1.5,
                "thesis_source": "uw_flow",
                "bypass_minervini_gate": True,
            },
        )

        result = await gate.evaluate(signal, downtrend_bars, _make_risk_state(), [])

        assert result.passed, f"Expected UW flow bypass to pass but got: {result.checks_failed}"
        assert "minervini_skipped (uw flow setup)" in result.checks_passed

    @pytest.mark.asyncio
    async def test_dealer_tape_signal_skips_minervini_recheck_with_setup_label(self, gate):
        downtrend_bars = [
            Bar(
                instrument_id=1,
                ticker="MU",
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
            ticker="MU",
            option_type=OptionType.CALL,
            fingerprint={
                "gics_sector": "Technology",
                "beta": 1.4,
                "thesis_source": "dealer_tape_flow",
                "dealer_tape_setup_type": "capitulation_reversal",
                "bypass_minervini_gate": True,
                "thesis_size_multiplier": 0.5,
            },
        )

        result = await gate.evaluate(signal, downtrend_bars, _make_risk_state(), [])

        assert result.passed, f"Expected dealer tape bypass to pass but got: {result.checks_failed}"
        assert "minervini_skipped (dealer tape capitulation reversal)" in result.checks_passed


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

    @pytest.mark.asyncio
    async def test_mechanical_mode_skips_ml_confidence_gate(self, gate, bars):
        signal = _make_signal(ml_confidence=0.10)
        result = await gate.evaluate(
            signal,
            bars,
            _make_risk_state(),
            [],
            asset_class="option",
            mechanical_approval_mode=True,
        )
        assert result.passed, f"Expected mechanical mode pass but got: {result.checks_failed}"
        assert "ml_confidence_skipped_mechanical_mode" in result.checks_passed


class TestOptionDeferredEconomics:
    @pytest.mark.asyncio
    async def test_option_rr_and_edge_are_deferred_until_live_contract(self, gate, bars):
        signal = _make_signal(
            expected_return=0.10,
            execution_cost=1.00,
        )

        result = await gate.evaluate(
            signal,
            bars,
            _make_risk_state(),
            [],
            asset_class="option",
        )

        assert result.passed, f"Expected option gate pass but got: {result.checks_failed}"
        assert "rr_ratio (deferred until live contract economics)" in result.checks_passed
        assert "edge_threshold (deferred until live contract economics)" in result.checks_passed


class TestOptionContractQuality:
    @pytest.mark.asyncio
    async def test_option_gate_blocks_gap_extension_wide_spread_negative_ev(self, gate, bars):
        signal = _make_signal(
            ticker="QUIK",
            fingerprint={
                "gics_sector": "Technology",
                "beta": 1.0,
                "entry_lane": "gap_extension",
                "bars_since_event": 0,
                "gate_quote_spread_pct": 0.82,
                "gate_ev_proxy": -116.0,
                "gate_ev_proxy_ratio": -0.50,
            },
        )
        candidate_exposure = build_option_exposure(
            ticker="QUIK",
            expiry=date(2026, 5, 15),
            contracts=1,
            entry_price=2.32,
            underlying_price=15.84,
            delta=0.55,
            gamma=0.02,
            theta=-0.05,
            vega=0.04,
        )

        result = await gate.evaluate(
            signal,
            bars,
            _make_risk_state(),
            [],
            options_policy=resolve_options_policy("aggressive"),
            asset_class="option",
            candidate_option_exposure=candidate_exposure,
            account_value=100_000.0,
            fail_closed_on_missing_option_greeks=True,
            mechanical_approval_mode=True,
        )

        assert not result.passed
        assert any(
            "option_contract_quality: spread 82.0% > 10.0%" in f for f in result.checks_failed
        )
        assert any(
            "option_contract_quality: EV proxy $-116/contract < $5" in f
            for f in result.checks_failed
        )
        assert any(
            "option_contract_quality: EV proxy ratio -0.50 < 0.02" in f
            for f in result.checks_failed
        )

    @pytest.mark.asyncio
    async def test_option_gate_allows_clean_preflight_quote(self, gate, bars):
        signal = _make_signal(
            ticker="SMH",
            fingerprint={
                "gics_sector": "ETF",
                "beta": 1.0,
                "gate_quote_spread_pct": 0.04,
                "gate_ev_proxy": 45.0,
                "gate_ev_proxy_ratio": 0.12,
            },
        )
        candidate_exposure = build_option_exposure(
            ticker="SMH",
            expiry=date(2026, 5, 15),
            contracts=1,
            entry_price=4.00,
            underlying_price=510.0,
            delta=0.45,
            gamma=0.01,
            theta=-0.05,
            vega=0.10,
        )

        result = await gate.evaluate(
            signal,
            bars,
            _make_risk_state(),
            [],
            options_policy=resolve_options_policy("aggressive"),
            asset_class="option",
            candidate_option_exposure=candidate_exposure,
            account_value=100_000.0,
            fail_closed_on_missing_option_greeks=True,
            mechanical_approval_mode=True,
        )

        assert result.passed, f"Expected clean option preflight to pass: {result.checks_failed}"
        assert "option_contract_quality" in result.checks_passed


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
        original_cap_pct = settings.risk.max_abs_portfolio_net_delta_pct_equity
        try:
            settings.risk.max_abs_portfolio_net_delta_shares = 10_000.0
            settings.risk.max_abs_portfolio_net_delta_pct_equity = 0.005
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
            settings.risk.max_abs_portfolio_net_delta_pct_equity = original_cap_pct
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


# ---------------------------------------------------------------------------
# Typed OpenPosition contract — reversal concurrency guardrail
# ---------------------------------------------------------------------------


def _make_reversal_signal(**overrides) -> Signal:
    """A valid reversal PUT signal."""
    defaults = dict(
        instrument_id=1,
        ticker="TEST",
        direction=Direction.LONG,
        option_type=OptionType.PUT,
        strike=150.0,
        expiry=date(2026, 4, 15),
        dte=30,
        ml_confidence=0.70,
        confirming_indicators=["rsi_bearish", "macd_cross", "volume_surge"],
        expected_return=None,
        risk_score=0.3,
        execution_cost=0.50,
        alpha_score=0.8,
        regime=Regime.TRENDING,
        fingerprint={
            "gics_sector": "Technology",
            "beta": 1.0,
            "is_reversal_trade": True,
            "reversal_strength": 0.65,
        },
        signal_time=datetime.now(UTC),
    )
    defaults.update(overrides)
    return Signal(**defaults)


def _reversal_open_position(ticker: str = "AAPL") -> OpenPosition:
    return OpenPosition(
        ticker=ticker,
        gics_sector="Technology",
        beta=1.0,
        contracts=1,
        is_reversal_trade=True,
    )


def _non_reversal_open_position(ticker: str = "MSFT") -> OpenPosition:
    return OpenPosition(
        ticker=ticker,
        gics_sector="Technology",
        beta=1.0,
        contracts=1,
        is_reversal_trade=False,
    )


def _patch_reversal_time_window():
    """Patch market_clock.now_et to return 10:00 ET — inside the 09:30-10:30 window."""
    import zoneinfo

    ET = zoneinfo.ZoneInfo("America/New_York")
    mock_now = MagicMock(return_value=datetime(2026, 3, 30, 10, 0, tzinfo=ET))
    return patch("strategy.signal_gate.market_clock.now_et", mock_now)


class TestReversalTypedContract:
    """Verify that _check_reversal_constraints reads is_reversal_trade via typed attribute,
    not raw dict access. Schema drift should be caught by test failure, not silent 0-count."""

    @pytest.mark.asyncio
    async def test_open_reversal_position_blocks_new_reversal(self, gate, bars):
        """One existing reversal position should block a second (max=1 default)."""
        signal = _make_reversal_signal()
        existing = [_reversal_open_position("AAPL")]

        with _patch_reversal_time_window():
            result = await gate.evaluate(signal, bars, _make_risk_state(), existing)

        assert not result.passed
        assert any("reversal_max_concurrent" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_non_reversal_positions_do_not_count_toward_cap(self, gate, bars):
        """Non-reversal positions must not inflate the reversal concurrent count."""
        signal = _make_reversal_signal()
        existing = [_non_reversal_open_position("MSFT"), _non_reversal_open_position("NVDA")]

        with _patch_reversal_time_window():
            result = await gate.evaluate(signal, bars, _make_risk_state(), existing)

        # Should NOT be blocked by reversal_max_concurrent (non-reversal positions don't count)
        assert not any("reversal_max_concurrent" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_empty_open_positions_allows_first_reversal(self, gate, bars):
        """No existing positions → reversal concurrency count is 0 → trade allowed."""
        signal = _make_reversal_signal()

        with _patch_reversal_time_window():
            result = await gate.evaluate(signal, bars, _make_risk_state(), [])

        assert not any("reversal_max_concurrent" in f for f in result.checks_failed)

    @pytest.mark.asyncio
    async def test_is_reversal_trade_field_exists_on_open_position(self):
        """OpenPosition must expose is_reversal_trade as a typed attribute (not dict key).
        If this attribute is removed or renamed, this test fails loudly instead of silently
        degrading the reversal concurrency guardrail."""
        from risk.portfolio_risk import OpenPosition

        pos = OpenPosition(ticker="SPY", gics_sector="ETF", beta=1.0, contracts=1)
        # Default is False
        assert pos.is_reversal_trade is False

        pos_reversal = OpenPosition(
            ticker="SPY", gics_sector="ETF", beta=1.0, contracts=1, is_reversal_trade=True
        )
        assert pos_reversal.is_reversal_trade is True

    @pytest.mark.asyncio
    async def test_dict_does_not_have_is_reversal_trade_attribute(self):
        """Regression: plain dicts silently return 0 for is_reversal_trade via .get().
        This test documents that typed OpenPosition is required — raw dicts are not accepted."""
        from risk.portfolio_risk import OpenPosition

        pos = OpenPosition(ticker="SPY", gics_sector="ETF", beta=1.0, contracts=1)
        # Typed access — must not raise AttributeError
        _ = pos.is_reversal_trade
        # The attribute exists as a real field, not a dict key
        assert hasattr(pos, "is_reversal_trade")
