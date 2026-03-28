"""
Drawdown tracker — monitors account peak and drawdown ladder (Rule 7).

Drawdown ladder:
    5% → reduce 25%
    8% → reduce 50%
    10% → pause 3 days
    15% → full stop, manual review

Usage:
    from risk.drawdown_tracker import drawdown_tracker
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from core.events import EventType, event_bus

logger = logging.getLogger(__name__)


class DrawdownTracker:
    """
    Tracks high water mark (account peak) and enforces drawdown ladder.

    The drawdown ladder progressively reduces position sizes and eventually
    pauses trading as drawdown deepens — protecting capital during losing streaks.
    """

    def __init__(self):
        self.account_peak: float = 0.0
        self.current_drawdown_pct: float = 0.0
        self.pause_until: datetime | None = None
        self._last_ladder_level: str = "none"

    def update(self, account_value: float) -> float:
        """
        Update high water mark and compute current drawdown.

        Returns the current drawdown percentage (0.0 to 100.0).
        """
        if account_value <= 0:
            return self.current_drawdown_pct

        # Update high water mark
        if account_value > self.account_peak:
            self.account_peak = account_value
            self.current_drawdown_pct = 0.0
            return 0.0

        # Compute drawdown as percentage
        self.current_drawdown_pct = (self.account_peak - account_value) / self.account_peak * 100

        return self.current_drawdown_pct

    async def check_ladder(self, account_value: float) -> None:
        """
        Check drawdown against ladder thresholds and publish events on transitions.
        """
        dd = self.update(account_value)

        # Determine current ladder level
        if dd >= 15:
            level = "stop"
        elif dd >= 10:
            level = "pause"
        elif dd >= 8:
            level = "reduce_50"
        elif dd >= 5:
            level = "reduce_25"
        else:
            level = "none"

        # Publish event on ladder transitions (worsening only)
        if level != self._last_ladder_level and level != "none":
            ladder_order = ["none", "reduce_25", "reduce_50", "pause", "stop"]
            old_idx = ladder_order.index(self._last_ladder_level)
            new_idx = ladder_order.index(level)

            if new_idx > old_idx:
                logger.warning(
                    f"Drawdown ladder: {self._last_ladder_level} → {level} "
                    f"(drawdown={dd:.1f}%, peak={self.account_peak:.0f}, "
                    f"current={account_value:.0f})"
                )

                # Set pause window for 10% threshold
                if level == "pause" and self.pause_until is None:
                    self.pause_until = datetime.now(UTC) + timedelta(days=3)
                    logger.critical(
                        f"Trading PAUSED for 3 days until {self.pause_until.isoformat()}"
                    )

                if level == "stop":
                    logger.critical("Trading STOPPED — 15% drawdown. Manual review required.")

                await event_bus.publish(
                    EventType.DRAWDOWN_THRESHOLD_HIT,
                    {
                        "level": level,
                        "drawdown_pct": round(dd, 2),
                        "account_peak": self.account_peak,
                        "account_value": account_value,
                        "pause_until": self.pause_until.isoformat() if self.pause_until else None,
                    },
                )

        self._last_ladder_level = level

    def get_size_multiplier(self) -> float:
        """
        Position size multiplier based on current drawdown.

        Returns:
            1.0  = no reduction
            0.75 = 25% reduction (5% drawdown)
            0.50 = 50% reduction (8% drawdown)
            0.0  = paused (10% drawdown, 3-day pause)
            -1.0 = full stop (15% drawdown, manual review)
        """
        if self.current_drawdown_pct >= 15:
            return -1.0
        elif self.current_drawdown_pct >= 10:
            return 0.0
        elif self.current_drawdown_pct >= 8:
            return 0.50
        elif self.current_drawdown_pct >= 5:
            return 0.75
        return 1.0

    def is_paused(self) -> bool:
        """True if in a 3-day pause window (10% drawdown)."""
        if self.pause_until is None:
            return False
        now = datetime.now(UTC)
        if now >= self.pause_until:
            self.pause_until = None
            logger.info("Drawdown pause expired — trading may resume")
            return False
        return True

    def is_stopped(self) -> bool:
        """True if 15%+ drawdown — manual review required."""
        return self.current_drawdown_pct >= 15

    def can_trade(self) -> tuple[bool, str]:
        """Check if trading is allowed. Returns (allowed, reason)."""
        if self.is_stopped():
            return (
                False,
                f"drawdown {self.current_drawdown_pct:.1f}% >= 15% — full stop, manual review",
            )
        if self.is_paused():
            return False, f"drawdown pause until {self.pause_until.isoformat()}"
        return True, "ok"

    async def load_from_db(self) -> None:
        """Restore account peak from daily_state table on startup."""
        try:
            from db.connection import db

            row = await db.fetchrow(
                "SELECT account_peak FROM daily_state ORDER BY state_date DESC LIMIT 1"
            )
            if row and row["account_peak"]:
                self.account_peak = float(row["account_peak"])
                logger.info(f"Drawdown tracker restored: peak={self.account_peak:.2f}")
        except Exception as e:
            logger.warning(f"Could not load drawdown state from DB: {e}")

    async def persist(self, account_value: float) -> None:
        """Save current state to daily_state table."""
        try:
            from db.connection import db

            await db.execute(
                """
                INSERT INTO daily_state (state_date, account_peak, drawdown_pct, account_value)
                VALUES (CURRENT_DATE, $1, $2, $3)
                ON CONFLICT (state_date) DO UPDATE
                  SET account_peak = GREATEST(daily_state.account_peak, $1),
                      drawdown_pct = $2,
                      account_value = $3
                """,
                self.account_peak,
                round(self.current_drawdown_pct, 4),
                account_value,
            )
        except Exception as e:
            logger.warning(f"Could not persist drawdown state: {e}")

    async def daily_reset(self) -> None:
        """Reset transient state at start of new trading day. Peak carries over."""
        self._last_ladder_level = "none"
        # Note: account_peak is NOT reset — it's a running high water mark
        # pause_until is also NOT reset — it spans multiple days
        logger.info(
            f"Drawdown tracker daily reset: peak={self.account_peak:.2f}, "
            f"drawdown={self.current_drawdown_pct:.1f}%"
        )


# ---- Singleton ----
drawdown_tracker = DrawdownTracker()
