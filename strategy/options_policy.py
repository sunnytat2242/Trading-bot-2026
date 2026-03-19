"""
Options mode policy resolver.

Step 1 goal:
- centralize options-mode defaults behind a typed policy object
- preserve current runtime behavior for the default aggressive mode
- avoid touching the stock flow
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, TYPE_CHECKING

from config.settings import settings

if TYPE_CHECKING:
    from config.settings import Settings


@dataclass(frozen=True)
class OptionsModePolicy:
    mode_name: str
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
    max_strike_distance_pct: float


def resolve_options_policy(
    mode: Optional[str] = None,
    settings_obj: Optional["Settings"] = None,
) -> OptionsModePolicy:
    """
    Resolve the current options-mode policy.

    Phase 1 behavior:
    - default aggressive mode reproduces today's live options defaults
    - stable mode is defined but not wired into runtime behavior yet
    """
    cfg = settings_obj or settings
    resolved_mode = mode or cfg.options.options_mode

    if resolved_mode == "aggressive":
        return OptionsModePolicy(
            mode_name="aggressive",
            min_dte=cfg.options.min_dte,
            max_dte=45,
            preferred_dte_min=cfg.options.preferred_dte_min,
            preferred_dte_max=cfg.options.preferred_dte_max,
            delta_min=cfg.options.delta_min,
            delta_max=cfg.options.delta_max,
            target_delta=round((cfg.options.delta_min + cfg.options.delta_max) / 2, 2),
            max_spread_pct=cfg.options.max_spread_pct,
            max_spread_abs_floor=cfg.options.max_spread_abs,
            max_spread_abs_mid_multiplier=0.05,
            min_open_interest=cfg.options.min_open_interest,
            min_daily_volume=cfg.options.min_daily_volume,
            min_confirming_indicators=cfg.signals.min_confirming_indicators,
            min_ai_conviction=50,
            max_strike_distance_pct=0.10,
        )

    if resolved_mode == "stable":
        return OptionsModePolicy(
            mode_name="stable",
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
            max_strike_distance_pct=0.07,
        )

    raise ValueError(f"Unknown options mode: {resolved_mode}")
