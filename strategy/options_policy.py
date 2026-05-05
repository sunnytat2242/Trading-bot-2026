"""
Options mode policy resolver.

Owns the options-only mode tables that downstream runtime paths consume.
Stocks flow must never depend on this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from config.settings import settings

if TYPE_CHECKING:
    from config.settings import Settings


@dataclass(frozen=True)
class OptionsModePolicy:
    mode_name: str
    max_risk_per_trade_pct: float
    force_market_entry: bool
    max_open_positions: int
    max_per_sector: int
    portfolio_beta_cap: float
    min_dte: int
    max_dte: int
    preferred_dte_min: int
    preferred_dte_max: int
    delta_min: float
    delta_max: float
    target_delta: float
    max_spread_pct: float
    max_spread_abs_floor: float
    max_spread_abs_mid_multiplier: float
    min_open_interest: int
    min_daily_volume: int
    min_confirming_indicators: int
    min_ai_conviction: int
    min_underlying_price: float
    min_underlying_adv20: float
    max_strike_distance_pct: float
    strike_distance_weight: float
    dte_weight: float
    delta_weight: float
    spread_pct_weight: float
    volume_penalty_no_print: float
    position_size_multiplier: float
    min_remaining_dte_exit: int
    # Profit ladder exits
    early_profit_protect_gain_pct: float
    early_profit_floor_exit_pct: float
    fresh_trade_early_profit_floor_exit_pct: float
    low_dte_early_profit_floor_exit_pct: float
    fresh_trade_first_profit_trim_gain_pct: float
    first_profit_trim_gain_pct: float
    first_profit_trim_fraction: float
    second_profit_trim_gain_pct: float
    second_profit_trim_fraction: float
    final_profit_exit_gain_pct: float
    post_trim_giveback_exit_pct: float
    low_dte_post_trim_giveback_exit_pct: float
    # Time stop: exit if not up time_stop_min_gain_pct after time_stop_days
    time_stop_days: int
    time_stop_min_gain_pct: float
    # DTE-tiered premium decay stops
    decay_stop_short_dte_pct: float  # DTE <= 14
    decay_stop_mid_dte_pct: float  # DTE 15-30
    # ---- Reversal / counter-trend trade parameters ----
    # When DirectionDecision.is_reversal is True, these override the normal
    # sizing, DTE window, and exit thresholds for that trade.
    reversal_enabled: bool = True
    reversal_position_size_multiplier: float = 0.40
    reversal_min_dte: int = 5
    reversal_max_dte: int = 14
    reversal_max_concurrent: int = 1
    # Split-runner giveback: when post_trim_giveback would fire, exit half
    # the remainder instead and trail the other half on a wider giveback.
    # Counter-factual analysis on 40 days of paper trades (2026-03 → 2026-05)
    # showed 73% (8 of 11) post_trim_giveback exits were worth more 5 trading
    # days later — median +14.3pp left on the table. Index ETFs and low-DTE
    # contracts mean-revert too fast to runner; they keep full-exit.
    # Disabled by default; flip on after [post_exit_pnl_review] telemetry
    # confirms the pattern persists in the current market regime.
    runner_giveback_split_enabled: bool = False
    runner_giveback_runner_fraction: float = 0.50  # half of remainder stays on
    runner_giveback_trail_pct: float = 0.25  # peak−current >= 25% on the runner → exit
    runner_giveback_index_etfs_full_exit: bool = True  # SPY/QQQ/IWM keep full-exit


def resolve_options_policy(
    mode: str | None = None,
    settings_obj: Settings | None = None,
) -> OptionsModePolicy:
    """
    Resolve the current options-mode policy.

    Returns the current policy table for an options mode.
    """
    cfg = settings_obj or settings
    resolved_mode = mode or cfg.options.options_mode

    if resolved_mode == "aggressive":
        return OptionsModePolicy(
            mode_name="aggressive",
            max_risk_per_trade_pct=cfg.options.aggressive_max_risk_per_trade_pct,
            force_market_entry=False,
            max_open_positions=8,
            max_per_sector=2,
            portfolio_beta_cap=5.0,
            min_dte=14,  # optimised: 14 beats 10 and 21
            max_dte=45,
            preferred_dte_min=14,
            preferred_dte_max=30,
            delta_min=0.25,
            delta_max=0.70,
            target_delta=0.45,
            max_spread_pct=0.10,
            max_spread_abs_floor=0.25,
            max_spread_abs_mid_multiplier=0.08,
            min_open_interest=250,
            min_daily_volume=50,
            min_confirming_indicators=1,
            min_ai_conviction=35,
            min_underlying_price=15.0,
            min_underlying_adv20=50_000_000.0,
            max_strike_distance_pct=0.15,
            strike_distance_weight=100,
            dte_weight=1.0,
            delta_weight=10,
            spread_pct_weight=10,
            volume_penalty_no_print=2.0,
            position_size_multiplier=1.0,
            min_remaining_dte_exit=5,
            # Profit ladder: arm winner protection earlier, especially for fresh trades.
            early_profit_protect_gain_pct=0.10,
            early_profit_floor_exit_pct=0.00,
            fresh_trade_early_profit_floor_exit_pct=0.02,
            low_dte_early_profit_floor_exit_pct=0.05,
            fresh_trade_first_profit_trim_gain_pct=0.15,
            first_profit_trim_gain_pct=0.20,  # carry trades trim earlier than the old +30%
            first_profit_trim_fraction=0.25,
            second_profit_trim_gain_pct=0.60,  # +60% → trim another 25%
            second_profit_trim_fraction=0.25,
            # Hard ceiling on per-trade gain. Counter-factual analysis on 40
            # days of paper exits: this trigger fired exactly once (SOXL #16),
            # capping a contract that ran to +703% by expiry. Raised from 1.00
            # to 2.50 so genuine fat tails can run; the giveback rule keeps
            # most exits well below this anyway.
            final_profit_exit_gain_pct=2.50,
            post_trim_giveback_exit_pct=0.12,
            low_dte_post_trim_giveback_exit_pct=0.06,
            # Time stop: kill theta bleeders after 10 days if < +10%
            time_stop_days=10,  # optimised: 10 > 7 > 5
            time_stop_min_gain_pct=0.10,
            # DTE-tiered premium decay stops
            decay_stop_short_dte_pct=0.20,  # DTE <= 14 (tight: less room)
            decay_stop_mid_dte_pct=0.35,  # DTE 15-30
        )

    if resolved_mode == "stable":
        return OptionsModePolicy(
            mode_name="stable",
            max_risk_per_trade_pct=cfg.risk.max_risk_per_trade_pct,
            force_market_entry=False,
            max_open_positions=cfg.risk.max_open_positions,
            max_per_sector=cfg.risk.max_per_sector,
            portfolio_beta_cap=cfg.risk.portfolio_beta_cap,
            min_dte=14,
            max_dte=30,
            preferred_dte_min=18,
            preferred_dte_max=28,
            delta_min=0.30,
            delta_max=0.45,
            target_delta=0.35,
            max_spread_pct=0.08,
            max_spread_abs_floor=0.12,
            max_spread_abs_mid_multiplier=0.04,
            min_open_interest=1000,
            min_daily_volume=250,
            min_confirming_indicators=3,
            min_ai_conviction=65,
            min_underlying_price=20.0,
            min_underlying_adv20=100_000_000.0,
            max_strike_distance_pct=0.07,
            strike_distance_weight=120,
            dte_weight=1.5,
            delta_weight=12,
            spread_pct_weight=16,
            volume_penalty_no_print=4.0,
            position_size_multiplier=0.85,
            min_remaining_dte_exit=7,
            early_profit_protect_gain_pct=0.10,
            early_profit_floor_exit_pct=0.00,
            fresh_trade_early_profit_floor_exit_pct=0.02,
            low_dte_early_profit_floor_exit_pct=0.05,
            fresh_trade_first_profit_trim_gain_pct=0.15,
            first_profit_trim_gain_pct=0.20,
            first_profit_trim_fraction=0.25,
            second_profit_trim_gain_pct=0.50,
            second_profit_trim_fraction=0.50,
            # See aggressive-mode comment above. Stable mode keeps the same
            # 2.50 ceiling — the cap is a sanity stop, not a target.
            final_profit_exit_gain_pct=2.50,
            post_trim_giveback_exit_pct=0.12,
            low_dte_post_trim_giveback_exit_pct=0.08,
            time_stop_days=14,
            time_stop_min_gain_pct=0.10,
            decay_stop_short_dte_pct=0.25,
            decay_stop_mid_dte_pct=0.40,
            # Reversal trades disabled in stable mode — too risky for conservative sizing.
            reversal_enabled=False,
        )

    raise ValueError(f"Unknown options mode: {resolved_mode}")


def is_aggressive_paper_options_mode(
    settings_obj: Settings | None = None,
) -> bool:
    """Return True when the active lane is paper + aggressive options."""
    cfg = settings_obj or settings
    if not cfg.is_paper or cfg.trade_mode != "options":
        return False
    return resolve_options_policy(settings_obj=cfg).mode_name == "aggressive"
