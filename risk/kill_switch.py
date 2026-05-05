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

    def __init__(
        self,
        *,
        broker=None,
        persist: bool = True,
        name: str = "primary",
    ):
        # Optional broker dependency. None → use the global execution_broker
        # singleton (preserves existing behavior for run_paper). When set,
        # all P&L and account queries route through this broker instead —
        # used by run_index_reaction to monitor a separate Alpaca account.
        self._broker = broker
        # When False, skip DB persistence of the triggered flag. The index
        # account runs broker-driven: every check re-queries the broker, so
        # there's no need to remember "we tripped" across restarts. Setting
        # persist=False also avoids cross-account collisions on the single
        # daily_state row, which is keyed only on state_date.
        self._persist = persist
        # Name used in log lines so multi-instance setups stay debuggable.
        self._name = name
        self.daily_realized_pnl: float = 0.0
        self.daily_unrealized_pnl: float = 0.0
        self.triggered: bool = False
        self._fallback_task = None
        self._running: bool = False

    def _get_broker(self):
        """Resolve the active broker — injected dependency or global singleton."""
        if self._broker is not None:
            return self._broker
        from data.execution import execution_broker

        return execution_broker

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

    async def on_fill(self, fill_data: dict) -> None:  # noqa: ARG002 — fill_data unused; kept for event-bus signature compat
        """
        Refresh P&L from the active broker, then check kill switch.

        Single source of truth: ``_refresh_pnl_from_account`` reads the
        broker's authoritative day P&L (which already reflects the just-booked
        fill). The previous implementation mixed an event-driven INCREMENT
        path with the broker REFRESH path, and on Alpaca that caused the
        realized loss of a closing fill to be counted twice (once via
        ``portfolio_history.profit_loss[-1]`` which already books fills,
        once via ``execution.realizedPNL +=``). The result was a kill-switch
        trigger at roughly 2× the real loss — see 2026-05-01 SPY 724C
        incident, ticket-style note in commit history.
        """
        try:
            await self._refresh_pnl_from_account()
        except Exception as e:
            logger.error(f"Kill switch on_fill error: {e}", exc_info=True)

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
            broker = self._get_broker()
            if not broker.is_connected:
                return

            pnl = await broker.get_pnl()
            self.daily_realized_pnl = pnl.daily_realized_pnl
            self.daily_unrealized_pnl = pnl.daily_unrealized_pnl
        except Exception as e:
            logger.debug(f"[{self._name}] Could not refresh P&L from account: {e}")

    async def _check_and_fire(self) -> None:
        """Core check — runs on every event."""
        if self.triggered:
            return  # already fired today

        # Get current account value via active broker
        broker = self._get_broker()
        acct = await broker.get_account()
        account_value = acct.equity

        if self.is_breached(account_value):
            if settings.is_paper and getattr(settings, "paper_test_ignore_kill_switch", False):
                cap = account_value * settings.risk.daily_loss_cap_pct
                logger.warning(
                    f"[{self._name}] Kill switch override active in paper mode: "
                    f"P&L={self.kill_switch_pnl:.2f} "
                    f"breached cap=-${cap:.2f}, continuing for test session"
                )
                return

            self.triggered = True
            cap = account_value * settings.risk.daily_loss_cap_pct

            logger.critical(
                f"KILL SWITCH TRIGGERED [{self._name}]: P&L={self.kill_switch_pnl:.2f} "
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
                    "name": self._name,
                },
            )

    # ================================================================
    # Persistence — survive restarts within the same trading day
    # ================================================================

    async def load_state(self) -> None:
        """Restore triggered state from today's daily_state row on startup.

        Skipped when ``persist=False`` — instances bound to non-primary brokers
        (e.g. the dedicated index account) re-evaluate from broker P&L on every
        check, so DB persistence would add noise without value.
        """
        if not self._persist:
            return
        try:
            today = market_clock.today_et()
            row = await db.fetchrow(
                "SELECT kill_switch_triggered FROM daily_state WHERE state_date = $1",
                today,
            )
            if row and row["kill_switch_triggered"]:
                self.triggered = True
                logger.warning(
                    "[%s] Kill switch restored as TRIGGERED from daily_state "
                    "(was active before restart)",
                    self._name,
                )
        except Exception as e:
            logger.warning("[%s] Could not load kill switch state from DB: %s", self._name, e)

    async def restore_pnl_on_startup(self, *, timeout_sec: float = 10.0) -> None:
        """Restore today's P&L from the broker after connect.

        Must be called after the configured broker's connect() succeeds.  If
        the broker does not respond within timeout_sec, we fail closed — the
        kill switch is treated as triggered so no new trades run on stale
        zero P&L.
        """
        if self.triggered:
            return  # already blocked, nothing to restore
        try:
            await asyncio.wait_for(self._refresh_pnl_from_account(), timeout=timeout_sec)
            logger.info(
                "[%s] Kill switch P&L restored from broker on startup: "
                "realized=%.2f unrealized=%.2f (kill_switch_pnl=%.2f)",
                self._name,
                self.daily_realized_pnl,
                self.daily_unrealized_pnl,
                self.kill_switch_pnl,
            )
        except TimeoutError:
            self.triggered = True
            logger.critical(
                "[%s] Kill switch: broker did not respond within %.0fs on startup — "
                "failing closed (triggered=True) to prevent trading on zero P&L",
                self._name,
                timeout_sec,
            )
        except Exception as e:
            self.triggered = True
            logger.critical(
                "[%s] Kill switch: P&L restore failed on startup (%s) — "
                "failing closed (triggered=True)",
                self._name,
                e,
            )

    async def _persist_triggered(self) -> None:
        """Write triggered=True to daily_state for crash/restart recovery."""
        if not self._persist:
            return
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
            logger.error("[%s] Failed to persist kill switch triggered state: %s", self._name, e)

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

    def reset_state(self) -> None:
        """Sync in-memory reset — clear P&L counters and the triggered flag.

        Called on trading-day rollover from synchronous code paths (e.g.
        ``IndexReactionRuntime._reset_daily_state_if_needed``). The full
        ``daily_reset`` coroutine wraps this and additionally clears the
        DB flag for the persisted (primary) instance.
        """
        self.daily_realized_pnl = 0.0
        self.daily_unrealized_pnl = 0.0
        self.triggered = False
        logger.info("[%s] Kill switch reset for new trading day", self._name)

    async def daily_reset(self) -> None:
        """Reset at midnight ET — in-memory state plus persisted DB flag."""
        self.reset_state()
        if not self._persist:
            return
        # Clear the DB flag so a same-day restart check sees the new day
        try:
            from core.clock import market_clock

            today = market_clock.today_et()
            await db.execute(
                "UPDATE daily_state SET kill_switch_triggered = FALSE WHERE state_date = $1",
                today,
            )
        except Exception as e:
            logger.warning(
                "[%s] Could not clear kill switch triggered flag in DB: %s", self._name, e
            )

    async def update_pnl(self, realized: float, unrealized: float) -> None:
        """Update P&L values — called by position tracker."""
        self.daily_realized_pnl = realized
        self.daily_unrealized_pnl = unrealized
        await self._check_and_fire()

    async def evaluate(self) -> bool:
        """Refresh broker P&L and check the cap. Returns True iff triggered.

        Public entry point for callers that drive the kill switch without
        going through the event bus (e.g. the index reaction engine, which
        polls each cycle instead of subscribing to fill events). Errors
        during refresh are swallowed and logged at debug — the existing
        ``triggered`` state is preserved on transient broker failures.
        """
        await self._refresh_pnl_from_account()
        await self._check_and_fire()
        return self.triggered


# ---- Singleton ----
kill_switch = KillSwitch()
