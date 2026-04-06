"""Minimal strategy-center replay utilities.

The original strategy-center build path was discontinued and removed.
This package is intentionally kept only for replay-oriented utilities and the
typed objects those utilities consume.
"""

from .models import (
    DirectionalFamily,
    LegRole,
    LegSide,
    PricingBasis,
    ProjectedPnlMethod,
    RankedOpportunity,
    StructureCandidate,
    StructureLeg,
    UnderlyingCandidate,
)
from .replay import (
    ReplayPricingContext,
    ReplayStatus,
    ReplayTradeResult,
    build_snapshot_lookup,
    replay_ranked_opportunity,
    replay_structure_candidate,
)
from .templates import StrategyTemplateId

ARCHIVED = True
SUPPORTED_USE_CASES = ("replay",)

__all__ = [
    "ARCHIVED",
    "DirectionalFamily",
    "LegRole",
    "LegSide",
    "PricingBasis",
    "ProjectedPnlMethod",
    "RankedOpportunity",
    "ReplayPricingContext",
    "ReplayStatus",
    "ReplayTradeResult",
    "StrategyTemplateId",
    "StructureCandidate",
    "StructureLeg",
    "SUPPORTED_USE_CASES",
    "UnderlyingCandidate",
    "build_snapshot_lookup",
    "replay_ranked_opportunity",
    "replay_structure_candidate",
]
