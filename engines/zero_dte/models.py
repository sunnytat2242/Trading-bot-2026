from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class DayType(str, Enum):
    NEUTRAL_BALANCED = "neutral_balanced"
    DIRECTIONAL_BULLISH = "directional_bullish"
    DIRECTIONAL_BEARISH = "directional_bearish"
    HIGH_EVENT_RISK = "high_event_risk"
    NO_TRADE = "no_trade"


class StrategyType(str, Enum):
    IRON_CONDOR_0DTE = "iron_condor_0dte"
    PUT_CREDIT_SPREAD_0DTE = "put_credit_spread_0dte"
    CALL_CREDIT_SPREAD_0DTE = "call_credit_spread_0dte"
    NO_TRADE = "no_trade"


class SessionPhase(str, Enum):
    OPENING_OBSERVATION = "opening_observation"
    PRIMARY_ENTRY_WINDOW = "primary_entry_window"
    SECONDARY_ENTRY_WINDOW = "secondary_entry_window"
    MANAGEMENT_WINDOW = "management_window"
    REDUCTION_WINDOW = "reduction_window"
    FORCE_FLAT_WINDOW = "force_flat_window"
    CLOSED_FOR_NEW_ENTRIES = "closed_for_new_entries"


class RiskSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    HARD_STOP = "hard_stop"


class PositionStatus(str, Enum):
    PENDING = "pending"
    OPEN = "open"
    CLOSING = "closing"
    CLOSED = "closed"
    REJECTED = "rejected"
    BROKEN = "broken"


class ExitAction(str, Enum):
    HOLD = "hold"
    TAKE_PROFIT = "take_profit"
    STOP_OUT = "stop_out"
    FORCE_FLAT = "force_flat"
    REDUCE = "reduce"


class MarketSnapshot(BaseModel):
    symbol: str
    timestamp: datetime
    price: float = Field(gt=0)
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    vwap: float | None = Field(default=None, gt=0)
    vix: float | None = Field(default=None, gt=0)
    vix1d: float | None = Field(default=None, gt=0)
    event_day: bool = False
    stale: bool = False

    @model_validator(mode="after")
    def validate_range(self) -> "MarketSnapshot":
        if self.low > self.high:
            raise ValueError("low cannot exceed high")
        return self


class MarketContext(BaseModel):
    day_type: DayType
    confidence: float = Field(ge=0.0, le=1.0)
    recommended_strategies: list[StrategyType] = Field(default_factory=list)
    risk_mode: str
    reason_codes: list[str] = Field(default_factory=list)


class ExpectedMove(BaseModel):
    symbol: str
    price: float = Field(gt=0)
    expected_move_points: float = Field(gt=0)
    upper_expected_move: float = Field(gt=0)
    lower_expected_move: float = Field(gt=0)
    move_consumed_pct: float = Field(ge=0.0)
    premium_richness_score: float | None = None


class IntradayBar(BaseModel):
    timestamp: datetime
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: float = Field(default=0.0, ge=0.0)
    vwap: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_range(self) -> "IntradayBar":
        if self.low > self.high:
            raise ValueError("low cannot exceed high")
        return self


class OptionChainQuote(BaseModel):
    option_symbol: str | None = None
    right: Literal["CALL", "PUT"]
    strike: float = Field(gt=0)
    expiry: date
    bid: float = Field(ge=0.0)
    ask: float = Field(ge=0.0)
    mid: float | None = Field(default=None, ge=0.0)
    delta: float | None = Field(default=None, ge=-1.0, le=1.0)

    @model_validator(mode="after")
    def validate_prices(self) -> "OptionChainQuote":
        if self.ask < self.bid:
            raise ValueError("ask cannot be less than bid")
        if self.mid is None:
            self.mid = round((self.bid + self.ask) / 2.0, 4)
        return self


class PremiumContext(BaseModel):
    premium_state: str
    allow_0dte: bool
    vix: float | None = Field(default=None, gt=0)
    vix1d: float | None = Field(default=None, gt=0)
    vix1d_minus_vix: float | None = None
    reason_codes: list[str] = Field(default_factory=list)


class StrategySelection(BaseModel):
    selected_strategy: StrategyType
    confidence: float = Field(ge=0.0, le=1.0)
    reason_codes: list[str] = Field(default_factory=list)


class OptionLegQuote(BaseModel):
    leg_id: str
    action: Literal["BUY", "SELL"]
    right: Literal["CALL", "PUT"]
    strike: float = Field(gt=0)
    expiry: date
    quantity: int = Field(default=1, gt=0)
    option_symbol: str | None = None
    broker_contract_id: str | None = None
    bid: float | None = Field(default=None, ge=0.0)
    ask: float | None = Field(default=None, ge=0.0)
    mid: float | None = Field(default=None, ge=0.0)
    delta: float | None = Field(default=None, ge=-1.0, le=1.0)

    @model_validator(mode="after")
    def validate_quote(self) -> "OptionLegQuote":
        if (
            self.bid is not None
            and self.ask is not None
            and self.ask < self.bid
        ):
            raise ValueError("ask cannot be less than bid")
        return self


class StrategyCandidate(BaseModel):
    candidate_id: str
    trade_id: str
    strategy: StrategyType
    symbol: str
    snapshot_time: datetime
    session_phase: SessionPhase
    legs: list[OptionLegQuote] = Field(min_length=2)
    entry_net_credit: float = Field(gt=0)
    width_points: float = Field(gt=0)
    max_loss: float = Field(gt=0)
    reason_codes: list[str] = Field(default_factory=list)
    score: float | None = None

    @model_validator(mode="after")
    def validate_structure(self) -> "StrategyCandidate":
        expected_leg_count = {
            StrategyType.IRON_CONDOR_0DTE: 4,
            StrategyType.PUT_CREDIT_SPREAD_0DTE: 2,
            StrategyType.CALL_CREDIT_SPREAD_0DTE: 2,
        }.get(self.strategy)

        if expected_leg_count is not None and len(self.legs) != expected_leg_count:
            raise ValueError(
                f"{self.strategy.value} requires {expected_leg_count} legs, got {len(self.legs)}"
            )

        sell_legs = [leg for leg in self.legs if leg.action == "SELL"]
        buy_legs = [leg for leg in self.legs if leg.action == "BUY"]
        if len(sell_legs) != len(buy_legs):
            raise ValueError("defined-risk candidates must contain balanced buy and sell legs")

        if self.score is not None and self.score < 0:
            raise ValueError("score cannot be negative")

        theoretical_max_loss = (self.width_points * 100.0) - (self.entry_net_credit * 100.0)
        if theoretical_max_loss <= 0:
            raise ValueError("width_points must imply positive max loss after credit")

        if self.max_loss > theoretical_max_loss + 1.0:
            raise ValueError("max_loss exceeds width/credit-implied bound")

        return self


class RiskDecision(BaseModel):
    approved: bool
    position_size: int = Field(default=0, ge=0)
    risk_budget_used_pct: float = Field(default=0.0, ge=0.0)
    risk_reason_codes: list[str] = Field(default_factory=list)


class PositionLegState(BaseModel):
    leg_id: str
    action: Literal["BUY", "SELL"]
    right: Literal["CALL", "PUT"]
    strike: float = Field(gt=0)
    expiry: date
    quantity: int = Field(gt=0)
    entry_price: float | None = Field(default=None, ge=0.0)
    current_price: float | None = Field(default=None, ge=0.0)
    broker_order_ref: str | None = None
    broker_contract_id: str | None = None


class PositionState(BaseModel):
    trade_id: str
    strategy: StrategyType
    symbol: str
    status: PositionStatus
    opened_at: datetime
    entry_credit: float = Field(gt=0)
    current_debit_to_close: float | None = Field(default=None, ge=0.0)
    current_pnl: float | None = None
    short_put_distance_points: float | None = None
    short_call_distance_points: float | None = None
    legs: list[PositionLegState] = Field(default_factory=list)

    @property
    def profit_capture_pct(self) -> float | None:
        if self.current_debit_to_close is None or self.entry_credit <= 0:
            return None
        captured = self.entry_credit - self.current_debit_to_close
        return captured / self.entry_credit


class ExitDecision(BaseModel):
    action: ExitAction
    reason_codes: list[str] = Field(default_factory=list)
    severity: RiskSeverity = RiskSeverity.INFO


class DryRunResult(BaseModel):
    snapshot: MarketSnapshot
    session_phase: SessionPhase
    market_context: MarketContext
    premium_context: PremiumContext
    expected_move: ExpectedMove
    selection: StrategySelection
    candidate: StrategyCandidate | None = None


class BacktestTradeResult(BaseModel):
    trade_id: str
    candidate_id: str
    strategy: StrategyType
    symbol: str
    entry_time: datetime
    exit_time: datetime | None = None
    entry_credit: float = Field(gt=0)
    exit_debit: float | None = Field(default=None, ge=0.0)
    realized_pnl: float = 0.0
    exit_reason: str = "open"


class BacktestRunResult(BaseModel):
    fixture_name: str
    trades: list[BacktestTradeResult] = Field(default_factory=list)
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    net_realized_pnl: float = 0.0
    no_trade_frames: int = 0
