"""
Unit tests for the review-feedback fixes:
  - Fix 1: earnings proximity check (_get_nearest_earnings_date cache + logic)
  - Fix 2: AI verdict timeout (asyncio.TimeoutError → key_risk="ai_timeout")
  - Fix 3: DTE-scaled monitor interval (_get_monitor_interval)
  - Fix 4: PDT caution mode (pdt_counter.caution_mode property)
  - Fix 6: max hold period (settings added to RiskConfig)
  - Fix 7: structured rejection logging (signal_gate emits JSON)
"""

import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.models import Bar, Direction, OptionType, Regime, RiskState, Signal, Timeframe


# ---------------------------------------------------------------------------
# Fix 3 — _get_monitor_interval
# ---------------------------------------------------------------------------

class TestGetMonitorInterval:
    """_get_monitor_interval returns correct sleep seconds based on open trade DTEs."""

    def _invoke(self, trades):
        # Import inline so the module is always fresh
        import importlib
        import scripts.run_paper as rp
        importlib.reload(rp)  # ensure clean state
        return rp._get_monitor_interval(trades)

    def test_no_open_trades_returns_60(self):
        from scripts.run_paper import _get_monitor_interval
        assert _get_monitor_interval([]) == 60

    def test_stocks_only_no_dte_returns_60(self):
        from scripts.run_paper import _get_monitor_interval
        trades = [{"dte": None, "option_type": None}] * 3
        assert _get_monitor_interval(trades) == 60

    def test_options_dte_25_returns_30(self):
        from scripts.run_paper import _get_monitor_interval
        trades = [{"dte": 25, "option_type": "call"}]
        assert _get_monitor_interval(trades) == 30

    def test_options_dte_21_boundary_returns_30(self):
        from scripts.run_paper import _get_monitor_interval
        trades = [{"dte": 21, "option_type": "call"}]
        assert _get_monitor_interval(trades) == 30

    def test_options_dte_15_returns_15(self):
        from scripts.run_paper import _get_monitor_interval
        trades = [{"dte": 15, "option_type": "put"}]
        assert _get_monitor_interval(trades) == 15

    def test_options_dte_8_boundary_returns_15(self):
        from scripts.run_paper import _get_monitor_interval
        trades = [{"dte": 8, "option_type": "call"}]
        assert _get_monitor_interval(trades) == 15

    def test_options_dte_5_returns_10(self):
        from scripts.run_paper import _get_monitor_interval
        trades = [{"dte": 5, "option_type": "call"}]
        assert _get_monitor_interval(trades) == 10

    def test_mixed_stock_and_option_uses_min_option_dte(self):
        from scripts.run_paper import _get_monitor_interval
        trades = [
            {"dte": None, "option_type": None},   # stock
            {"dte": 25, "option_type": "call"},    # option DTE 25 → 30s
        ]
        assert _get_monitor_interval(trades) == 30

    def test_multiple_options_uses_minimum_dte(self):
        from scripts.run_paper import _get_monitor_interval
        trades = [
            {"dte": 25, "option_type": "call"},   # would give 30
            {"dte": 6, "option_type": "put"},     # would give 10 — wins
        ]
        assert _get_monitor_interval(trades) == 10


# ---------------------------------------------------------------------------
# Fix 4 — pdt_counter.caution_mode
# ---------------------------------------------------------------------------

class TestPDTCautionMode:
    """pdt_counter.caution_mode is True when exactly 1 day-trade slot remains."""

    def _make_counter(self, day_trades_used: int, swing_only: bool = False):
        from risk.pdt_counter import PDTCounter
        counter = PDTCounter()
        today = date.today()
        counter._day_trade_dates = [today] * day_trades_used
        counter.swing_only_mode = swing_only
        return counter

    def test_caution_mode_false_when_2_remaining(self):
        # pdt_limit=3, used=1 → remaining=2 → caution=False
        counter = self._make_counter(day_trades_used=1)
        assert counter.day_trades_remaining == 2
        assert counter.caution_mode is False

    def test_caution_mode_true_when_1_remaining(self):
        # pdt_limit=3, used=2 → remaining=1 → caution=True
        counter = self._make_counter(day_trades_used=2)
        assert counter.day_trades_remaining == 1
        assert counter.caution_mode is True

    def test_caution_mode_false_when_0_remaining(self):
        # pdt_limit=3, used=3 → remaining=0 → swing_only kicks in, caution=False
        counter = self._make_counter(day_trades_used=3, swing_only=True)
        assert counter.day_trades_remaining == 0
        assert counter.caution_mode is False

    def test_caution_mode_false_when_swing_only_active(self):
        # Even with remaining=1, swing_only overrides caution
        counter = self._make_counter(day_trades_used=2, swing_only=True)
        assert counter.day_trades_remaining == 1
        assert counter.caution_mode is False

    def test_caution_mode_false_when_all_slots_available(self):
        counter = self._make_counter(day_trades_used=0)
        assert counter.day_trades_remaining == 3
        assert counter.caution_mode is False


# ---------------------------------------------------------------------------
# Fix 4 — signal_gate PDT caution blocks low-confidence signals
# ---------------------------------------------------------------------------

def _make_bars(n=300, direction="up"):
    """Bars that pass Stage 2 Minervini."""
    return [
        Bar(
            instrument_id=1, ticker="TEST", timeframe=Timeframe.D1,
            bar_time=datetime(2025, 1, 1, tzinfo=timezone.utc),
            open=50 + (i * 80 / (n - 1)),
            high=50 + (i * 80 / (n - 1)) * 1.01,
            low=50 + (i * 80 / (n - 1)) * 0.99,
            close=50 + (i * 80 / (n - 1)),
            volume=1000,
        )
        for i in range(n)
    ]


def _make_signal(**overrides) -> Signal:
    defaults = dict(
        instrument_id=1, ticker="TEST", direction=Direction.LONG,
        option_type=OptionType.CALL, strike=150.0, expiry=date(2026, 4, 15),
        dte=30, ml_confidence=0.70,
        confirming_indicators=["rsi_bullish", "macd_cross", "volume_surge"],
        expected_return=None, risk_score=0.3, execution_cost=0.50,
        alpha_score=0.8, regime=Regime.TRENDING,
        fingerprint={"gics_sector": "Technology", "beta": 1.0},
        signal_time=datetime.now(timezone.utc),
    )
    defaults.update(overrides)
    return Signal(**defaults)


def _make_risk_state(**overrides) -> RiskState:
    defaults = dict(
        account_value=100_000, account_peak=100_000, drawdown_pct=0.0,
        daily_realized_pnl=0.0, daily_unrealized_pnl=0.0, kill_switch_pnl=0.0,
        day_trade_count=0, streak_count=0, protect_mode=False,
        swing_only_mode=False, open_positions=0, portfolio_beta=0.0,
    )
    defaults.update(overrides)
    return RiskState(**defaults)


class TestSignalGatePDTCaution:
    """When pdt_counter.caution_mode=True, low-confidence signals are blocked."""

    @pytest.mark.asyncio
    async def test_caution_blocks_low_confidence(self):
        from strategy.signal_gate import SignalGate
        from risk.pdt_counter import pdt_counter

        gate = SignalGate()
        bars = _make_bars()
        # ml_confidence=0.70 < high_confidence_override=0.80
        signal = _make_signal(ml_confidence=0.70)
        risk_state = _make_risk_state(day_trade_count=2)  # 1 remaining

        old_caution = pdt_counter.caution_mode
        old_remaining = pdt_counter.day_trades_remaining
        try:
            # Force caution mode: set 2 day trades used
            today = date.today()
            pdt_counter._day_trade_dates = [today, today]
            pdt_counter.swing_only_mode = False

            result = await gate.evaluate(signal, bars, risk_state, [])
            assert not result.passed
            assert any("pdt_caution" in f for f in result.checks_failed)
        finally:
            pdt_counter._day_trade_dates = []
            pdt_counter.swing_only_mode = False

    @pytest.mark.asyncio
    async def test_caution_allows_high_confidence(self):
        from strategy.signal_gate import SignalGate
        from risk.pdt_counter import pdt_counter

        gate = SignalGate()
        bars = _make_bars()
        # ml_confidence=0.85 >= high_confidence_override=0.80
        signal = _make_signal(ml_confidence=0.85)
        risk_state = _make_risk_state(day_trade_count=2)

        try:
            today = date.today()
            pdt_counter._day_trade_dates = [today, today]
            pdt_counter.swing_only_mode = False

            result = await gate.evaluate(signal, bars, risk_state, [])
            # Should NOT be blocked by pdt_caution
            assert not any("pdt_caution" in f for f in result.checks_failed)
        finally:
            pdt_counter._day_trade_dates = []
            pdt_counter.swing_only_mode = False


# ---------------------------------------------------------------------------
# Fix 7 — structured rejection logging in signal_gate
# ---------------------------------------------------------------------------

class TestStructuredRejectionLogging:
    @pytest.mark.asyncio
    async def test_rejection_emits_json_log(self, caplog):
        from strategy.signal_gate import SignalGate

        gate = SignalGate()
        bars = _make_bars()
        # ml_confidence=0.40 will fail
        signal = _make_signal(ml_confidence=0.40)
        risk_state = _make_risk_state()

        with caplog.at_level(logging.INFO, logger="strategy.signal_gate"):
            result = await gate.evaluate(signal, bars, risk_state, [])

        assert not result.passed

        # Find JSON log entries
        json_logs = []
        for record in caplog.records:
            try:
                entry = json.loads(record.getMessage())
                if entry.get("event") == "trade_rejected":
                    json_logs.append(entry)
            except (json.JSONDecodeError, AttributeError):
                pass

        assert len(json_logs) >= 1
        entry = json_logs[0]
        assert entry["ticker"] == "TEST"
        assert "gate" in entry
        assert "failing_value" in entry
        assert "timestamp" in entry

    @pytest.mark.asyncio
    async def test_approved_signal_emits_no_rejection_log(self, caplog):
        from strategy.signal_gate import SignalGate

        gate = SignalGate()
        bars = _make_bars()
        signal = _make_signal()
        risk_state = _make_risk_state()

        with caplog.at_level(logging.INFO, logger="strategy.signal_gate"):
            result = await gate.evaluate(signal, bars, risk_state, [])

        assert result.passed
        json_rejections = []
        for record in caplog.records:
            try:
                entry = json.loads(record.getMessage())
                if entry.get("event") == "trade_rejected":
                    json_rejections.append(entry)
            except (json.JSONDecodeError, AttributeError):
                pass
        assert len(json_rejections) == 0


# ---------------------------------------------------------------------------
# Fix 2 — AI verdict timeout
# ---------------------------------------------------------------------------

class TestAIVerdictTimeout:
    @pytest.mark.asyncio
    async def test_timeout_returns_ai_timeout_key_risk(self):
        from strategy.ai_verdict import AIVerdict

        verdict = AIVerdict()

        async def _slow_thread(*args, **kwargs):
            raise asyncio.TimeoutError()

        with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError()):
            result = await verdict.evaluate(
                ticker="AAPL", price=150.0,
                technicals={}, fundamentals={},
                news_headlines=[], sentiment_score=0.0,
                analyst_consensus={}, earnings_calendar=[],
                regime="TRENDING", signal_gate_checks=[],
            )

        assert result.conviction == 0
        assert result.key_risk == "ai_timeout"
        assert result.recommendation == "avoid"

    @pytest.mark.asyncio
    async def test_api_error_returns_api_error_key_risk(self):
        from strategy.ai_verdict import AIVerdict

        verdict = AIVerdict()

        with patch("asyncio.wait_for", side_effect=RuntimeError("connection refused")):
            result = await verdict.evaluate(
                ticker="AAPL", price=150.0,
                technicals={}, fundamentals={},
                news_headlines=[], sentiment_score=0.0,
                analyst_consensus={}, earnings_calendar=[],
                regime="TRENDING", signal_gate_checks=[],
            )

        assert result.conviction == 0
        assert result.key_risk == "api_error"


# ---------------------------------------------------------------------------
# Fix 1 — earnings cache behaviour
# ---------------------------------------------------------------------------

class TestEarningsCache:
    @pytest.mark.asyncio
    async def test_cache_hit_avoids_second_finnhub_call(self):
        """If the cache is fresh, finnhub.get_earnings_calendar is not called again."""
        import scripts.run_paper as rp

        ticker = "AAPL"
        now = datetime.now(timezone.utc)
        future_date = (now + timedelta(days=3)).date()

        # Prime the cache directly
        rp._earnings_cache[ticker] = (future_date, now)

        call_count = 0
        original_fn = rp.finnhub.get_earnings_calendar

        async def mock_calendar(t):
            nonlocal call_count
            call_count += 1
            return []

        rp.finnhub.get_earnings_calendar = mock_calendar
        try:
            result = await rp._get_nearest_earnings_date(ticker)
            assert result == future_date
            assert call_count == 0  # cache hit — no API call
        finally:
            rp.finnhub.get_earnings_calendar = original_fn
            rp._earnings_cache.pop(ticker, None)

    @pytest.mark.asyncio
    async def test_stale_cache_triggers_refresh(self):
        """A cache entry older than 4 hours causes a new Finnhub call."""
        import scripts.run_paper as rp

        ticker = "MSFT"
        stale_time = datetime.now(timezone.utc) - timedelta(hours=5)
        rp._earnings_cache[ticker] = (None, stale_time)

        call_count = 0
        original_fn = rp.finnhub.get_earnings_calendar

        async def mock_calendar(t):
            nonlocal call_count
            call_count += 1
            return [{"date": "2099-01-01"}]

        rp.finnhub.get_earnings_calendar = mock_calendar
        try:
            result = await rp._get_nearest_earnings_date(ticker)
            assert call_count == 1  # stale — refresh triggered
            assert result == date(2099, 1, 1)
        finally:
            rp.finnhub.get_earnings_calendar = original_fn
            rp._earnings_cache.pop(ticker, None)

    @pytest.mark.asyncio
    async def test_returns_nearest_upcoming_date(self):
        """When multiple earnings dates exist, the nearest upcoming one is returned."""
        import scripts.run_paper as rp

        ticker = "TSLA"
        rp._earnings_cache.pop(ticker, None)

        today = date.today()
        near = today + timedelta(days=2)
        far = today + timedelta(days=30)

        original_fn = rp.finnhub.get_earnings_calendar

        async def mock_calendar(t):
            return [
                {"date": far.isoformat()},
                {"date": near.isoformat()},
            ]

        rp.finnhub.get_earnings_calendar = mock_calendar
        try:
            result = await rp._get_nearest_earnings_date(ticker)
            assert result == near
        finally:
            rp.finnhub.get_earnings_calendar = original_fn
            rp._earnings_cache.pop(ticker, None)

    @pytest.mark.asyncio
    async def test_past_dates_are_excluded(self):
        """Earnings dates in the past are not returned."""
        import scripts.run_paper as rp

        ticker = "NVDA"
        rp._earnings_cache.pop(ticker, None)

        today = date.today()
        past = today - timedelta(days=1)

        original_fn = rp.finnhub.get_earnings_calendar

        async def mock_calendar(t):
            return [{"date": past.isoformat()}]

        rp.finnhub.get_earnings_calendar = mock_calendar
        try:
            result = await rp._get_nearest_earnings_date(ticker)
            assert result is None
        finally:
            rp.finnhub.get_earnings_calendar = original_fn
            rp._earnings_cache.pop(ticker, None)


# ---------------------------------------------------------------------------
# Fix 6 — max_hold_days settings wired correctly
# ---------------------------------------------------------------------------

class TestMaxHoldSettings:
    def test_max_hold_days_stocks_default(self):
        from config.settings import settings
        assert settings.risk.max_hold_days_stocks == 20

    def test_max_hold_days_options_default(self):
        from config.settings import settings
        assert settings.risk.max_hold_days_options == 0

    def test_earnings_config_loaded(self):
        from config.settings import settings
        assert hasattr(settings, "earnings")
        assert settings.earnings.force_exit_stocks_days_before >= 0
        assert settings.earnings.force_exit_options_days_before >= 0

    def test_ai_verdict_timeout_config(self):
        from config.settings import settings
        assert settings.ai_verdict.max_latency_ms > 0
        assert settings.ai_verdict.ai_unavailable_policy in ("reject", "skip")
