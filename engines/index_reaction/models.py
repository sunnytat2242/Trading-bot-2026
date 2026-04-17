from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass(frozen=True, slots=True)
class PriceZone:
    level: float
    strength: float
    score: float
    hit_count: int
    kind: str
    dominant_bias: str


@dataclass(frozen=True, slots=True)
class InterestLevel:
    symbol: str
    level_price: float
    expiry_bucket: str
    source_mix: tuple[str, ...] = field(default_factory=tuple)
    importance_score: float = 0.0
    total_premium: float = 0.0
    call_premium: float = 0.0
    put_premium: float = 0.0
    volume: int = 0
    open_interest: int = 0
    volume_oi_ratio: float | None = None
    recency_minutes: float | None = None
    distance_from_spot_pct: float | None = None
    row_count: int = 0
    distinct_expiry_count: int = 0
    off_hours_contribution: float = 0.0
    dark_pool_contribution: float = 0.0
    spx_context_reinforcement: float = 0.0


@dataclass(frozen=True, slots=True)
class SessionPositioningSnapshot:
    symbol: str
    created_at: datetime
    valid_until: datetime
    state: str
    confidence: float
    pressure_score: float
    bullish_flow_score: float
    bearish_flow_score: float
    support_zones: tuple[PriceZone, ...] = field(default_factory=tuple)
    resistance_zones: tuple[PriceZone, ...] = field(default_factory=tuple)
    market_tide_bias: str = "unavailable"
    expiration_profile: dict[str, int] = field(default_factory=dict)
    source_flow_count: int = 0
    source_rows_considered: int = 0
    invalid_strike_flow_count: int = 0
    low_score_flow_count: int = 0
    actionable_flow_count: int = 0
    inferred_actionable_flow_count: int = 0
    bullish_flow_count: int = 0
    bearish_flow_count: int = 0
    mixed_flow_count: int = 0
    context_only_flow_count: int = 0
    likely_closing_flow_count: int = 0
    directional_confidence_profile: dict[str, int] = field(default_factory=dict)
    opening_confidence_profile: dict[str, int] = field(default_factory=dict)
    usage_mode_profile: dict[str, int] = field(default_factory=dict)
    actionability_blocker_profile: dict[str, int] = field(default_factory=dict)
    invalidation_reason: str = ""


@dataclass(frozen=True, slots=True)
class GammaRegimeSnapshot:
    symbol: str
    as_of: datetime
    flip_level: float
    price: float
    distance_from_flip_pct: float
    gex_sign: str
    gex_magnitude: float
    nearest_wall: float | None = None
    nearest_wall_distance_pct: float | None = None
    regime: str = "unavailable"
    confidence: float = 0.0
    provider: str = "none"


@dataclass(frozen=True, slots=True)
class IndexEntryDecision:
    symbol: str
    decision: str
    reason: str
    option_type: str
    reference_level: float
    snapshot_state: str
    gamma_regime: str
    confidence: float


@dataclass(frozen=True, slots=True)
class IndexRangeEstimate:
    symbol: str
    as_of: datetime
    price: float
    lower_bound: float
    upper_bound: float
    midpoint: float
    downside_buffer: float
    upside_buffer: float
    directional_bias: str
    confidence: float
    support_reference: float | None = None
    resistance_reference: float | None = None
    gamma_regime: str = "unavailable"
    reasons: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class IndexIronCorridorPlan:
    underlying_symbol: str
    execution_symbol: str
    as_of: datetime
    expiry: date
    price: float
    lower_bound: float
    upper_bound: float
    midpoint: float
    directional_bias: str
    confidence: float
    wing_width_points: float
    target_credit_floor: float
    support_reference: float | None = None
    resistance_reference: float | None = None
    gamma_regime: str = "unavailable"
    reasons: tuple[str, ...] = field(default_factory=tuple)
