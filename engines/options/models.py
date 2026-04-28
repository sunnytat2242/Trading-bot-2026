from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import Enum

from core.models import Direction, OptionQuote, OptionType, Regime, RiskState, Signal
from data.brokers.base import OptionContract, OptionSnapshot

# Broad index ETFs that require higher entry conviction.
# A directional bet on these is a macro call, not a stock pick.
# Used by `engine/scan_cycle.py` (stricter setup score, 20% multiplier) and
# the live freshness gate (stricter bars_since_event threshold). Pre-2026-04-28
# also used by `engines/options/scanning.py:ScanFilterEngine._score_underlying_setup`,
# which has since been deleted as dead code (see audit C3+H1).
INDEX_ETF_TICKERS: frozenset[str] = frozenset({"SPY", "QQQ", "IWM", "DIA", "VTI", "VOO"})

# Mega-cap tickers: require bars_since_event >= 1 before entry by default.
# These are deep-liquid names with high institutional participation — the first
# breakdown/breakout bar has an elevated fakeout rate vs mid-caps because large
# buyers/sellers often fade the initial move before confirming direction. The
# live freshness gate has one narrow exception for unusually strong same-bar
# PUT breakdowns; CALLs still require follow-through with no exception.
MEGA_CAP_TICKERS: frozenset[str] = frozenset(
    {"META", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "TSLA", "NFLX", "AMD"}
)


class MarketBias(str, Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    NEUTRAL = "neutral"


@dataclass(frozen=True)
class ReversalInfo:
    """Metadata attached to a DirectionDecision when a counter-trend setup is detected.

    reversal_type:
        "bounce" — structural bias is BEARISH, intraday tape is bullish → trade CALL.
        "fade"   — structural bias is BULLISH, intraday tape is bearish → trade PUT.
    strength: confluence score 0.0–1.0 (≥0.40 required to fire).
    signals: human-readable list of confirming indicators.
    """

    reversal_type: str
    strength: float
    signals: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DirectionDecision:
    bias: MarketBias
    confidence: float
    reasons: list[str] = field(default_factory=list)
    # True when structural daily bias conflicts with today's intraday tape.
    # The policy layer gates on this rather than having the direction engine
    # silently return NEUTRAL, which would hide the conflict from sizing/debugging.
    intraday_conflict: bool = False
    # The raw structural bias before any intraday override (same as bias when
    # no conflict exists; useful for logging and downstream sizing logic).
    structural_bias: MarketBias = MarketBias.NEUTRAL
    # Non-None when the direction engine detected a counter-trend reversal setup.
    # Downstream consumers check .is_reversal to apply reduced sizing and tighter exits.
    reversal_info: ReversalInfo | None = None
    # VIX level at the time of assessment — recorded on the Signal so it lands in the DB.
    vix_level: float = 0.0

    @property
    def is_reversal(self) -> bool:
        return self.reversal_info is not None

    @property
    def option_type(self) -> OptionType | None:
        if self.bias == MarketBias.BULLISH:
            return OptionType.CALL
        if self.bias == MarketBias.BEARISH:
            return OptionType.PUT
        return None

    @property
    def thesis_direction(self) -> Direction | None:
        if self.bias == MarketBias.BULLISH:
            return Direction.LONG
        if self.bias == MarketBias.BEARISH:
            return Direction.SHORT
        return None


@dataclass(frozen=True)
class FilterThresholds:
    min_underlying_price: float = 20.0
    min_underlying_volume: int = 1_000_000
    min_underlying_volume_iex: int = 250_000
    min_trend_bars: int = 50
    min_setup_score: float = 0.55
    min_dte: int = 7
    max_dte: int = 21
    min_abs_delta: float = 0.30
    max_abs_delta: float = 0.50
    target_abs_delta: float = 0.40
    min_open_interest: int = 500
    min_volume: int = 100
    max_spread_pct: float = 0.10
    max_ask_price: float = 8.0
    # IV/HV ratio gate: reject contracts where implied vol exceeds historical vol
    # by this multiple.  IV > HV * 1.5 means the market is pricing in fear/event
    # premium you cannot reliably capture — you are buying expensive options.
    # Set to 0.0 to disable.
    max_iv_over_hv: float = 1.5
    # First-bar fakeout guard: on bars_since_event == 0, both conditions must hold
    # to allow entry (exceptional confirmation exception to the general block).
    # Mega-cap PUTs use a stricter dedicated override in engine.scan_cycle;
    # mega-cap CALLs remain hard-blocked on the first bar.
    first_bar_block_volume_ratio_min: float = 3.0  # snapshot volume > 3x 20-bar avg
    first_bar_block_break_distance_min: float = 0.005  # price > 0.5% beyond the level


@dataclass(frozen=True)
class OptionCandidate:
    ticker: str
    contract: OptionContract
    snapshot: OptionSnapshot
    underlying_price: float
    score: float
    reasons: list[str] = field(default_factory=list)
    metrics: dict[str, float] = field(default_factory=dict)

    @property
    def spread_pct(self) -> float:
        bid = float(self.snapshot.bid or 0.0)
        ask = float(self.snapshot.ask or 0.0)
        mid = (bid + ask) / 2 if bid > 0 and ask > 0 else 0.0
        if mid <= 0:
            return float("inf")
        return (ask - bid) / mid

    @property
    def dte(self) -> int:
        return (self.contract.expiry - date.today()).days


@dataclass(frozen=True)
class ScanResult:
    decision: DirectionDecision
    candidates: list[OptionCandidate] = field(default_factory=list)
    rejected: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class EntryPlan:
    signal: Signal
    option_quote: OptionQuote
    quantity: int
    reason: str


@dataclass(frozen=True)
class MonitoredPosition:
    trade_id: int
    ticker: str
    option_type: OptionType
    expiry: date
    strike: float
    contracts: int
    entry_price: float
    current_price: float
    underlying_price: float
    quote_time: datetime
    unrealized_pnl_pct: float
    dte: int
    spread_pct: float
    trend_reversal: bool = False
    # True when this position was entered as a counter-trend reversal trade.
    # Used by ExitStrategy to apply tighter TP/SL thresholds.
    is_reversal_trade: bool = False
    # Calendar days since entry — populated from trades.entry_time.
    # Used by ExitStrategy for the time stop ("kill theta bleeders").
    holding_days: int = 0
    # Set by the live monitor when the underlying invalidates the original
    # setup thesis (for example, a fresh breakout losing the breakout level).
    thesis_failure_reason: str | None = None
    # Credit spread fields — populated when the trade is a BULL_PUT_SPREAD or BEAR_CALL_SPREAD.
    # unrealized_pnl_pct for credit spreads uses the inverted formula:
    #   (net_credit_received - current_spread_mark) / net_credit_received
    # so positive = profit (spread decayed), negative = loss (spread expanded).
    is_credit_spread: bool = False
    net_credit_received: float = 0.0
    long_strike: float | None = None


@dataclass(frozen=True)
class ExitDecision:
    action: str
    reason: str
    confidence: float = 1.0


def build_signal_from_candidate(
    *,
    candidate: OptionCandidate,
    decision: DirectionDecision,
    regime: Regime = Regime.UNKNOWN,
) -> Signal:
    thesis_direction = decision.thesis_direction or Direction.LONG
    return Signal(
        instrument_id=0,
        ticker=candidate.ticker,
        direction=Direction.LONG,
        option_type=decision.option_type
        or (OptionType.CALL if candidate.contract.right == "C" else OptionType.PUT),
        strike=candidate.contract.strike,
        expiry=candidate.contract.expiry,
        dte=(candidate.contract.expiry - date.today()).days,
        ml_confidence=max(0.0, min(1.0, candidate.score)),
        confirming_indicators=list(candidate.reasons[:3]),
        expected_return=None,
        risk_score=max(0.0, 1.0 - candidate.score),
        execution_cost=max(0.01, candidate.spread_pct),
        alpha_score=candidate.score,
        regime=regime,
        fingerprint={
            "contract_id": candidate.contract.contract_id,
            "underlying_price": candidate.underlying_price,
            "open_interest": candidate.snapshot.open_interest or 0,
            "option_volume": candidate.snapshot.volume or 0,
            "delta": candidate.snapshot.delta,
            "iv": candidate.snapshot.iv,
            **candidate.metrics,
        },
        signal_time=datetime.now(UTC),
        thesis_direction=thesis_direction,
    )


def build_option_quote_from_candidate(candidate: OptionCandidate) -> OptionQuote:
    bid = float(candidate.snapshot.bid or 0.0)
    ask = float(candidate.snapshot.ask or 0.0)
    mid = (bid + ask) / 2 if bid > 0 and ask > 0 else 0.0
    return OptionQuote(
        instrument_id=0,
        ticker=candidate.ticker,
        snapshot_time=datetime.now(UTC),
        expiry=candidate.contract.expiry,
        strike=candidate.contract.strike,
        option_type=OptionType.CALL if candidate.contract.right == "C" else OptionType.PUT,
        bid=bid,
        ask=ask,
        mid=mid,
        last=float(candidate.snapshot.last or 0.0) or None,
        volume=int(candidate.snapshot.volume or 0),
        open_interest=int(candidate.snapshot.open_interest or 0),
        implied_vol=float(candidate.snapshot.iv or 0.0),
        delta=float(candidate.snapshot.delta or 0.0),
        gamma=float(candidate.snapshot.gamma or 0.0),
        theta=float(candidate.snapshot.theta or 0.0),
        vega=float(candidate.snapshot.vega or 0.0),
        underlying_price=float(candidate.underlying_price),
        source="alpaca",
    )


def default_risk_state() -> RiskState:
    return RiskState(account_value=0.0, account_peak=0.0)
