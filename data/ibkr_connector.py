"""
IBKR Connection Manager — watchdog, reconnect, state recovery.

This is the foundation everything else depends on. The watchdog must be
rock-solid because every risk rule (kill switch, PDT counter, stops)
depends on knowing the connection is alive.

Architecture:
    - Single asyncio event loop (no threads — ib_insync requires this)
    - Watchdog is an asyncio coroutine, NOT a thread (Grok bug fix)
    - order_map keyed by permId (server-assigned, survives reconnects)
    - NOT by orderId (client-local, can be reused across sessions)

Usage:
    from data.ibkr_connector import ibkr

    await ibkr.connect()
    # ... bot runs ...
    await ibkr.disconnect()
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from ib_insync import IB, Trade, Position, Contract, Fill, Stock

from config.settings import settings
from core.events import event_bus, EventType
from core.models import ConnectionState

logger = logging.getLogger(__name__)


@dataclass
class _Subscription:
    """Tracked data subscription for replay after reconnect."""
    contract: Contract
    req_id: int
    sub_type: str  # "mkt_data" | "realtime_bars" | "historical"
    kwargs: dict = field(default_factory=dict)
    description: str = ""


class IBKRConnector:
    """
    IBKR connection manager with async watchdog and reconnect.

    Key design decisions:
    - order_map keyed by permId (NOT orderId) — survives reconnects
    - position_map keyed by conId — quick lookup by contract
    - Watchdog uses await asyncio.sleep(), NOT time.sleep() (deadlocks ib_insync)
    - Reconnect sequence: reqOpenOrders → reqAllOpenOrders → reqPositions → reqExecutions
    """

    def __init__(self):
        self.ib = IB()
        self.state = ConnectionState()

        # Persistent maps — keyed by permId / conId (server-assigned, unique)
        self.order_map: dict[int, Trade] = {}       # permId → Trade
        self.position_map: dict[int, Position] = {}  # conId → Position

        # Watchdog
        self._watchdog_task: Optional[asyncio.Task] = None
        self._running = False

        # Data line tracking (100-line IBKR limit)
        self._active_data_lines: dict[int, str] = {}  # reqId → description

        # Subscription registry — tracks active streams for replay after reconnect
        # Learned from ThetaGang/PyOptionTrader: after TWS restart, isConnected()
        # returns True but data streams are silently dead. Must replay them.
        self._subscriptions: dict[int, _Subscription] = {}  # reqId → Subscription

        # Probe contract — verifies data actually flows after reconnect
        self._probe_contract: Contract = Stock("SPY", "SMART", "USD")
        self._probe_timeout_sec: float = 5.0

    # ================================================================
    # Connection lifecycle
    # ================================================================

    async def connect(self) -> bool:
        """
        Connect to TWS/Gateway and start watchdog.

        Returns True if connection successful.
        """
        try:
            # nest_asyncio.apply() in run_paper.py allows this synchronous call
            # to work within async context without deadlocking
            self.ib.connect(
                host=settings.ibkr.host,
                port=settings.ibkr.port,
                clientId=settings.ibkr.client_id,
                timeout=settings.ibkr.timeout_sec,
                readonly=False,
            )

            # Register event callbacks (eventkit += pattern, NOT decorators)
            self.ib.connectedEvent += self._on_connected
            self.ib.disconnectedEvent += self._on_disconnected
            self.ib.errorEvent += self._on_error
            self.ib.orderStatusEvent += self._on_order_status
            self.ib.execDetailsEvent += self._on_fill
            self.ib.positionEvent += self._on_position

            # Enable delayed market data when live is not subscribed
            # Type 3 = delayed data (15-min), avoids Error 10089
            self.ib.reqMarketDataType(3)

            # Build initial state
            await self._rebuild_state()

            # Start watchdog
            self._running = True
            self._watchdog_task = asyncio.ensure_future(self._watchdog())

            self.state.connected = True
            self.state.last_heartbeat = datetime.now(timezone.utc)

            logger.info(
                f"Connected to IBKR at {settings.ibkr.host}:{settings.ibkr.port} "
                f"(clientId={settings.ibkr.client_id})"
            )
            return True

        except Exception as e:
            logger.error(f"Failed to connect to IBKR: {e}")
            self.state.connected = False
            return False

    async def disconnect(self) -> None:
        """Clean shutdown."""
        self._running = False
        if self._watchdog_task:
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
        if self.ib.isConnected():
            self.ib.disconnect()
        self.state.connected = False
        logger.info("Disconnected from IBKR")

    # ================================================================
    # Watchdog — asyncio coroutine, NOT a thread
    # ================================================================

    async def _watchdog(self) -> None:
        """
        Heartbeat monitor — detects disconnects and triggers reconnect.

        MUST be asyncio coroutine with await asyncio.sleep().
        Using time.sleep() in a thread deadlocks ib_insync's event loop.
        """
        interval = settings.ibkr.watchdog_interval_sec
        logger.info(f"Watchdog started (interval={interval}s)")

        while self._running:
            await asyncio.sleep(interval)

            if not self.ib.isConnected():
                self.state.missed_heartbeats += 1
                logger.warning(
                    f"Watchdog: connection lost "
                    f"(missed heartbeats: {self.state.missed_heartbeats})"
                )

                if self.state.connected:
                    # First detection of disconnect
                    self.state.connected = False
                    self.state.last_disconnect = datetime.now(timezone.utc)
                    await event_bus.publish(EventType.CONNECTION_LOST)

                # Attempt reconnect
                await self._reconnect_and_sync()
            else:
                self.state.last_heartbeat = datetime.now(timezone.utc)
                self.state.missed_heartbeats = 0

    # ================================================================
    # Reconnect and state recovery
    # ================================================================

    async def _reconnect_and_sync(self) -> bool:
        """
        4-step reconnect sequence:
        1. reqOpenOrders()
        2. reqAllOpenOrders()
        3. reqPositions()
        4. reqExecutions() — catches offline fills

        Then rebuild order_map and position_map, re-arm stops.
        """
        max_attempts = settings.ibkr.max_reconnect_attempts
        delay = settings.ibkr.reconnect_delay_sec

        for attempt in range(1, max_attempts + 1):
            try:
                logger.info(f"Reconnect attempt {attempt}/{max_attempts}")

                # Disconnect cleanly first
                if self.ib.isConnected():
                    self.ib.disconnect()
                await asyncio.sleep(delay)

                # Reconnect with same clientId (critical for order persistence)
                self.ib.connect(
                    host=settings.ibkr.host,
                    port=settings.ibkr.port,
                    clientId=settings.ibkr.client_id,
                    timeout=settings.ibkr.timeout_sec,
                    readonly=False,
                )

                # Rebuild state
                await self._rebuild_state()

                # Reconcile offline fills
                await self._reconcile_offline_fills()

                # Replay data subscriptions and verify connection quality
                await self._replay_subscriptions()
                probe_ok = await self._probe_connection()
                if not probe_ok:
                    logger.warning(
                        "Reconnected but probe failed — data may be stale. "
                        "Check TWS market data subscriptions."
                    )

                self.state.connected = True
                self.state.reconnect_count += 1
                self.state.last_heartbeat = datetime.now(timezone.utc)

                logger.info(
                    f"Reconnected successfully (attempt {attempt}, "
                    f"total reconnects: {self.state.reconnect_count})"
                )

                await event_bus.publish(EventType.CONNECTION_RESTORED)
                return True

            except Exception as e:
                logger.error(f"Reconnect attempt {attempt} failed: {e}")
                await asyncio.sleep(delay * attempt)  # exponential-ish backoff

        logger.critical(
            f"Failed to reconnect after {max_attempts} attempts. "
            f"Manual intervention required."
        )
        return False

    async def _rebuild_state(self) -> None:
        """Rebuild order_map and position_map from IBKR server state."""
        # Step 1 & 2: Orders
        self.ib.reqOpenOrders()
        self.ib.reqAllOpenOrders()
        await asyncio.sleep(0.5)  # allow responses to arrive

        self.order_map.clear()
        for trade in self.ib.openTrades():
            perm_id = trade.order.permId
            if perm_id:
                self.order_map[perm_id] = trade

        # Step 3: Positions
        self.ib.reqPositions()
        await asyncio.sleep(0.5)

        self.position_map.clear()
        for pos in self.ib.positions():
            con_id = pos.contract.conId
            if con_id:
                self.position_map[con_id] = pos

        # Step 4: Recent executions
        self.ib.reqExecutions()
        await asyncio.sleep(0.5)

        logger.info(
            f"State rebuilt: {len(self.order_map)} open orders, "
            f"{len(self.position_map)} positions"
        )

    async def _reconcile_offline_fills(self) -> None:
        """
        Detect fills that occurred during disconnect.

        Compare ib.positions() vs our internal position_map snapshot
        taken before disconnect. Any delta = fill that happened offline.
        """
        current_positions = {
            pos.contract.conId: pos for pos in self.ib.positions()
        }

        offline_fills = 0
        for con_id, pos in current_positions.items():
            if con_id not in self.position_map:
                # New position appeared while disconnected
                offline_fills += 1
                logger.warning(
                    f"Reconciled offline fill: new position in "
                    f"{pos.contract.localSymbol} ({pos.position} contracts)"
                )
                await event_bus.publish(
                    EventType.OFFLINE_FILL_RECONCILED,
                    {"con_id": con_id, "position": pos},
                )

        # Check for positions that disappeared (closed while offline)
        for con_id in self.position_map:
            if con_id not in current_positions:
                offline_fills += 1
                logger.warning(
                    f"Reconciled offline fill: position closed for conId={con_id}"
                )
                await event_bus.publish(
                    EventType.OFFLINE_FILL_RECONCILED,
                    {"con_id": con_id, "position": None, "closed": True},
                )

        self.state.offline_fills_pending = offline_fills
        if offline_fills > 0:
            logger.info(f"Reconciled {offline_fills} offline fill(s)")

        # Update position_map to current state
        self.position_map = current_positions

    # ================================================================
    # Event callbacks (eventkit += pattern)
    # ================================================================

    def _on_connected(self) -> None:
        logger.info("IBKR connected event fired")

    def _on_disconnected(self) -> None:
        logger.warning("IBKR disconnected event fired")

    def _on_error(self, reqId: int, errorCode: int, errorString: str, contract) -> None:
        # Filter out non-critical messages
        # Codes 2103-2108 are market data farm connection messages
        if 2100 <= errorCode <= 2110:
            logger.debug(f"IBKR info [{errorCode}]: {errorString}")
        else:
            logger.error(f"IBKR error [{errorCode}] reqId={reqId}: {errorString}")

    def _on_order_status(self, trade: Trade) -> None:
        """Update order_map on any status change."""
        perm_id = trade.order.permId
        if perm_id:
            self.order_map[perm_id] = trade

    def _on_fill(self, trade: Trade, fill: Fill) -> None:
        """
        Handle fill events — publish to event bus for:
        - Kill switch (P&L check)
        - PDT counter (day trade detection)
        - Slippage logger
        - Attribution
        """
        logger.info(
            f"Fill: {fill.contract.localSymbol} "
            f"{fill.execution.side} {fill.execution.shares}@{fill.execution.price} "
            f"permId={trade.order.permId}"
        )
        # Publish asynchronously — create task since callback is sync
        asyncio.ensure_future(
            event_bus.publish(EventType.FILL_RECEIVED, {
                "trade": trade,
                "fill": fill,
                "perm_id": trade.order.permId,
                "con_id": fill.contract.conId,
                "time": fill.execution.time,
            })
        )

    def _on_position(self, position: Position) -> None:
        """Update position_map and publish for kill switch P&L check."""
        con_id = position.contract.conId
        if con_id:
            if position.position == 0:
                self.position_map.pop(con_id, None)
            else:
                self.position_map[con_id] = position

        asyncio.ensure_future(
            event_bus.publish(EventType.POSITION_UPDATED, {
                "con_id": con_id,
                "position": position,
            })
        )

    # ================================================================
    # Data line management (100-line IBKR limit)
    # ================================================================

    @property
    def data_lines_used(self) -> int:
        return len(self._active_data_lines)

    @property
    def data_lines_available(self) -> int:
        # Reserve 10 lines for TWS GUI overhead
        return settings.ibkr.max_data_lines - 10 - self.data_lines_used

    def register_data_line(self, req_id: int, description: str) -> bool:
        """
        Register a new data line. Returns False if limit would be exceeded.
        """
        if self.data_lines_available <= 0:
            logger.warning(
                f"Data line limit reached ({self.data_lines_used} in use). "
                f"Cannot register: {description}"
            )
            return False
        self._active_data_lines[req_id] = description
        self.state.data_lines_in_use = self.data_lines_used
        return True

    def release_data_line(self, req_id: int) -> None:
        """Release a data line when no longer needed."""
        removed = self._active_data_lines.pop(req_id, None)
        self.state.data_lines_in_use = self.data_lines_used
        if removed:
            logger.debug(f"Released data line: {removed} (now using {self.data_lines_used})")

    # ================================================================
    # Subscription registry (replay after reconnect)
    # ================================================================

    def register_subscription(
        self, req_id: int, contract: Contract,
        sub_type: str, description: str, **kwargs,
    ) -> None:
        """
        Track an active data subscription for replay after reconnect.

        Call this after every reqMktData / reqRealTimeBars call.
        """
        self._subscriptions[req_id] = _Subscription(
            contract=contract, req_id=req_id, sub_type=sub_type,
            kwargs=kwargs, description=description,
        )
        logger.debug(f"Registered subscription: {description} (reqId={req_id})")

    def unregister_subscription(self, req_id: int) -> None:
        """Remove a subscription from the registry (when intentionally cancelled)."""
        removed = self._subscriptions.pop(req_id, None)
        if removed:
            logger.debug(f"Unregistered subscription: {removed.description}")

    async def _replay_subscriptions(self) -> int:
        """
        Re-subscribe to all tracked data streams after reconnect.

        Without this, after TWS restart isConnected() is True but
        all data streams are silently dead. Learned from ThetaGang.
        """
        replayed = 0
        for req_id, sub in list(self._subscriptions.items()):
            try:
                if sub.sub_type == "mkt_data":
                    self.ib.reqMktData(sub.contract, **sub.kwargs)
                elif sub.sub_type == "realtime_bars":
                    self.ib.reqRealTimeBars(sub.contract, **sub.kwargs)
                # historical subs are one-shot, don't replay
                replayed += 1
                logger.info(f"Replayed subscription: {sub.description}")
            except Exception as e:
                logger.error(f"Failed to replay {sub.description}: {e}")
        logger.info(f"Replayed {replayed}/{len(self._subscriptions)} subscriptions")
        return replayed

    # ================================================================
    # Probe contract (verify data flows after reconnect)
    # ================================================================

    async def _probe_connection(self) -> bool:
        """
        Request a SPY quote to verify data streams are actually alive.

        After TWS restart, TCP may be up but data dead. This catches that.
        Only runs during market hours (off-hours SPY has no quotes).
        """
        try:
            from core.clock import market_clock
            if not market_clock.is_market_open():
                logger.debug("Probe skipped — market closed (SPY has no quotes)")
                return True  # Assume OK during off-hours

            ticker = self.ib.reqMktData(self._probe_contract, snapshot=True)
            checks = int(self._probe_timeout_sec / 0.1)
            for _ in range(checks):
                await asyncio.sleep(0.1)
                if ticker.last is not None or ticker.close is not None:
                    self.ib.cancelMktData(self._probe_contract)
                    logger.info("Probe: connection verified (SPY data flowing)")
                    return True
            self.ib.cancelMktData(self._probe_contract)
            logger.error("Probe: TIMEOUT — data streams may be dead despite TCP up")
            return False
        except Exception as e:
            logger.error(f"Probe failed: {e}")
            return False

    # ================================================================
    # Account info
    # ================================================================

    async def get_account_value(self) -> float:
        """Get current account net liquidation value."""
        account_values = self.ib.accountValues()
        for av in account_values:
            if av.tag == "NetLiquidation" and av.currency == "USD":
                return float(av.value)
        return 0.0

    async def get_account_summary(self) -> dict:
        """Get key account metrics."""
        summary = {}
        for av in self.ib.accountValues():
            if av.currency == "USD" and av.tag in (
                "NetLiquidation", "TotalCashValue", "BuyingPower",
                "GrossPositionValue", "MaintMarginReq",
            ):
                summary[av.tag] = float(av.value)
        return summary


# ---- Singleton ----
ibkr = IBKRConnector()
