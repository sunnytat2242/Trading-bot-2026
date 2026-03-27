from __future__ import annotations

from dataclasses import dataclass

from core.models import OptionExposure, OptionQuote, PortfolioGreekSnapshot, Signal


@dataclass(frozen=True)
class ExecutionIntent:
    signal: Signal
    asset_class: str  # "stock" | "option"
    quantity: int
    current_price: float | None = None
    option_quote: OptionQuote | None = None
    risk_budget: float | None = None
    ai_conviction: float | None = None
    allocation_reason: str = ""
    leg: str = "entry_1"
    portfolio_greek_snapshot: PortfolioGreekSnapshot | None = None
    candidate_option_exposure: OptionExposure | None = None
    post_trade_portfolio_greek_snapshot: PortfolioGreekSnapshot | None = None

    @property
    def ticker(self) -> str:
        return self.signal.ticker
