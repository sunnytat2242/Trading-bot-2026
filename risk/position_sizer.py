"""
Position sizing — formula-driven only (Rule 6, Fix #1).

contracts = floor(risk_budget / effective_stop_per_contract)
risk_budget = account_value * max_risk_pct
effective_stop = (entry_ask - exit_bid_at_stop_level) + spread_cost

Risk-per-trade comes from one of three sources, in this priority order:
  1. `max_risk_pct` argument passed by the caller (explicit override).
     `engine/scan_cycle.py` and `scripts/run_paper.py` resolve this from the
     active `OptionsModePolicy`, which sets the value per mode:
       - aggressive: cfg.options.aggressive_max_risk_per_trade_pct (0.02 default)
       - stable:     cfg.risk.max_risk_per_trade_pct (0.05 default)
  2. `risk_budget_override` argument (a fully-resolved USD budget, used by
     the portfolio constructor after sector and exposure caps have been
     applied). When set, max_risk_pct is bypassed entirely.
  3. Fallback: `settings.risk.max_risk_per_trade_pct` (0.05 default in
     `config/settings.base.yaml`). This is the caller-of-last-resort path
     for stocks and any non-options call sites.

Live values (2026-04-28):
  - settings.risk.max_risk_per_trade_pct      = 0.05  (5% — the YAML default)
  - aggressive_max_risk_per_trade_pct          = 0.02  (2% — paper aggressive)
  - stable mode reads settings.risk.max_risk_per_trade_pct directly = 0.05

The 5% YAML default is the system-wide ceiling; mode policies may tighten it
but never widen it above 0.05 without an explicit caller override.

The pre-2026-04-28 docstring claimed "1% per trade hard cap" — that was never
true in the live config. Updated as part of strategy-audit C2.

Spread cost is NEVER ignored.

Usage:
    from risk.position_sizer import calculate_position_size
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from config.settings import settings

logger = logging.getLogger(__name__)

# Options multiplier (1 contract = 100 shares)
OPTIONS_MULTIPLIER = 100

# Pyramiding allocation for stocks (must sum to 1.0 across all legs).
# Options enter the full position at once — no pyramiding.
# Unknown legs fall back to 1.0 (full budget) via dict.get default.
PYRAMID_ALLOCATION = {
    "entry_1": 0.50,  # stock pyramid leg 1
    "pyramid_2": 0.30,  # stock pyramid leg 2
    "pyramid_3": 0.20,  # stock pyramid leg 3
    "options_entry": 1.0,  # options: full budget, no pyramiding
    "stock_entry": 1.0,  # stock single-entry (non-pyramid path)
}


@dataclass
class PositionSizeResult:
    """Result of position sizing calculation."""

    contracts: int
    risk_per_contract: float
    total_risk: float
    risk_budget: float
    streak_multiplier: float
    drawdown_multiplier: float
    regime_multiplier: float
    mode_multiplier: float
    combined_multiplier: float
    vix_multiplier: float = 1.0  # 0.7 when VIX elevated, else 1.0
    confirmation_multiplier: float = 1.0  # 0.5/0.75 based on bars_since_event
    session_regime_multiplier: float = 1.0  # intraday session regime overlay
    lane_multiplier: float = 1.0  # entry-lane sizing reduction (e.g. HMC = 0.5)
    reason: str | None = None  # set when contracts=0
    minimum_contract_floor_used: bool = (
        False  # True when a 1-contract floor prevents a zero-size skip
    )
    streak_was_applied: bool = False  # True only when drawdown_multiplier >= 1.0 (streak is used);
    # False when drawdown is active (<1.0) or trading is paused (<=0) — in those cases
    # streak_multiplier stores the input value but contributed nothing to contract count.


def calculate_position_size(
    account_value: float,
    entry_price: float,
    stop_price: float,
    spread_cost: float,
    regime_multiplier: float,
    max_risk_pct: float | None = None,
    risk_budget_override: float | None = None,
    streak_multiplier: float = 1.0,
    drawdown_multiplier: float = 1.0,
    mode_multiplier: float = 1.0,
    leg: str = "entry_1",
    vix_multiplier: float = 1.0,
    confirmation_multiplier: float = 1.0,
    session_regime_multiplier: float = 1.0,
    lane_multiplier: float = 1.0,
    allow_minimum_one_contract: bool = False,
) -> PositionSizeResult:
    """
    Calculate number of option contracts for a trade.

    Args:
        account_value: Current account equity.
        entry_price: Option premium at entry (ask side).
        stop_price: Option premium at stop level (bid side estimate).
        spread_cost: Bid-ask spread cost per contract.
        regime_multiplier: From regime classifier (0.0 for crisis, 1.0 for trending).
        risk_budget_override: Explicit post-allocation USD risk budget. When
            provided, this bypasses the account_value × max_risk_pct budget
            calculation and uses the supplied budget directly.
        streak_multiplier: From RiskState.size_multiplier_streak.
        drawdown_multiplier: From drawdown_tracker.get_size_multiplier().
        leg: Position leg — "options_entry" (100%), "stock_entry" (100%),
             "entry_1" (50%), "pyramid_2" (30%), "pyramid_3" (20%).

    Returns:
        PositionSizeResult with contract count and breakdown.
    """
    # lane_multiplier is reduction-only (HMC = 0.5x by config). Clamp defensively
    # so an inverted/misconfigured value cannot increase position size. See HMC
    # rules doc I7.
    lane_multiplier = max(0.0, min(float(lane_multiplier), 1.0))

    # Risk budget: max_risk_pct of account.
    # Caller-supplied max_risk_pct wins; otherwise fall back to settings (5% default).
    # See module docstring for the resolution order and live values.
    resolved_max_risk_pct = (
        settings.risk.max_risk_per_trade_pct if max_risk_pct is None else max_risk_pct
    )
    full_risk_budget = account_value * resolved_max_risk_pct

    if risk_budget_override is not None:
        risk_budget = max(float(risk_budget_override), 0.0)
    else:
        # Apply pyramid allocation
        allocation = PYRAMID_ALLOCATION.get(leg, 1.0)
        risk_budget = full_risk_budget * allocation

    # Effective stop: how much we lose per contract if stopped out
    # Spread cost is NEVER ignored (Rule 6, Fix #1)
    effective_stop = abs(entry_price - stop_price) + spread_cost

    # Sanity checks
    if effective_stop <= 0:
        return PositionSizeResult(
            contracts=0,
            risk_per_contract=0,
            total_risk=0,
            risk_budget=risk_budget,
            streak_multiplier=streak_multiplier,
            drawdown_multiplier=drawdown_multiplier,
            regime_multiplier=regime_multiplier,
            mode_multiplier=mode_multiplier,
            combined_multiplier=0,
            reason="effective_stop <= 0 (stop too tight or invalid)",
        )

    if account_value <= 0:
        return PositionSizeResult(
            contracts=0,
            risk_per_contract=0,
            total_risk=0,
            risk_budget=0,
            streak_multiplier=streak_multiplier,
            drawdown_multiplier=drawdown_multiplier,
            regime_multiplier=regime_multiplier,
            mode_multiplier=mode_multiplier,
            combined_multiplier=0,
            reason="account_value <= 0",
        )

    # Risk per contract (options: multiply by 100)
    risk_per_contract = effective_stop * OPTIONS_MULTIPLIER

    # Raw contract count before multipliers
    raw_contracts = risk_budget / risk_per_contract

    # Combined multiplier: drawdown overrides streak when active (Rule 7).
    # vix_multiplier and confirmation_multiplier stack on top — they represent
    # independent risk dimensions (vol regime and timing confirmation).
    if drawdown_multiplier <= 0:
        combined = 0.0  # paused or stopped
        streak_applied = False
    elif drawdown_multiplier < 1.0:
        combined = drawdown_multiplier * regime_multiplier  # drawdown active, ignore streak
        streak_applied = False
    else:
        combined = streak_multiplier * regime_multiplier
        streak_applied = True
    combined *= mode_multiplier
    combined *= vix_multiplier
    combined *= confirmation_multiplier
    combined *= session_regime_multiplier
    combined *= lane_multiplier

    # Apply multiplier and floor
    floor_used = False
    final_contracts = max(0, math.floor(raw_contracts * combined))
    if (
        final_contracts == 0
        and allow_minimum_one_contract
        and combined > 0
        and raw_contracts >= 1.0
    ):
        final_contracts = 1
        floor_used = True

    total_risk = final_contracts * risk_per_contract

    result = PositionSizeResult(
        contracts=final_contracts,
        risk_per_contract=round(risk_per_contract, 2),
        total_risk=round(total_risk, 2),
        risk_budget=round(risk_budget, 2),
        streak_multiplier=streak_multiplier,
        drawdown_multiplier=drawdown_multiplier,
        regime_multiplier=regime_multiplier,
        mode_multiplier=mode_multiplier,
        combined_multiplier=round(combined, 4),
        vix_multiplier=vix_multiplier,
        confirmation_multiplier=confirmation_multiplier,
        session_regime_multiplier=session_regime_multiplier,
        lane_multiplier=lane_multiplier,
        minimum_contract_floor_used=floor_used,
        streak_was_applied=streak_applied,
    )

    if floor_used:
        result.reason = "minimum 1-contract floor applied after cascade penalties"
    elif final_contracts == 0 and combined > 0:
        result.reason = "risk_budget too small for 1 contract at this stop width"
    elif final_contracts == 0:
        result.reason = f"trading restricted (combined_multiplier={combined})"

    logger.debug(
        f"Position size: {final_contracts} contracts | "
        f"budget=${risk_budget:.0f} | risk/contract=${risk_per_contract:.2f} | "
        f"multiplier={combined:.2f} ({leg})"
    )

    return result


def calculate_credit_spread_size(
    account_value: float,
    spread_width: float,
    net_credit_per_spread: float,
    regime_multiplier: float,
    max_risk_pct: float | None = None,
    risk_budget_override: float | None = None,
    streak_multiplier: float = 1.0,
    drawdown_multiplier: float = 1.0,
    mode_multiplier: float = 1.0,
    vix_multiplier: float = 1.0,
    confirmation_multiplier: float = 1.0,
    session_regime_multiplier: float = 1.0,
) -> PositionSizeResult:
    """
    Size a credit spread.

    Max risk per spread = (spread_width - net_credit_per_spread) × OPTIONS_MULTIPLIER.
    If the spread moves to full width at expiry, that is the maximum loss.
    """
    resolved_max_risk_pct = (
        settings.risk.max_risk_per_trade_pct if max_risk_pct is None else max_risk_pct
    )
    full_risk_budget = account_value * resolved_max_risk_pct

    if risk_budget_override is not None:
        risk_budget = max(float(risk_budget_override), 0.0)
    else:
        risk_budget = full_risk_budget

    max_risk_per_spread = (spread_width - net_credit_per_spread) * OPTIONS_MULTIPLIER

    if max_risk_per_spread <= 0:
        return PositionSizeResult(
            contracts=0,
            risk_per_contract=0,
            total_risk=0,
            risk_budget=risk_budget,
            streak_multiplier=streak_multiplier,
            drawdown_multiplier=drawdown_multiplier,
            regime_multiplier=regime_multiplier,
            mode_multiplier=mode_multiplier,
            combined_multiplier=0,
            reason="credit spread max risk <= 0 (net credit >= spread width)",
        )

    if account_value <= 0:
        return PositionSizeResult(
            contracts=0,
            risk_per_contract=0,
            total_risk=0,
            risk_budget=0,
            streak_multiplier=streak_multiplier,
            drawdown_multiplier=drawdown_multiplier,
            regime_multiplier=regime_multiplier,
            mode_multiplier=mode_multiplier,
            combined_multiplier=0,
            reason="account_value <= 0",
        )

    risk_per_contract = max_risk_per_spread
    raw_contracts = risk_budget / risk_per_contract

    if drawdown_multiplier <= 0:
        combined = 0.0
        streak_applied = False
    elif drawdown_multiplier < 1.0:
        combined = drawdown_multiplier * regime_multiplier
        streak_applied = False
    else:
        combined = streak_multiplier * regime_multiplier
        streak_applied = True
    combined *= mode_multiplier
    combined *= vix_multiplier
    combined *= confirmation_multiplier
    combined *= session_regime_multiplier

    final_contracts = max(0, math.floor(raw_contracts * combined))
    total_risk = final_contracts * risk_per_contract

    result = PositionSizeResult(
        contracts=final_contracts,
        risk_per_contract=round(risk_per_contract, 2),
        total_risk=round(total_risk, 2),
        risk_budget=round(risk_budget, 2),
        streak_multiplier=streak_multiplier,
        drawdown_multiplier=drawdown_multiplier,
        regime_multiplier=regime_multiplier,
        mode_multiplier=mode_multiplier,
        combined_multiplier=round(combined, 4),
        vix_multiplier=vix_multiplier,
        confirmation_multiplier=confirmation_multiplier,
        session_regime_multiplier=session_regime_multiplier,
        streak_was_applied=streak_applied,
    )

    if final_contracts == 0 and combined > 0:
        result.reason = "risk_budget too small for 1 spread at this width"
    elif final_contracts == 0:
        result.reason = f"trading restricted (combined_multiplier={combined})"

    logger.debug(
        f"Credit spread size: {final_contracts} spreads | "
        f"width={spread_width:.2f} net_credit={net_credit_per_spread:.2f} "
        f"max_risk/spread=${risk_per_contract:.2f} | budget=${risk_budget:.0f} | "
        f"multiplier={combined:.2f}"
    )

    return result


def max_premium_check(
    contracts: int,
    entry_price: float,
    account_value: float,
) -> tuple[bool, str]:
    """
    Verify total premium at risk doesn't exceed max_premium_at_risk_pct.

    Returns (passes, reason).

    Production premium-cap ownership
    ---------------------------------
    This function is the per-trade premium gate used by scan_cycle immediately
    after sizing. It checks whether the *single trade* fits within the cap.

    Cycle-level headroom (preventing the sum of all trades in one scan from
    exceeding the cap) is enforced inline in scan_cycle via
    ``cycle_option_premium_reserved``. That counter is separate from this check
    and is not the responsibility of position_sizer.
    """
    total_premium = contracts * entry_price * OPTIONS_MULTIPLIER
    max_allowed = account_value * settings.risk.max_premium_at_risk_pct

    if total_premium > max_allowed:
        return False, (
            f"total premium ${total_premium:.0f} exceeds "
            f"{settings.risk.max_premium_at_risk_pct:.0%} cap (${max_allowed:.0f})"
        )
    return True, "ok"
