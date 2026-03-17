"""
Order manager — places orders via IBKR with execution policy.

Execution policy (Rule 6):
- Spread <= 5%: marketable limit (mid + 0.02 offset toward ask)
- Spread 5-10%: passive limit at mid, 30s timeout
- Spread > 10%: don't trade (too illiquid)
- Partial fill + edge decays: do not complete

Usage:
    from execution.order_manager import order_manager
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from ib_insync import LimitOrder, Option, Trade

from config.settings import settings
from core.events import event_bus, EventType
from core.models import (
    Signal, OptionQuote, OrderAction, TradeStatus, LegType, Direction, OptionType,
)
from data.ibkr_connector import ibkr
from db.connection import db

logger = logging.getLogger(__name__)

# Execution policy thresholds
_MARKETABLE_SPREAD_PCT = 0.05   # <= 5%: marketable limit
_PASSIVE_SPREAD_PCT = 0.10      # 5-10%: passive limit with timeout
_MARKETABLE_OFFSET = 0.02       # offset toward ask for marketable orders
_PASSIVE_TIMEOUT_SEC = 30       # seconds to wait for passive fill


@dataclass
class OrderResult:
    """Result of an order execution attempt."""
    success: bool
    trade_id: Optional[int]      # DB trade_id after recording
    fill_price: float
    contracts: int
    slippage: float              # fill_price - expected_price
    action_taken: str            # "marketable_limit", "passive_limit", "cancelled"
    reason: str


class OrderManager:
    """
    Manages order placement, fill tracking, and DB recording.

    Uses spread-based execution policy to minimize slippage on options orders.
    All orders go through IBKR via ib_insync's placeOrder().
    """

    def __init__(self) -> None:
        self._pending_orders: dict[int, dict] = {}  # permId -> order info

    def _determine_action(self, spread_pct: float) -> OrderAction:
        """Determine execution action based on bid-ask spread percentage."""
        if spread_pct <= _MARKETABLE_SPREAD_PCT:
            return OrderAction.MARKETABLE_LIMIT
        elif spread_pct <= _PASSIVE_SPREAD_PCT:
            return OrderAction.PASSIVE_LIMIT
        else:
            return OrderAction.CANCEL

    def _compute_limit_price(
        self,
        action: OrderAction,
        mid: float,
        ask: float,
        bid: float,
        direction: Direction,
    ) -> float:
        """
        Compute limit price based on execution action and trade direction.

        For BUY (entry long / exit short):
            - Marketable: mid + offset toward ask
            - Passive: mid
        For SELL (exit long / entry short):
            - Marketable: mid - offset toward bid
            - Passive: mid
        """
        if action == OrderAction.PASSIVE_LIMIT:
            return round(mid, 2)

        # Marketable limit: offset toward the unfavorable side
        if direction == Direction.LONG:
            # Buying: offset toward ask
            price = mid + _MARKETABLE_OFFSET
            return round(min(price, ask), 2)  # never exceed ask
        else:
            # Selling: offset toward bid
            price = mid - _MARKETABLE_OFFSET
            return round(max(price, bid), 2)  # never go below bid

    def _build_ib_contract(self, signal: Signal) -> Option:
        """Build an ib_insync Option contract from a Signal."""
        right = "C" if signal.option_type == OptionType.CALL else "P"
        expiry_str = signal.expiry.strftime("%Y%m%d")
        return Option(
            symbol=signal.ticker,
            lastTradeDateOrContractMonth=expiry_str,
            strike=signal.strike,
            right=right,
            exchange="SMART",
        )

    async def _wait_for_fill(
        self, trade: Trade, timeout_sec: float
    ) -> tuple[bool, float]:
        """
        Wait for a trade to fill within timeout.

        Returns (filled: bool, fill_price: float).
        """
        elapsed = 0.0
        poll_interval = 0.5

        while elapsed < timeout_sec:
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval

            if trade.isDone():
                if trade.orderStatus.status == "Filled":
                    return True, trade.orderStatus.avgFillPrice
                else:
                    # Cancelled or error
                    return False, 0.0

            # Check for partial fills
            if trade.orderStatus.filled > 0:
                logger.info(
                    f"Partial fill: {trade.orderStatus.filled}/"
                    f"{trade.order.totalQuantity} @ "
                    f"{trade.orderStatus.avgFillPrice}"
                )

        return False, 0.0

    async def _record_trade_entry(
        self,
        signal: Signal,
        fill_price: float,
        contracts: int,
        slippage: float,
        leg: str,
    ) -> Optional[int]:
        """Record a new trade entry in the database. Returns trade_id."""
        try:
            option_contract = (
                f"{signal.ticker} "
                f"{signal.expiry.strftime('%Y%m%d')} "
                f"{signal.strike} "
                f"{'C' if signal.option_type == OptionType.CALL else 'P'}"
            )
            trade_id = await db.fetchval(
                """
                INSERT INTO trades (
                    instrument_id, option_contract, direction, option_type,
                    strike, expiry, dte_at_entry, entry_time, entry_price,
                    contracts, planned_risk, slippage_entry, status,
                    regime, ml_confidence, alpha_score, fingerprint
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13,
                    $14, $15, $16, $17
                )
                RETURNING trade_id
                """,
                signal.instrument_id,
                option_contract,
                signal.direction.value,
                signal.option_type.value,
                signal.strike,
                signal.expiry,
                signal.dte,
                datetime.now(timezone.utc),
                fill_price,
                contracts,
                signal.risk_score,
                slippage,
                TradeStatus.OPEN.value,
                signal.regime.value,
                signal.ml_confidence,
                signal.alpha_score,
                str(signal.fingerprint),
            )
            logger.info(f"Recorded trade entry: trade_id={trade_id} {signal.ticker}")
            return trade_id
        except Exception as e:
            logger.error(f"Failed to record trade entry for {signal.ticker}: {e}")
            return None

    async def _record_trade_exit(
        self,
        trade_id: int,
        exit_price: float,
        contracts: int,
        reason: str,
    ) -> bool:
        """Update an existing trade record with exit info."""
        try:
            await db.execute(
                """
                UPDATE trades SET
                    exit_time = $1,
                    exit_price = $2,
                    status = $3,
                    stop_type_hit = $4
                WHERE trade_id = $5
                """,
                datetime.now(timezone.utc),
                exit_price,
                TradeStatus.CLOSED.value,
                reason,
                trade_id,
            )
            logger.info(f"Recorded trade exit: trade_id={trade_id} reason={reason}")
            return True
        except Exception as e:
            logger.error(f"Failed to record trade exit for trade_id={trade_id}: {e}")
            return False

    async def execute_entry(
        self,
        signal: Signal,
        contracts: int,
        option_quote: OptionQuote,
        leg: str = "entry_1",
    ) -> OrderResult:
        """
        Execute entry using spread-based policy.

        Spread policy:
            - spread <= 5%: marketable limit (mid + 0.02 offset toward ask)
            - spread 5-10%: passive limit at mid, wait 30s, cancel if no fill
            - spread > 10%: don't trade (too illiquid)

        Uses ibkr.ib.placeOrder() from ib_insync.
        Publishes ORDER_PLACED event.
        Records trade in DB.
        """
        ticker = signal.ticker
        spread_pct = option_quote.spread_pct

        # Determine execution action
        action = self._determine_action(spread_pct)

        if action == OrderAction.CANCEL:
            logger.warning(
                f"Entry blocked for {ticker}: spread {spread_pct:.1%} > "
                f"{_PASSIVE_SPREAD_PCT:.0%} (too illiquid)"
            )
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"spread {spread_pct:.1%} exceeds 10% illiquidity threshold",
            )

        # Compute limit price
        limit_price = self._compute_limit_price(
            action=action,
            mid=option_quote.mid,
            ask=option_quote.ask,
            bid=option_quote.bid,
            direction=signal.direction,
        )

        # Build contract and order
        contract = self._build_ib_contract(signal)
        side = "BUY" if signal.direction == Direction.LONG else "SELL"
        order = LimitOrder(side, contracts, limit_price)

        try:
            # Place order via IBKR
            logger.info(
                f"Placing {action.value} entry: {side} {contracts}x "
                f"{ticker} @ {limit_price:.2f} (mid={option_quote.mid:.2f} "
                f"spread={spread_pct:.1%})"
            )
            trade = ibkr.ib.placeOrder(contract, order)

            # Track pending order
            perm_id = trade.order.permId
            self._pending_orders[perm_id] = {
                "signal": signal,
                "contracts": contracts,
                "limit_price": limit_price,
                "action": action,
                "leg": leg,
                "placed_at": datetime.now(timezone.utc),
            }

            # Publish event
            await event_bus.publish(EventType.ORDER_PLACED, {
                "ticker": ticker,
                "side": side,
                "contracts": contracts,
                "limit_price": limit_price,
                "action": action.value,
                "leg": leg,
                "perm_id": perm_id,
            })

            # Wait for fill
            timeout = (
                10.0 if action == OrderAction.MARKETABLE_LIMIT
                else _PASSIVE_TIMEOUT_SEC
            )
            filled, fill_price = await self._wait_for_fill(trade, timeout)

            if filled:
                slippage = round(fill_price - option_quote.mid, 4)
                # Remove from pending
                self._pending_orders.pop(perm_id, None)

                # Record in DB
                trade_id = await self._record_trade_entry(
                    signal=signal,
                    fill_price=fill_price,
                    contracts=contracts,
                    slippage=slippage,
                    leg=leg,
                )

                logger.info(
                    f"Entry filled: {ticker} {contracts}x @ {fill_price:.2f} "
                    f"(slippage={slippage:+.4f}, trade_id={trade_id})"
                )
                return OrderResult(
                    success=True,
                    trade_id=trade_id,
                    fill_price=fill_price,
                    contracts=contracts,
                    slippage=slippage,
                    action_taken=action.value,
                    reason="filled",
                )
            else:
                # Timeout — cancel the order
                logger.warning(
                    f"Entry timeout for {ticker} after {timeout}s — cancelling"
                )
                ibkr.ib.cancelOrder(order)
                self._pending_orders.pop(perm_id, None)

                await event_bus.publish(EventType.ORDER_TIMEOUT, {
                    "ticker": ticker,
                    "perm_id": perm_id,
                    "action": action.value,
                })

                return OrderResult(
                    success=False,
                    trade_id=None,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason=f"no fill within {timeout}s ({action.value})",
                )

        except Exception as e:
            logger.error(f"Order execution failed for {ticker}: {e}", exc_info=True)
            return OrderResult(
                success=False,
                trade_id=None,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"execution error: {e}",
            )

    async def execute_exit(
        self,
        trade_id: int,
        contracts: int,
        reason: str,  # "stop_atr", "stop_premium", "profit_target", "manual"
    ) -> OrderResult:
        """
        Exit an open position.

        Looks up the trade from DB, builds the exit order,
        and places it as a marketable limit (always want to exit quickly).
        """
        try:
            # Fetch trade info from DB
            row = await db.fetchrow(
                """
                SELECT t.instrument_id, i.ticker, t.direction, t.option_type,
                       t.strike, t.expiry, t.entry_price, t.contracts
                FROM trades t
                JOIN instruments i ON t.instrument_id = i.instrument_id
                WHERE t.trade_id = $1 AND t.status = 'open'
                """,
                trade_id,
            )

            if not row:
                logger.error(f"Exit failed: trade_id={trade_id} not found or not open")
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=0,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason="trade not found or not open",
                )

            ticker = row["ticker"]
            direction = row["direction"]
            option_type = row["option_type"]
            strike = row["strike"]
            expiry = row["expiry"]

            # Build contract
            right = "C" if option_type == "call" else "P"
            expiry_str = expiry.strftime("%Y%m%d")
            contract = Option(
                symbol=ticker,
                lastTradeDateOrContractMonth=expiry_str,
                strike=strike,
                right=right,
                exchange="SMART",
            )

            # Exit side is opposite of entry direction
            side = "SELL" if direction == "long" else "BUY"

            # Get current market data for limit price
            # Use a slightly aggressive price to ensure fill
            ticker_data = ibkr.ib.reqMktData(contract, snapshot=True)
            await asyncio.sleep(2)  # wait for snapshot

            mid = (
                (ticker_data.bid + ticker_data.ask) / 2
                if ticker_data.bid and ticker_data.ask
                else ticker_data.last or row["entry_price"]
            )

            # Exit always uses marketable limit (we want out)
            if side == "SELL":
                limit_price = round(mid - _MARKETABLE_OFFSET, 2)
                limit_price = max(limit_price, 0.01)
            else:
                limit_price = round(mid + _MARKETABLE_OFFSET, 2)

            ibkr.ib.cancelMktData(contract)

            order = LimitOrder(side, contracts, limit_price)

            logger.info(
                f"Placing exit: {side} {contracts}x {ticker} @ {limit_price:.2f} "
                f"(reason={reason}, trade_id={trade_id})"
            )
            trade = ibkr.ib.placeOrder(contract, order)

            # Wait for fill (exits get more time)
            filled, fill_price = await self._wait_for_fill(trade, timeout_sec=60.0)

            if filled:
                slippage = round(fill_price - mid, 4)

                # Update DB
                await self._record_trade_exit(trade_id, fill_price, contracts, reason)

                logger.info(
                    f"Exit filled: {ticker} {contracts}x @ {fill_price:.2f} "
                    f"(reason={reason}, slippage={slippage:+.4f})"
                )
                return OrderResult(
                    success=True,
                    trade_id=trade_id,
                    fill_price=fill_price,
                    contracts=contracts,
                    slippage=slippage,
                    action_taken="marketable_limit",
                    reason=f"exit filled ({reason})",
                )
            else:
                logger.warning(
                    f"Exit timeout for {ticker} trade_id={trade_id} — "
                    f"order remains open"
                )
                return OrderResult(
                    success=False,
                    trade_id=trade_id,
                    fill_price=0.0,
                    contracts=contracts,
                    slippage=0.0,
                    action_taken="cancelled",
                    reason=f"exit timeout after 60s ({reason})",
                )

        except Exception as e:
            logger.error(
                f"Exit execution failed for trade_id={trade_id}: {e}",
                exc_info=True,
            )
            return OrderResult(
                success=False,
                trade_id=trade_id,
                fill_price=0.0,
                contracts=0,
                slippage=0.0,
                action_taken="cancelled",
                reason=f"exit error: {e}",
            )

    async def cancel_order(self, perm_id: int) -> bool:
        """
        Cancel a pending order by permId.

        Returns True if cancellation was sent successfully.
        """
        try:
            order_info = self._pending_orders.get(perm_id)
            if not order_info:
                logger.warning(f"Cancel: permId={perm_id} not in pending orders")
                return False

            # Find the trade in IBKR's order map
            trade = ibkr.order_map.get(perm_id)
            if trade is None:
                logger.warning(f"Cancel: permId={perm_id} not found in IBKR order map")
                self._pending_orders.pop(perm_id, None)
                return False

            ibkr.ib.cancelOrder(trade.order)
            self._pending_orders.pop(perm_id, None)

            await event_bus.publish(EventType.ORDER_CANCELLED, {
                "perm_id": perm_id,
                "ticker": order_info.get("signal", {}).ticker
                if hasattr(order_info.get("signal"), "ticker")
                else "unknown",
            })

            logger.info(f"Cancelled order permId={perm_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to cancel order permId={perm_id}: {e}")
            return False

    @property
    def pending_count(self) -> int:
        """Number of orders currently pending fill."""
        return len(self._pending_orders)


# ---- Singleton ----
order_manager = OrderManager()
