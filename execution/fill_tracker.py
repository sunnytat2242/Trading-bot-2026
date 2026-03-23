"""
Fill tracker — reconciliation, slippage logging, and execution quality alerts.

Tracks expected vs actual fill prices per trade and computes rolling slippage.
Alerts at 1.5x the configured slippage baseline and halts new sizing at 2x.

Usage:
    from execution.fill_tracker import fill_tracker

    # After each fill:
    await fill_tracker.record_fill(
        trade_id=42,
        expected_fill=5.00,
        actual_fill=5.08,
        spread_at_signal=0.05,
        spread_at_fill=0.09,
    )

    # In position sizer:
    multiplier = fill_tracker.size_multiplier  # 1.0 / 0.75 / 0.0
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from config.settings import settings
from core.events import event_bus, EventType
from db.connection import db

logger = logging.getLogger(__name__)

# Rolling window: use last N fills to compute avg slippage
_WINDOW = 20
# Minimum fills before thresholds are evaluated
_MIN_FILLS = 3


class FillTracker:
    """
    Tracks fill slippage and enforces execution quality guardrails.

    Thresholds (relative to settings.risk.max_daily_slippage_pct):
      >= 1.5x  → SLIPPAGE_ALERT event + size reduced 25%
      >= 2.0x  → SLIPPAGE_HALT event + new trades blocked (size_multiplier=0)

    State resets at daily_reset() so each session starts clean.
    """

    def __init__(self) -> None:
        self._recent_bps: list[float] = []   # rolling window of slippage in bps
        self._alert_active: bool = False
        self._halt_active: bool = False

    # ================================================================
    # Public API
    # ================================================================

    async def record_fill(
        self,
        trade_id: int,
        expected_fill: float,
        actual_fill: float,
        spread_at_signal: float = 0.0,
        spread_at_fill: float = 0.0,
    ) -> float:
        """
        Record one fill, persist to attribution_slippage, check thresholds.

        Returns slippage in basis points (positive = paid more than expected).
        """
        if expected_fill > 0:
            slippage_bps = (actual_fill - expected_fill) / expected_fill * 10_000
        else:
            slippage_bps = 0.0

        await self._persist(trade_id, expected_fill, actual_fill, slippage_bps,
                            spread_at_signal, spread_at_fill)

        self._recent_bps.append(slippage_bps)
        if len(self._recent_bps) > _WINDOW:
            self._recent_bps = self._recent_bps[-_WINDOW:]

        logger.info(
            "Fill recorded: trade_id=%s expected=%.4f actual=%.4f slippage=%.1fbps",
            trade_id, expected_fill, actual_fill, slippage_bps,
        )

        await self._check_thresholds()
        return slippage_bps

    @property
    def size_multiplier(self) -> float:
        """
        Multiplier to apply to position sizing based on execution quality.

        1.00 — normal
        0.75 — alert: slippage >= 1.5x baseline
        0.00 — halt: slippage >= 2.0x baseline
        """
        if self._halt_active:
            return 0.0
        if self._alert_active:
            return 0.75
        return 1.0

    @property
    def avg_slippage_bps(self) -> float:
        """Average slippage over the rolling window, in basis points."""
        if not self._recent_bps:
            return 0.0
        return sum(self._recent_bps) / len(self._recent_bps)

    @property
    def status(self) -> dict:
        """Current tracker state for Telegram/logging."""
        return {
            "avg_slippage_bps": round(self.avg_slippage_bps, 2),
            "fills_in_window": len(self._recent_bps),
            "alert_active": self._alert_active,
            "halt_active": self._halt_active,
            "size_multiplier": self.size_multiplier,
        }

    async def daily_reset(self) -> None:
        """Reset state at midnight — called by daily reset handler."""
        self._recent_bps.clear()
        self._alert_active = False
        self._halt_active = False
        logger.info("Fill tracker reset for new trading day")

    # ================================================================
    # Internal
    # ================================================================

    async def _check_thresholds(self) -> None:
        if len(self._recent_bps) < _MIN_FILLS:
            return

        avg = self.avg_slippage_bps
        baseline_bps = settings.risk.max_daily_slippage_pct * 10_000

        if avg >= 2.0 * baseline_bps:
            if not self._halt_active:
                self._halt_active = True
                self._alert_active = True
                logger.warning(
                    "FILL TRACKER HALT: avg slippage %.1fbps >= 2x baseline %.1fbps — "
                    "blocking new position sizing",
                    avg, baseline_bps,
                )
                await event_bus.publish(EventType.SLIPPAGE_HALT, {
                    "avg_slippage_bps": avg,
                    "baseline_bps": baseline_bps,
                    "fills_in_window": len(self._recent_bps),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })

        elif avg >= 1.5 * baseline_bps:
            if not self._alert_active:
                self._alert_active = True
                logger.warning(
                    "FILL TRACKER ALERT: avg slippage %.1fbps >= 1.5x baseline %.1fbps — "
                    "reducing size 25%%",
                    avg, baseline_bps,
                )
                await event_bus.publish(EventType.SLIPPAGE_ALERT, {
                    "avg_slippage_bps": avg,
                    "baseline_bps": baseline_bps,
                    "fills_in_window": len(self._recent_bps),
                    "size_multiplier": 0.75,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })

        else:
            # Recovered below thresholds — reset alert (but not halt, that requires manual review)
            if self._alert_active and not self._halt_active:
                self._alert_active = False
                logger.info(
                    "Fill tracker: slippage %.1fbps recovered below alert threshold",
                    avg,
                )

    async def _persist(
        self,
        trade_id: int,
        expected_fill: float,
        actual_fill: float,
        slippage_bps: float,
        spread_at_signal: float,
        spread_at_fill: float,
    ) -> None:
        try:
            await db.execute(
                """
                INSERT INTO attribution_slippage
                    (trade_id, expected_fill, actual_fill, slippage_bps,
                     spread_at_signal, spread_at_fill)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                trade_id, expected_fill, actual_fill, slippage_bps,
                spread_at_signal, spread_at_fill,
            )
        except Exception as exc:
            logger.warning("fill_tracker: failed to persist slippage for trade_id=%s: %s",
                           trade_id, exc)


# Singleton
fill_tracker = FillTracker()
