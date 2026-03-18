"""
Pyramiding manager — Minervini 50/30/20 with constant risk (Rule 6).

Initial: 50% of planned position
Add 30%: price confirms, moves 2.5% in favor
Add 20%: momentum continues, moves 5.0% in favor

Total risk stays constant — stop tightens as tranches added.

Usage:
    from execution.pyramid_manager import pyramid_manager
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Optional

from risk.position_sizer import PYRAMID_ALLOCATION

logger = logging.getLogger(__name__)


@dataclass
class PyramidState:
    """Tracks the pyramiding state for a single trade."""
    trade_id: int
    ticker: str
    direction: str              # "LONG" or "SHORT"
    entry_price: float          # underlying price at initial entry
    total_planned_contracts: int
    leg_1_contracts: int
    leg_2_contracts: int
    leg_2_filled: bool
    leg_3_contracts: int
    leg_3_filled: bool
    add_1_trigger_pct: float    # default 0.025 (2.5%)
    add_2_trigger_pct: float    # default 0.05 (5.0%)


class PyramidManager:
    """
    Manages pyramiding (scaling into positions) using the Minervini
    50/30/20 allocation model.

    After the initial entry (leg 1 = 50% of planned size), the manager
    tracks the underlying price and triggers add-on orders when the
    price moves favorably by predefined percentages.

    Leg allocations come from risk.position_sizer.PYRAMID_ALLOCATION:
        entry_1:   50%
        pyramid_2: 30%
        pyramid_3: 20%
    """

    def __init__(self) -> None:
        self._active: dict[int, PyramidState] = {}  # trade_id -> state

    def start_pyramid(
        self,
        trade_id: int,
        ticker: str,
        direction: str,
        entry_price: float,
        total_contracts: int,
        add_1_trigger_pct: float = 0.025,
        add_2_trigger_pct: float = 0.05,
    ) -> PyramidState:
        """
        Initialize pyramid tracking after leg 1 fills.

        Computes contract counts for each leg based on PYRAMID_ALLOCATION
        ratios. Uses floor rounding; any remainder goes to leg 1.

        Args:
            trade_id: Database trade ID for this position.
            ticker: Underlying ticker symbol.
            direction: "LONG" or "SHORT".
            entry_price: Underlying price at time of initial entry.
            total_contracts: Total planned contracts for the full position.
            add_1_trigger_pct: Price move % for leg 2 trigger (default 2.5%).
            add_2_trigger_pct: Price move % for leg 3 trigger (default 5.0%).

        Returns:
            The initialized PyramidState.
        """
        if trade_id in self._active:
            logger.warning(
                f"Pyramid already active for trade_id={trade_id} ({ticker}). "
                f"Replacing with new state."
            )

        # Compute contracts per leg
        leg_2_contracts = math.floor(
            total_contracts * PYRAMID_ALLOCATION.get("pyramid_2", 0.30)
        )
        leg_3_contracts = math.floor(
            total_contracts * PYRAMID_ALLOCATION.get("pyramid_3", 0.20)
        )
        # Leg 1 gets the remainder (at least 50%, possibly more due to rounding)
        leg_1_contracts = total_contracts - leg_2_contracts - leg_3_contracts

        state = PyramidState(
            trade_id=trade_id,
            ticker=ticker,
            direction=direction.upper(),
            entry_price=entry_price,
            total_planned_contracts=total_contracts,
            leg_1_contracts=leg_1_contracts,
            leg_2_contracts=leg_2_contracts,
            leg_3_contracts=leg_3_contracts,
            leg_2_filled=False,
            leg_3_filled=False,
            add_1_trigger_pct=add_1_trigger_pct,
            add_2_trigger_pct=add_2_trigger_pct,
        )

        self._active[trade_id] = state

        logger.info(
            f"Pyramid started: trade_id={trade_id} {ticker} {direction} "
            f"@ {entry_price:.2f} | legs: {leg_1_contracts}/{leg_2_contracts}/"
            f"{leg_3_contracts} (total={total_contracts}) | "
            f"triggers: +{add_1_trigger_pct:.1%} / +{add_2_trigger_pct:.1%}"
        )

        return state

    def check_add_triggers(
        self,
        trade_id: int,
        current_underlying_price: float,
    ) -> Optional[str]:
        """
        Check if pyramid add conditions are met.

        Evaluates whether the underlying has moved enough in the favorable
        direction to trigger adding the next pyramid leg.

        Args:
            trade_id: The trade to check.
            current_underlying_price: Current price of the underlying.

        Returns:
            "pyramid_2" if leg 2 should be added,
            "pyramid_3" if leg 3 should be added,
            or None if no trigger conditions are met.
        """
        state = self._active.get(trade_id)
        if state is None:
            logger.debug(f"check_add_triggers: trade_id={trade_id} not tracked")
            return None

        entry = state.entry_price
        if entry <= 0:
            logger.warning(
                f"Invalid entry_price={entry} for trade_id={trade_id}"
            )
            return None

        # Calculate price move percentage
        # Round to 8 decimal places to avoid IEEE 754 boundary errors
        # (e.g. 210 * 1.025 = 215.24999... → move_pct = 0.024999... misses >= 0.025)
        if state.direction == "LONG":
            move_pct = round((current_underlying_price - entry) / entry, 8)
        else:
            # SHORT: favorable move is price going down
            move_pct = round((entry - current_underlying_price) / entry, 8)

        # Check leg 3 first (higher threshold), then leg 2
        # This prevents triggering leg 2 when leg 3 is also ready
        if (
            not state.leg_3_filled
            and state.leg_2_filled
            and state.leg_3_contracts > 0
            and move_pct >= state.add_2_trigger_pct
        ):
            logger.info(
                f"Pyramid leg 3 triggered: trade_id={trade_id} {state.ticker} "
                f"move={move_pct:.2%} >= {state.add_2_trigger_pct:.2%} | "
                f"{state.leg_3_contracts} contracts"
            )
            return "pyramid_3"

        if (
            not state.leg_2_filled
            and state.leg_2_contracts > 0
            and move_pct >= state.add_1_trigger_pct
        ):
            logger.info(
                f"Pyramid leg 2 triggered: trade_id={trade_id} {state.ticker} "
                f"move={move_pct:.2%} >= {state.add_1_trigger_pct:.2%} | "
                f"{state.leg_2_contracts} contracts"
            )
            return "pyramid_2"

        return None

    def mark_filled(self, trade_id: int, leg: str) -> None:
        """
        Mark a pyramid leg as filled after order execution.

        Args:
            trade_id: The trade to update.
            leg: "pyramid_2" or "pyramid_3".

        Raises:
            ValueError: If leg is not a valid pyramid leg name.
        """
        state = self._active.get(trade_id)
        if state is None:
            logger.warning(
                f"mark_filled: trade_id={trade_id} not tracked"
            )
            return

        if leg == "pyramid_2":
            state.leg_2_filled = True
            logger.info(
                f"Pyramid leg 2 filled: trade_id={trade_id} {state.ticker} "
                f"({state.leg_2_contracts} contracts)"
            )
        elif leg == "pyramid_3":
            state.leg_3_filled = True
            logger.info(
                f"Pyramid leg 3 filled: trade_id={trade_id} {state.ticker} "
                f"({state.leg_3_contracts} contracts)"
            )
        else:
            logger.error(
                f"mark_filled: invalid leg '{leg}' for trade_id={trade_id}. "
                f"Expected 'pyramid_2' or 'pyramid_3'."
            )

    def remove(self, trade_id: int) -> None:
        """
        Remove pyramid tracking when a trade closes.

        Args:
            trade_id: The trade to remove.
        """
        state = self._active.pop(trade_id, None)
        if state:
            filled_legs = 1  # leg 1 always filled
            if state.leg_2_filled:
                filled_legs += 1
            if state.leg_3_filled:
                filled_legs += 1
            total_filled = (
                state.leg_1_contracts
                + (state.leg_2_contracts if state.leg_2_filled else 0)
                + (state.leg_3_contracts if state.leg_3_filled else 0)
            )
            logger.info(
                f"Pyramid removed: trade_id={trade_id} {state.ticker} "
                f"{filled_legs}/3 legs filled, "
                f"{total_filled}/{state.total_planned_contracts} contracts"
            )
        else:
            logger.debug(f"Pyramid remove: trade_id={trade_id} was not tracked")

    def get_state(self, trade_id: int) -> Optional[PyramidState]:
        """Get the current pyramid state for a trade, or None."""
        return self._active.get(trade_id)

    def get_contracts_for_leg(self, trade_id: int, leg: str) -> int:
        """
        Get the number of contracts planned for a specific leg.

        Args:
            trade_id: The trade to query.
            leg: "entry_1", "pyramid_2", or "pyramid_3".

        Returns:
            Number of contracts for the leg, or 0 if not tracked.
        """
        state = self._active.get(trade_id)
        if state is None:
            return 0

        if leg == "entry_1":
            return state.leg_1_contracts
        elif leg == "pyramid_2":
            return state.leg_2_contracts
        elif leg == "pyramid_3":
            return state.leg_3_contracts
        else:
            logger.warning(f"get_contracts_for_leg: invalid leg '{leg}'")
            return 0

    def is_fully_filled(self, trade_id: int) -> bool:
        """Check if all pyramid legs have been filled."""
        state = self._active.get(trade_id)
        if state is None:
            return False

        # If no contracts planned for a leg, consider it "filled"
        leg_2_done = state.leg_2_filled or state.leg_2_contracts == 0
        leg_3_done = state.leg_3_filled or state.leg_3_contracts == 0
        return leg_2_done and leg_3_done

    @property
    def active_count(self) -> int:
        """Number of trades with active pyramid tracking."""
        return len(self._active)

    @property
    def active_trade_ids(self) -> list[int]:
        """List of trade IDs with active pyramid tracking."""
        return list(self._active.keys())


# ---- Singleton ----
pyramid_manager = PyramidManager()
