"""
Broker abstraction layer — unified interface for IBKR and Alpaca.

Every method has an identical signature on both adapters. Callers never
import ibkr_connector or alpaca_connector directly; they use:

    from data.brokers import active_broker

Capability gaps (scanner, options on Alpaca; derived P&L) are modular:
each adapter raises BrokerCapabilityError with a clear message so callers
can catch and fall back gracefully.

Method→API mapping
──────────────────
Method                 IBKR                         Alpaca
──────────────────────────────────────────────────────────────────────────
place_order            ib.placeOrder                POST /v2/orders
get_orders             ib.reqOpenOrders             GET  /v2/orders
cancel_order           ib.cancelOrder               DELETE /v2/orders/{id}
cancel_all_orders      ib.reqGlobalCancel           DELETE /v2/orders
get_positions          ib.reqPositions              GET  /v2/positions
get_account            ib.reqAccountSummary         GET  /v2/account
get_executions         ib.reqExecutions             GET  /v2/account/activities
get_bars               ib.reqHistoricalData         GET  /v2/stocks/{sym}/bars
get_quotes             ib.reqMktData (snapshot)     GET  /v2/stocks/quotes/latest
get_trades             ib.reqTickByTickData         GET  /v2/stocks/{sym}/trades
get_snapshots          ib.reqMktData (brief)        GET  /v2/stocks/snapshots
scan                   ib.reqScannerSubscription    GET  /v1beta1/screener/*   [limited]
get_option_contracts   ib.reqContractDetails        GET  /v2/options/contracts [beta]
get_option_chain       ib.reqSecDefOptParams        GET  /v1beta1/options/snapshots/{sym} [beta]
place_option_order     ib.placeOrder (Option)       POST /v2/orders (option fields) [beta]
get_pnl                ib.reqPnL                    derived from activities [derived]
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from datetime import date, datetime

# ── Capability error ──────────────────────────────────────────────────────────


class BrokerCapabilityError(NotImplementedError):
    """
    Raised when a method is called on a broker that does not support it.

    Callers should catch this and degrade gracefully, e.g. fall back to the
    DB watchlist when scan() is unavailable on Alpaca.
    """


# ── Unified dataclasses ───────────────────────────────────────────────────────


@dataclass
class BrokerOrder:
    """Unified order — covers IBKR Trade (permId) and Alpaca order (UUID)."""

    order_id: str  # IBKR: str(permId); Alpaca: UUID string
    symbol: str
    side: str  # "buy" | "sell"
    qty: int
    order_type: str  # "market" | "limit" | "stop"
    status: str  # "pending" | "filled" | "cancelled" | "rejected"
    filled_qty: int = 0
    filled_avg_price: float = 0.0
    limit_price: float | None = None
    asset_class: str = "us_equity"  # "us_equity" | "option"
    created_at: datetime | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class BrokerPosition:
    """Unified position — covers IBKR Position and Alpaca position dict."""

    symbol: str
    qty: int  # positive = long, negative = short
    avg_entry_price: float
    market_value: float
    unrealized_pl: float
    unrealized_plpc: float  # fraction, e.g. 0.05 = +5%
    asset_class: str = "us_equity"
    raw: dict = field(default_factory=dict)


@dataclass
class BrokerAccount:
    """Unified account summary."""

    account_id: str
    equity: float  # net liquidation value
    cash: float
    buying_power: float
    gross_position_value: float
    maintenance_margin: float = 0.0
    raw: dict = field(default_factory=dict)


@dataclass
class BrokerExecution:
    """A single fill/execution record."""

    execution_id: str
    order_id: str
    symbol: str
    side: str  # "buy" | "sell"
    qty: int
    price: float
    timestamp: datetime
    realized_pnl: float = 0.0
    raw: dict = field(default_factory=dict)


@dataclass
class BrokerBar:
    """OHLCV bar — timeframe is caller-specified."""

    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    vwap: float | None = None


@dataclass
class BrokerQuote:
    """Best bid/ask at a point in time."""

    symbol: str
    bid: float | None
    ask: float | None
    bid_size: int | None = None
    ask_size: int | None = None
    timestamp: datetime | None = None


@dataclass
class BrokerTradeTick:
    """Individual trade tick (time & sales)."""

    symbol: str
    price: float
    size: int
    timestamp: datetime
    conditions: list[str] = field(default_factory=list)


@dataclass
class BrokerSnapshot:
    """Full market snapshot — last price + quote + daily volume."""

    symbol: str
    last: float
    bid: float | None
    ask: float | None
    volume: int
    spread: float | None = None
    day_open: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    prev_close: float | None = None
    source: str = ""  # "alpaca" | "ibkr"


@dataclass
class ScannerResult:
    """Single scanner hit."""

    symbol: str
    rank: int = 0
    scan_type: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class OptionContract:
    """Option contract descriptor."""

    underlying: str
    contract_id: str  # IBKR: str(conId); Alpaca: contract symbol
    expiry: date
    strike: float
    right: str  # "C" | "P"
    exchange: str = ""
    multiplier: int = 100


@dataclass
class OptionSnapshot:
    """Option quote + Greeks."""

    contract: OptionContract
    timestamp: datetime | None = None
    last: float | None = None
    bid: float | None = None
    ask: float | None = None
    volume: int | None = None
    open_interest: int | None = None
    iv: float | None = None
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None


@dataclass
class PnLResult:
    """Daily P&L snapshot used by kill switch."""

    daily_realized_pnl: float
    daily_unrealized_pnl: float
    total_unrealized_pnl: float
    timestamp: datetime


# ── Abstract base ─────────────────────────────────────────────────────────────


class BrokerBase(abc.ABC):
    """
    Abstract broker interface. All 16 capabilities are declared here.

    Concrete adapters (IBKRBroker, AlpacaBroker) must implement every
    abstract method. Capability-gap methods have a default that raises
    BrokerCapabilityError — override in the adapter when the broker
    supports it.
    """

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    @abc.abstractmethod
    async def connect(self) -> bool:
        """Connect to the broker. Returns True on success."""

    @abc.abstractmethod
    async def disconnect(self) -> None:
        """Graceful shutdown."""

    @property
    @abc.abstractmethod
    def is_connected(self) -> bool:
        """True when the broker connection is alive."""

    # ── Orders ────────────────────────────────────────────────────────────────

    @abc.abstractmethod
    async def place_order(
        self,
        symbol: str,
        qty: int,
        side: str,
        order_type: str = "market",
        limit_price: float | None = None,
        time_in_force: str = "day",
        **kwargs,
    ) -> BrokerOrder:
        """
        Place a stock order.

        IBKR → ib.placeOrder(Stock(symbol), LimitOrder/MarketOrder)
        Alpaca → POST /v2/orders
        """

    @abc.abstractmethod
    async def get_orders(self, status: str = "open") -> list[BrokerOrder]:
        """
        Fetch open (or all) orders.

        IBKR → ib.reqOpenOrders + ib.reqAllOpenOrders
        Alpaca → GET /v2/orders?status={status}
        """

    @abc.abstractmethod
    async def cancel_order(self, order_id: str) -> bool:
        """
        Cancel a single unfilled order.

        IBKR → ib.cancelOrder(trade.order)
        Alpaca → DELETE /v2/orders/{order_id}
        """

    @abc.abstractmethod
    async def cancel_all_orders(self) -> int:
        """
        Cancel all open orders. Returns count cancelled.

        IBKR → ib.reqGlobalCancel()
        Alpaca → DELETE /v2/orders
        """

    # ── Positions & Account ───────────────────────────────────────────────────

    @abc.abstractmethod
    async def get_positions(self) -> list[BrokerPosition]:
        """
        All open positions.

        IBKR → ib.reqPositions → position_map
        Alpaca → GET /v2/positions
        """

    @abc.abstractmethod
    async def get_account(self) -> BrokerAccount:
        """
        Account summary (equity, cash, buying power, margin).

        IBKR → ib.reqAccountSummary / ib.accountValues()
        Alpaca → GET /v2/account
        """

    @abc.abstractmethod
    async def get_executions(
        self,
        since: datetime | None = None,
    ) -> list[BrokerExecution]:
        """
        Fill history.

        IBKR → ib.reqExecutions / ib.fills()
        Alpaca → GET /v2/account/activities?activity_type=FILL
        """

    # ── Market Data ───────────────────────────────────────────────────────────

    @abc.abstractmethod
    async def get_bars(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        limit: int = 1000,
    ) -> list[BrokerBar]:
        """
        Historical OHLCV bars.

        IBKR → ib.reqHistoricalData(contract, ...)
        Alpaca → GET /v2/stocks/{symbol}/bars
        """

    @abc.abstractmethod
    async def get_quotes(self, symbols: list[str]) -> dict[str, BrokerQuote]:
        """
        Latest bid/ask for a list of symbols.

        IBKR → ib.reqMktData(contract, snapshot=True) per symbol
        Alpaca → GET /v2/stocks/quotes/latest?symbols=...
        """

    @abc.abstractmethod
    async def get_trades(
        self,
        symbol: str,
        limit: int = 100,
    ) -> list[BrokerTradeTick]:
        """
        Recent trade ticks (time & sales).

        IBKR → ib.reqHistoricalTicks / reqTickByTickData
        Alpaca → GET /v2/stocks/{symbol}/trades
        """

    @abc.abstractmethod
    async def get_snapshots(
        self,
        symbols: list[str],
    ) -> dict[str, BrokerSnapshot]:
        """
        Full snapshots (last + quote + daily volume) for multiple symbols.

        IBKR → brief reqMktData stream per symbol (snapshot=True)
        Alpaca → GET /v2/stocks/snapshots?symbols=...
        """

    # ── Scanner ───────────────────────────────────────────────────────────────

    async def scan(
        self,
        scan_type: str,
        **kwargs,
    ) -> list[ScannerResult]:
        """
        Market scanner.

        IBKR → ib.reqScannerSubscription (TOP_PERC_GAIN, HIGH_VS_13W_HL, …)
        Alpaca → GET /v1beta1/screener/stocks/most_actives  [limited]

        Raises BrokerCapabilityError if scan_type is unsupported by the adapter.
        Default raises for all types — override in concrete adapter.
        """
        raise BrokerCapabilityError(
            f"scan('{scan_type}') is not supported by {self.__class__.__name__}"
        )

    # ── Options ───────────────────────────────────────────────────────────────

    async def get_option_contracts(
        self,
        symbol: str,
        expiry: date | None = None,
        right: str | None = None,
        strike_range: tuple[float, float] | None = None,
    ) -> list[OptionContract]:
        """
        Option contract definitions.

        IBKR → ib.reqContractDetails(Option(symbol, …))
        Alpaca → GET /v2/options/contracts  [beta]

        Raises BrokerCapabilityError if not supported.
        """
        raise BrokerCapabilityError(
            f"get_option_contracts() is not supported by {self.__class__.__name__}"
        )

    async def get_option_chain(
        self,
        symbol: str,
    ) -> list[OptionSnapshot]:
        """
        Full option chain with Greeks for all strikes/expiries.

        IBKR → ib.reqSecDefOptParams + reqMktData with genericTickList="100"
        Alpaca → GET /v1beta1/options/snapshots/{symbol}  [beta]

        Raises BrokerCapabilityError if not supported.
        """
        raise BrokerCapabilityError(
            f"get_option_chain() is not supported by {self.__class__.__name__}"
        )

    async def place_option_order(
        self,
        symbol: str,
        right: str,
        expiry: date,
        strike: float,
        qty: int,
        side: str,
        order_type: str = "limit",
        limit_price: float | None = None,
        position_intent: str | None = None,
    ) -> BrokerOrder:
        """
        Place an option order.

        IBKR → ib.placeOrder(Option(symbol, expiry, strike, right), order)
        Alpaca → POST /v2/orders with option_type and option_contract  [beta]

        Raises BrokerCapabilityError if not supported.
        """
        raise BrokerCapabilityError(
            f"place_option_order() is not supported by {self.__class__.__name__}"
        )

    async def place_multi_leg_option_order(
        self,
        *,
        underlying: str,
        legs: list[dict],
        qty: int = 1,
        net_limit_price: float | None = None,
    ) -> BrokerOrder:
        """
        Place a multi-leg options order as a single atomic order.

        Each leg dict: {right, expiry, strike, side, position_intent}
        qty: number of spreads/condors (applies to all legs equally)
        net_limit_price: net credit (positive) or debit (negative) per spread

        Raises BrokerCapabilityError if not supported.
        """
        raise BrokerCapabilityError(
            f"place_multi_leg_option_order() is not supported by {self.__class__.__name__}"
        )

    # ── P&L ───────────────────────────────────────────────────────────────────

    @abc.abstractmethod
    async def get_pnl(self) -> PnLResult:
        """
        Daily realized + unrealized P&L for the kill switch.

        IBKR → ib.reqPnL / ib.accountValues() RealizedPnL + UnrealizedPnL
        Alpaca → derived: sum unrealized_pl from /v2/positions +
                          sum realized pnl from /v2/account/activities (today)
        """

    # ── Helpers ───────────────────────────────────────────────────────────────

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(connected={self.is_connected})"
