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

from config.settings import settings
from core.clock import market_clock
from core.events import EventType, event_bus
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
        self._running: bool = False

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
        """
        Update realized P&L from fill data, then check kill switch.

        Extracts P&L from IBKR fill/trade objects when available,
        otherwise falls back to account-level P&L query.
        """
        try:
            fill = fill_data.get("fill")
            trade = fill_data.get("trade")

            if fill and trade:
                execution = fill.execution
                # commissionReport has realizedPNL after a closing fill
                if hasattr(execution, "realizedPNL") and execution.realizedPNL:
                    self.daily_realized_pnl += execution.realizedPNL
                    logger.debug(
                        f"Kill switch: fill P&L += {execution.realizedPNL:.2f}, "
                        f"daily total = {self.daily_realized_pnl:.2f}"
                    )
            else:
                # Fallback: query IBKR for account-level daily P&L
                await self._refresh_pnl_from_account()

        except Exception as e:
            logger.error(f"Kill switch on_fill error: {e}", exc_info=True)
            # Still check even if P&L extraction failed
            await self._refresh_pnl_from_account()

        await self._check_and_fire()

    async def on_position_update(self, position_data: dict) -> None:
        """
        Update unrealized P&L from position data, then check kill switch.
        """
        try:
            position = position_data.get("position")
            if position and hasattr(position, "unrealizedPNL"):
                # Accumulate unrealized P&L across all positions
                await self._refresh_pnl_from_account()
        except Exception as e:
            logger.error(f"Kill switch on_position_update error: {e}", exc_info=True)

        await self._check_and_fire()

    async def _refresh_pnl_from_account(self) -> None:
        """Query the active broker for daily P&L values."""
        try:
            from data.execution import execution_broker

            if not execution_broker.is_connected:
                return

            pnl = await execution_broker.get_pnl()
            self.daily_realized_pnl = pnl.daily_realized_pnl
            self.daily_unrealized_pnl = pnl.daily_unrealized_pnl
        except Exception as e:
            logger.debug(f"Could not refresh P&L from account: {e}")

    async def _check_and_fire(self) -> None:
        """Core check — runs on every event."""
        if self.triggered:
            return  # already fired today

        # Get current account value via active broker
        from data.execution import execution_broker

        acct = await execution_broker.get_account()
        account_value = acct.equity

        if self.is_breached(account_value):
            if settings.is_paper and getattr(settings, "paper_test_ignore_kill_switch", False):
                cap = account_value * settings.risk.daily_loss_cap_pct
                logger.warning(
                    f"Kill switch override active in paper mode: P&L={self.kill_switch_pnl:.2f} "
                    f"breached cap=-${cap:.2f}, continuing for test session"
                )
                return

            self.triggered = True
            cap = account_value * settings.risk.daily_loss_cap_pct

            logger.critical(
                f"KILL SWITCH TRIGGERED: P&L={self.kill_switch_pnl:.2f} "
                f"breached cap=-${cap:.2f}"
            )

            # Persist so restarts within the same trading day don't bypass the cap.
            await self._persist_triggered()

            await event_bus.publish(
                EventType.KILL_SWITCH_TRIGGERED,
                {
                    "pnl": self.kill_switch_pnl,
                    "cap": -cap,
                    "account_value": account_value,
                    "reason": f"daily loss cap (${cap:.0f})",
                },
            )

    # ================================================================
    # Persistence — survive restarts within the same trading day
    # ================================================================

    async def load_state(self) -> None:
        """Restore triggered state from today's daily_state row on startup."""
        try:
            today = market_clock.today_et()
            row = await db.fetchrow(
                "SELECT kill_switch_triggered FROM daily_state WHERE state_date = $1",
                today,
            )
            if row and row["kill_switch_triggered"]:
                self.triggered = True
                logger.warning(
                    "Kill switch restored as TRIGGERED from daily_state "
                    "(was active before restart)"
                )
        except Exception as e:
            logger.warning("Could not load kill switch state from DB: %s", e)

    async def restore_pnl_on_startup(self, *, timeout_sec: float = 10.0) -> None:
        """Restore today's P&L from the broker after connect.

        Must be called after execution_broker.connect() succeeds.  If the
        broker does not respond within timeout_sec, we fail closed — the kill
        switch is treated as triggered so no new trades run on stale zero P&L.
        """
        if self.triggered:
            return  # already blocked, nothing to restore
        try:
            await asyncio.wait_for(self._refresh_pnl_from_account(), timeout=timeout_sec)
            logger.info(
                "Kill switch P&L restored from broker on startup: "
                "realized=%.2f unrealized=%.2f (kill_switch_pnl=%.2f)",
                self.daily_realized_pnl,
                self.daily_unrealized_pnl,
                self.kill_switch_pnl,
            )
        except TimeoutError:
            self.triggered = True
            logger.critical(
                "Kill switch: broker did not respond within %.0fs on startup — "
                "failing closed (triggered=True) to prevent trading on zero P&L",
                timeout_sec,
            )
        except Exception as e:
            self.triggered = True
            logger.critical(
                "Kill switch: P&L restore failed on startup (%s) — "
                "failing closed (triggered=True)",
                e,
            )

    async def _persist_triggered(self) -> None:
        """Write triggered=True to daily_state for crash/restart recovery."""
        try:
            today = market_clock.today_et()
            await db.execute(
                """
                INSERT INTO daily_state (state_date, kill_switch_triggered)
                VALUES ($1, TRUE)
                ON CONFLICT (state_date) DO UPDATE
                SET kill_switch_triggered = TRUE, updated_at = NOW()
                """,
                today,
            )
        except Exception as e:
            logger.error("Failed to persist kill switch triggered state: %s", e)

    # ================================================================
    # Fallback polling (30-second heartbeat)
    # ================================================================

    async def start_fallback_polling(self) -> None:
        """30-second polling as backup in case event callbacks are delayed."""
        self._running = True
        self._fallback_task = asyncio.create_task(self._polling_loop())

    async def _polling_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(30)
                if not self._running:
                    break
                if market_clock.is_market_open():
                    await self._refresh_pnl_from_account()
                    await self._check_and_fire()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Kill switch polling error: {e}", exc_info=True)

    async def stop(self) -> None:
        """Clean shutdown — cancel fallback polling."""
        self._running = False
        if self._fallback_task and not self._fallback_task.done():
            self._fallback_task.cancel()
            try:
                await self._fallback_task
            except asyncio.CancelledError:
                pass
        logger.info("Kill switch stopped")

    # ================================================================
    # Daily reset
    # ================================================================

    async def daily_reset(self) -> None:
        """Reset at midnight ET."""
        self.daily_realized_pnl = 0.0
        self.daily_unrealized_pnl = 0.0
        self.triggered = False
        logger.info("Kill switch reset for new trading day")
        # Clear the DB flag so a same-day restart check sees the new day
        try:
            from core.clock import market_clock

            today = market_clock.today_et()
            await db.execute(
                "UPDATE daily_state SET kill_switch_triggered = FALSE WHERE state_date = $1",
                today,
            )
        except Exception as e:
            logger.warning("Could not clear kill switch triggered flag in DB: %s", e)

    async def update_pnl(self, realized: float, unrealized: float) -> None:
        """Update P&L values — called by position tracker."""
        self.daily_realized_pnl = realized
        self.daily_unrealized_pnl = unrealized
        await self._check_and_fire()


# ---- Singleton ----
kill_switch = KillSwitch()
