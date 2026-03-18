from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from core.models import OptionQuote, Signal


@dataclass(frozen=True)
class ExecutionIntent:
    signal: Signal
    asset_class: str  # "stock" | "option"
    quantity: int
    current_price: Optional[float] = None
    option_quote: Optional[OptionQuote] = None
    risk_budget: Optional[float] = None
    ai_conviction: Optional[float] = None
    allocation_reason: str = ""
    leg: str = "entry_1"

    @property
    def ticker(self) -> str:
        return self.signal.ticker
