"""
Risk edge-case integration tests.

Tests scenarios that are critical for money safety:
- PDT window rolling
- Kill switch reset and re-trigger
- Concurrent event handling under pressure

Run:
    docker-compose up -d
    pytest tests/integration/test_risk_scenarios.py -v
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from datetime import datetime, date, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from core.events import EventBus, EventType
from core.models import RiskState


# ================================================================
# Scenario A: PDT Window Rolling
# ================================================================

class TestPDTWindowRolling:
    """PDT counter prunes old day trades and exits swing-only mode."""

    def test_prune_old_day_trades(self):
        """Day trades older than 5 business days are pruned."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()

        # Add 3 day trades from 8 business days ago
        old_date = date(2026, 3, 4)  # Well over 5 business days before March 16
        counter._day_trade_dates = [old_date, old_date, old_date]
        counter.swing_only_mode = True

        # Mock market_clock to return a cutoff that's after old_date
        with patch("risk.pdt_counter.market_clock") as mock_clock, \
             patch("risk.pdt_counter.settings") as mock_settings:
            mock_clock.rolling_trading_days.return_value = date(2026, 3, 10)
            mock_settings.risk.pdt_limit = 3

            counter._prune_window()

        assert len(counter._day_trade_dates) == 0
        assert counter.swing_only_mode is False

    def test_keep_recent_day_trades(self):
        """Day trades within 5 business days are NOT pruned."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        recent_date = date(2026, 3, 16)
        counter._day_trade_dates = [recent_date, recent_date]

        with patch("risk.pdt_counter.market_clock") as mock_clock:
            mock_clock.rolling_trading_days.return_value = date(2026, 3, 10)
            counter._prune_window()

        assert len(counter._day_trade_dates) == 2

    def test_swing_only_deactivates_after_prune(self):
        """Swing-only mode deactivates when day trades drop below limit."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        counter.swing_only_mode = True
        # 2 old trades that will be pruned, 1 recent
        old_date = date(2026, 3, 4)
        recent_date = date(2026, 3, 16)
        counter._day_trade_dates = [old_date, old_date, recent_date]

        with patch("risk.pdt_counter.market_clock") as mock_clock, \
             patch("risk.pdt_counter.settings") as mock_settings:
            mock_clock.rolling_trading_days.return_value = date(2026, 3, 10)
            mock_settings.risk.pdt_limit = 3

            counter._prune_window()

        assert len(counter._day_trade_dates) == 1
        assert counter.swing_only_mode is False

    def test_can_day_trade_exempt_above_25k(self):
        """Accounts >= $25k are exempt from PDT."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        counter._day_trade_dates = [date(2026, 3, 16)] * 5  # way over limit

        with patch("risk.pdt_counter.settings") as mock_settings, \
             patch("risk.pdt_counter.market_clock") as mock_clock:
            mock_settings.risk.pdt_limit = 3
            mock_settings.risk.account_min_for_no_pdt = 25_000
            mock_clock.rolling_trading_days.return_value = date(2026, 3, 10)

            assert counter.can_day_trade(account_value=30_000.0) is True
            assert counter.can_day_trade(account_value=20_000.0) is False


# ================================================================
# Scenario B: Kill Switch Reset & Re-trigger
# ================================================================

class TestKillSwitchReset:
    """Kill switch resets at midnight and can re-trigger the next day."""

    @pytest.mark.asyncio
    async def test_reset_clears_state(self):
        """daily_reset clears P&L, triggered flag, and unrealized."""
        from risk.kill_switch import KillSwitch

        ks = KillSwitch()
        ks.daily_realized_pnl = -800.0
        ks.daily_unrealized_pnl = -200.0
        ks.triggered = True

        await ks.daily_reset()

        assert ks.daily_realized_pnl == 0.0
        assert ks.daily_unrealized_pnl == 0.0
        assert ks.triggered is False
        assert ks.kill_switch_pnl == 0.0

    @pytest.mark.asyncio
    async def test_can_retrigger_after_reset(self):
        """After reset, kill switch can trigger again the next day."""
        from risk.kill_switch import KillSwitch

        ks = KillSwitch()

        # Day 1: trigger
        ks.daily_realized_pnl = -700.0
        ks.daily_unrealized_pnl = 0.0

        mock_broker = MagicMock()
        mock_broker.get_account = AsyncMock(return_value=MagicMock(equity=40_000.0))

        bus = EventBus()
        events = []

        async def capture(data):
            events.append(data)

        bus.subscribe(EventType.KILL_SWITCH_TRIGGERED, capture)

        with patch("risk.kill_switch.event_bus", bus), \
             patch("risk.kill_switch.settings") as mock_settings, \
             patch("data.execution.execution_broker", mock_broker):
            mock_settings.risk.daily_loss_cap_pct = 0.015
            mock_settings.is_paper = False
            mock_settings.paper_test_ignore_kill_switch = False
            await ks._check_and_fire()

        assert ks.triggered is True
        assert len(events) == 1

        # Day 2: reset
        await ks.daily_reset()
        events.clear()

        # Day 2: new losses trigger again
        ks.daily_realized_pnl = -650.0
        ks.daily_unrealized_pnl = -50.0

        with patch("risk.kill_switch.event_bus", bus), \
             patch("risk.kill_switch.settings") as mock_settings, \
             patch("data.execution.execution_broker", mock_broker):
            mock_settings.risk.daily_loss_cap_pct = 0.015
            mock_settings.is_paper = False
            mock_settings.paper_test_ignore_kill_switch = False
            await ks._check_and_fire()

        assert ks.triggered is True
        assert len(events) == 1

    @pytest.mark.asyncio
    async def test_update_pnl_triggers_check(self):
        """update_pnl sets values and runs breach check."""
        from risk.kill_switch import KillSwitch

        ks = KillSwitch()

        mock_broker = MagicMock()
        mock_broker.get_account = AsyncMock(return_value=MagicMock(equity=40_000.0))

        bus = EventBus()
        events = []

        async def capture(data):
            events.append(data)

        bus.subscribe(EventType.KILL_SWITCH_TRIGGERED, capture)

        with patch("risk.kill_switch.event_bus", bus), \
             patch("risk.kill_switch.settings") as mock_settings, \
             patch("data.execution.execution_broker", mock_broker):
            mock_settings.risk.daily_loss_cap_pct = 0.015
            mock_settings.is_paper = False
            mock_settings.paper_test_ignore_kill_switch = False
            await ks.update_pnl(realized=-400.0, unrealized=-300.0)

        assert ks.daily_realized_pnl == -400.0
        assert ks.daily_unrealized_pnl == -300.0
        assert ks.triggered is True


# ================================================================
# Scenario C: Concurrent Event Stress Test
# ================================================================

class TestConcurrentEvents:
    """Verify the event bus handles rapid concurrent events correctly."""

    @pytest.mark.asyncio
    async def test_rapid_fire_events(self):
        """50 events fired rapidly all get processed."""
        bus = EventBus()
        received = []

        async def handler(data):
            received.append(data)

        bus.subscribe(EventType.FILL_RECEIVED, handler)

        # Fire 50 fills in rapid succession
        await asyncio.gather(
            *(bus.publish(EventType.FILL_RECEIVED, {"fill_id": i}) for i in range(50))
        )

        assert len(received) == 50
        fill_ids = {r["fill_id"] for r in received}
        assert fill_ids == set(range(50))

    @pytest.mark.asyncio
    async def test_mixed_event_types(self):
        """Different event types are routed to correct handlers."""
        bus = EventBus()
        fills = []
        kills = []
        regimes = []

        async def fill_handler(data):
            fills.append(data)

        async def kill_handler(data):
            kills.append(data)

        async def regime_handler(data):
            regimes.append(data)

        bus.subscribe(EventType.FILL_RECEIVED, fill_handler)
        bus.subscribe(EventType.KILL_SWITCH_TRIGGERED, kill_handler)
        bus.subscribe(EventType.REGIME_CHANGED, regime_handler)

        # Fire all types concurrently
        await asyncio.gather(
            bus.publish(EventType.FILL_RECEIVED, {"type": "fill"}),
            bus.publish(EventType.KILL_SWITCH_TRIGGERED, {"type": "kill"}),
            bus.publish(EventType.REGIME_CHANGED, {"type": "regime"}),
        )

        assert len(fills) == 1
        assert len(kills) == 1
        assert len(regimes) == 1
        assert fills[0]["type"] == "fill"
        assert kills[0]["type"] == "kill"
        assert regimes[0]["type"] == "regime"

    @pytest.mark.asyncio
    async def test_slow_handler_does_not_block_fast(self):
        """A slow handler doesn't prevent fast handlers from completing."""
        bus = EventBus()
        fast_received = []
        slow_received = []

        async def slow_handler(data):
            await asyncio.sleep(0.1)
            slow_received.append(data)

        async def fast_handler(data):
            fast_received.append(data)

        bus.subscribe(EventType.FILL_RECEIVED, slow_handler)
        bus.subscribe(EventType.FILL_RECEIVED, fast_handler)

        await bus.publish(EventType.FILL_RECEIVED, {"test": True})

        # Both should have received (gather waits for all)
        assert len(fast_received) == 1
        assert len(slow_received) == 1


# ================================================================
# Scenario D: Drawdown Ladder Edge Cases
# ================================================================

class TestDrawdownLadder:
    """Verify drawdown ladder boundary conditions."""

    def test_no_drawdown(self):
        """0% drawdown = normal sizing."""
        state = RiskState(drawdown_pct=0.0, streak_count=0)
        assert state.effective_size_multiplier == 1.0

    def test_boundary_5_percent(self):
        """Exactly 5% drawdown triggers first reduction."""
        state = RiskState(drawdown_pct=5.0)
        assert state.size_multiplier_drawdown == 0.75

    def test_boundary_8_percent(self):
        """8% drawdown halves position size."""
        state = RiskState(drawdown_pct=8.0)
        assert state.size_multiplier_drawdown == 0.50

    def test_boundary_10_percent(self):
        """10% drawdown pauses trading (multiplier = 0)."""
        state = RiskState(drawdown_pct=10.0)
        assert state.size_multiplier_drawdown == 0
        assert state.effective_size_multiplier == 0

    def test_boundary_15_percent(self):
        """15% drawdown = full stop (multiplier = -1)."""
        state = RiskState(drawdown_pct=15.0)
        assert state.size_multiplier_drawdown == -1
        assert state.effective_size_multiplier == -1

    def test_between_thresholds(self):
        """Values between thresholds use the lower bracket."""
        state = RiskState(drawdown_pct=6.5)
        assert state.size_multiplier_drawdown == 0.75

        state.drawdown_pct = 9.0
        assert state.size_multiplier_drawdown == 0.50

    def test_drawdown_overrides_winning_streak(self):
        """Even a strong winning streak can't override drawdown."""
        state = RiskState(streak_count=10, drawdown_pct=10.0)
        assert state.effective_size_multiplier == 0

    def test_slight_drawdown_uses_streak(self):
        """Below 5% drawdown, streak scaling applies."""
        state = RiskState(streak_count=-3, drawdown_pct=3.0)
        assert state.effective_size_multiplier == 0.50  # from streak


# ================================================================
# Scenario E: PDT Enforcement Edge Cases
# ================================================================

class TestPDTEnforcement:
    """PDT exit/entry blocking in swing-only mode."""

    def test_stop_override_in_swing_mode(self):
        """Stops are always allowed, even in swing-only mode."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        counter.swing_only_mode = True
        counter._open_legs[9001] = date(2026, 3, 16)

        with patch("risk.pdt_counter.market_clock") as mock_clock:
            mock_clock.today_et.return_value = date(2026, 3, 16)

            # Without stop: blocked
            assert counter.is_exit_allowed(9001, dte=14, stop_triggered=False) is False
            # With stop: allowed
            assert counter.is_exit_allowed(9001, dte=14, stop_triggered=True) is True

    def test_different_day_exit_allowed(self):
        """Next-day exits are always allowed in swing-only mode."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        counter.swing_only_mode = True
        counter._open_legs[9002] = date(2026, 3, 16)

        with patch("risk.pdt_counter.market_clock") as mock_clock:
            # Closing on a different day
            mock_clock.today_et.return_value = date(2026, 3, 17)
            assert counter.is_exit_allowed(9002, dte=14, stop_triggered=False) is True

    def test_entry_requires_dte_7_in_swing_mode(self):
        """Swing-only mode requires DTE >= 7."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        counter.swing_only_mode = True

        assert counter.is_entry_allowed(dte=5, is_intraday=False) is False
        assert counter.is_entry_allowed(dte=7, is_intraday=False) is True
        assert counter.is_entry_allowed(dte=14, is_intraday=False) is True

    def test_normal_mode_allows_everything(self):
        """Without swing-only mode, no restrictions."""
        from risk.pdt_counter import PDTCounter

        counter = PDTCounter()
        counter.swing_only_mode = False

        assert counter.is_entry_allowed(dte=1, is_intraday=True) is True
        assert counter.is_exit_allowed(9003, dte=1, stop_triggered=False) is True


# ================================================================
# Scenario F: Database Persistence (PDT state)
# ================================================================

class TestPDTPersistence:
    """Verify PDT state persists across simulated restarts."""

    @pytest.mark.asyncio
    async def test_persist_and_reload_open_legs(self, seeded_db):
        """Open legs survive restart via pdt_trades table."""
        # Insert an open leg
        await seeded_db.execute(
            "INSERT INTO pdt_trades (con_id, open_date) VALUES ($1, $2)",
            12345, date(2026, 3, 16),
        )

        # Query it back (simulating load_state)
        rows = await seeded_db.fetch(
            "SELECT con_id, open_date FROM pdt_trades WHERE close_date IS NULL"
        )
        open_legs = {row["con_id"]: row["open_date"] for row in rows}

        assert 12345 in open_legs
        assert open_legs[12345] == date(2026, 3, 16)

    @pytest.mark.asyncio
    async def test_persist_day_trade(self, seeded_db):
        """Day trade is recorded with close_date and is_day_trade=true."""
        # Open
        await seeded_db.execute(
            "INSERT INTO pdt_trades (con_id, open_date) VALUES ($1, $2)",
            22222, date(2026, 3, 16),
        )
        # Close same day
        await seeded_db.execute(
            """
            UPDATE pdt_trades SET close_date = $1, is_day_trade = true
            WHERE con_id = $2 AND close_date IS NULL
            """,
            date(2026, 3, 16), 22222,
        )

        row = await seeded_db.fetchrow(
            "SELECT * FROM pdt_trades WHERE con_id = 22222"
        )
        assert row["is_day_trade"] is True
        assert row["close_date"] == date(2026, 3, 16)

    @pytest.mark.asyncio
    async def test_daily_state_upsert(self, seeded_db):
        """Daily state can be inserted and updated."""
        today = date(2026, 3, 16)

        # Insert
        await seeded_db.execute(
            """
            INSERT INTO daily_state (state_date, day_trade_count, swing_only_mode)
            VALUES ($1, $2, $3)
            """,
            today, 2, False,
        )

        # Upsert
        await seeded_db.execute(
            """
            INSERT INTO daily_state (state_date, day_trade_count, swing_only_mode)
            VALUES ($1, $2, $3)
            ON CONFLICT (state_date) DO UPDATE
            SET day_trade_count = $2, swing_only_mode = $3, updated_at = NOW()
            """,
            today, 3, True,
        )

        state = await seeded_db.fetchrow(
            "SELECT * FROM daily_state WHERE state_date = $1", today
        )
        assert state["day_trade_count"] == 3
        assert state["swing_only_mode"] is True
