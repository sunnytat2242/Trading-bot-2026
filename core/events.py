"""
Internal event bus — cross-module communication without tight coupling.

Usage:
    from core.events import event_bus, EventType

    # Subscribe
    event_bus.subscribe(EventType.FILL_RECEIVED, my_handler)

    # Publish
    await event_bus.publish(EventType.FILL_RECEIVED, fill_data)

    # Handlers are async:
    async def my_handler(data):
        ...
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from enum import Enum, auto
from typing import Any, Callable, Coroutine

logger = logging.getLogger(__name__)


class EventType(Enum):
    """All events in the system. Add new events here."""

    # ---- Connection ----
    CONNECTION_LOST = auto()
    CONNECTION_RESTORED = auto()

    # ---- Fills & Positions ----
    FILL_RECEIVED = auto()
    POSITION_UPDATED = auto()
    OFFLINE_FILL_RECONCILED = auto()

    # ---- Risk ----
    KILL_SWITCH_TRIGGERED = auto()
    PDT_LIMIT_REACHED = auto()
    PDT_LIMIT_CLEARED = auto()
    PROTECT_MODE_ENTERED = auto()
    PROTECT_MODE_EXITED = auto()
    DRAWDOWN_THRESHOLD_HIT = auto()

    # ---- Regime ----
    REGIME_CHANGED = auto()

    # ---- Data ----
    CORPORATE_ACTION_DETECTED = auto()
    CORPORATE_ACTION_APPLIED = auto()
    BAR_COMPLETED = auto()
    FEATURE_GENERATED = auto()

    # ---- Daily lifecycle ----
    DAILY_RESET = auto()
    PRE_MARKET_SCAN_START = auto()
    MARKET_OPEN = auto()
    MARKET_CLOSE = auto()

    # ---- Signals ----
    SIGNAL_GENERATED = auto()
    SIGNAL_BLOCKED = auto()

    # ---- AI Verdict ----
    AI_VERDICT_APPROVED = auto()
    AI_VERDICT_REJECTED = auto()

    # ---- Orders ----
    ORDER_PLACED = auto()
    ORDER_CANCELLED = auto()
    ORDER_TIMEOUT = auto()

    # ---- Execution ----
    TRADE_EXECUTED = auto()
    PYRAMID_ADD = auto()

    # ---- Execution quality ----
    SLIPPAGE_ALERT = auto()    # avg slippage >= 1.5x baseline → reduce size 25%
    SLIPPAGE_HALT = auto()     # avg slippage >= 2.0x baseline → block new sizing

    # ---- Monitoring ----
    ALERT_SENT = auto()


# Type alias for event handlers
EventHandler = Callable[[Any], Coroutine[Any, Any, None]]


class EventBus:
    """
    Async publish-subscribe event bus.

    All handlers are called concurrently via asyncio.gather.
    A failing handler logs the error but does not block other handlers.
    """

    def __init__(self):
        self._subscribers: dict[EventType, list[EventHandler]] = defaultdict(list)
        self._event_log: list[tuple[EventType, Any]] = []
        self._max_log_size: int = 1000

    def subscribe(self, event_type: EventType, handler: EventHandler) -> None:
        """Register a handler for an event type."""
        self._subscribers[event_type].append(handler)
        logger.debug(f"Subscribed {handler.__qualname__} to {event_type.name}")

    def unsubscribe(self, event_type: EventType, handler: EventHandler) -> None:
        """Remove a handler."""
        try:
            self._subscribers[event_type].remove(handler)
        except ValueError:
            pass

    async def publish(self, event_type: EventType, data: Any = None) -> None:
        """
        Publish an event to all subscribers.

        All handlers run concurrently. Exceptions are caught and logged
        so one bad handler never blocks others — especially critical for
        the kill switch which must fire regardless of other handler failures.
        """
        handlers = self._subscribers.get(event_type, [])

        # Log the event
        self._event_log.append((event_type, data))
        if len(self._event_log) > self._max_log_size:
            self._event_log = self._event_log[-self._max_log_size:]

        if not handlers:
            return

        logger.debug(f"Publishing {event_type.name} to {len(handlers)} handlers")

        results = await asyncio.gather(
            *(self._safe_call(handler, event_type, data) for handler in handlers),
            return_exceptions=True,
        )

        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(
                    f"Handler {handlers[i].__qualname__} failed on "
                    f"{event_type.name}: {result}",
                    exc_info=result,
                )

    async def _safe_call(
        self, handler: EventHandler, event_type: EventType, data: Any
    ) -> None:
        """Call a handler with error isolation."""
        try:
            await handler(data)
        except Exception as e:
            logger.error(
                f"Event handler error: {handler.__qualname__} "
                f"on {event_type.name}: {e}"
            )
            raise

    def get_recent_events(self, n: int = 50) -> list[tuple[EventType, Any]]:
        """Return the most recent N events for debugging."""
        return self._event_log[-n:]

    def subscriber_count(self, event_type: EventType) -> int:
        """How many handlers are registered for this event type."""
        return len(self._subscribers.get(event_type, []))

    def clear_all(self) -> None:
        """Remove all subscribers. Used in testing only."""
        self._subscribers.clear()
        self._event_log.clear()


# ---- Singleton ----
event_bus = EventBus()
