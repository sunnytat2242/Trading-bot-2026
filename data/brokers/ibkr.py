"""
IBKR adapter — implements BrokerBase using ib_insync.

All 16 capabilities are supported natively. This adapter wraps the
IBKRConnector singleton (ibkr) and translates ib_insync types into
the unified broker dataclasses.

Usage:
    from data.brokers import active_broker
    # do not import this directly — go through data.brokers
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime

from ib_insync import (
    LimitOrder,
    MarketOrder,
    Option,
    ScannerSubscription,
    Stock,
)

from config.settings import settings
from data.brokers.base import (
    BrokerAccount,
    BrokerBar,
    BrokerBase,
    BrokerExecution,
    BrokerOrder,
    BrokerPosition,
    BrokerQuote,
    BrokerSnapshot,
    BrokerTradeTick,
    OptionContract,
    OptionSnapshot,
    PnLResult,
    ScannerResult,
)

logger = logging.getLogger(__name__)


class IBKRBroker(BrokerBase):
    """
    BrokerBase adapter backed by IBKRConnector (ib_insync).

    Delegates connection lifecycle, watchdog, and state recovery to
    ibkr_connector. This class only handles the BrokerBase method
    translations.
    """

    def __init__(self):
        # Import here to avoid circular dependency at module load time
        from data.ibkr_connector import ibkr as _ibkr

        self._ibkr = _ibkr

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def connect(self) -> bool:
        return await self._ibkr.connect()

    async def disconnect(self) -> None:
        await self._ibkr.disconnect()

    @property
    def is_connected(self) -> bool:
        return self._ibkr.ib.isConnected()

    # ── Orders ────────────────────────────────────────────────────────────────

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
        IBKR stock order via ib.placeOrder.

        For option orders use place_option_order().
        """
        contract = Stock(symbol, "SMART", "USD")
        await asyncio.get_event_loop().run_in_executor(
            None, lambda: self._ibkr.ib.qualifyContracts(contract)
        )

        action = side.upper()  # "BUY" | "SELL"
        tif = time_in_force.upper()

        if order_type == "market":
            order = MarketOrder(action, qty, tif=tif)
        else:
            if limit_price is None:
                raise ValueError("limit_price required for limit orders")
            order = LimitOrder(action, qty, limit_price, tif=tif)

        trade = self._ibkr.ib.placeOrder(contract, order)
        await asyncio.sleep(0.3)  # brief settle for permId assignment

        return BrokerOrder(
            order_id=str(trade.order.permId or trade.order.orderId),
            symbol=symbol,
            side=side.lower(),
            qty=qty,
            order_type=order_type,
            status=trade.orderStatus.status.lower() if trade.orderStatus.status else "pending",
            filled_qty=int(trade.orderStatus.filled),
            filled_avg_price=trade.orderStatus.avgFillPrice or 0.0,
            limit_price=limit_price,
            raw={"trade": trade},
        )

    async def get_orders(self, status: str = "open") -> list[BrokerOrder]:
        """ib.reqOpenOrders + ib.reqAllOpenOrders → list[BrokerOrder]."""
        self._ibkr.ib.reqOpenOrders()
        self._ibkr.ib.reqAllOpenOrders()
        await asyncio.sleep(0.5)

        orders = []
        for trade in self._ibkr.ib.openTrades():
            perm_id = trade.order.permId
            orders.append(
                BrokerOrder(
                    order_id=str(perm_id or trade.order.orderId),
                    symbol=trade.contract.symbol,
                    side=trade.order.action.lower(),
                    qty=int(trade.order.totalQuantity),
                    order_type=trade.order.orderType.lower().replace(" ", ""),
                    status=trade.orderStatus.status.lower(),
                    filled_qty=int(trade.orderStatus.filled),
                    filled_avg_price=trade.orderStatus.avgFillPrice or 0.0,
                    limit_price=getattr(trade.order, "lmtPrice", None) or None,
                    raw={"trade": trade},
                )
            )
        return orders

    async def cancel_order(self, order_id: str) -> bool:
        """ib.cancelOrder via permId lookup in order_map."""
        perm_id = int(order_id) if order_id.isdigit() else None
        if perm_id and perm_id in self._ibkr.order_map:
            trade = self._ibkr.order_map[perm_id]
            self._ibkr.ib.cancelOrder(trade.order)
            logger.info(f"IBKR cancel sent for permId={perm_id}")
            return True
        logger.warning(f"cancel_order: permId {order_id} not found in order_map")
        return False

    async def cancel_all_orders(self) -> int:
        """ib.reqGlobalCancel — returns count of open orders cancelled."""
        count = len(list(self._ibkr.ib.openTrades()))
        self._ibkr.ib.reqGlobalCancel()
        logger.info(f"IBKR global cancel issued ({count} open orders)")
        return count

    # ── Positions & Account ───────────────────────────────────────────────────

    async def get_positions(self) -> list[BrokerPosition]:
        """ibkr.position_map → list[BrokerPosition]."""
        positions = []
        for pos in self._ibkr.position_map.values():
            contract = pos.contract
            unrealized = getattr(pos, "unrealizedPNL", 0.0) or 0.0
            mkt_price = getattr(pos, "marketPrice", 0.0) or 0.0
            avg_cost = pos.avgCost or 0.0
            qty = int(pos.position)
            market_value = mkt_price * abs(qty)
            plpc = (unrealized / (avg_cost * abs(qty))) if avg_cost and qty else 0.0

            positions.append(
                BrokerPosition(
                    symbol=contract.symbol,
                    qty=qty,
                    avg_entry_price=avg_cost,
                    market_value=market_value,
                    unrealized_pl=unrealized,
                    unrealized_plpc=plpc,
                    asset_class="option" if contract.secType == "OPT" else "us_equity",
                    raw={"position": pos},
                )
            )
        return positions

    async def get_account(self) -> BrokerAccount:
        """ib.accountValues() → BrokerAccount."""
        summary = {}
        for av in self._ibkr.ib.accountValues():
            if av.currency == "USD":
                summary[av.tag] = float(av.value)

        return BrokerAccount(
            account_id=self._ibkr.ib.managedAccounts()[0]
            if self._ibkr.ib.managedAccounts()
            else "",
            equity=summary.get("NetLiquidation", 0.0),
            cash=summary.get("TotalCashValue", 0.0),
            buying_power=summary.get("BuyingPower", 0.0),
            gross_position_value=summary.get("GrossPositionValue", 0.0),
            maintenance_margin=summary.get("MaintMarginReq", 0.0),
            raw=summary,
        )

    async def get_executions(
        self,
        since: datetime | None = None,
    ) -> list[BrokerExecution]:
        """ib.reqExecutions / ib.fills() → list[BrokerExecution]."""
        self._ibkr.ib.reqExecutions()
        await asyncio.sleep(0.5)

        executions = []
        for fill in self._ibkr.ib.fills():
            exec_time = fill.execution.time
            if since and exec_time < since:
                continue
            executions.append(
                BrokerExecution(
                    execution_id=str(fill.execution.execId),
                    order_id=str(fill.execution.orderId),
                    symbol=fill.contract.symbol,
                    side="buy" if fill.execution.side.upper() == "BOT" else "sell",
                    qty=int(fill.execution.shares),
                    price=float(fill.execution.price),
                    timestamp=exec_time
                    if isinstance(exec_time, datetime)
                    else datetime.fromisoformat(str(exec_time)),
                    realized_pnl=float(fill.commissionReport.realizedPNL or 0.0),
                    raw={"fill": fill},
                )
            )
        return executions

    # ── Market Data ───────────────────────────────────────────────────────────

    async def get_bars(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        limit: int = 1000,
    ) -> list[BrokerBar]:
        """
        ib.reqHistoricalData → list[BrokerBar].

        timeframe: "1 day" | "1 hour" | "5 mins" | "1 min" (IB format)
        """
        contract = Stock(symbol, "SMART", "USD")
        duration = _timeframe_to_duration(timeframe, start, end)
        bar_size = timeframe

        bars_raw = self._ibkr.ib.reqHistoricalData(
            contract,
            endDateTime=end,
            durationStr=duration,
            barSizeSetting=bar_size,
            whatToShow="TRADES",
            useRTH=True,
        )
        await asyncio.sleep(0.5)

        return [
            BrokerBar(
                symbol=symbol,
                timestamp=b.date
                if isinstance(b.date, datetime)
                else datetime.combine(b.date, datetime.min.time(), tzinfo=UTC),
                open=b.open,
                high=b.high,
                low=b.low,
                close=b.close,
                volume=int(b.volume),
                vwap=getattr(b, "average", None),
            )
            for b in (bars_raw or [])
        ]

    async def get_quotes(self, symbols: list[str]) -> dict[str, BrokerQuote]:
        """
        ib.reqMktData(snapshot=True) per symbol → dict[symbol, BrokerQuote].
        """
        quotes = {}
        for symbol in symbols:
            contract = Stock(symbol, "SMART", "USD")
            try:
                ticker = self._ibkr.ib.reqMktData(contract, snapshot=True)
                await asyncio.sleep(settings.ibkr.snapshot_pacing_sec)

                if ticker.bid is not None or ticker.ask is not None:
                    quotes[symbol] = BrokerQuote(
                        symbol=symbol,
                        bid=ticker.bid,
                        ask=ticker.ask,
                        bid_size=int(ticker.bidSize or 0),
                        ask_size=int(ticker.askSize or 0),
                    )
                self._ibkr.ib.cancelMktData(contract)
            except Exception as e:
                logger.warning(f"get_quotes IBKR error for {symbol}: {e}")
        return quotes

    async def get_trades(
        self,
        symbol: str,
        limit: int = 100,
    ) -> list[BrokerTradeTick]:
        """
        ib.reqHistoricalTicks → list[BrokerTradeTick].
        """
        contract = Stock(symbol, "SMART", "USD")
        try:
            ticks = self._ibkr.ib.reqHistoricalTicks(
                contract,
                startDateTime="",
                endDateTime=datetime.now(UTC),
                numberOfTicks=limit,
                whatToShow="TRADES",
                useRth=True,
            )
            return [
                BrokerTradeTick(
                    symbol=symbol,
                    price=float(t.price),
                    size=int(t.size),
                    timestamp=t.time,
                )
                for t in ticks
            ]
        except Exception as e:
            logger.warning(f"get_trades IBKR error for {symbol}: {e}")
            return []

    async def get_snapshots(
        self,
        symbols: list[str],
    ) -> dict[str, BrokerSnapshot]:
        """
        Brief reqMktData stream (snapshot=True) for each symbol.
        """
        snapshots = {}
        for symbol in symbols:
            contract = Stock(symbol, "SMART", "USD")
            try:
                ticker = self._ibkr.ib.reqMktData(contract, snapshot=True)
                await asyncio.sleep(settings.ibkr.snapshot_pacing_sec)

                last = ticker.last or ticker.close or 0.0
                if last and last > 0:
                    snapshots[symbol] = BrokerSnapshot(
                        symbol=symbol,
                        last=float(last),
                        bid=ticker.bid,
                        ask=ticker.ask,
                        volume=int(ticker.volume or 0),
                        spread=(ticker.ask - ticker.bid) if ticker.ask and ticker.bid else None,
                        source="ibkr",
                    )
                self._ibkr.ib.cancelMktData(contract)
            except Exception as e:
                logger.warning(f"get_snapshots IBKR error for {symbol}: {e}")
        return snapshots

    # ── Scanner ───────────────────────────────────────────────────────────────

    async def scan(
        self,
        scan_type: str,
        **kwargs,
    ) -> list[ScannerResult]:
        """
        ib.reqScannerDataAsync → list[ScannerResult].

        scan_type maps to IBKR scanCode:
            "top_pct_gain"   → TOP_PERC_GAIN
            "high_52w"       → HIGH_VS_13W_HL
            "hot_by_volume"  → HOT_BY_VOLUME
        """
        scan_code_map = {
            "top_pct_gain": "TOP_PERC_GAIN",
            "high_52w": "HIGH_VS_13W_HL",
            "hot_by_volume": "HOT_BY_VOLUME",
        }
        ibkr_code = scan_code_map.get(scan_type, scan_type.upper())

        sub = ScannerSubscription(
            instrument="STK",
            locationCode="STK.US.MAJOR",
            scanCode=ibkr_code,
            numberOfRows=kwargs.get("number_of_rows", 50),
        )
        try:
            results = await self._ibkr.ib.reqScannerDataAsync(sub)
            return [
                ScannerResult(
                    symbol=r.contractDetails.contract.symbol,
                    rank=i + 1,
                    scan_type=scan_type,
                    extra={"distance": getattr(r, "distance", "")},
                )
                for i, r in enumerate(results or [])
            ]
        except Exception as e:
            logger.error(f"IBKR scan '{scan_type}' failed: {e}")
            return []

    # ── Options ───────────────────────────────────────────────────────────────

    async def get_option_contracts(
        self,
        symbol: str,
        expiry: date | None = None,
        right: str | None = None,
        strike_range: tuple[float, float] | None = None,
    ) -> list[OptionContract]:
        """
        ib.reqContractDetails(Option) → list[OptionContract].
        """
        expiry_str = expiry.strftime("%Y%m%d") if expiry else ""
        right_str = right or ""
        option_contract = Option(symbol, expiry_str, 0, right_str, "SMART")

        try:
            details = self._ibkr.ib.reqContractDetails(option_contract)
            contracts = []
            for d in details:
                c = d.contract
                if strike_range:
                    lo, hi = strike_range
                    if not (lo <= c.strike <= hi):
                        continue
                contracts.append(
                    OptionContract(
                        underlying=symbol,
                        contract_id=str(c.conId),
                        expiry=datetime.strptime(c.lastTradeDateOrContractMonth, "%Y%m%d").date(),
                        strike=float(c.strike),
                        right=c.right,
                        exchange=c.exchange,
                        multiplier=int(c.multiplier or 100),
                    )
                )
            return contracts
        except Exception as e:
            logger.error(f"get_option_contracts IBKR error for {symbol}: {e}")
            return []

    async def get_option_chain(
        self,
        symbol: str,
    ) -> list[OptionSnapshot]:
        """
        ib.reqSecDefOptParams + reqMktData(genericTickList='100') → list[OptionSnapshot].
        """
        stock = Stock(symbol, "SMART", "USD")
        try:
            chains = self._ibkr.ib.reqSecDefOptParams(stock.symbol, "", stock.secType, stock.conId)
            if not chains:
                return []

            chain = chains[0]
            snapshots = []

            for expiry_str in list(chain.expirations)[:3]:
                for strike in list(chain.strikes):
                    for right in ("C", "P"):
                        opt = Option(symbol, expiry_str, strike, right, "SMART")
                        try:
                            self._ibkr.ib.qualifyContracts(opt)
                            ticker = self._ibkr.ib.reqMktData(
                                opt, genericTickList="100", snapshot=False
                            )
                            await asyncio.sleep(0.2)

                            exp_date = datetime.strptime(expiry_str, "%Y%m%d").date()
                            opt_contract = OptionContract(
                                underlying=symbol,
                                contract_id=str(opt.conId),
                                expiry=exp_date,
                                strike=strike,
                                right=right,
                            )
                            snapshots.append(
                                OptionSnapshot(
                                    contract=opt_contract,
                                    last=ticker.last,
                                    bid=ticker.bid,
                                    ask=ticker.ask,
                                    volume=int(ticker.volume or 0),
                                    delta=getattr(ticker.modelGreeks, "delta", None)
                                    if ticker.modelGreeks
                                    else None,
                                    gamma=getattr(ticker.modelGreeks, "gamma", None)
                                    if ticker.modelGreeks
                                    else None,
                                    theta=getattr(ticker.modelGreeks, "theta", None)
                                    if ticker.modelGreeks
                                    else None,
                                    vega=getattr(ticker.modelGreeks, "vega", None)
                                    if ticker.modelGreeks
                                    else None,
                                    iv=getattr(ticker.modelGreeks, "impliedVol", None)
                                    if ticker.modelGreeks
                                    else None,
                                )
                            )
                            self._ibkr.ib.cancelMktData(opt)
                        except Exception:
                            pass

            return snapshots
        except Exception as e:
            logger.error(f"get_option_chain IBKR error for {symbol}: {e}")
            return []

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
        ib.placeOrder(Option contract, LimitOrder/MarketOrder).
        """
        expiry_str = expiry.strftime("%Y%m%d")
        contract = Option(symbol, expiry_str, strike, right.upper(), "SMART")
        self._ibkr.ib.qualifyContracts(contract)

        action = side.upper()
        if order_type == "market":
            order = MarketOrder(action, qty)
        else:
            if limit_price is None:
                raise ValueError("limit_price required for limit option orders")
            order = LimitOrder(action, qty, limit_price, tif="DAY")

        trade = self._ibkr.ib.placeOrder(contract, order)
        await asyncio.sleep(0.3)

        return BrokerOrder(
            order_id=str(trade.order.permId or trade.order.orderId),
            symbol=symbol,
            side=side.lower(),
            qty=qty,
            order_type=order_type,
            status=trade.orderStatus.status.lower() if trade.orderStatus.status else "pending",
            filled_qty=int(trade.orderStatus.filled),
            filled_avg_price=trade.orderStatus.avgFillPrice or 0.0,
            limit_price=limit_price,
            asset_class="option",
            raw={"trade": trade},
        )

    # ── P&L ───────────────────────────────────────────────────────────────────

    async def get_pnl(self) -> PnLResult:
        """
        ib.accountValues() RealizedPnL + UnrealizedPnL → PnLResult.
        """
        realized = 0.0
        unrealized = 0.0

        for av in self._ibkr.ib.accountValues():
            if av.currency != "USD":
                continue
            if av.tag == "RealizedPnL":
                realized = float(av.value)
            elif av.tag == "UnrealizedPnL":
                unrealized = float(av.value)

        return PnLResult(
            daily_realized_pnl=realized,
            daily_unrealized_pnl=unrealized,
            total_unrealized_pnl=unrealized,
            timestamp=datetime.now(UTC),
        )


# ── Helpers ───────────────────────────────────────────────────────────────────


def _timeframe_to_duration(timeframe: str, start: datetime, end: datetime) -> str:
    """Convert timeframe + date range to an IBKR durationStr."""
    delta = end - start
    days = max(delta.days + 1, 1)
    if days <= 7:
        return f"{days} D"
    if days <= 365:
        return f"{(days // 7) + 1} W"
    return f"{(days // 365) + 1} Y"
