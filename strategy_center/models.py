from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from core.models import OptionType
from data.brokers.base import OptionContract, OptionSnapshot

from .templates import StrategyTemplateId


class DirectionalFamily(str, Enum):
    """Directional label kept for replay-era research records."""

    BULLISH = "bullish_family"
    BEARISH = "bearish_family"
    NEUTRAL = "neutral_family"


class LegSide(str, Enum):
    LONG = "long"
    SHORT = "short"


class PricingBasis(str, Enum):
    MID = "mid"
    NATURAL_SIDE = "natural_side"


class ProjectedPnlMethod(str, Enum):
    HALF_IMPLIED_MOVE_MID_MARK = "half_implied_move_mid_mark"


class LegRole(str, Enum):
    LONG_CALL = "long_call"
    SHORT_CALL = "short_call"
    LONG_PUT = "long_put"
    SHORT_PUT = "short_put"


@dataclass(frozen=True)
class UnderlyingCandidate:
    directional_family: DirectionalFamily
    pass_id: str
    ticker: str
    underlying_price: float
    setup_score: float
    setup_reasons: tuple[str, ...] = field(default_factory=tuple)
    regime_metadata: Mapping[str, Any] = field(default_factory=dict)
    event_metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StructureLeg:
    snapshot: OptionSnapshot
    option_type: OptionType
    role: LegRole
    side: LegSide
    quantity_ratio: int = 1
    pricing_basis: PricingBasis = PricingBasis.MID
    quote_timestamp: datetime | None = None
    quote_age_seconds: float | None = None

    @property
    def contract(self) -> OptionContract:
        return self.snapshot.contract


@dataclass(frozen=True)
class StructureCandidate:
    template_id: StrategyTemplateId
    underlying_candidate: UnderlyingCandidate
    legs: tuple[StructureLeg, ...]
    structure_pricing_basis: PricingBasis
    net_debit: float | None = None
    net_credit: float | None = None
    max_loss: float | None = None
    max_profit: float | None = None
    breakevens: tuple[float, ...] = field(default_factory=tuple)
    capital_at_risk: float = 0.0
    aggregated_greeks: Mapping[str, float] = field(default_factory=dict)
    quote_freshness_summary: str = ""
    structure_metrics: Mapping[str, Any] = field(default_factory=dict)
    estimated_slippage_dollars: float = 0.0
    execution_realism_note: str = ""


@dataclass(frozen=True)
class RankedOpportunity:
    structure_candidate: StructureCandidate
    raw_quality_score: float
    rank_score: float
    normalized_score_per_dollar_at_risk: float
    projected_pnl_at_profile_horizon: float
    projected_pnl_method: ProjectedPnlMethod
    explanation_factors: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)
