"""
Core data models — shared across all modules.

Every module communicates through these data classes.
No raw dicts crossing module boundaries.
All timestamps are UTC internally.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum

# ============================================================
# Enums
# ============================================================


class Timeframe(Enum):
    M5 = "5m"
    H1 = "1h"
    D1 = "1d"


class Regime(Enum):
    TRENDING = "trending"
    MEAN_REVERSION = "mean_reversion"
    HIGH_VOL = "high_vol"
    LOW_VOL = "low_vol"
    CRISIS = "crisis"
    UNKNOWN = "unknown"  # before classifier has enough data


class Direction(Enum):
    LONG = "long"
    SHORT = "short"


class OptionType(Enum):
    CALL = "call"
    PUT = "put"


class OrderAction(Enum):
    MARKETABLE_LIMIT = "marketable_limit"
    PASSIVE_LIMIT = "passive_limit"
    CANCEL = "cancel"
    DO_NOT_COMPLETE = "do_not_complete"


class StopType(Enum):
    ATR = "atr"
    PREMIUM_DECAY = "premium_decay"
    TRAILING = "trailing"
    MANUAL = "manual"


class TradeStatus(Enum):
    OPEN = "open"
    CLOSED = "closed"
    CANCELLED = "cancelled"


class LegType(Enum):
    ENTRY_1 = "entry_1"  # 50% initial
    PYRAMID_2 = "pyramid_2"  # 30% add
    PYRAMID_3 = "pyramid_3"  # 20% add
    PARTIAL_EXIT = "partial_exit"
    FULL_EXIT = "full_exit"


class MarketDataStage(Enum):
    """Three-stage market data pipeline stages."""

    SNAPSHOT = "snapshot"  # Stage 1: consumes 0 persistent lines
    GREEKS_STREAM = "greeks_stream"  # Stage 2: brief stream for Greeks
    PERSISTENT = "persistent"  # Stage 3: held open for duration of trade


# ============================================================
# Data Classes — Market Data
# ============================================================


@dataclass
class Bar:
    """Single OHLCV bar — the canonical unit of price data."""

    instrument_id: int
    ticker: str
    timeframe: Timeframe
    bar_time: datetime  # UTC
    open: float
    high: float
    low: float
    close: float
    volume: int
    vwap: float | None = None
    adj_factor: float = 1.0  # cumulative corporate action adjustment
    source: str = "ibkr"


@dataclass
class OptionQuote:
    """Single options contract snapshot with Greeks."""

    instrument_id: int
    ticker: str
    snapshot_time: datetime  # UTC
    expiry: date
    strike: float
    option_type: OptionType
    bid: float
    ask: float
    mid: float
    last: float | None = None
    volume: int = 0
    open_interest: int = 0
    implied_vol: float = 0.0
    delta: float = 0.0
    gamma: float = 0.0
    theta: float = 0.0
    vega: float = 0.0
    iv_rank: float = 0.0  # 0–100 percentile
    underlying_price: float = 0.0
    available_greeks: tuple[str, ...] = ("delta", "gamma", "theta", "vega")
    source: str = "ibkr"

    @property
    def spread(self) -> float:
        return self.ask - self.bid

    @property
    def spread_pct(self) -> float:
        """Spread as percentage of mid price."""
        return self.spread / self.mid if self.mid > 0 else float("inf")

    @property
    def dte(self) -> int:
        """Days to expiration from snapshot time."""
        return (self.expiry - self.snapshot_time.date()).days

    def passes_liquidity_filter(
        self,
        min_oi: int = 500,
        max_spread_pct: float = 0.10,
        max_spread_abs: float = 0.15,
        min_volume: int = 100,
    ) -> bool:
        """Rule 6 liquidity gate — all conditions must pass."""
        return (
            self.open_interest >= min_oi
            and self.spread_pct <= max_spread_pct
            and self.spread <= max_spread_abs
            and self.volume >= min_volume
        )


@dataclass
class Instrument:
    """Reference data for a tradeable instrument."""

    instrument_id: int
    ticker: str
    name: str = ""
    gics_sector: str = ""
    gics_industry: str = ""
    beta_to_spy: float = 1.0
    avg_option_vol: int = 0
    in_watchlist: bool = False


# ============================================================
# Data Classes — Features
# ============================================================


@dataclass
class FeatureVector:
    """Complete feature set for one ticker at one point in time."""

    instrument_id: int
    ticker: str
    feature_time: datetime
    timeframe: Timeframe
    features: dict[str, float]  # {"rsi_14": 55.2, "macd": 0.45, ...}
    adj_version: int = 1


# ============================================================
# Data Classes — Signals & Trading
# ============================================================


@dataclass
class Signal:
    """Output of the signal gate — a qualified trade candidate."""

    instrument_id: int
    ticker: str
    direction: Direction
    option_type: OptionType
    strike: float
    expiry: date
    dte: int
    ml_confidence: float
    confirming_indicators: list[str]
    expected_return: float | None  # None in Phase 2, populated Phase 2b+
    risk_score: float
    execution_cost: float
    alpha_score: float
    regime: Regime
    fingerprint: dict  # Rule 2 setup fingerprint
    signal_time: datetime
    thesis_direction: Direction | None = None
    vix_at_entry: float = 0.0

    @property
    def passes_edge_threshold(self) -> bool:
        """Rule 4: expected return >= 2x execution cost."""
        if self.expected_return is None:
            return True  # skip check in Phase 2 when not available
        return self.expected_return >= 2.0 * self.execution_cost

    @property
    def resolved_thesis_direction(self) -> Direction:
        """Underlying thesis direction; falls back to position side for legacy callers."""
        return self.thesis_direction or self.direction


@dataclass
class OptionExposure:
    """Per-position options exposure used for portfolio-level concentration checks."""

    ticker: str
    expiry: date
    contracts: int
    entry_price: float
    underlying_price: float
    signed_delta: float
    signed_gamma: float
    signed_theta: float
    signed_vega: float
    gross_premium: float
    dollar_gamma_1pct: float
    missing_fields: tuple[str, ...] = ()


@dataclass
class PortfolioGreekSnapshot:
    """Aggregate option-book exposure at one point in time."""

    net_delta: float = 0.0
    gross_delta: float = 0.0
    gross_vega: float = 0.0
    gross_gamma_1pct: float = 0.0
    gross_theta: float = 0.0
    gross_premium: float = 0.0
    front_week_gross_premium: float = 0.0
    ticker_net_delta: dict[str, float] = field(default_factory=dict)
    ticker_gross_vega: dict[str, float] = field(default_factory=dict)
    ticker_gross_premium: dict[str, float] = field(default_factory=dict)
    expiry_gross_premium: dict[str, float] = field(default_factory=dict)
    missing_positions: list[str] = field(default_factory=list)
    required_greek_fields: tuple[str, ...] = ()


@dataclass
class TradeRecord:
    """Complete record of a trade for logging and attribution."""

    trade_id: int | None = None
    instrument_id: int = 0
    ticker: str = ""
    option_contract: str = ""
    direction: Direction = Direction.LONG
    option_type: OptionType = OptionType.CALL
    strike: float = 0.0
    expiry: date | None = None
    dte_at_entry: int = 0
    entry_time: datetime | None = None
    exit_time: datetime | None = None
    entry_price: float = 0.0  # actual fill price (ask side)
    exit_price: float = 0.0  # actual fill price (bid side)
    contracts: int = 0
    planned_risk: float = 0.0  # risk budget allocated
    actual_pnl: float = 0.0
    slippage_entry: float = 0.0  # fill vs mid at signal time
    slippage_exit: float = 0.0
    stop_type_hit: StopType | None = None
    status: TradeStatus = TradeStatus.OPEN
    # Context at time of trade
    regime: Regime = Regime.UNKNOWN
    ml_confidence: float = 0.0
    ensemble_score: float = 0.0
    alpha_score: float = 0.0
    models_agreeing: int = 0
    fingerprint: dict | None = None
    vix_at_entry: float = 0.0
    iv_rank_at_entry: float = 0.0
    signal_source: str = ""
    blocked_reason: str | None = None


# ============================================================
# Data Classes — Risk State
# ============================================================


@dataclass
class RiskState:
    """
    Snapshot of current risk state — rebuilt on reconnect.
    This is the bot's "vital signs" at any given moment.
    """

    account_value: float = 0.0
    account_peak: float = 0.0
    drawdown_pct: float = 0.0
    daily_realized_pnl: float = 0.0
    daily_unrealized_pnl: float = 0.0
    kill_switch_pnl: float = 0.0  # realized + min(unrealized, 0)
    day_trade_count: int = 0
    streak_count: int = 0  # positive = wins, negative = losses
    protect_mode: bool = False
    swing_only_mode: bool = False
    open_positions: int = 0
    portfolio_beta: float = 0.0
    sector_exposure: dict[str, int] = field(default_factory=dict)
    correlation_pairs_above: int = 0  # how many pairs > 0.75

    @property
    def size_multiplier_streak(self) -> float:
        """Position size multiplier from streak scaling (Rule 1)."""
        if self.streak_count <= -4:
            return 0.25
        elif self.streak_count == -3:
            return 0.50
        elif self.streak_count == -2:
            return 0.75
        elif self.streak_count >= 5:
            return 1.25
        return 1.0

    @property
    def size_multiplier_drawdown(self) -> float:
        """Position size multiplier from drawdown ladder (Rule 7). Overrides streak."""
        if self.drawdown_pct >= 15:
            return -1  # full stop — manual review
        elif self.drawdown_pct >= 10:
            return 0  # pause 3 days
        elif self.drawdown_pct >= 8:
            return 0.50
        elif self.drawdown_pct >= 5:
            return 0.75
        return 1.0

    @property
    def effective_size_multiplier(self) -> float:
        """Drawdown ladder always wins over streak scaling (design doc tiebreaker)."""
        dd = self.size_multiplier_drawdown
        if dd <= 0:
            return dd  # paused or stopped
        if self.drawdown_pct >= 5:
            return dd  # drawdown active — ignore streak
        return self.size_multiplier_streak

    @property
    def kill_switch_triggered(self) -> bool:
        """True if daily loss cap is breached."""
        # Caller must compare against daily_loss_cap from settings
        return False  # computed externally with account_value × cap %


@dataclass
class ConnectionState:
    """IBKR connection health — updated by watchdog."""

    connected: bool = False
    last_heartbeat: datetime | None = None
    reconnect_count: int = 0
    missed_heartbeats: int = 0
    last_disconnect: datetime | None = None
    offline_fills_pending: int = 0
    data_lines_in_use: int = 0  # track against 100-line limit


# ============================================================
# Data Classes — Corporate Actions
# ============================================================


@dataclass
class CorporateAction:
    """A corporate action event affecting stored bar data."""

    action_id: int | None = None
    instrument_id: int = 0
    ticker: str = ""
    action_date: date | None = None
    action_type: str = ""  # 'split', 'reverse_split', 'dividend', 'spinoff'
    factor: float = 1.0  # e.g. 2.0 for 2:1 split
    raw_payload: dict | None = None
    applied: bool = False
