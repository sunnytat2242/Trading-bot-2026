"""
Alpaca adapter — implements BrokerBase using Alpaca REST APIs.

Capability map:
  Fully supported   : place_order, get_orders, cancel_order, cancel_all_orders,
                      get_positions, get_account, get_executions, get_bars,
                      get_quotes, get_trades, get_snapshots, get_pnl (derived)
  Beta / modular    : get_option_contracts, get_option_chain, place_option_order
                      (Alpaca /v2/options and /v1beta1/options endpoints)
  Limited           : scan → /v1beta1/screener/stocks/most_actives only;
                      other scan_types raise BrokerCapabilityError

P&L is derived:
  daily_total_pnl      ← latest profit_loss from /v2/account/portfolio/history
  daily_unrealized_pnl ← sum(unrealized_pl) from /v2/positions
  daily_realized_pnl   ← daily_total_pnl - daily_unrealized_pnl

Usage:
    from data.brokers import active_broker
    # do not import this directly
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime

from config.settings import settings
from data.brokers.base import (
    BrokerAccount,
    BrokerBar,
    BrokerBase,
    BrokerCapabilityError,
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

_OCC_OPTION_SYMBOL_RE = re.compile(
    r"^(?P<underlying>[A-Z]+)(?P<expiry>\d{6})(?P<right>[CP])(?P<strike>\d{8})$"
)


def _parse_optional_alpaca_timestamp(raw_ts: str | None) -> datetime | None:
    if not raw_ts:
        return None
    try:
        return datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_occ_option_symbol(contract_id: str) -> OptionContract | None:
    """
    Parse OCC option symbols like AAPL240119C00150000 into OptionContract.

    Alpaca's option snapshot endpoint returns the contract metadata in the
    contract symbol key rather than a nested "details" object, so we decode it
    here instead of dropping valid snapshots.
    """
    match = _OCC_OPTION_SYMBOL_RE.match(contract_id)
    if not match:
        return None

    expiry = match.group("expiry")
    try:
        exp_date = date(
            2000 + int(expiry[:2]),
            int(expiry[2:4]),
            int(expiry[4:6]),
        )
    except ValueError:
        return None

    return OptionContract(
        underlying=match.group("underlying"),
        contract_id=contract_id,
        expiry=exp_date,
        strike=int(match.group("strike")) / 1000.0,
        right=match.group("right"),
    )


def _enrich_missing_greeks(
    snapshots: list[OptionSnapshot],
    underlying_price: float,
    today: date | None = None,
) -> int:
    """
    Fill in None Greek fields on Alpaca option snapshots using a local BSM model.

    Alpaca's options snapshot endpoint omits delta/gamma/theta/vega for a
    significant fraction of contracts. Downstream code that defaults missing
    Greeks to 0.0 silently bypasses delta-range filters and reports zero
    portfolio Greek exposure. This helper backfills the gaps via py_vollib.

    Only fields that are currently None are written; existing values from the
    broker are preserved. Snapshots without IV are left untouched (downstream
    code must distinguish None from 0.0). Returns the number of snapshots that
    received at least one filled field — useful for telemetry.
    """
    if underlying_price <= 0 or not snapshots:
        return 0

    try:
        from core.models import OptionType
        from data.options_chain import get_greeks
    except ImportError:
        logger.warning("Greeks fallback unavailable — skipping Alpaca enrichment")
        return 0

    if today is None:
        today = date.today()

    filled_count = 0
    for snap in snapshots:
        iv = snap.iv
        if iv is None or iv <= 0:
            continue
        if (
            snap.delta is not None
            and snap.gamma is not None
            and snap.theta is not None
            and snap.vega is not None
        ):
            continue

        dte = (snap.contract.expiry - today).days
        if dte <= 0:
            continue

        opt_type = OptionType.CALL if snap.contract.right.upper() == "C" else OptionType.PUT
        greeks = get_greeks(
            strike=float(snap.contract.strike),
            underlying_price=underlying_price,
            iv=float(iv),
            dte=dte,
            option_type=opt_type,
        )
        # get_greeks returns all-zero on internal failure; treat that as no-op.
        if greeks.delta == 0.0 and greeks.gamma == 0.0:
            continue

        wrote_any = False
        if snap.delta is None:
            snap.delta = greeks.delta
            wrote_any = True
        if snap.gamma is None:
            snap.gamma = greeks.gamma
            wrote_any = True
        if snap.theta is None:
            snap.theta = greeks.theta
            wrote_any = True
        if snap.vega is None:
            snap.vega = greeks.vega
            wrote_any = True
        if wrote_any:
            filled_count += 1

    return filled_count


class AlpacaBroker(BrokerBase):
    """
    BrokerBase adapter backed by AlpacaConnector (httpx REST).

    Delegates all HTTP calls to the AlpacaConnector singleton.
    This class handles translation of Alpaca JSON into unified types.

    Pass an explicit ``connector`` to route orders to a different Alpaca
    account (e.g. a dedicated index-reaction paper account).
    """

    def __init__(self, connector=None):
        if connector is not None:
            self._alpaca = connector
        else:
            from data.alpaca_connector import alpaca as _alpaca

            self._alpaca = _alpaca

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def connect(self) -> bool:
        return await self._alpaca.connect()

    async def disconnect(self) -> None:
        await self._alpaca.disconnect()

    @property
    def is_connected(self) -> bool:
        return self._alpaca.connected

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
        """POST /v2/orders → BrokerOrder."""
        raw = await self._alpaca.place_order(
            symbol=symbol,
            qty=qty,
            side=side.lower(),
            order_type=order_type,
            limit_price=limit_price,
            time_in_force=time_in_force,
        )
        return _order_from_alpaca(raw)

    async def get_orders(self, status: str = "open") -> list[BrokerOrder]:
        """GET /v2/orders?status={status} → list[BrokerOrder]."""
        client = await self._alpaca.api_client()
        resp = await client.get("/orders", params={"status": status, "limit": 500})
        resp.raise_for_status()
        return [_order_from_alpaca(o) for o in resp.json()]

    async def get_order(self, order_id: str) -> dict:
        """GET /v2/orders/{order_id} → raw Alpaca order dict (incl. legs)."""
        return await self._alpaca.get_order(order_id)

    async def cancel_order(self, order_id: str) -> bool:
        """DELETE /v2/orders/{order_id} → bool."""
        return await self._alpaca.cancel_order(order_id)

    async def cancel_all_orders(self) -> int:
        """DELETE /v2/orders → count cancelled."""
        client = await self._alpaca.api_client()
        resp = await client.delete("/orders")
        if resp.status_code in (200, 204, 207):
            cancelled = resp.json() if resp.status_code == 207 else []
            count = len(cancelled) if isinstance(cancelled, list) else 0
            logger.info(f"Alpaca cancel_all_orders: {count} cancelled")
            return count
        logger.warning(f"cancel_all_orders failed: {resp.status_code}")
        return 0

    # ── Positions & Account ───────────────────────────────────────────────────

    async def get_positions(self) -> list[BrokerPosition]:
        """GET /v2/positions → list[BrokerPosition]."""
        raw_list = await self._alpaca.get_positions()
        return [_position_from_alpaca(p) for p in raw_list]

    async def get_account(self) -> BrokerAccount:
        """GET /v2/account → BrokerAccount."""
        raw = await self._alpaca.get_account()
        return BrokerAccount(
            account_id=raw.get("id", ""),
            equity=float(raw.get("equity", 0)),
            cash=float(raw.get("cash", 0)),
            buying_power=float(raw.get("buying_power", 0)),
            gross_position_value=float(raw.get("long_market_value", 0))
            + abs(float(raw.get("short_market_value", 0))),
            maintenance_margin=float(raw.get("maintenance_margin", 0)),
            raw=raw,
        )

    async def get_executions(
        self,
        since: datetime | None = None,
    ) -> list[BrokerExecution]:
        """
        GET /v2/account/activities?activity_type=FILL → list[BrokerExecution].
        """
        params: dict = {"activity_type": "FILL", "page_size": 500}
        if since:
            params["after"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")

        try:
            client = await self._alpaca.api_client()
            resp = await client.get("/account/activities", params=params)
            resp.raise_for_status()
            executions = []
            for item in resp.json():
                ts_str = item.get("transaction_time", "")
                try:
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                except Exception:
                    ts = datetime.now(UTC)

                executions.append(
                    BrokerExecution(
                        execution_id=item.get("id", ""),
                        order_id=item.get("order_id", ""),
                        symbol=item.get("symbol", ""),
                        side=item.get("side", "").lower(),
                        qty=int(float(item.get("qty", 0))),
                        price=float(item.get("price", 0)),
                        timestamp=ts,
                        realized_pnl=0.0,  # Alpaca FILL activities don't include realized PnL
                        raw=item,
                    )
                )
            return executions
        except Exception as e:
            logger.error(f"get_executions Alpaca error: {e}")
            return []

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
        GET /v2/stocks/{symbol}/bars → list[BrokerBar].

        timeframe: "1Day" | "1Hour" | "5Min" | "1Min" (Alpaca format)
        """
        feed = settings.alpaca.stock_feed
        params = {
            "timeframe": timeframe,
            "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "limit": limit,
            "feed": feed,
            "adjustment": "all",
        }
        try:
            data_client = await self._alpaca.data_client()
            resp = await data_client.get(f"/v2/stocks/{symbol}/bars", params=params)
            resp.raise_for_status()
            bars = []
            for b in resp.json().get("bars") or []:
                ts_str = b.get("t", "")
                try:
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                except Exception:
                    ts = datetime.now(UTC)
                bars.append(
                    BrokerBar(
                        symbol=symbol,
                        timestamp=ts,
                        open=float(b.get("o", 0)),
                        high=float(b.get("h", 0)),
                        low=float(b.get("l", 0)),
                        close=float(b.get("c", 0)),
                        volume=int(b.get("v", 0)),
                        vwap=float(b.get("vw")) if b.get("vw") else None,
                    )
                )
            return bars
        except Exception as e:
            logger.error(f"get_bars Alpaca error for {symbol}: {e}")
            return []

    async def get_quotes(self, symbols: list[str]) -> dict[str, BrokerQuote]:
        """
        GET /v2/stocks/quotes/latest?symbols=... → dict[symbol, BrokerQuote].
        """
        try:
            feed = settings.alpaca.stock_feed
            data_client = await self._alpaca.data_client()
            resp = await data_client.get(
                "/v2/stocks/quotes/latest",
                params={"symbols": ",".join(symbols), "feed": feed},
            )
            resp.raise_for_status()
            quotes = {}
            for sym, q in resp.json().get("quotes", {}).items():
                ts_str = q.get("t", "")
                try:
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                except Exception:
                    ts = None
                quotes[sym] = BrokerQuote(
                    symbol=sym,
                    bid=float(q["bp"]) if q.get("bp") else None,
                    ask=float(q["ap"]) if q.get("ap") else None,
                    bid_size=int(q.get("bs", 0)),
                    ask_size=int(q.get("as", 0)),
                    timestamp=ts,
                )
            return quotes
        except Exception as e:
            logger.error(f"get_quotes Alpaca error: {e}")
            return {}

    async def get_trades(
        self,
        symbol: str,
        limit: int = 100,
    ) -> list[BrokerTradeTick]:
        """
        GET /v2/stocks/{symbol}/trades → list[BrokerTradeTick].
        """
        try:
            feed = settings.alpaca.stock_feed
            data_client = await self._alpaca.data_client()
            resp = await data_client.get(
                f"/v2/stocks/{symbol}/trades",
                params={"limit": limit, "feed": feed},
            )
            resp.raise_for_status()
            ticks = []
            for t in resp.json().get("trades", []):
                ts_str = t.get("t", "")
                try:
                    ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                except Exception:
                    ts = datetime.now(UTC)
                ticks.append(
                    BrokerTradeTick(
                        symbol=symbol,
                        price=float(t.get("p", 0)),
                        size=int(t.get("s", 0)),
                        timestamp=ts,
                        conditions=t.get("c", []),
                    )
                )
            return ticks
        except Exception as e:
            logger.error(f"get_trades Alpaca error for {symbol}: {e}")
            return []

    async def get_snapshots(
        self,
        symbols: list[str],
    ) -> dict[str, BrokerSnapshot]:
        """GET /v2/stocks/snapshots → dict[symbol, BrokerSnapshot]."""
        raw = await self._alpaca.get_snapshots(symbols)
        return {
            sym: BrokerSnapshot(
                symbol=sym,
                last=float(snap["last"]),
                bid=snap.get("bid"),
                ask=snap.get("ask"),
                volume=int(snap.get("volume", 0)),
                spread=snap.get("spread"),
                day_open=snap.get("day_open"),
                day_high=snap.get("day_high"),
                day_low=snap.get("day_low"),
                prev_close=snap.get("prev_close"),
                source=str(snap.get("source") or f"alpaca:{settings.alpaca.stock_feed}"),
            )
            for sym, snap in raw.items()
        }

    # ── Scanner (limited) ─────────────────────────────────────────────────────

    # Alpaca screener coverage:
    #   TOP_PERC_GAIN / top_pct_gain  → /v1beta1/screener/stocks/movers (gainers)
    #   HOT_BY_VOLUME / hot_by_volume → /v1beta1/screener/stocks/most-actives
    #   HIGH_VS_13W_HL               → no equivalent, raises BrokerCapabilityError
    _SCAN_GAINERS = {"TOP_PERC_GAIN", "top_pct_gain"}
    _SCAN_ACTIVES = {"HOT_BY_VOLUME", "hot_by_volume", "most_actives", "top_volume"}
    _SCAN_NO_EQUIV = {"HIGH_VS_13W_HL", "high_52w"}

    async def scan(
        self,
        scan_type: str,
        **kwargs,
    ) -> list[ScannerResult]:
        """
        Route to Alpaca screener endpoints by scan_type:

          TOP_PERC_GAIN / top_pct_gain  → GET /v1beta1/screener/stocks/movers
                                          (gainers, sorted by change_percent desc)
          HOT_BY_VOLUME / hot_volume    → GET /v1beta1/screener/stocks/most-actives
                                          (by volume)
          HIGH_VS_13W_HL               → raises BrokerCapabilityError
                                          (no Alpaca equivalent for 52w breakout)
        """
        top = kwargs.get("number_of_rows", kwargs.get("top", 50))

        if scan_type in self._SCAN_NO_EQUIV:
            raise BrokerCapabilityError(
                f"Alpaca has no equivalent for scan_type='{scan_type}' "
                f"(52-week high/low breakout). Use broker=ibkr for this scan."
            )

        if scan_type in self._SCAN_GAINERS:
            return await self._scan_movers(scan_type, top=top, side="gainers")

        if scan_type in self._SCAN_ACTIVES:
            return await self._scan_most_actives(scan_type, top=top)

        raise BrokerCapabilityError(
            f"Alpaca scanner does not support scan_type='{scan_type}'. "
            f"Supported: gainers ({self._SCAN_GAINERS}), "
            f"most-actives ({self._SCAN_ACTIVES})."
        )

    async def _scan_movers(
        self, scan_type: str, top: int, side: str = "gainers"
    ) -> list[ScannerResult]:
        """GET /v1beta1/screener/stocks/movers → top gainers."""
        try:
            resp = await self._alpaca._data_client.get(
                "/v1beta1/screener/stocks/movers",
                params={"top": top},
            )
            resp.raise_for_status()
            items = resp.json().get(side, [])
            return [
                ScannerResult(
                    symbol=item.get("symbol", ""),
                    rank=i + 1,
                    scan_type=scan_type,
                    extra={
                        "change": item.get("change", 0.0),
                        "change_percent": item.get("change_percent", 0.0),
                        "price": item.get("price", 0.0),
                    },
                )
                for i, item in enumerate(items)
            ]
        except BrokerCapabilityError:
            raise
        except Exception as e:
            logger.error(f"Alpaca movers scan error: {e}")
            return []

    async def _scan_most_actives(self, scan_type: str, top: int) -> list[ScannerResult]:
        """GET /v1beta1/screener/stocks/most-actives → by volume."""
        try:
            data_client = await self._alpaca.data_client()
            resp = await data_client.get(
                "/v1beta1/screener/stocks/most-actives",
                params={"by": "volume", "top": top},
            )
            resp.raise_for_status()
            items = resp.json().get("most_actives", [])
            return [
                ScannerResult(
                    symbol=item.get("symbol", ""),
                    rank=i + 1,
                    scan_type=scan_type,
                    extra={
                        "volume": item.get("volume", 0),
                        "trade_count": item.get("trade_count", 0),
                    },
                )
                for i, item in enumerate(items)
            ]
        except BrokerCapabilityError:
            raise
        except Exception as e:
            logger.error(f"Alpaca most-actives scan error: {e}")
            return []

    # ── Options (beta) ────────────────────────────────────────────────────────

    async def get_option_contracts(
        self,
        symbol: str,
        expiry: date | None = None,
        right: str | None = None,
        strike_range: tuple[float, float] | None = None,
    ) -> list[OptionContract]:
        """
        GET /v2/options/contracts → list[OptionContract].   [Alpaca beta]
        """
        params: dict = {"underlying_symbols": symbol, "limit": 1000}
        if expiry:
            params["expiration_date"] = expiry.isoformat()
        if right:
            params["type"] = "call" if right.upper() == "C" else "put"
        if strike_range:
            params["strike_price_gte"] = str(strike_range[0])
            params["strike_price_lte"] = str(strike_range[1])

        try:
            client = await self._alpaca.api_client()
            resp = await client.get("/options/contracts", params=params)
            resp.raise_for_status()
            contracts = []
            for c in resp.json().get("option_contracts", []):
                try:
                    exp_date = date.fromisoformat(c["expiration_date"])
                except Exception:
                    continue
                contracts.append(
                    OptionContract(
                        underlying=symbol,
                        contract_id=c.get("symbol", ""),
                        expiry=exp_date,
                        strike=float(c.get("strike_price", 0)),
                        right="C" if c.get("type", "").lower() == "call" else "P",
                        exchange=c.get("primary_exchange", ""),
                    )
                )
            return contracts
        except Exception as e:
            logger.error(f"get_option_contracts Alpaca error for {symbol}: {e}")
            return []

    async def get_option_chain(
        self,
        symbol: str,
    ) -> list[OptionSnapshot]:
        """
        GET /v1beta1/options/snapshots/{symbol} → list[OptionSnapshot].   [beta]
        """
        try:
            data_client = await self._alpaca.data_client()
            snapshots = []
            page_token: str | None = None

            while True:
                params = {"feed": "indicative", "limit": 1000}
                if page_token:
                    params["page_token"] = page_token

                resp = await data_client.get(
                    f"/v1beta1/options/snapshots/{symbol}",
                    params=params,
                )
                resp.raise_for_status()
                body = resp.json()

                for contract_sym, snap in body.get("snapshots", {}).items():
                    opt_contract = _parse_occ_option_symbol(contract_sym)
                    if not opt_contract:
                        continue

                    latest_quote = snap.get("latestQuote", {})
                    latest_trade = snap.get("latestTrade", {})
                    greeks = snap.get("greeks", {})
                    snapshot_ts = _parse_optional_alpaca_timestamp(
                        latest_quote.get("t") or latest_trade.get("t")
                    )
                    snapshots.append(
                        OptionSnapshot(
                            contract=opt_contract,
                            timestamp=snapshot_ts,
                            last=float(latest_trade.get("p")) if latest_trade.get("p") else None,
                            bid=float(latest_quote.get("bp")) if latest_quote.get("bp") else None,
                            ask=float(latest_quote.get("ap")) if latest_quote.get("ap") else None,
                            volume=int(snap.get("dailyBar", {}).get("v", 0)),
                            open_interest=(
                                int(snap.get("openInterest"))
                                if snap.get("openInterest") is not None
                                else int(snap.get("open_interest"))
                                if snap.get("open_interest") is not None
                                else None
                            ),
                            iv=float(snap.get("impliedVolatility"))
                            if snap.get("impliedVolatility")
                            else None,
                            delta=float(greeks.get("delta")) if greeks.get("delta") else None,
                            gamma=float(greeks.get("gamma")) if greeks.get("gamma") else None,
                            theta=float(greeks.get("theta")) if greeks.get("theta") else None,
                            vega=float(greeks.get("vega")) if greeks.get("vega") else None,
                        )
                    )

                page_token = body.get("next_page_token")
                if not page_token:
                    break

            await self._enrich_chain_greeks(symbol, snapshots)
            return snapshots
        except Exception as e:
            logger.error(f"get_option_chain Alpaca error for {symbol}: {e}")
            return []

    async def _enrich_chain_greeks(
        self,
        symbol: str,
        snapshots: list[OptionSnapshot],
    ) -> None:
        """
        Fill missing Greeks on the chain via local BSM. Best-effort — failures
        log and return without disturbing the snapshots.
        """
        if not snapshots:
            return
        needs_fill = any(
            (s.delta is None or s.gamma is None or s.theta is None or s.vega is None)
            and s.iv is not None
            and s.iv > 0
            for s in snapshots
        )
        if not needs_fill:
            return
        try:
            underlying = await self.get_snapshots([symbol])
        except Exception as exc:
            logger.warning(
                "Greeks fallback skipped for %s — underlying snapshot fetch failed: %s",
                symbol,
                exc,
            )
            return
        snap = underlying.get(symbol)
        if snap is None or snap.last is None or snap.last <= 0:
            return
        filled = _enrich_missing_greeks(snapshots, float(snap.last))
        if filled:
            logger.info(
                "Filled BSM Greeks for %d/%d %s contracts (Alpaca returned partial)",
                filled,
                len(snapshots),
                symbol,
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
        POST /v2/orders with option fields.   [Alpaca beta]

        Uses the option contract symbol format e.g. AAPL240119C00150000.
        """
        # Alpaca option order: specify the option symbol directly as `symbol`
        # format: {underlying}{YYMMDD}{C/P}{strike*1000 padded to 8 digits}
        exp_str = expiry.strftime("%y%m%d")
        strike_int = int(strike * 1000)
        normalized_right = str(right or "").strip().upper()
        if normalized_right == "CALL":
            normalized_right = "C"
        elif normalized_right == "PUT":
            normalized_right = "P"
        option_symbol = f"{symbol}{exp_str}{normalized_right}{strike_int:08d}"

        payload: dict = {
            "symbol": option_symbol,
            "qty": str(qty),
            "side": side.lower(),
            "type": order_type,
            "time_in_force": "day",
        }
        if order_type == "limit" and limit_price:
            payload["limit_price"] = str(round(limit_price, 2))
        if position_intent:
            payload["position_intent"] = position_intent

        try:
            client = await self._alpaca.api_client()
            resp = await client.post("/orders", json=payload)
            if not resp.is_success:
                body = ""
                try:
                    body = resp.text
                except Exception:
                    pass
                logger.error(
                    "place_option_order Alpaca HTTP %s: symbol=%s side=%s qty=%s body=%s",
                    resp.status_code,
                    payload.get("symbol"),
                    payload.get("side"),
                    payload.get("qty"),
                    body,
                )
            resp.raise_for_status()
            raw = resp.json()
            order = _order_from_alpaca(raw)
            order.asset_class = "option"
            return order
        except Exception as e:
            logger.error(f"place_option_order Alpaca error: {e}")
            raise

    async def place_credit_spread_order(
        self,
        symbol: str,
        expiry: date,
        right: str,
        short_strike: float,
        long_strike: float,
        qty: int,
        short_limit_price: float | None = None,
        long_limit_price: float | None = None,
    ) -> tuple[BrokerOrder, BrokerOrder]:
        """
        Place a two-leg credit spread: SELL short_strike + BUY long_strike.

        For BULL_PUT_SPREAD: right="P", short_strike > long_strike (short is closer to ATM).
        For BEAR_CALL_SPREAD: right="C", short_strike < long_strike.

        Returns (short_order, long_order).
        """
        short_order = await self.place_option_order(
            symbol=symbol,
            right=right,
            expiry=expiry,
            strike=short_strike,
            qty=qty,
            side="sell",
            order_type="limit" if short_limit_price else "market",
            limit_price=short_limit_price,
            position_intent="sell_to_open",
        )
        long_order = await self.place_option_order(
            symbol=symbol,
            right=right,
            expiry=expiry,
            strike=long_strike,
            qty=qty,
            side="buy",
            order_type="limit" if long_limit_price else "market",
            limit_price=long_limit_price,
            position_intent="buy_to_open",
        )
        return short_order, long_order

    @staticmethod
    def _build_occ_symbol(underlying: str, right: str, expiry: date, strike: float) -> str:
        exp_str = expiry.strftime("%y%m%d")
        strike_int = int(strike * 1000)
        normalized_right = str(right or "").strip().upper()
        if normalized_right == "CALL":
            normalized_right = "C"
        elif normalized_right == "PUT":
            normalized_right = "P"
        return f"{underlying}{exp_str}{normalized_right}{strike_int:08d}"

    async def place_multi_leg_option_order(
        self,
        *,
        underlying: str,
        legs: list[dict],
        qty: int = 1,
        net_limit_price: float | None = None,
    ) -> BrokerOrder:
        """
        Submit all legs as one atomic mleg order so Alpaca recognises the spread
        and applies defined-risk margin instead of cash-secured collateral.

        Each leg dict: {right, expiry (date), strike (float), side, position_intent}
        net_limit_price: minimum net credit per spread (positive = receiving credit).
        """
        order_type = "limit" if net_limit_price is not None else "market"
        payload: dict = {
            "order_class": "mleg",
            "qty": str(qty),
            "type": order_type,
            "time_in_force": "day",
        }
        if order_type == "limit" and net_limit_price is not None:
            payload["limit_price"] = str(round(net_limit_price, 2))

        payload["legs"] = [
            {
                "symbol": self._build_occ_symbol(
                    underlying=underlying,
                    right=leg["right"],
                    expiry=leg["expiry"],
                    strike=leg["strike"],
                ),
                "side": str(leg["side"]).lower(),
                "ratio_qty": "1",
                "position_intent": leg.get("position_intent", ""),
            }
            for leg in legs
        ]

        try:
            client = await self._alpaca.api_client()
            resp = await client.post("/orders", json=payload)
            if not resp.is_success:
                body = ""
                try:
                    body = resp.text
                except Exception:
                    pass
                logger.error(
                    "place_multi_leg_option_order Alpaca HTTP %s: underlying=%s legs=%s body=%s",
                    resp.status_code,
                    underlying,
                    [leg.get("symbol", "") for leg in payload.get("legs", [])],
                    body,
                )
            resp.raise_for_status()
            raw = resp.json()
            order = _order_from_alpaca(raw)
            order.asset_class = "option"
            return order
        except Exception as e:
            logger.error(f"place_multi_leg_option_order Alpaca error: {e}")
            raise

    # ── P&L (derived) ─────────────────────────────────────────────────────────

    async def get_pnl(self) -> PnLResult:
        """
        Derived P&L:
          daily_total      ← latest profit_loss from /v2/account/portfolio/history
          daily_unrealized ← sum(unrealized_pl) from /v2/positions

        Alpaca does not expose a documented "PNL" account activity type, so we
        derive realized P&L from the total day P&L minus current unrealized P&L.
        """
        now = datetime.now(UTC)
        daily_total = 0.0

        # Total day P&L: use the latest portfolio history sample.
        try:
            client = await self._alpaca.api_client()
            resp = await client.get(
                "/account/portfolio/history",
                params={
                    "period": "1D",
                    "timeframe": "5Min",
                    "extended_hours": "true",
                },
            )
            if resp.status_code == 200:
                payload = resp.json()
                profit_loss = payload.get("profit_loss") or []
                if profit_loss:
                    daily_total = float(profit_loss[-1] or 0.0)
        except Exception as e:
            logger.warning(f"get_pnl: portfolio history fetch failed ({e}), total=0")

        # Unrealized: sum from open positions
        daily_unrealized = 0.0
        try:
            positions = await self._alpaca.get_positions()
            for p in positions:
                daily_unrealized += float(p.get("unrealized_pl", 0) or 0)
        except Exception as e:
            logger.warning(f"get_pnl: positions fetch failed ({e}), unrealized=0")

        daily_realized = daily_total - daily_unrealized

        return PnLResult(
            daily_realized_pnl=daily_realized,
            daily_unrealized_pnl=daily_unrealized,
            total_unrealized_pnl=daily_unrealized,
            timestamp=now,
        )


# ── Translation helpers ───────────────────────────────────────────────────────


def _order_from_alpaca(raw: dict) -> BrokerOrder:
    ts_str = raw.get("created_at", "")
    try:
        created_at = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    except Exception:
        created_at = None

    qty_str = raw.get("qty") or raw.get("notional") or "0"
    filled_qty_str = raw.get("filled_qty", "0") or "0"
    filled_price_str = raw.get("filled_avg_price") or "0"
    limit_str = raw.get("limit_price")

    return BrokerOrder(
        order_id=raw.get("id", ""),
        symbol=raw.get("symbol", ""),
        side=raw.get("side", "").lower(),
        qty=int(float(qty_str)),
        order_type=raw.get("type", "market").lower(),
        status=raw.get("status", "").lower(),
        filled_qty=int(float(filled_qty_str)),
        filled_avg_price=float(filled_price_str),
        limit_price=float(limit_str) if limit_str else None,
        asset_class=raw.get("asset_class", "us_equity"),
        created_at=created_at,
        raw=raw,
    )


def _position_from_alpaca(raw: dict) -> BrokerPosition:
    qty = int(float(raw.get("qty", 0) or 0))
    # Alpaca can represent short options in two different ways depending on the
    # endpoint/account state:
    # - qty already signed negative with side="short"
    # - qty positive with side="short"
    # Preserve an already-signed quantity and only derive the sign from side
    # when Alpaca gave us a positive absolute quantity.
    if qty > 0 and raw.get("side", "long") == "short":
        qty = -qty

    return BrokerPosition(
        symbol=raw.get("symbol", ""),
        qty=qty,
        avg_entry_price=float(raw.get("avg_entry_price", 0)),
        market_value=float(raw.get("market_value", 0)),
        unrealized_pl=float(raw.get("unrealized_pl", 0) or 0),
        unrealized_plpc=float(raw.get("unrealized_plpc", 0) or 0),
        asset_class=raw.get("asset_class", "us_equity"),
        raw=raw,
    )
