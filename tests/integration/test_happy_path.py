"""
Happy path integration tests — full trading bot workflow simulation.

Tests the complete workflow WITHOUT IBKR or real market data.
Uses real PostgreSQL and mocked external dependencies.

Run:
    docker-compose up -d
    pytest tests/integration/test_happy_path.py -v

Another agent can run this independently to validate correctness.
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from fixtures.synthetic_data import (
    generate_bars,
    generate_fill_event,
    generate_option_quotes,
)

from core.events import EventBus, EventType
from core.models import OptionQuote, OptionType, RiskState
from features.technical import compute_technical_features

# ================================================================
# Scenario 1: Database Init & Health Check
# ================================================================


class TestDatabaseInit:
    """Verify schema creation and basic DB operations."""

    @pytest.mark.asyncio
    async def test_schema_creation(self, test_db):
        """Schema creates all expected tables."""
        tables = await test_db.fetch("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public'
            ORDER BY table_name
        """)
        table_names = {t["table_name"] for t in tables}

        expected = {
            "instruments",
            "corporate_actions",
            "bars",
            "option_snapshots",
            "iv_surface",
            "features",
            "feature_vectors",
            "trades",
            "trade_legs",
            "daily_state",
            "pdt_trades",
            "system_log",
            "attribution_model",
            "attribution_regime",
            "attribution_slippage",
            "attribution_construction",
        }
        for t in expected:
            assert t in table_names, f"Missing table: {t}"

    @pytest.mark.asyncio
    async def test_seed_instruments(self, seeded_db):
        """Instruments table has 5 seeded rows."""
        count = await seeded_db.fetchval("SELECT count(*) FROM instruments")
        assert count == 5

    @pytest.mark.asyncio
    async def test_instrument_data_correct(self, seeded_db):
        """Seeded instruments have correct attributes."""
        aapl = await seeded_db.fetchrow("SELECT * FROM instruments WHERE ticker = 'AAPL'")
        assert aapl is not None
        assert aapl["name"] == "Apple Inc."
        assert aapl["gics_sector"] == "Technology"
        assert aapl["in_watchlist"] is True

    @pytest.mark.asyncio
    async def test_health_check(self, test_db):
        """DB responds to health check query."""
        result = await test_db.fetchval("SELECT 1")
        assert result == 1

    @pytest.mark.asyncio
    async def test_bars_partitions_exist(self, test_db):
        """Monthly bar partitions exist for 2026."""
        partitions = await test_db.fetch("""
            SELECT tablename FROM pg_tables
            WHERE schemaname = 'public' AND tablename LIKE 'bars_2026_%'
        """)
        assert len(partitions) >= 12, "Expected 12 monthly partitions for 2026"


# ================================================================
# Scenario 2: Event Bus Wiring
# ================================================================


class TestEventBus:
    """Verify event bus pub-sub and error isolation."""

    @pytest.mark.asyncio
    async def test_concurrent_handlers(self, fresh_event_bus):
        """Multiple handlers receive the same event concurrently."""
        results = []

        async def handler_a(data):
            results.append(("a", data))

        async def handler_b(data):
            results.append(("b", data))

        fresh_event_bus.subscribe(EventType.FILL_RECEIVED, handler_a)
        fresh_event_bus.subscribe(EventType.FILL_RECEIVED, handler_b)

        await fresh_event_bus.publish(EventType.FILL_RECEIVED, {"price": 4.50})

        assert len(results) == 2
        assert any(r[0] == "a" for r in results)
        assert any(r[0] == "b" for r in results)
        assert all(r[1]["price"] == 4.50 for r in results)

    @pytest.mark.asyncio
    async def test_error_isolation(self, fresh_event_bus):
        """A failing handler does NOT block other handlers."""
        received = []

        async def bad_handler(data):
            raise RuntimeError("intentional failure")

        async def good_handler(data):
            received.append(data)

        fresh_event_bus.subscribe(EventType.KILL_SWITCH_TRIGGERED, bad_handler)
        fresh_event_bus.subscribe(EventType.KILL_SWITCH_TRIGGERED, good_handler)

        await fresh_event_bus.publish(EventType.KILL_SWITCH_TRIGGERED, {"reason": "test"})

        # good_handler still fired despite bad_handler crashing
        assert len(received) == 1
        assert received[0]["reason"] == "test"

    @pytest.mark.asyncio
    async def test_event_log(self, fresh_event_bus):
        """Events are logged in order."""
        await fresh_event_bus.publish(EventType.MARKET_OPEN, {})
        await fresh_event_bus.publish(EventType.FILL_RECEIVED, {"con_id": 1})
        await fresh_event_bus.publish(EventType.MARKET_CLOSE, {})

        recent = fresh_event_bus.get_recent_events(10)
        types = [e[0] for e in recent]
        assert types == [EventType.MARKET_OPEN, EventType.FILL_RECEIVED, EventType.MARKET_CLOSE]

    @pytest.mark.asyncio
    async def test_unsubscribe(self, fresh_event_bus):
        """Unsubscribed handler no longer receives events."""
        received = []

        async def handler(data):
            received.append(data)

        fresh_event_bus.subscribe(EventType.REGIME_CHANGED, handler)
        await fresh_event_bus.publish(EventType.REGIME_CHANGED, {"regime": "trending"})
        assert len(received) == 1

        fresh_event_bus.unsubscribe(EventType.REGIME_CHANGED, handler)
        await fresh_event_bus.publish(EventType.REGIME_CHANGED, {"regime": "crisis"})
        assert len(received) == 1  # no new event received


# ================================================================
# Scenario 3: Feature Computation
# ================================================================


class TestFeatureComputation:
    """Verify technical indicator computation from synthetic bars."""

    def test_requires_200_bars(self):
        """Returns empty dict with < 200 bars."""
        bars = generate_bars(n=100)
        features = compute_technical_features(bars)
        assert features == {}

    def test_computes_all_features(self, sample_bars):
        """Returns all expected technical features from 250 bars."""
        features = compute_technical_features(sample_bars)

        expected_keys = [
            "rsi_14",
            "macd_line",
            "macd_signal",
            "macd_histogram",
            "ema_9",
            "ema_21",
            "ema_50",
            "ema_200",
            "ema_alignment",
            "volume_surge_ratio",
            "price_vs_ema50",
            "price_vs_ema200",
            "atr_14",
            "atr_direction",
            "bollinger_zscore",
            "bollinger_width",
            "rsi_extreme_oversold",
            "rsi_extreme_overbought",
            "vwap_deviation",
            "price_vs_ma20",
            "stochastic_k",
            "stochastic_d",
        ]
        for key in expected_keys:
            assert key in features, f"Missing feature: {key}"

    def test_rsi_in_range(self, sample_bars):
        """RSI should be between 0 and 100."""
        features = compute_technical_features(sample_bars)
        assert 0 <= features["rsi_14"] <= 100

    def test_ema_alignment_normalized(self, sample_bars):
        """EMA alignment score should be between -1 and 1."""
        features = compute_technical_features(sample_bars)
        assert -1.0 <= features["ema_alignment"] <= 1.0

    def test_no_nan_values(self, sample_bars):
        """No NaN values in computed features."""
        import math

        features = compute_technical_features(sample_bars)
        for key, value in features.items():
            assert not math.isnan(value), f"NaN in feature: {key}"
            assert not math.isinf(value), f"Inf in feature: {key}"

    def test_atr_positive(self, sample_bars):
        """ATR should always be positive."""
        features = compute_technical_features(sample_bars)
        assert features["atr_14"] > 0

    def test_bollinger_width_positive(self, sample_bars):
        """Bollinger bandwidth should be positive."""
        features = compute_technical_features(sample_bars)
        assert features["bollinger_width"] > 0

    def test_deterministic(self, sample_bars):
        """Same input produces same output (no random state)."""
        f1 = compute_technical_features(sample_bars)
        f2 = compute_technical_features(sample_bars)
        assert f1 == f2


# ================================================================
# Scenario 4: Data Storage
# ================================================================


class TestDataStorage:
    """Verify bars and options are stored correctly in the database."""

    @pytest.mark.asyncio
    async def test_bars_inserted(self, db_with_bars):
        """250 synthetic bars are inserted correctly."""
        count = await db_with_bars.fetchval("SELECT count(*) FROM bars")
        assert count == 250

    @pytest.mark.asyncio
    async def test_bars_ohlcv_valid(self, db_with_bars):
        """All bars have valid OHLCV relationships."""
        invalid = await db_with_bars.fetchval("""
            SELECT count(*) FROM bars
            WHERE high < low OR high < open OR high < close
               OR low > open OR low > close
        """)
        assert invalid == 0, "Found bars with invalid OHLCV relationships"

    @pytest.mark.asyncio
    async def test_bars_volume_positive(self, db_with_bars):
        """All bars have positive volume."""
        zero_vol = await db_with_bars.fetchval("SELECT count(*) FROM bars WHERE volume <= 0")
        assert zero_vol == 0

    @pytest.mark.asyncio
    async def test_option_snapshots_stored(self, seeded_db):
        """Option snapshots can be inserted and queried."""
        quotes = generate_option_quotes(instrument_id=1, ticker="AAPL")
        for q in quotes:
            await seeded_db.execute(
                """
                INSERT INTO option_snapshots
                    (instrument_id, snapshot_time, expiry, strike, option_type,
                     bid, ask, mid, volume, open_interest, implied_vol,
                     delta, gamma, theta, vega, iv_rank, underlying_price)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
                """,
                q.instrument_id,
                q.snapshot_time,
                q.expiry,
                q.strike,
                q.option_type.value,
                q.bid,
                q.ask,
                q.mid,
                q.volume,
                q.open_interest,
                q.implied_vol,
                q.delta,
                q.gamma,
                q.theta,
                q.vega,
                q.iv_rank,
                q.underlying_price,
            )

        count = await seeded_db.fetchval("SELECT count(*) FROM option_snapshots")
        assert count == 5

    @pytest.mark.asyncio
    async def test_features_stored(self, seeded_db):
        """Feature vectors can be stored and queried."""
        bars = generate_bars(instrument_id=1, ticker="AAPL", n=250)
        features = compute_technical_features(bars)

        now = datetime.now(UTC)
        for name, value in features.items():
            await seeded_db.execute(
                """
                INSERT INTO features (instrument_id, feature_time, timeframe, feature_name, feature_value)
                VALUES ($1, $2, $3, $4, $5)
                """,
                1,
                now,
                "1d",
                name,
                value,
            )

        count = await seeded_db.fetchval("SELECT count(*) FROM features")
        assert count == len(features)


# ================================================================
# Scenario 5: Trade Fill → PDT Tracking
# ================================================================


class TestPDTTracking:
    """Verify PDT counter correctly detects day trades and enforces limits."""

    @pytest.mark.asyncio
    async def test_opening_fill_tracked(self, fresh_event_bus):
        """Opening fill is recorded in _open_legs."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        now = datetime(2026, 3, 16, 14, 0, tzinfo=UTC)

        fill = generate_fill_event(con_id=1001, fill_time=now, action="BUY")

        # Patch DB calls since we're not using real DB here
        with patch.object(counter, "_persist_open_leg", new_callable=AsyncMock):
            await counter.on_fill(fill)

        assert 1001 in counter._open_legs
        assert counter._open_legs[1001] == now.date()

    @pytest.mark.asyncio
    async def test_same_day_close_is_day_trade(self, fresh_event_bus):
        """Same-day open+close is detected as a day trade."""
        from core.clock import market_clock
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        trade_day = market_clock.today_et()
        open_time = datetime(trade_day.year, trade_day.month, trade_day.day, 14, 0, tzinfo=UTC)
        close_time = datetime(trade_day.year, trade_day.month, trade_day.day, 19, 0, tzinfo=UTC)

        open_fill = generate_fill_event(con_id=2001, fill_time=open_time, action="BUY")
        close_fill = generate_fill_event(con_id=2001, fill_time=close_time, action="SELL")

        with (
            patch.object(counter, "_persist_open_leg", new_callable=AsyncMock),
            patch.object(counter, "_persist_day_trade", new_callable=AsyncMock),
            patch.object(counter, "_check_limit", new_callable=AsyncMock),
        ):
            await counter.on_fill(open_fill)
            await counter.on_fill(close_fill)

        assert 2001 not in counter._open_legs  # closed
        assert len(counter._day_trade_dates) == 1

    @pytest.mark.asyncio
    async def test_different_day_close_not_day_trade(self, fresh_event_bus):
        """Open on day 1 + close on day 2 is NOT a day trade."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        open_time = datetime(2026, 3, 16, 14, 0, tzinfo=UTC)
        close_time = datetime(2026, 3, 17, 14, 0, tzinfo=UTC)

        open_fill = generate_fill_event(con_id=3001, fill_time=open_time)
        close_fill = generate_fill_event(con_id=3001, fill_time=close_time)

        with (
            patch.object(counter, "_persist_open_leg", new_callable=AsyncMock),
            patch.object(counter, "_persist_close_leg", new_callable=AsyncMock),
        ):
            await counter.on_fill(open_fill)
            await counter.on_fill(close_fill)

        assert 3001 not in counter._open_legs
        assert len(counter._day_trade_dates) == 0

    @pytest.mark.asyncio
    async def test_pdt_limit_triggers_swing_only(self):
        """3 day trades activate swing-only mode and publish PDT_LIMIT_REACHED."""
        from core.clock import market_clock
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        events_published = []

        bus = EventBus()

        async def capture_event(data):
            events_published.append(data)

        bus.subscribe(EventType.PDT_LIMIT_REACHED, capture_event)

        # Simulate 3 day trades
        trade_day = market_clock.today_et()
        for i in range(3):
            counter._open_legs[4000 + i] = trade_day
            counter._day_trade_dates.append(trade_day)

        # Patch the event bus and settings for _check_limit
        with (
            patch("risk.pdt_counter.event_bus", bus),
            patch("risk.pdt_counter.settings") as mock_settings,
        ):
            mock_settings.risk.pdt_limit = 3
            await counter._check_limit()

        assert counter.swing_only_mode is True
        assert len(events_published) == 1

    def test_swing_only_blocks_intraday(self):
        """In swing-only mode, intraday entries are blocked."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        counter.swing_only_mode = True

        assert counter.is_entry_allowed(dte=14, is_intraday=True) is False
        assert counter.is_entry_allowed(dte=14, is_intraday=False) is True
        assert counter.is_entry_allowed(dte=3, is_intraday=False) is False  # DTE < 7


# ================================================================
# Scenario 6: Kill Switch Trigger
# ================================================================


class TestKillSwitch:
    """Verify kill switch P&L logic and trigger behavior."""

    def test_pnl_formula(self):
        """kill_switch_pnl = realized + min(unrealized, 0)."""
        from risk.kill_switch import KillSwitch

        ks = KillSwitch()

        # Unrealized gains ignored
        ks.daily_realized_pnl = -200.0
        ks.daily_unrealized_pnl = 500.0
        assert ks.kill_switch_pnl == -200.0

        # Unrealized losses count
        ks.daily_unrealized_pnl = -300.0
        assert ks.kill_switch_pnl == -500.0

    def test_breach_detection(self):
        """is_breached detects when P&L exceeds daily cap."""
        from risk.kill_switch import KillSwitch

        ks = KillSwitch()
        ks.daily_realized_pnl = -400.0
        ks.daily_unrealized_pnl = -250.0  # total = -650

        with patch("risk.kill_switch.settings") as mock_settings:
            mock_settings.risk.daily_loss_cap_pct = 0.015  # 1.5%
            # Account = $40k → cap = $600
            assert ks.is_breached(40_000.0) is True
            # Account = $50k → cap = $750
            assert ks.is_breached(50_000.0) is False

    @pytest.mark.asyncio
    async def test_trigger_fires_event(self):
        """Kill switch trigger publishes KILL_SWITCH_TRIGGERED event."""
        from risk.kill_switch import KillSwitch

        ks = KillSwitch()
        ks.daily_realized_pnl = -400.0
        ks.daily_unrealized_pnl = -250.0  # total = -650

        events = []
        bus = EventBus()

        async def capture(data):
            events.append(data)

        bus.subscribe(EventType.KILL_SWITCH_TRIGGERED, capture)

        mock_broker = MagicMock()
        mock_broker.get_account = AsyncMock(return_value=MagicMock(equity=40_000.0))

        with (
            patch("risk.kill_switch.event_bus", bus),
            patch("risk.kill_switch.settings") as mock_settings,
            patch("data.execution.execution_broker", mock_broker),
        ):
            mock_settings.risk.daily_loss_cap_pct = 0.015
            mock_settings.is_paper = False  # disable paper-mode override so kill switch fires
            await ks._check_and_fire()

        assert ks.triggered is True
        assert len(events) == 1
        assert events[0]["pnl"] == -650.0

    @pytest.mark.asyncio
    async def test_no_re_trigger(self):
        """Once triggered, kill switch does NOT fire again."""
        from risk.kill_switch import KillSwitch

        ks = KillSwitch()
        ks.triggered = True  # already triggered

        events = []
        bus = EventBus()

        async def capture(data):
            events.append(data)

        bus.subscribe(EventType.KILL_SWITCH_TRIGGERED, capture)

        with patch("risk.kill_switch.event_bus", bus):
            await ks._check_and_fire()

        assert len(events) == 0  # no new event

    @pytest.mark.asyncio
    async def test_daily_reset(self):
        """daily_reset clears P&L and triggered flag."""
        from risk.kill_switch import KillSwitch

        ks = KillSwitch()
        ks.daily_realized_pnl = -500.0
        ks.daily_unrealized_pnl = -200.0
        ks.triggered = True

        await ks.daily_reset()

        assert ks.daily_realized_pnl == 0.0
        assert ks.daily_unrealized_pnl == 0.0
        assert ks.triggered is False


# ================================================================
# Scenario 7: Telegram Alerts (Mocked)
# ================================================================


class TestTelegramAlerts:
    """Verify alert formatting and rate limiting with mocked Telegram bot."""

    @pytest.mark.asyncio
    async def test_connection_lost_alert(self, mock_telegram_bot):
        """CONNECTION_LOST event sends alert with action items."""
        from monitoring.telegram_alerts import TelegramAlerter

        alerter = TelegramAlerter()
        alerter._bot = mock_telegram_bot
        alerter._chat_id = "test_chat"
        alerter._enabled = True

        await alerter._on_connection_lost({})

        assert len(mock_telegram_bot.sent_messages) == 1
        msg = mock_telegram_bot.sent_messages[0]["text"]
        assert "Connection Lost" in msg
        assert "Action needed" in msg

    @pytest.mark.asyncio
    async def test_kill_switch_alert(self, mock_telegram_bot):
        """KILL_SWITCH_TRIGGERED sends alert with P&L details."""
        from monitoring.telegram_alerts import TelegramAlerter

        alerter = TelegramAlerter()
        alerter._bot = mock_telegram_bot
        alerter._chat_id = "test_chat"
        alerter._enabled = True

        await alerter._on_kill_switch({"reason": "daily loss cap", "pnl": -650})

        assert len(mock_telegram_bot.sent_messages) == 1
        msg = mock_telegram_bot.sent_messages[0]["text"]
        assert "KILL SWITCH" in msg

    @pytest.mark.asyncio
    async def test_rate_limiting(self, mock_telegram_bot):
        """Duplicate alerts within 60s are suppressed."""
        from monitoring.telegram_alerts import TelegramAlerter

        alerter = TelegramAlerter()
        alerter._bot = mock_telegram_bot
        alerter._chat_id = "test_chat"
        alerter._enabled = True

        # First message goes through
        result1 = await alerter.send_message("test", "connection_lost")
        assert result1 is True

        # Second same-type message within 60s is suppressed
        result2 = await alerter.send_message("test again", "connection_lost")
        assert result2 is False

        # Different type goes through
        result3 = await alerter.send_message("other alert", "kill_switch")
        assert result3 is True

        assert len(mock_telegram_bot.sent_messages) == 2

    @pytest.mark.asyncio
    async def test_disabled_alerter_no_send(self):
        """Disabled alerter returns False and sends nothing."""
        from monitoring.telegram_alerts import TelegramAlerter

        alerter = TelegramAlerter()
        alerter._enabled = False

        result = await alerter.send_message("test", "general")
        assert result is False


# ================================================================
# Scenario 8: Risk State Models
# ================================================================


class TestRiskStateModels:
    """Verify risk state calculations (streak scaling, drawdown ladder)."""

    def test_streak_scaling_losses(self):
        """Losing streaks reduce position size."""
        state = RiskState(streak_count=-2)
        assert state.size_multiplier_streak == 0.75

        state.streak_count = -3
        assert state.size_multiplier_streak == 0.50

        state.streak_count = -4
        assert state.size_multiplier_streak == 0.25

    def test_streak_scaling_wins(self):
        """5+ win streak gets slight increase."""
        state = RiskState(streak_count=5)
        assert state.size_multiplier_streak == 1.25

    def test_drawdown_ladder(self):
        """Drawdown thresholds override streak scaling."""
        state = RiskState(drawdown_pct=5.0)
        assert state.size_multiplier_drawdown == 0.75

        state.drawdown_pct = 8.0
        assert state.size_multiplier_drawdown == 0.50

        state.drawdown_pct = 10.0
        assert state.size_multiplier_drawdown == 0  # pause

        state.drawdown_pct = 15.0
        assert state.size_multiplier_drawdown == -1  # full stop

    def test_drawdown_overrides_streak(self):
        """Drawdown always wins over streak in effective multiplier."""
        state = RiskState(streak_count=5, drawdown_pct=8.0)
        # Streak says 1.25, drawdown says 0.50 — drawdown wins
        assert state.effective_size_multiplier == 0.50

    def test_option_quote_liquidity(self):
        """Liquidity filter validates spread, OI, and volume."""
        # Passes all filters
        good = OptionQuote(
            instrument_id=1,
            ticker="AAPL",
            snapshot_time=datetime.now(UTC),
            expiry=date(2026, 4, 17),
            strike=200.0,
            option_type=OptionType.CALL,
            bid=2.00,
            ask=2.10,
            mid=2.05,
            volume=500,
            open_interest=1000,
        )
        assert good.passes_liquidity_filter() is True

        # Fails: wide spread
        wide = OptionQuote(
            instrument_id=1,
            ticker="AAPL",
            snapshot_time=datetime.now(UTC),
            expiry=date(2026, 4, 17),
            strike=200.0,
            option_type=OptionType.CALL,
            bid=1.50,
            ask=2.50,
            mid=2.00,
            volume=500,
            open_interest=1000,
        )
        assert wide.passes_liquidity_filter() is False

        # Fails: low OI
        low_oi = OptionQuote(
            instrument_id=1,
            ticker="AAPL",
            snapshot_time=datetime.now(UTC),
            expiry=date(2026, 4, 17),
            strike=200.0,
            option_type=OptionType.CALL,
            bid=2.00,
            ask=2.10,
            mid=2.05,
            volume=500,
            open_interest=100,
        )
        assert low_oi.passes_liquidity_filter() is False


# ================================================================
# Scenario 9: Full Day Simulation (DB + Events)
# ================================================================


class TestFullDaySimulation:
    """Simulate a complete trading day: startup → scan → fills → EOD."""

    @pytest.mark.asyncio
    async def test_full_day_flow(self, seeded_db):
        """
        End-to-end: seed data → store bars → compute features →
        simulate fills → check PDT → verify DB state.
        """
        # 1. Insert bars
        bars = generate_bars(instrument_id=1, ticker="AAPL", n=250)
        for bar in bars:
            await seeded_db.execute(
                """
                INSERT INTO bars (instrument_id, timeframe, bar_time, open, high, low, close, volume, vwap)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                ON CONFLICT DO NOTHING
                """,
                bar.instrument_id,
                bar.timeframe.value,
                bar.bar_time,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.volume,
                bar.vwap,
            )

        # 2. Verify bars stored
        bar_count = await seeded_db.fetchval("SELECT count(*) FROM bars")
        assert bar_count == 250

        # 3. Compute features
        features = compute_technical_features(bars)
        assert len(features) > 15  # Should have ~22 features

        # 4. Store features
        now = datetime.now(UTC)
        for name, value in features.items():
            await seeded_db.execute(
                """
                INSERT INTO features (instrument_id, feature_time, timeframe, feature_name, feature_value)
                VALUES ($1, $2, $3, $4, $5)
                """,
                1,
                now,
                "1d",
                name,
                value,
            )

        # 5. Store option snapshots
        quotes = generate_option_quotes(instrument_id=1, ticker="AAPL")
        for q in quotes:
            await seeded_db.execute(
                """
                INSERT INTO option_snapshots
                    (instrument_id, snapshot_time, expiry, strike, option_type,
                     bid, ask, mid, volume, open_interest, implied_vol,
                     delta, gamma, theta, vega, iv_rank, underlying_price)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
                """,
                q.instrument_id,
                q.snapshot_time,
                q.expiry,
                q.strike,
                q.option_type.value,
                q.bid,
                q.ask,
                q.mid,
                q.volume,
                q.open_interest,
                q.implied_vol,
                q.delta,
                q.gamma,
                q.theta,
                q.vega,
                q.iv_rank,
                q.underlying_price,
            )

        snap_count = await seeded_db.fetchval("SELECT count(*) FROM option_snapshots")
        assert snap_count == 5

        # 6. Simulate a trade (insert into trades table)
        await seeded_db.execute(
            """
            INSERT INTO trades
                (instrument_id, option_contract, direction, option_type, strike,
                 expiry, dte_at_entry, entry_time, entry_price, contracts, status,
                 regime, ml_confidence)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
            """,
            1,
            "AAPL 200C 2026-04-17",
            "long",
            "call",
            200.0,
            date(2026, 4, 17),
            21,
            now,
            4.50,
            2,
            "open",
            "trending",
            0.72,
        )

        trade = await seeded_db.fetchrow("SELECT * FROM trades WHERE status = 'open'")
        assert trade is not None
        assert trade["entry_price"] == 4.50

        # 7. Close the trade with profit
        await seeded_db.execute(
            """
            UPDATE trades SET exit_time = $1, exit_price = $2,
                actual_pnl = $3, status = 'closed'
            WHERE trade_id = $4
            """,
            now + timedelta(hours=2),
            5.80,
            260.0,
            trade["trade_id"],
        )

        closed = await seeded_db.fetchrow(
            "SELECT * FROM trades WHERE trade_id = $1", trade["trade_id"]
        )
        assert closed["status"] == "closed"
        assert closed["actual_pnl"] == 260.0

        # 8. Persist daily state
        await seeded_db.execute(
            """
            INSERT INTO daily_state
                (state_date, realized_pnl, unrealized_pnl, kill_switch_pnl,
                 day_trade_count, swing_only_mode)
            VALUES (CURRENT_DATE, $1, $2, $3, $4, $5)
            """,
            260.0,
            0.0,
            260.0,
            0,
            False,
        )

        state = await seeded_db.fetchrow(
            "SELECT * FROM daily_state WHERE state_date = CURRENT_DATE"
        )
        assert state is not None
        assert state["realized_pnl"] == 260.0

        # 9. Store system log entry
        await seeded_db.execute(
            """
            INSERT INTO system_log (level, module, event_type, message, data)
            VALUES ($1, $2, $3, $4, $5)
            """,
            "INFO",
            "test",
            "MARKET_CLOSE",
            "End of day simulation complete",
            '{"bars": 250, "features": 22, "trades": 1}',
        )

        log_count = await seeded_db.fetchval("SELECT count(*) FROM system_log")
        assert log_count == 1
