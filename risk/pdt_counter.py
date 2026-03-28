"""
PDT (Pattern Day Trader) counter + swing-only fallback.

FINRA Rule 4210: max 3 day trades in rolling 5 business days for
margin accounts under $25k. A day trade = opening + closing the
same equity option on the same calendar day.

Paper accounts do NOT enforce PDT — this counter is critical
because the bot would breach the limit on its first live week
without it.

Usage:
    from risk.pdt_counter import pdt_counter

    # Subscribe to fills at startup
    event_bus.subscribe(EventType.FILL_RECEIVED, pdt_counter.on_fill)

    # Check before any new entry
    if pdt_counter.can_day_trade():
        ...
"""

from __future__ import annotations

import logging
from datetime import date, datetime

from config.settings import settings
from core.clock import market_clock
from core.events import EventType, event_bus
from db.connection import db

logger = logging.getLogger(__name__)


class PDTCounter:
    """
    Tracks day trades and enforces swing-only mode when limit is reached.

    Key design:
    - Subscribes to FILL_RECEIVED events (eventkit += pattern, NOT decorator)
    - Tracks open legs by conId → entry_date
    - Detects round-trips (open + close on same calendar day)
    - Rolling 5-business-day window using market calendar
    - Persisted to DB for crash recovery
    """

    def __init__(self):
        # conId → date the position was opened
        self._open_legs: dict[int, date] = {}

        # List of day trade dates in current rolling window
        self._day_trade_dates: list[date] = []

        self.swing_only_mode: bool = False

    @property
    def day_trade_count(self) -> int:
        """Number of day trades in the current rolling 5-business-day window."""
        self._prune_window()
        return len(self._day_trade_dates)

    @property
    def day_trades_remaining(self) -> int:
        """How many day trades are still allowed."""
        return max(0, settings.risk.pdt_limit - self.day_trade_count)

    @property
    def caution_mode(self) -> bool:
        """True when exactly 1 day-trade slot remains.

        At this point the bot should only spend the last slot on a high-conviction
        setup. swing_only_mode is a harder gate and supersedes this.
        """
        return self.day_trades_remaining == 1 and not self.swing_only_mode

    def can_day_trade(self, account_value: float = 0) -> bool:
        """
        True if a new day trade is allowed.

        Accounts >= $25k are exempt from PDT entirely.
        """
        if account_value >= settings.risk.account_min_for_no_pdt:
            return True
        return self.day_trade_count < settings.risk.pdt_limit

    # ================================================================
    # Fill event handler
    # ================================================================

    async def on_fill(self, fill_data: dict) -> None:
        """
        Handle fill events — detect day trades.

        Called via event bus:
            event_bus.subscribe(EventType.FILL_RECEIVED, pdt_counter.on_fill)

        fill_data expected keys:
            con_id: int
            time: datetime
            trade: Trade
            fill: Fill
        """
        try:
            con_id = fill_data["con_id"]
            fill_time = fill_data["time"]
            fill_date = fill_time.date() if isinstance(fill_time, datetime) else fill_time

            if con_id not in self._open_legs:
                # This is an opening leg — record it
                self._open_legs[con_id] = fill_date
                await self._persist_open_leg(con_id, fill_date)
                logger.debug(f"PDT: Opening leg recorded conId={con_id} date={fill_date}")

            elif self._open_legs[con_id] == fill_date:
                # Same-day close — this IS a day trade
                self._day_trade_dates.append(fill_date)
                del self._open_legs[con_id]

                await self._persist_day_trade(con_id, fill_date)

                logger.warning(
                    f"PDT: Day trade detected! conId={con_id} "
                    f"({self.day_trade_count}/{settings.risk.pdt_limit})"
                )

                # Check if limit is now reached
                await self._check_limit()

            else:
                # Different-day close — NOT a day trade
                open_date = self._open_legs.pop(con_id)
                await self._persist_close_leg(con_id, fill_date)
                logger.debug(
                    f"PDT: Multi-day close conId={con_id} "
                    f"(opened {open_date}, closed {fill_date})"
                )

        except Exception as e:
            logger.error(f"PDT counter error on fill: {e}", exc_info=True)

    # ================================================================
    # Limit enforcement
    # ================================================================

    async def _check_limit(self) -> None:
        """Check if PDT limit is reached and activate swing-only mode."""
        if self.day_trade_count >= settings.risk.pdt_limit and not self.swing_only_mode:
            self.swing_only_mode = True
            logger.warning(
                f"PDT LIMIT REACHED ({self.day_trade_count} day trades). "
                f"Swing-only mode activated."
            )
            await event_bus.publish(
                EventType.PDT_LIMIT_REACHED,
                {
                    "day_trade_count": self.day_trade_count,
                    "window_dates": list(self._day_trade_dates),
                },
            )

    def is_exit_allowed(self, con_id: int, dte: int, stop_triggered: bool) -> bool:
        """
        In swing-only mode, block same-day exits UNLESS a stop triggered.

        Per design doc:
        - Block same-day exits unless dual stop (ATR or premium decay) fires
        - Only DTE >= 7 entries permitted
        """
        if not self.swing_only_mode:
            return True

        if stop_triggered:
            return True  # stops always allowed, even in swing-only

        # Check if this would be a same-day exit
        today = market_clock.today_et()
        if con_id in self._open_legs and self._open_legs[con_id] == today:
            logger.warning(
                f"PDT: Blocking same-day exit for conId={con_id} "
                f"(swing-only mode, no stop triggered)"
            )
            return False

        return True

    def is_entry_allowed(self, dte: int, is_intraday: bool) -> bool:
        """
        In swing-only mode:
        - Block all intraday signals
        - Only allow DTE >= 7 entries flagged as overnight holds
        """
        if not self.swing_only_mode:
            return True

        if is_intraday:
            return False

        if dte < 7:
            return False

        return True

    # ================================================================
    # Window management
    # ================================================================

    def _prune_window(self) -> None:
        """Remove day trades that have rolled out of the 5-business-day window."""
        if not self._day_trade_dates:
            return

        cutoff = market_clock.rolling_trading_days(5)
        before = len(self._day_trade_dates)
        self._day_trade_dates = [d for d in self._day_trade_dates if d >= cutoff]

        pruned = before - len(self._day_trade_dates)
        if pruned > 0:
            logger.info(f"PDT: Pruned {pruned} day trade(s) from rolling window")

            # Check if we can exit swing-only mode
            if self.swing_only_mode and self.day_trade_count < settings.risk.pdt_limit:
                self.swing_only_mode = False
                logger.info("PDT: Swing-only mode deactivated — day trades rolled out")
                import asyncio

                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(event_bus.publish(EventType.PDT_LIMIT_CLEARED))
                except RuntimeError:
                    pass  # No running event loop (sync context) — event skipped

    async def daily_reset(self) -> None:
        """Called at midnight ET — roll the window forward."""
        self._prune_window()
        await self._persist_state()

    # ================================================================
    # Persistence — survive restarts
    # ================================================================

    async def load_state(self) -> None:
        """Rebuild PDT state from database on startup."""
        cutoff = market_clock.rolling_trading_days(5)

        # Load day trades in current window
        rows = await db.fetch(
            """
            SELECT con_id, open_date, close_date
            FROM pdt_trades
            WHERE is_day_trade = true AND open_date >= $1
            """,
            cutoff,
        )
        self._day_trade_dates = [row["open_date"] for row in rows]

        # Load currently open legs
        open_rows = await db.fetch(
            "SELECT con_id, open_date FROM pdt_trades WHERE close_date IS NULL"
        )
        self._open_legs = {row["con_id"]: row["open_date"] for row in open_rows}

        # Check if swing-only should be active
        if self.day_trade_count >= settings.risk.pdt_limit:
            self.swing_only_mode = True

        logger.info(
            f"PDT state loaded: {self.day_trade_count} day trades in window, "
            f"{len(self._open_legs)} open legs, swing_only={self.swing_only_mode}"
        )

    async def _persist_open_leg(self, con_id: int, open_date: date) -> None:
        await db.execute(
            "INSERT INTO pdt_trades (con_id, open_date) VALUES ($1, $2)",
            con_id,
            open_date,
        )

    async def _persist_day_trade(self, con_id: int, close_date: date) -> None:
        await db.execute(
            """
            UPDATE pdt_trades
            SET close_date = $1, is_day_trade = true
            WHERE con_id = $2 AND close_date IS NULL
            """,
            close_date,
            con_id,
        )

    async def _persist_close_leg(self, con_id: int, close_date: date) -> None:
        await db.execute(
            """
            UPDATE pdt_trades
            SET close_date = $1, is_day_trade = false
            WHERE con_id = $2 AND close_date IS NULL
            """,
            close_date,
            con_id,
        )

    async def _persist_state(self) -> None:
        """Update daily_state table with PDT info."""
        today = market_clock.today_et()
        await db.execute(
            """
            INSERT INTO daily_state (state_date, day_trade_count, swing_only_mode)
            VALUES ($1, $2, $3)
            ON CONFLICT (state_date) DO UPDATE
            SET day_trade_count = $2, swing_only_mode = $3, updated_at = NOW()
            """,
            today,
            self.day_trade_count,
            self.swing_only_mode,
        )


# ---- Singleton ----
pdt_counter = PDTCounter()
