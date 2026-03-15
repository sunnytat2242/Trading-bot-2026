"""
Event-driven kill switch — daily loss cap enforcement.

Fires on EVERY fill and position update, not on a timer.
30-second polling retained as fallback heartbeat only.

P&L formula: realized + min(unrealized, 0)
    - Unrealized gains are ignored
    - Only unrealized losses count toward the daily cap
    - Prevents temporary dips from locking the bot

Usage:
    from risk.kill_switch import kill_switch

    event_bus.subscribe(EventType.FILL_RECEIVED, kill_switch.on_fill)
    event_bus.subscribe(EventType.POSITION_UPDATED, kill_switch.on_position_update)
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from config.settings import settings
from core.events import event_bus, EventType
from core.clock import market_clock
from db.connection import db

logger = logging.getLogger(__name__)


class KillSwitch:
    """
    Event-driven kill switch for daily loss cap.

    Design from Rule 1:
    - Fires on every fill confirmation
    - Fires on every bid/ask update on an open position
    - Fires on every IBKR account update event
    - 30-second polling as fallback heartbeat only
    - Reacts in under 1 second to fast market moves
    """

    def __init__(self):
        self.daily_realized_pnl: float = 0.0
        self.daily_unrealized_pnl: float = 0.0
        self.triggered: bool = False
        self._fallback_task = None

    @property
    def kill_switch_pnl(self) -> float:
        """realized + min(unrealized, 0) — Fix #4."""
        return self.daily_realized_pnl + min(self.daily_unrealized_pnl, 0.0)

    def is_breached(self, account_value: float) -> bool:
        """Check if daily loss cap is breached."""
        cap = account_value * settings.risk.daily_loss_cap_pct
        return self.kill_switch_pnl <= -cap

    # ================================================================
    # Event handlers
    # ================================================================

    async def on_fill(self, fill_data: dict) -> None:
        """Check P&L on every fill."""
        await self._check_and_fire()

    async def on_position_update(self, position_data: dict) -> None:
        """Check P&L on every position update."""
        await self._check_and_fire()

    async def _check_and_fire(self) -> None:
        """Core check — runs on every event."""
        if self.triggered:
            return  # already fired today

        # Get current account value
        from data.ibkr_connector import ibkr
        account_value = await ibkr.get_account_value()

        if self.is_breached(account_value):
            self.triggered = True
            cap = account_value * settings.risk.daily_loss_cap_pct

            logger.critical(
                f"KILL SWITCH TRIGGERED: P&L={self.kill_switch_pnl:.2f} "
                f"breached cap=-${cap:.2f}"
            )

            await event_bus.publish(EventType.KILL_SWITCH_TRIGGERED, {
                "pnl": self.kill_switch_pnl,
                "cap": -cap,
                "account_value": account_value,
            })

    # ================================================================
    # Fallback polling (30-second heartbeat)
    # ================================================================

    async def start_fallback_polling(self) -> None:
        """30-second polling as backup in case event callbacks are delayed."""
        self._fallback_task = asyncio.ensure_future(self._polling_loop())

    async def _polling_loop(self) -> None:
        while True:
            await asyncio.sleep(30)
            if market_clock.is_market_open():
                await self._check_and_fire()

    # ================================================================
    # Daily reset
    # ================================================================

    async def daily_reset(self) -> None:
        """Reset at midnight ET."""
        self.daily_realized_pnl = 0.0
        self.daily_unrealized_pnl = 0.0
        self.triggered = False
        logger.info("Kill switch reset for new trading day")

    async def update_pnl(self, realized: float, unrealized: float) -> None:
        """Update P&L values — called by position tracker."""
        self.daily_realized_pnl = realized
        self.daily_unrealized_pnl = unrealized
        await self._check_and_fire()


# ---- Singleton ----
kill_switch = KillSwitch()
