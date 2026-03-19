"""
Core workflow integration tests — Options flow and Stocks flow.

Tests the complete trading lifecycle for both trade modes using mocked
external dependencies (broker, DB, market data) but real in-memory logic
(stop_manager, pyramid_manager, _profit_targets_hit, all rule calculations).

Reference spec: docs/workflow_spec.md

Run (requires no DB or broker):
    pytest tests/integration/test_workflows.py -v

Each test class is self-contained. No shared mutable state between tests —
all singletons are reset in setUp/teardown via pytest fixtures.
"""

from __future__ import annotations

import sys
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch, call

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from core.models import (
    Direction, OptionType, Regime, Signal, OptionQuote, Bar, Timeframe,
)
from data.brokers.base import BrokerPosition
from execution.stop_manager import StopManager, ActiveStop
from execution.pyramid_manager import PyramidManager


# ─────────────────────────────────────────────────────────────────────────────
# Shared helpers
# ─────────────────────────────────────────────────────────────────────────────

TRADE_ID = 42
TICKER = "AAPL"
UNDERLYING_PRICE = 210.0   # stock price
OPTION_PREMIUM = 5.20      # option fill price
ATR = 3.50                 # ATR value
EXPIRY_DATE = date(2026, 4, 17)


def _make_signal(direction=Direction.LONG, option_type=OptionType.CALL) -> Signal:
    return Signal(
        instrument_id=1,
        ticker=TICKER,
        direction=direction,
        option_type=option_type,
        strike=210.0,
        expiry=EXPIRY_DATE,
        dte=21,
        ml_confidence=0.80,
        confirming_indicators=["rsi_14", "adx_14"],
        risk_score=0.5,
        execution_cost=0.02,
        alpha_score=0.7,
        regime=Regime.TRENDING,
        signal_time=datetime.now(timezone.utc),
        expected_return=0.08,
        fingerprint={"setup": "test"},
    )


def _make_option_quote(bid=5.00, ask=5.40) -> OptionQuote:
    mid = (bid + ask) / 2
    return OptionQuote(
        instrument_id=1,
        ticker=TICKER,
        snapshot_time=datetime.now(timezone.utc),
        expiry=EXPIRY_DATE,          # date object — not a string
        strike=210.0,
        option_type=OptionType.CALL,
        bid=bid,
        ask=ask,
        mid=mid,
        last=mid,
        volume=5000,
        open_interest=12000,
        implied_vol=0.30,
        delta=0.45,
        gamma=0.02,
        theta=-0.08,
        vega=0.15,
        underlying_price=UNDERLYING_PRICE,
    )


def _make_broker_order(order_id="test-order-123"):
    mo = MagicMock()
    mo.order_id = order_id
    return mo


# ─────────────────────────────────────────────────────────────────────────────
# OptionQuote type contract
# ─────────────────────────────────────────────────────────────────────────────

class TestOptionQuoteContract:
    """OptionQuote.expiry must always be a date object."""

    def test_expiry_is_date_not_string(self):
        quote = _make_option_quote()
        assert isinstance(quote.expiry, date), (
            "OptionQuote.expiry must be datetime.date, not a string"
        )

    def test_dte_computed_from_date_expiry(self):
        """spread_pct and other computed properties work with date expiry."""
        quote = _make_option_quote()
        spread_pct = quote.spread_pct
        assert 0 < spread_pct < 1.0


# ─────────────────────────────────────────────────────────────────────────────
# Stop registration invariants
# ─────────────────────────────────────────────────────────────────────────────

class TestStopRegistration:
    """entry_underlying must be stock price, entry_premium must be option fill."""

    def setup_method(self):
        self.sm = StopManager()

    def test_entry_underlying_is_stock_price(self):
        stop = self.sm.register_stop(
            trade_id=TRADE_ID,
            direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE,    # 210.0
            atr=ATR,
            entry_premium=OPTION_PREMIUM,          # 5.20
        )
        assert stop.entry_underlying == UNDERLYING_PRICE, (
            "entry_underlying must be the stock price, not option premium"
        )
        assert stop.entry_underlying != OPTION_PREMIUM, (
            "entry_underlying was set to option premium — stop level will be wrong"
        )

    def test_entry_premium_is_option_fill(self):
        stop = self.sm.register_stop(
            trade_id=TRADE_ID,
            direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE,
            atr=ATR,
            entry_premium=OPTION_PREMIUM,
        )
        assert stop.entry_premium == OPTION_PREMIUM

    def test_atr_stop_computed_from_underlying(self):
        """ATR stop should be near underlying price ± ATR, not near option premium."""
        stop = self.sm.register_stop(
            trade_id=TRADE_ID,
            direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE,
            atr=ATR,
            entry_premium=OPTION_PREMIUM,
        )
        # Default multiplier 2.0 → stop = 210 - 2*3.5 = 203.0
        expected_stop = UNDERLYING_PRICE - (2.0 * ATR)
        assert abs(stop.atr_stop_price - expected_stop) < 0.01
        # Stop must be near stock price, not option premium
        assert abs(stop.atr_stop_price - OPTION_PREMIUM) > 50.0

    def test_entry_underlying_preserved_through_trailing(self):
        """trailing_high updates must not affect entry_underlying."""
        stop = self.sm.register_stop(
            trade_id=TRADE_ID,
            direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE,
            atr=ATR,
            entry_premium=OPTION_PREMIUM,
        )
        # Simulate favourable price move
        self.sm.update_trailing(TRADE_ID, UNDERLYING_PRICE + 10.0)
        self.sm.update_trailing(TRADE_ID, UNDERLYING_PRICE + 20.0)

        # entry_underlying must still be the original entry price
        assert stop.entry_underlying == UNDERLYING_PRICE

    def teardown_method(self):
        self.sm.remove_stops(TRADE_ID)


# ─────────────────────────────────────────────────────────────────────────────
# Stop trigger logic
# ─────────────────────────────────────────────────────────────────────────────

class TestStopTriggers:

    def setup_method(self):
        self.sm = StopManager()
        self.sm.register_stop(
            trade_id=TRADE_ID,
            direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE,
            atr=ATR,
            entry_premium=OPTION_PREMIUM,
        )

    def teardown_method(self):
        self.sm.remove_stops(TRADE_ID)

    def test_atr_stop_not_triggered_above_level(self):
        from core.models import StopType
        result = self.sm.check_stops(TRADE_ID, UNDERLYING_PRICE + 5.0, OPTION_PREMIUM)
        assert result is None

    def test_atr_stop_triggers_below_level(self):
        from core.models import StopType
        stop = self.sm.get_stop(TRADE_ID)
        price_below_stop = stop.atr_stop_price - 0.01
        result = self.sm.check_stops(TRADE_ID, price_below_stop, OPTION_PREMIUM)
        assert result == StopType.ATR

    def test_premium_decay_stop_triggers_at_40pct_loss(self):
        from core.models import StopType
        # 40% decay from 5.20 = 3.12
        decayed_premium = OPTION_PREMIUM * 0.60
        result = self.sm.check_stops(TRADE_ID, UNDERLYING_PRICE, decayed_premium)
        assert result == StopType.PREMIUM_DECAY

    def test_premium_decay_stop_no_trigger_at_30pct_loss(self):
        # 30% decay is below the 40% threshold — should not trigger
        decayed_premium = OPTION_PREMIUM * 0.70
        result = self.sm.check_stops(TRADE_ID, UNDERLYING_PRICE, decayed_premium)
        assert result is None

    def test_trailing_stop_raises_on_new_high(self):
        stop = self.sm.get_stop(TRADE_ID)
        original_stop = stop.atr_stop_price

        self.sm.update_trailing(TRADE_ID, UNDERLYING_PRICE + 10.0)

        assert stop.atr_stop_price > original_stop, "Trailing stop must ratchet up on new high"

    def test_trailing_stop_never_lowers(self):
        stop = self.sm.get_stop(TRADE_ID)
        self.sm.update_trailing(TRADE_ID, UNDERLYING_PRICE + 10.0)
        high_water_stop = stop.atr_stop_price

        # Price drops back — stop must NOT lower
        self.sm.update_trailing(TRADE_ID, UNDERLYING_PRICE)
        assert stop.atr_stop_price == high_water_stop

    def test_remove_stops_clears_state(self):
        self.sm.remove_stops(TRADE_ID)
        assert self.sm.get_stop(TRADE_ID) is None


# ─────────────────────────────────────────────────────────────────────────────
# Pyramid manager invariants
# ─────────────────────────────────────────────────────────────────────────────

class TestPyramidRegistration:

    def setup_method(self):
        self.pm = PyramidManager()

    def teardown_method(self):
        self.pm.remove(TRADE_ID)

    def test_entry_price_is_underlying_not_premium(self):
        """Pyramid entry_price must be stock price for trigger math to work."""
        state = self.pm.start_pyramid(
            trade_id=TRADE_ID,
            ticker=TICKER,
            direction="LONG",
            entry_price=UNDERLYING_PRICE,   # stock price
            total_contracts=10,
        )
        assert state.entry_price == UNDERLYING_PRICE
        assert state.entry_price != OPTION_PREMIUM

    def test_leg_split_50_30_20(self):
        state = self.pm.start_pyramid(
            trade_id=TRADE_ID, ticker=TICKER,
            direction="LONG", entry_price=UNDERLYING_PRICE,
            total_contracts=10,
        )
        assert state.leg_2_contracts == 3   # floor(10 × 0.30)
        assert state.leg_3_contracts == 2   # floor(10 × 0.20)
        assert state.leg_1_contracts == 5   # 10 - 3 - 2

    def test_leg2_triggers_at_2pt5pct(self):
        self.pm.start_pyramid(
            trade_id=TRADE_ID, ticker=TICKER,
            direction="LONG", entry_price=UNDERLYING_PRICE,
            total_contracts=10,
        )
        # Use 3% to avoid floating-point precision issues at the exact 2.5% boundary
        price_above_threshold = UNDERLYING_PRICE * 1.03
        result = self.pm.check_add_triggers(TRADE_ID, price_above_threshold)
        assert result == "pyramid_2"

    def test_leg3_triggers_at_5pct_after_leg2_filled(self):
        self.pm.start_pyramid(
            trade_id=TRADE_ID, ticker=TICKER,
            direction="LONG", entry_price=UNDERLYING_PRICE,
            total_contracts=10,
        )
        self.pm.mark_filled(TRADE_ID, "pyramid_2")
        price_at_5 = UNDERLYING_PRICE * 1.05
        result = self.pm.check_add_triggers(TRADE_ID, price_at_5)
        assert result == "pyramid_3"

    def test_leg2_not_triggered_below_threshold(self):
        self.pm.start_pyramid(
            trade_id=TRADE_ID, ticker=TICKER,
            direction="LONG", entry_price=UNDERLYING_PRICE,
            total_contracts=10,
        )
        price_below = UNDERLYING_PRICE * 1.02   # 2% — below 2.5% threshold
        result = self.pm.check_add_triggers(TRADE_ID, price_below)
        assert result is None

    def test_leg3_not_triggered_before_leg2_filled(self):
        self.pm.start_pyramid(
            trade_id=TRADE_ID, ticker=TICKER,
            direction="LONG", entry_price=UNDERLYING_PRICE,
            total_contracts=10,
        )
        # leg_2_filled = False → leg 3 should not trigger even at 5%
        price_at_5 = UNDERLYING_PRICE * 1.05
        result = self.pm.check_add_triggers(TRADE_ID, price_at_5)
        # Should return leg 2 (first unfilled leg), not leg 3
        assert result == "pyramid_2"

    def test_idempotent_once_fully_filled(self):
        self.pm.start_pyramid(
            trade_id=TRADE_ID, ticker=TICKER,
            direction="LONG", entry_price=UNDERLYING_PRICE,
            total_contracts=10,
        )
        self.pm.mark_filled(TRADE_ID, "pyramid_2")
        self.pm.mark_filled(TRADE_ID, "pyramid_3")
        assert self.pm.is_fully_filled(TRADE_ID)

        price_at_10 = UNDERLYING_PRICE * 1.10
        result = self.pm.check_add_triggers(TRADE_ID, price_at_10)
        assert result is None


# ─────────────────────────────────────────────────────────────────────────────
# Profit target ladder (Rule 8)
# ─────────────────────────────────────────────────────────────────────────────

class TestProfitTargets:
    """Tests _check_profit_targets() from scripts/run_paper.py."""

    def setup_method(self):
        self.sm = StopManager()
        self.sm.register_stop(
            trade_id=TRADE_ID,
            direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE,
            atr=ATR,
            entry_premium=OPTION_PREMIUM,
        )
        # Clear global profit-target state
        import scripts.run_paper as rp
        rp._profit_targets_hit.clear()
        self._rp = rp

    def teardown_method(self):
        self.sm.remove_stops(TRADE_ID)
        self._rp._profit_targets_hit.clear()

    @pytest.mark.asyncio
    async def test_1x_atr_moves_stop_to_breakeven(self):
        stop = self.sm.get_stop(TRADE_ID)
        original_stop = stop.atr_stop_price

        # 1x ATR = 210 + 3.5 = 213.5
        price_1x = UNDERLYING_PRICE + ATR

        with patch("scripts.run_paper._exit_trade", new_callable=AsyncMock) as mock_exit:
            await self._rp._check_profit_targets(TRADE_ID, stop, price_1x, 10)

        # No exit should have been placed at 1x
        mock_exit.assert_not_called()
        # Stop must have moved to breakeven (entry price)
        assert stop.atr_stop_price == UNDERLYING_PRICE
        # 1x hit must be recorded
        assert "1x" in self._rp._profit_targets_hit[TRADE_ID]

    @pytest.mark.asyncio
    async def test_2x_atr_exits_25pct(self):
        stop = self.sm.get_stop(TRADE_ID)
        price_2x = UNDERLYING_PRICE + (ATR * 2)

        with patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=True) as mock_exit:
            await self._rp._check_profit_targets(TRADE_ID, stop, price_2x, 10)

        # Must have called exit with 25% of 10 = 2 contracts
        # _exit_trade(trade_id, contracts, reason, is_partial=...) — positional args
        calls = mock_exit.call_args_list
        exit_calls = [c for c in calls if len(c.args) > 2 and c.args[2] == "profit_2x_atr"]
        assert len(exit_calls) == 1
        assert exit_calls[0].args[1] == 2   # floor(10 × 0.25)
        assert exit_calls[0].kwargs["is_partial"] is True

    @pytest.mark.asyncio
    async def test_3x_atr_exits_25pct(self):
        stop = self.sm.get_stop(TRADE_ID)
        price_3x = UNDERLYING_PRICE + (ATR * 3)

        # Pre-mark 1x and 2x as already hit
        self._rp._profit_targets_hit[TRADE_ID] = {"1x", "2x"}

        with patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=True) as mock_exit:
            await self._rp._check_profit_targets(TRADE_ID, stop, price_3x, 8)

        exit_calls = [c for c in mock_exit.call_args_list if len(c.args) > 2 and c.args[2] == "profit_3x_atr"]
        assert len(exit_calls) == 1
        assert exit_calls[0].args[1] == 2   # floor(8 × 0.25)

    @pytest.mark.asyncio
    async def test_5x_atr_exits_all_remaining(self):
        stop = self.sm.get_stop(TRADE_ID)
        price_5x = UNDERLYING_PRICE + (ATR * 5)
        remaining = 6

        # Pre-mark prior levels
        self._rp._profit_targets_hit[TRADE_ID] = {"1x", "2x", "3x"}

        with patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=True) as mock_exit, \
             patch("scripts.run_paper.stop_manager", self.sm), \
             patch.object(self.sm, "remove_stops") as mock_remove:
            await self._rp._check_profit_targets(TRADE_ID, stop, price_5x, remaining)

        exit_calls = [c for c in mock_exit.call_args_list if len(c.args) > 2 and c.args[2] == "profit_5x_atr"]
        assert len(exit_calls) == 1
        assert exit_calls[0].args[1] == remaining
        assert exit_calls[0].kwargs["is_partial"] is False
        # Cleanup must occur on successful 5x exit
        assert TRADE_ID not in self._rp._profit_targets_hit
        mock_remove.assert_called_once_with(TRADE_ID)

    @pytest.mark.asyncio
    async def test_profit_levels_are_idempotent(self):
        """A target level already hit must never fire again."""
        stop = self.sm.get_stop(TRADE_ID)
        price_2x = UNDERLYING_PRICE + (ATR * 2)
        # Pre-mark 2x as already hit
        self._rp._profit_targets_hit[TRADE_ID] = {"1x", "2x"}

        with patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=True) as mock_exit:
            await self._rp._check_profit_targets(TRADE_ID, stop, price_2x, 10)

        profit_exits = [
            c for c in mock_exit.call_args_list
            if "profit_2x_atr" in str(c)
        ]
        assert len(profit_exits) == 0

    @pytest.mark.asyncio
    async def test_failed_exit_removes_hit_key_for_retry(self):
        """If broker exit fails, the level key is discarded so it retries next cycle."""
        stop = self.sm.get_stop(TRADE_ID)
        price_2x = UNDERLYING_PRICE + (ATR * 2)

        with patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=False):
            await self._rp._check_profit_targets(TRADE_ID, stop, price_2x, 10)

        # 2x should have been added then discarded
        assert "2x" not in self._rp._profit_targets_hit.get(TRADE_ID, set())


# ─────────────────────────────────────────────────────────────────────────────
# Options flow — execute_option_entry
# ─────────────────────────────────────────────────────────────────────────────

class TestOptionsEntryExecution:

    @pytest.mark.asyncio
    async def test_wait_for_fill_returns_partial_qty_on_timeout(self):
        """Timed-out partial fills must preserve the executed quantity."""
        from execution.order_manager import FillWaitResult, OrderManager

        om = OrderManager()
        trade = SimpleNamespace(
            orderStatus=SimpleNamespace(
                filled=2,
                avgFillPrice=OPTION_PREMIUM,
                status="Submitted",
            ),
            order=SimpleNamespace(totalQuantity=5),
            isDone=lambda: False,
        )

        with patch("execution.order_manager.asyncio.sleep", new_callable=AsyncMock):
            result = await om._wait_for_fill(trade, timeout_sec=1.0)

        assert result == FillWaitResult(
            filled=False,
            fill_price=OPTION_PREMIUM,
            filled_qty=2,
        )

    @pytest.mark.asyncio
    async def test_alpaca_option_entry_fills_and_records(self):
        """Full Alpaca option entry: order placed → fill → DB record → OrderResult."""
        from execution.order_manager import OrderManager
        from data.brokers.alpaca import AlpacaBroker

        om = OrderManager()
        signal = _make_signal()
        quote = _make_option_quote()

        mock_broker = AsyncMock(spec=AlpacaBroker)
        mock_broker.place_option_order = AsyncMock(return_value=_make_broker_order())

        with patch("execution.order_manager.active_broker", mock_broker), \
             patch("execution.order_manager.alpaca_conn") as mock_alpaca, \
             patch.object(om, "_record_trade_entry", new_callable=AsyncMock, return_value=TRADE_ID) as mock_record:

            mock_alpaca.wait_for_fill = AsyncMock(return_value=(True, OPTION_PREMIUM))

            result = await om.execute_option_entry(signal, contracts=5, option_quote=quote)

        assert result.success is True
        assert result.trade_id == TRADE_ID
        assert result.fill_price == OPTION_PREMIUM
        assert result.contracts == 5
        mock_broker.place_option_order.assert_called_once()
        mock_record.assert_called_once()

    @pytest.mark.asyncio
    async def test_ibkr_option_entry_delegates_no_double_order(self):
        """IBKR path must NOT call place_option_order — it delegates to execute_entry only."""
        from execution.order_manager import OrderManager

        om = OrderManager()
        signal = _make_signal()
        quote = _make_option_quote()

        # MagicMock() is NOT an instance of AlpacaBroker — isinstance returns False naturally
        mock_broker = MagicMock()

        with patch("execution.order_manager.active_broker", mock_broker), \
             patch.object(om, "execute_entry", new_callable=AsyncMock) as mock_entry:
            mock_entry.return_value = MagicMock(success=True, trade_id=TRADE_ID,
                                                 fill_price=OPTION_PREMIUM, contracts=5,
                                                 slippage=0.0, action_taken="marketable_limit",
                                                 reason="filled")
            result = await om.execute_option_entry(signal, contracts=5, option_quote=quote)

        # place_option_order must NOT have been called on the broker
        mock_broker.place_option_order.assert_not_called()
        # execute_entry must have been called exactly once
        mock_entry.assert_called_once()

    @pytest.mark.asyncio
    async def test_illiquid_spread_cancels_order(self):
        """Spread > 10% → cancel before placing any order."""
        from execution.order_manager import OrderManager
        from data.brokers.alpaca import AlpacaBroker

        om = OrderManager()
        signal = _make_signal()
        # bid=1.0, ask=3.0 → spread=2.0/3.0=66.7%
        illiquid_quote = _make_option_quote(bid=1.0, ask=3.0)

        mock_broker = AsyncMock(spec=AlpacaBroker)

        with patch("execution.order_manager.active_broker", mock_broker):
            result = await om.execute_option_entry(signal, contracts=5, option_quote=illiquid_quote)

        assert result.success is False
        assert "spread" in result.reason
        mock_broker.place_option_order.assert_not_called()

    @pytest.mark.asyncio
    async def test_option_entry_expiry_passed_as_date(self):
        """execute_option_entry must pass expiry as date, not YYYYMMDD string."""
        from execution.order_manager import OrderManager
        from data.brokers.alpaca import AlpacaBroker

        om = OrderManager()
        signal = _make_signal()
        quote = _make_option_quote()

        mock_broker = AsyncMock(spec=AlpacaBroker)
        mock_broker.place_option_order = AsyncMock(return_value=_make_broker_order())

        with patch("execution.order_manager.active_broker", mock_broker), \
             patch("execution.order_manager.alpaca_conn") as mock_alpaca, \
             patch.object(om, "_record_trade_entry", new_callable=AsyncMock, return_value=TRADE_ID):

            mock_alpaca.wait_for_fill = AsyncMock(return_value=(True, OPTION_PREMIUM))
            await om.execute_option_entry(signal, contracts=5, option_quote=quote)

        # Check that expiry kwarg was a date object
        call_kwargs = mock_broker.place_option_order.call_args.kwargs
        assert isinstance(call_kwargs["expiry"], date), (
            "expiry passed to broker must be datetime.date, not a string"
        )

    @pytest.mark.asyncio
    async def test_ibkr_entry_partial_timeout_records_partial_fill(self):
        """IBKR partial fills must be recorded before cancelling the remainder."""
        from execution.order_manager import FillWaitResult, OrderManager

        om = OrderManager()
        signal = _make_signal()
        quote = _make_option_quote()

        fake_trade = MagicMock()
        fake_trade.order.permId = 12345

        with patch("execution.order_manager._assert_paper_account"), \
             patch("execution.order_manager.ibkr") as mock_ibkr, \
             patch("execution.order_manager.event_bus.publish", new_callable=AsyncMock) as mock_publish, \
             patch.object(
                 om,
                 "_wait_for_fill",
                 new_callable=AsyncMock,
                 return_value=FillWaitResult(False, OPTION_PREMIUM, 2),
             ), \
             patch.object(om, "_record_trade_entry", new_callable=AsyncMock, return_value=TRADE_ID) as mock_record:

            mock_ibkr.ib.placeOrder.return_value = fake_trade
            result = await om.execute_entry(signal, contracts=5, option_quote=quote)

        assert result.success is True
        assert result.trade_id == TRADE_ID
        assert result.contracts == 2
        assert result.requested_qty == 5
        assert result.filled_qty == 2
        assert "partial fill 2/5" in result.reason
        mock_ibkr.ib.cancelOrder.assert_called_once()
        mock_record.assert_called_once()
        assert mock_record.await_args.kwargs["contracts"] == 2
        timeout_events = [
            call.args[0]
            for call in mock_publish.await_args_list
            if call.args and call.args[0].name == "ORDER_TIMEOUT"
        ]
        assert timeout_events, "Expected ORDER_TIMEOUT event for cancelled remainder"


# ─────────────────────────────────────────────────────────────────────────────
# Options flow — execute_option_exit (full + partial)
# ─────────────────────────────────────────────────────────────────────────────

class TestOptionsExitExecution:

    def _trade_row(self):
        return {
            "instrument_id": 1,
            "ticker": TICKER,
            "direction": "long",
            "option_type": "call",
            "strike": 210.0,
            "expiry": EXPIRY_DATE,
            "entry_price": OPTION_PREMIUM,
            "contracts": 10,
        }

    @pytest.mark.asyncio
    async def test_full_exit_calls_record_trade_exit(self):
        from execution.order_manager import OrderManager
        from data.brokers.alpaca import AlpacaBroker

        om = OrderManager()
        mock_broker = AsyncMock(spec=AlpacaBroker)
        mock_broker.get_option_chain = AsyncMock(return_value=[])
        mock_broker.place_option_order = AsyncMock(return_value=_make_broker_order())

        with patch("execution.order_manager.active_broker", mock_broker), \
             patch("execution.order_manager.db") as mock_db, \
             patch("execution.order_manager.alpaca_conn") as mock_alpaca, \
             patch.object(om, "_record_trade_exit", new_callable=AsyncMock, return_value=True) as mock_record:

            mock_db.fetchrow = AsyncMock(return_value=self._trade_row())
            mock_alpaca.wait_for_fill = AsyncMock(return_value=(True, 6.50))

            result = await om.execute_option_exit(TRADE_ID, contracts=10, reason="atr", is_partial=False)

        assert result.success is True
        mock_record.assert_called_once_with(TRADE_ID, 6.50, 10, "atr")

    @pytest.mark.asyncio
    async def test_partial_exit_calls_record_partial_exit(self):
        from execution.order_manager import OrderManager
        from data.brokers.alpaca import AlpacaBroker

        om = OrderManager()
        mock_broker = AsyncMock(spec=AlpacaBroker)
        mock_broker.get_option_chain = AsyncMock(return_value=[])
        mock_broker.place_option_order = AsyncMock(return_value=_make_broker_order())

        with patch("execution.order_manager.active_broker", mock_broker), \
             patch("execution.order_manager.db") as mock_db, \
             patch("execution.order_manager.alpaca_conn") as mock_alpaca, \
             patch.object(om, "_record_partial_exit", new_callable=AsyncMock, return_value=True) as mock_partial:

            mock_db.fetchrow = AsyncMock(return_value=self._trade_row())
            mock_alpaca.wait_for_fill = AsyncMock(return_value=(True, 6.50))

            result = await om.execute_option_exit(TRADE_ID, contracts=3, reason="profit_2x_atr", is_partial=True)

        assert result.success is True
        mock_partial.assert_called_once_with(TRADE_ID, 6.50, 3, "profit_2x_atr")


# ─────────────────────────────────────────────────────────────────────────────
# Partial exit DB recording
# ─────────────────────────────────────────────────────────────────────────────

class TestPartialExitRecording:

    @pytest.mark.asyncio
    async def test_partial_exit_inserts_trade_leg(self):
        from execution.order_manager import OrderManager

        om = OrderManager()

        with patch("execution.order_manager.db") as mock_db:
            mock_db.execute = AsyncMock()
            mock_db.fetchval = AsyncMock(return_value=7)  # 10 - 3 = 7 remaining

            await om._record_partial_exit(TRADE_ID, exit_price=6.50, contracts=3, reason="profit_2x_atr")

        # First db.execute call should be the INSERT INTO trade_legs
        first_call_sql = mock_db.execute.call_args_list[0].args[0]
        assert "trade_legs" in first_call_sql.lower()

    @pytest.mark.asyncio
    async def test_partial_exit_decrements_contracts(self):
        from execution.order_manager import OrderManager

        om = OrderManager()

        with patch("execution.order_manager.db") as mock_db:
            mock_db.execute = AsyncMock()
            mock_db.fetchval = AsyncMock(return_value=7)  # remaining after decrement

            await om._record_partial_exit(TRADE_ID, exit_price=6.50, contracts=3, reason="profit_2x_atr")

        update_sql = mock_db.fetchval.call_args.args[0]
        assert "contracts = contracts - $1" in update_sql

    @pytest.mark.asyncio
    async def test_partial_exit_closes_trade_when_contracts_reach_zero(self):
        from execution.order_manager import OrderManager

        om = OrderManager()
        closed = {}

        with patch("execution.order_manager.db") as mock_db:
            mock_db.execute = AsyncMock()
            mock_db.fetchval = AsyncMock(return_value=0)  # all contracts exited

            await om._record_partial_exit(TRADE_ID, exit_price=6.50, contracts=10, reason="profit_5x_atr")

        # Second execute call should close the trade
        second_call_sql = mock_db.execute.call_args_list[-1].args[0]
        assert "status" in second_call_sql.lower()
        args = mock_db.execute.call_args_list[-1].args
        # 'closed' should appear in the positional args
        assert any("closed" in str(a) for a in args)

    @pytest.mark.asyncio
    async def test_partial_exit_does_not_close_when_contracts_remain(self):
        from execution.order_manager import OrderManager

        om = OrderManager()

        with patch("execution.order_manager.db") as mock_db:
            mock_db.execute = AsyncMock()
            mock_db.fetchval = AsyncMock(return_value=5)  # still 5 remaining

            await om._record_partial_exit(TRADE_ID, exit_price=6.50, contracts=5, reason="profit_2x_atr")

        # Only 1 execute call (INSERT into trade_legs) — no close UPDATE
        assert mock_db.execute.call_count == 1


# ─────────────────────────────────────────────────────────────────────────────
# Stocks flow — execute_stock_entry / execute_stock_exit
# ─────────────────────────────────────────────────────────────────────────────

class TestStocksExecution:

    @pytest.mark.asyncio
    async def test_stock_entry_routes_through_active_broker(self):
        """execute_stock_entry must NOT import alpaca directly — must use active_broker."""
        from execution.order_manager import OrderManager
        from data.brokers.alpaca import AlpacaBroker

        om = OrderManager()
        signal = _make_signal()

        mock_broker = AsyncMock(spec=AlpacaBroker)
        mock_broker.place_order = AsyncMock(return_value=_make_broker_order())

        with patch("execution.order_manager.active_broker", mock_broker), \
             patch("execution.order_manager.alpaca_conn") as mock_alpaca, \
             patch.object(om, "_record_stock_trade", new_callable=AsyncMock, return_value=TRADE_ID):

            mock_alpaca.wait_for_fill = AsyncMock(return_value=(True, UNDERLYING_PRICE))
            result = await om.execute_stock_entry(signal, shares=100, current_price=UNDERLYING_PRICE)

        assert result.success is True
        assert result.trade_id == TRADE_ID
        mock_broker.place_order.assert_called_once()
        # Verify broker-agnostic call — not alpaca-specific
        call_kwargs = mock_broker.place_order.call_args.kwargs
        assert call_kwargs["symbol"] == TICKER
        assert call_kwargs["order_type"] == "market"

    @pytest.mark.asyncio
    async def test_stock_exit_routes_through_active_broker(self):
        from execution.order_manager import OrderManager
        from data.brokers.alpaca import AlpacaBroker

        om = OrderManager()
        trade_row = {
            "instrument_id": 1, "ticker": TICKER, "direction": "long",
            "entry_price": UNDERLYING_PRICE, "shares": 100,
        }

        mock_broker = AsyncMock(spec=AlpacaBroker)
        mock_broker.place_order = AsyncMock(return_value=_make_broker_order())

        with patch("execution.order_manager.active_broker", mock_broker), \
             patch("execution.order_manager.db") as mock_db, \
             patch("execution.order_manager.alpaca_conn") as mock_alpaca, \
             patch.object(om, "_record_trade_exit", new_callable=AsyncMock, return_value=True):

            mock_db.fetchrow = AsyncMock(return_value=trade_row)
            mock_alpaca.wait_for_fill = AsyncMock(return_value=(True, UNDERLYING_PRICE + 5))

            result = await om.execute_stock_exit(TRADE_ID)

        assert result.success is True
        mock_broker.place_order.assert_called_once()

    @pytest.mark.asyncio
    async def test_stock_entry_uses_market_order(self):
        from execution.order_manager import OrderManager
        from data.brokers.alpaca import AlpacaBroker

        om = OrderManager()
        signal = _make_signal()

        mock_broker = AsyncMock(spec=AlpacaBroker)
        mock_broker.place_order = AsyncMock(return_value=_make_broker_order())

        with patch("execution.order_manager.active_broker", mock_broker), \
             patch("execution.order_manager.alpaca_conn") as mock_alpaca, \
             patch.object(om, "_record_stock_trade", new_callable=AsyncMock, return_value=TRADE_ID):
            mock_alpaca.wait_for_fill = AsyncMock(return_value=(True, UNDERLYING_PRICE))
            await om.execute_stock_entry(signal, shares=100, current_price=UNDERLYING_PRICE)

        call_kwargs = mock_broker.place_order.call_args.kwargs
        assert call_kwargs["order_type"] == "market"


# ─────────────────────────────────────────────────────────────────────────────
# Position monitor loop
# ─────────────────────────────────────────────────────────────────────────────

class TestPositionMonitorLoop:

    def setup_method(self):
        import scripts.run_paper as rp
        rp._profit_targets_hit.clear()
        rp._earnings_cache.clear()
        self._sm = StopManager()
        self._pm = PyramidManager()

    def teardown_method(self):
        import scripts.run_paper as rp
        rp._profit_targets_hit.clear()

    @pytest.mark.asyncio
    async def test_monitor_skips_when_market_closed(self):
        """_monitor_open_positions should not be called outside market hours."""
        import scripts.run_paper as rp

        with patch("scripts.run_paper.market_clock") as mock_clock, \
             patch("scripts.run_paper._monitor_open_positions", new_callable=AsyncMock) as mock_monitor, \
             patch("scripts.run_paper._shutdown_called", True):
            mock_clock.is_market_open.return_value = False
            # Simulate one loop iteration
            await rp._position_monitor_loop()

        mock_monitor.assert_not_called()

    @pytest.mark.asyncio
    async def test_monitor_stop_trigger_cleans_up_state(self):
        """When a stop triggers and exit succeeds, state is cleaned up."""
        import scripts.run_paper as rp
        from core.models import StopType

        # Register real stop
        rp._profit_targets_hit[TRADE_ID] = {"1x"}

        sm = StopManager()
        sm.register_stop(
            trade_id=TRADE_ID,
            direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE,
            atr=ATR,
            entry_premium=OPTION_PREMIUM,
        )
        pm = PyramidManager()
        pm.start_pyramid(TRADE_ID, TICKER, "LONG", UNDERLYING_PRICE, 10)

        open_trade_row = {
            "trade_id": TRADE_ID, "ticker": TICKER, "direction": "long",
            "contracts": 10, "option_type": "call", "strike": 210.0, "expiry": EXPIRY_DATE,
            "entry_time": datetime(2026, 3, 15, 9, 30, tzinfo=timezone.utc),  # 2 days ago
            "dte": 31,
        }

        # Price below ATR stop
        stop = sm.get_stop(TRADE_ID)
        price_below_stop = stop.atr_stop_price - 1.0

        with patch("scripts.run_paper.db") as mock_db, \
             patch("scripts.run_paper.market_data_pipeline") as mock_mdp, \
             patch("scripts.run_paper.active_broker") as mock_broker, \
             patch("scripts.run_paper.stop_manager", sm), \
             patch("scripts.run_paper.pyramid_manager", pm), \
             patch("scripts.run_paper._get_nearest_earnings_date", new_callable=AsyncMock, return_value=None), \
             patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=True) as mock_exit, \
             patch("scripts.run_paper.telegram_alerter") as mock_tg:

            mock_db.fetch = AsyncMock(return_value=[open_trade_row])
            mock_mdp.stage1_snapshot_scan = AsyncMock(
                return_value=[{"ticker": TICKER, "last": price_below_stop}]
            )
            mock_broker.get_option_chain = AsyncMock(return_value=[])
            mock_tg.send_message = AsyncMock()

            await rp._monitor_open_positions()

        mock_exit.assert_called_once_with(
            TRADE_ID, 10, StopType.ATR.value, is_partial=False
        )
        assert TRADE_ID not in rp._profit_targets_hit
        assert sm.get_stop(TRADE_ID) is None
        assert pm.get_state(TRADE_ID) is None

    @pytest.mark.asyncio
    async def test_monitor_no_stop_checks_profit_targets(self):
        """When no stop triggers, profit target check must still run."""
        import scripts.run_paper as rp

        sm = StopManager()
        # entry_premium=0.0 so premium decay check never fires — test focuses on profit targets
        sm.register_stop(
            trade_id=TRADE_ID, direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE, atr=ATR, entry_premium=0.0,
        )
        pm = PyramidManager()

        open_trade_row = {
            "trade_id": TRADE_ID, "ticker": TICKER, "direction": "long",
            "contracts": 10, "option_type": "call", "strike": 210.0, "expiry": EXPIRY_DATE,
            "entry_time": datetime(2026, 3, 15, 9, 30, tzinfo=timezone.utc),  # 2 days ago
            "dte": 31,
        }

        # Price well above stop but below 1x ATR target — no stop, no profit target
        safe_price = UNDERLYING_PRICE + 1.0

        with patch("scripts.run_paper.db") as mock_db, \
             patch("scripts.run_paper.market_data_pipeline") as mock_mdp, \
             patch("scripts.run_paper.active_broker") as mock_broker, \
             patch("scripts.run_paper.stop_manager", sm), \
             patch("scripts.run_paper.pyramid_manager", pm), \
             patch("scripts.run_paper._get_nearest_earnings_date", new_callable=AsyncMock, return_value=None), \
             patch("scripts.run_paper._check_profit_targets", new_callable=AsyncMock) as mock_pt, \
             patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=True):

            mock_db.fetch = AsyncMock(return_value=[open_trade_row])
            mock_mdp.stage1_snapshot_scan = AsyncMock(
                return_value=[{"ticker": TICKER, "last": safe_price}]
            )
            mock_broker.get_option_chain = AsyncMock(return_value=[])

            await rp._monitor_open_positions()

        mock_pt.assert_called_once()

    @pytest.mark.asyncio
    async def test_monitor_pyramid_add_triggered_on_move(self):
        """When price moves +2.5%, pyramid add must be attempted."""
        import scripts.run_paper as rp

        sm = StopManager()
        # entry_premium=0.0 so premium decay check never fires — test focuses on pyramid adds
        sm.register_stop(
            trade_id=TRADE_ID, direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE, atr=ATR, entry_premium=0.0,
        )
        pm = PyramidManager()
        pm.start_pyramid(TRADE_ID, TICKER, "LONG", UNDERLYING_PRICE, 10)

        open_trade_row = {
            "trade_id": TRADE_ID, "ticker": TICKER, "direction": "long",
            "contracts": 10, "option_type": "call", "strike": 210.0, "expiry": EXPIRY_DATE,
            "entry_time": datetime(2026, 3, 15, 9, 30, tzinfo=timezone.utc),  # 2 days ago
            "dte": 31,
        }

        # +3% move — above leg 2 threshold of +2.5%
        price_up = UNDERLYING_PRICE * 1.03

        with patch("scripts.run_paper.db") as mock_db, \
             patch("scripts.run_paper.market_data_pipeline") as mock_mdp, \
             patch("scripts.run_paper.active_broker") as mock_broker, \
             patch("scripts.run_paper.stop_manager", sm), \
             patch("scripts.run_paper.pyramid_manager", pm), \
             patch("scripts.run_paper._get_nearest_earnings_date", new_callable=AsyncMock, return_value=None), \
             patch("scripts.run_paper._execute_pyramid_add", new_callable=AsyncMock) as mock_add, \
             patch("scripts.run_paper._check_profit_targets", new_callable=AsyncMock):

            mock_db.fetch = AsyncMock(return_value=[open_trade_row])
            mock_mdp.stage1_snapshot_scan = AsyncMock(
                return_value=[{"ticker": TICKER, "last": price_up}]
            )
            mock_broker.get_option_chain = AsyncMock(return_value=[])

            await rp._monitor_open_positions()

        mock_add.assert_called_once_with(TRADE_ID, TICKER, "pyramid_2", price_up)

    @pytest.mark.asyncio
    async def test_monitor_exits_on_earnings_proximity(self):
        """When earnings are within the configured threshold, the trade is exited before the event."""
        import scripts.run_paper as rp

        sm = StopManager()
        sm.register_stop(
            trade_id=TRADE_ID, direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE, atr=ATR, entry_premium=0.0,
        )
        pm = PyramidManager()
        pm.start_pyramid(TRADE_ID, TICKER, "LONG", UNDERLYING_PRICE, 10)
        rp._profit_targets_hit[TRADE_ID] = {"1x"}

        open_trade_row = {
            "trade_id": TRADE_ID, "ticker": TICKER, "direction": "long",
            "contracts": 10, "option_type": None, "strike": None, "expiry": None,
            "entry_time": datetime(2026, 3, 15, 9, 30, tzinfo=timezone.utc),
            "dte": None,
        }

        near_earnings = datetime.now(timezone.utc).date() + timedelta(days=1)

        with patch("scripts.run_paper.db") as mock_db, \
             patch("scripts.run_paper.market_data_pipeline") as mock_mdp, \
             patch("scripts.run_paper.stop_manager", sm), \
             patch("scripts.run_paper.pyramid_manager", pm), \
             patch("scripts.run_paper._get_nearest_earnings_date", new_callable=AsyncMock, return_value=near_earnings), \
             patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=True) as mock_exit, \
             patch("scripts.run_paper.telegram_alerter") as mock_tg:

            mock_db.fetch = AsyncMock(return_value=[open_trade_row])
            mock_mdp.stage1_snapshot_scan = AsyncMock()
            mock_tg.send_message = AsyncMock()

            await rp._monitor_open_positions()

        mock_exit.assert_called_once_with(
            TRADE_ID, 10, "earnings_proximity", is_partial=False
        )
        mock_mdp.stage1_snapshot_scan.assert_not_called()
        assert TRADE_ID not in rp._profit_targets_hit
        assert sm.get_stop(TRADE_ID) is None
        assert pm.get_state(TRADE_ID) is None

    @pytest.mark.asyncio
    async def test_monitor_exits_on_max_hold_period(self):
        """When a stock trade exceeds max_hold_days_stocks, the monitor forces an exit."""
        import scripts.run_paper as rp
        from config.settings import settings

        sm = StopManager()
        sm.register_stop(
            trade_id=TRADE_ID, direction=Direction.LONG,
            entry_underlying=UNDERLYING_PRICE, atr=ATR, entry_premium=0.0,
        )
        pm = PyramidManager()
        pm.start_pyramid(TRADE_ID, TICKER, "LONG", UNDERLYING_PRICE, 10)
        rp._profit_targets_hit[TRADE_ID] = {"1x"}

        stale_entry = datetime.now(timezone.utc) - timedelta(days=settings.risk.max_hold_days_stocks + 1)
        open_trade_row = {
            "trade_id": TRADE_ID, "ticker": TICKER, "direction": "long",
            "contracts": 10, "option_type": None, "strike": None, "expiry": None,
            "entry_time": stale_entry,
            "dte": None,
        }

        with patch("scripts.run_paper.db") as mock_db, \
             patch("scripts.run_paper.market_data_pipeline") as mock_mdp, \
             patch("scripts.run_paper.stop_manager", sm), \
             patch("scripts.run_paper.pyramid_manager", pm), \
             patch("scripts.run_paper._get_nearest_earnings_date", new_callable=AsyncMock, return_value=None), \
             patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=True) as mock_exit, \
             patch("scripts.run_paper.telegram_alerter") as mock_tg:

            mock_db.fetch = AsyncMock(return_value=[open_trade_row])
            mock_mdp.stage1_snapshot_scan = AsyncMock()
            mock_tg.send_message = AsyncMock()

            await rp._monitor_open_positions()

        mock_exit.assert_called_once_with(
            TRADE_ID, 10, "max_hold_period", is_partial=False
        )
        mock_mdp.stage1_snapshot_scan.assert_not_called()
        assert TRADE_ID not in rp._profit_targets_hit
        assert sm.get_stop(TRADE_ID) is None
        assert pm.get_state(TRADE_ID) is None

    @pytest.mark.asyncio
    async def test_monitor_uses_broker_quantity_for_option_exit(self):
        import scripts.run_paper as rp

        open_trade_row = {
            "trade_id": TRADE_ID, "ticker": TICKER, "direction": "long",
            "contracts": 2, "entry_price": 5.0, "option_type": "call", "strike": 210.0, "expiry": date.today() + timedelta(days=4),
            "entry_time": datetime.now(timezone.utc) - timedelta(days=1),
            "dte": 4,
        }
        broker_pos = BrokerPosition(
            symbol="AAPL260323C00210000",
            qty=4,
            avg_entry_price=5.0,
            market_value=1000.0,
            unrealized_pl=50.0,
            unrealized_plpc=0.05,
            asset_class="option",
        )

        with patch("scripts.run_paper.db") as mock_db, \
             patch("scripts.run_paper.execution_broker") as mock_exec_broker, \
             patch("scripts.run_paper.market_data_provider") as mock_mdp, \
             patch("scripts.run_paper.startup_reconciliation_service") as mock_reconcile, \
             patch("scripts.run_paper._get_nearest_earnings_date", new_callable=AsyncMock, return_value=None), \
             patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=True) as mock_exit:

            mock_db.is_initialized = True
            mock_db.health_check = AsyncMock(return_value=True)
            mock_db.fetch = AsyncMock(return_value=[open_trade_row])
            mock_exec_broker.get_positions = AsyncMock(return_value=[broker_pos])
            mock_mdp.stage1_snapshot_scan = AsyncMock()
            mock_reconcile.reconcile_runtime_positions = AsyncMock(
                return_value=SimpleNamespace(items=[], repair_actions_count=0)
            )

            await rp._monitor_open_positions()

        mock_exit.assert_called_once_with(TRADE_ID, 4, "remaining_dte_floor", is_partial=False)

    @pytest.mark.asyncio
    async def test_monitor_reconstructs_option_stop_after_restart_and_exits_on_premium_decay(self):
        import scripts.run_paper as rp

        sm = StopManager()
        pm = PyramidManager()
        open_trade_row = {
            "trade_id": TRADE_ID, "ticker": TICKER, "direction": "long",
            "contracts": 2, "entry_price": 5.0, "option_type": "call", "strike": 210.0, "expiry": EXPIRY_DATE,
            "entry_time": datetime.now(timezone.utc) - timedelta(days=1),
            "dte": 12,
        }
        broker_pos = BrokerPosition(
            symbol="AAPL260417C00210000",
            qty=2,
            avg_entry_price=5.0,
            market_value=600.0,
            unrealized_pl=-400.0,
            unrealized_plpc=-0.4,
            asset_class="option",
        )

        class Contract:
            right = "C"
            strike = 210.0
            expiry = EXPIRY_DATE

        class Snap:
            def __init__(self):
                self.contract = Contract()
                self.bid = 2.9
                self.ask = 3.1

        with patch("scripts.run_paper.db") as mock_db, \
             patch("scripts.run_paper.execution_broker") as mock_exec_broker, \
             patch("scripts.run_paper.market_data_provider") as mock_mdp, \
             patch("scripts.run_paper.stop_manager", sm), \
             patch("scripts.run_paper.pyramid_manager", pm), \
             patch("scripts.run_paper.startup_reconciliation_service") as mock_reconcile, \
             patch("scripts.run_paper._get_nearest_earnings_date", new_callable=AsyncMock, return_value=None), \
             patch("scripts.run_paper._exit_trade", new_callable=AsyncMock, return_value=True) as mock_exit:

            mock_db.is_initialized = True
            mock_db.health_check = AsyncMock(return_value=True)
            mock_db.fetch = AsyncMock(return_value=[open_trade_row])
            mock_exec_broker.get_positions = AsyncMock(return_value=[broker_pos])
            mock_mdp.stage1_snapshot_scan = AsyncMock(return_value=[{"ticker": TICKER, "last": UNDERLYING_PRICE}])
            mock_mdp.get_option_chain = AsyncMock(return_value=[Snap()])
            mock_reconcile.reconcile_runtime_positions = AsyncMock(
                return_value=SimpleNamespace(items=[], repair_actions_count=0)
            )

            await rp._monitor_open_positions()

        mock_exit.assert_called_once_with(TRADE_ID, 2, "premium_decay", is_partial=False)


# ─────────────────────────────────────────────────────────────────────────────
# Exit routing
# ─────────────────────────────────────────────────────────────────────────────

class TestExitRouting:

    @pytest.mark.asyncio
    async def test_options_mode_routes_to_option_exit(self):
        import scripts.run_paper as rp
        from config.settings import settings

        orig = settings.trade_mode
        settings.trade_mode = "options"
        try:
            with patch("scripts.run_paper.order_manager") as mock_om:
                mock_om.execute_option_exit = AsyncMock(
                    return_value=MagicMock(success=True)
                )
                result = await rp._exit_trade(TRADE_ID, 5, "atr", is_partial=False)

            mock_om.execute_option_exit.assert_called_once_with(
                trade_id=TRADE_ID, contracts=5, reason="atr", is_partial=False
            )
            mock_om.execute_stock_exit.assert_not_called()
            assert result is True
        finally:
            settings.trade_mode = orig

    @pytest.mark.asyncio
    async def test_stocks_mode_routes_to_stock_exit(self):
        import scripts.run_paper as rp
        from config.settings import settings

        orig = settings.trade_mode
        settings.trade_mode = "stocks"
        try:
            with patch("scripts.run_paper.order_manager") as mock_om:
                mock_om.execute_stock_exit = AsyncMock(
                    return_value=MagicMock(success=True)
                )
                result = await rp._exit_trade(TRADE_ID, 5, "atr", is_partial=False)

            mock_om.execute_stock_exit.assert_called_once_with(trade_id=TRADE_ID)
            mock_om.execute_option_exit.assert_not_called()
            assert result is True
        finally:
            settings.trade_mode = orig
