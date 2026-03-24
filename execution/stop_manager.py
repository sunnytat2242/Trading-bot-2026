"""
Dual stop system (Rule 6, Fix #15).

Stop 1: ATR-based on underlying price
Stop 2: 40% premium decay on option price

Both run in parallel. First to trigger closes the position.

Usage:
    from execution.stop_manager import stop_manager
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from config.settings import settings
from core.models import Direction, StopType

logger = logging.getLogger(__name__)

# Default ATR multiplier for stop distance
DEFAULT_ATR_MULTIPLIER = 2.0


@dataclass
class ActiveStop:
    """Active stop for a single trade — tracks both stop types."""
    trade_id: int
    direction: Direction
    # ATR-based stop on underlying
    atr_stop_price: float         # underlying price level that triggers
    atr_value: float              # raw ATR used to compute stop
    atr_multiplier: float = DEFAULT_ATR_MULTIPLIER
    trailing_high: Optional[float] = None  # for trailing adjustment (longs)
    trailing_low: Optional[float] = None   # for trailing adjustment (shorts)
    # Premium decay stop
    entry_premium: float = 0.0    # option premium at entry
    decay_threshold: float = 0.40  # from settings.options.premium_decay_stop_pct
    # Original underlying price at entry — used for profit target calculations
    # (trailing_high gets modified by trailing logic, so it can't be used)
    entry_underlying: float = 0.0


def compute_atr_stop(
    entry_underlying: float,
    atr: float,
    direction: Direction,
    multiplier: float = DEFAULT_ATR_MULTIPLIER,
) -> float:
    """
    Compute initial ATR-based stop price on the underlying.

    Long: entry - (multiplier × ATR)
    Short: entry + (multiplier × ATR)
    """
    distance = multiplier * atr
    if direction == Direction.LONG:
        return entry_underlying - distance
    else:
        return entry_underlying + distance


class StopManager:
    """
    Manages dual stops for all open trades.

    Two independent stop systems run in parallel:
    1. ATR-based stop on the underlying price
    2. Premium decay stop on the option price (40% loss from entry)

    First to trigger wins — the position is closed.
    """

    def __init__(self):
        self._stops: dict[int, ActiveStop] = {}  # keyed by trade_id

    def register_stop(
        self,
        trade_id: int,
        direction: Direction,
        entry_underlying: float,
        atr: float,
        entry_premium: float,
        atr_multiplier: float = DEFAULT_ATR_MULTIPLIER,
    ) -> ActiveStop:
        """
        Register dual stops for a new trade.

        Args:
            trade_id: Unique trade identifier.
            direction: LONG or SHORT.
            entry_underlying: Underlying stock price at entry.
            atr: Current ATR value for the underlying.
            entry_premium: Option premium paid at entry.
            atr_multiplier: How many ATRs away to set the stop.

        Returns:
            The created ActiveStop instance.
        """
        atr_stop = compute_atr_stop(entry_underlying, atr, direction, atr_multiplier)
        decay_threshold = settings.options.premium_decay_stop_pct

        stop = ActiveStop(
            trade_id=trade_id,
            direction=direction,
            atr_stop_price=atr_stop,
            atr_value=atr,
            atr_multiplier=atr_multiplier,
            trailing_high=entry_underlying if direction == Direction.LONG else None,
            trailing_low=entry_underlying if direction == Direction.SHORT else None,
            entry_premium=entry_premium,
            decay_threshold=decay_threshold,
            entry_underlying=entry_underlying,
        )

        self._stops[trade_id] = stop

        logger.info(
            f"Stops registered: trade={trade_id} direction={direction.value} | "
            f"ATR stop={atr_stop:.2f} ({atr_multiplier}×{atr:.2f}) | "
            f"Premium decay stop={decay_threshold:.0%} of ${entry_premium:.2f}"
        )

        return stop

    def check_stops(
        self,
        trade_id: int,
        current_underlying: float,
        current_premium: float,
    ) -> Optional[StopType]:
        """
        Check if either stop has triggered for a trade.

        Returns the StopType that triggered, or None if neither has.
        First triggered stop wins.
        """
        stop = self._stops.get(trade_id)
        if stop is None:
            return None

        # Check ATR stop
        atr_triggered = self._check_atr_stop(stop, current_underlying)
        if atr_triggered:
            logger.warning(
                f"ATR STOP triggered: trade={trade_id} | "
                f"underlying={current_underlying:.2f} vs stop={stop.atr_stop_price:.2f}"
            )
            return StopType.ATR

        # Check premium decay stop
        premium_triggered = self._check_premium_stop(stop, current_premium)
        if premium_triggered:
            decay_pct = 1.0 - (current_premium / stop.entry_premium) if stop.entry_premium > 0 else 0
            logger.warning(
                f"PREMIUM DECAY STOP triggered: trade={trade_id} | "
                f"premium=${current_premium:.2f} ({decay_pct:.0%} loss from ${stop.entry_premium:.2f})"
            )
            return StopType.PREMIUM_DECAY

        return None

    def _check_atr_stop(self, stop: ActiveStop, current_underlying: float) -> bool:
        """Check if ATR stop on underlying has been breached."""
        if stop.atr_value <= 0 or stop.entry_underlying <= 0:
            return False
        if stop.direction == Direction.LONG:
            return current_underlying <= stop.atr_stop_price
        else:
            return current_underlying >= stop.atr_stop_price

    def _check_premium_stop(self, stop: ActiveStop, current_premium: float) -> bool:
        """Check if premium has decayed beyond threshold."""
        if stop.entry_premium <= 0:
            return False
        if stop.direction == Direction.LONG:
            decay_pct = 1.0 - (current_premium / stop.entry_premium)
            return decay_pct >= stop.decay_threshold

        adverse_move_pct = (current_premium / stop.entry_premium) - 1.0
        return adverse_move_pct >= stop.decay_threshold

    def update_trailing(self, trade_id: int, current_underlying: float) -> None:
        """
        Update trailing stop — only tightens, never loosens.

        For longs: if price makes new high, raise the ATR stop.
        For shorts: if price makes new low, lower the ATR stop.
        """
        stop = self._stops.get(trade_id)
        if stop is None:
            return
        if stop.atr_value <= 0 or stop.entry_underlying <= 0:
            return

        if stop.direction == Direction.LONG:
            if stop.trailing_high is None or current_underlying > stop.trailing_high:
                stop.trailing_high = current_underlying
                new_stop = current_underlying - (stop.atr_multiplier * stop.atr_value)
                if new_stop > stop.atr_stop_price:
                    old_stop = stop.atr_stop_price
                    stop.atr_stop_price = new_stop
                    logger.debug(
                        f"Trailing stop raised: trade={trade_id} "
                        f"{old_stop:.2f} → {new_stop:.2f}"
                    )
        else:
            if stop.trailing_low is None or current_underlying < stop.trailing_low:
                stop.trailing_low = current_underlying
                new_stop = current_underlying + (stop.atr_multiplier * stop.atr_value)
                if new_stop < stop.atr_stop_price:
                    old_stop = stop.atr_stop_price
                    stop.atr_stop_price = new_stop
                    logger.debug(
                        f"Trailing stop lowered: trade={trade_id} "
                        f"{old_stop:.2f} → {new_stop:.2f}"
                    )

    def remove_stops(self, trade_id: int) -> None:
        """Remove stops for a closed trade."""
        if trade_id in self._stops:
            del self._stops[trade_id]
            logger.debug(f"Stops removed: trade={trade_id}")

    def get_stop(self, trade_id: int) -> Optional[ActiveStop]:
        """Get the active stop for a trade."""
        return self._stops.get(trade_id)

    @property
    def active_count(self) -> int:
        """Number of trades with active stops."""
        return len(self._stops)


# ---- Singleton ----
stop_manager = StopManager()
