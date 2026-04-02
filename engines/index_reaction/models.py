from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True, slots=True)
class PriceZone:
    level: float
    strength: float
    score: float
    hit_count: int
    kind: str
    dominant_bias: str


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
    bullish_flow_count: int = 0
    bearish_flow_count: int = 0
    mixed_flow_count: int = 0
    context_only_flow_count: int = 0
    likely_closing_flow_count: int = 0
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
