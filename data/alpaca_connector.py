"""
Alpaca REST connector for paper trading.

Provides market data snapshots and stock order execution via Alpaca's REST API.
Used alongside IBKR (which provides scanner discovery only).

Usage:
    from data.alpaca_connector import alpaca
    await alpaca.connect()
    snaps = await alpaca.get_snapshots(["AAPL", "NVDA"])
    order = await alpaca.place_order("AAPL", 10, "buy", "market")
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from config.settings import settings

logger = logging.getLogger(__name__)


class AlpacaConnector:
    """Lightweight async REST client for Alpaca paper trading.

    When constructed without arguments, credentials are pulled from
    ``settings.alpaca`` at connect-time.  Pass explicit credentials to
    create a second connector for a different Alpaca account (e.g. a
    dedicated index-reaction paper account).
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        base_url: str | None = None,
        data_url: str | None = None,
    ):
        self._api_key = api_key
        self._api_secret = api_secret
        self._base_url = base_url
        self._data_url = data_url
        self._client: httpx.AsyncClient | None = None
        self._data_client: httpx.AsyncClient | None = None
        self._connect_lock = asyncio.Lock()
        self.connected: bool = False
        self.account_id: str = ""

    async def _reset_clients_unlocked(self) -> None:
        """Close and clear HTTP clients. Caller must hold _connect_lock."""
        if self._client:
            await self._client.aclose()
            self._client = None
        if self._data_client:
            await self._data_client.aclose()
            self._data_client = None
        self.connected = False

    # ---- Connection ----

    async def connect(self) -> bool:
        """Verify Alpaca credentials by calling GET /v2/account."""
        async with self._connect_lock:
            if self.connected and self._client is not None and self._data_client is not None:
                return True

            try:
                if self._client is not None:
                    await self._client.aclose()
                if self._data_client is not None:
                    await self._data_client.aclose()

                headers = {
                    "APCA-API-KEY-ID": self._api_key or settings.alpaca.api_key,
                    "APCA-API-SECRET-KEY": self._api_secret or settings.alpaca.api_secret,
                }

                self._client = httpx.AsyncClient(
                    base_url=self._base_url or settings.alpaca.base_url,
                    headers=headers,
                    timeout=30.0,
                )
                self._data_client = httpx.AsyncClient(
                    base_url=self._data_url or settings.alpaca.data_url,
                    headers=headers,
                    timeout=30.0,
                )

                resp = await self._client.get("/account")
                if resp.status_code != 200:
                    logger.error(f"Alpaca auth failed: {resp.status_code} {resp.text}")
                    await self._reset_clients_unlocked()
                    return False

                acct = resp.json()
                self.account_id = acct.get("id", "")
                self.connected = True

                equity = acct.get("equity", "?")
                buying_power = acct.get("buying_power", "?")
                status = acct.get("status", "?")
                logger.info(
                    f"Alpaca connected — account={self.account_id[:8]}... "
                    f"equity=${equity} buying_power=${buying_power} status={status}"
                )
                return True

            except Exception as e:
                logger.error(f"Alpaca connect failed: {e}")
                await self._reset_clients_unlocked()
                return False

    async def disconnect(self) -> None:
        """Close HTTP clients."""
        async with self._connect_lock:
            await self._reset_clients_unlocked()
            logger.info("Alpaca disconnected")

    async def api_client(self) -> httpx.AsyncClient:
        """Return an authenticated trading client, reconnecting if needed."""
        if self._client is None or not self.connected:
            connected = await self.connect()
            if not connected or self._client is None:
                raise RuntimeError("Alpaca trading client is not connected")
        return self._client

    async def data_client(self) -> httpx.AsyncClient:
        """Return an authenticated market-data client, reconnecting if needed."""
        if self._data_client is None or not self.connected:
            connected = await self.connect()
            if not connected or self._data_client is None:
                raise RuntimeError("Alpaca data client is not connected")
        return self._data_client

    # ---- Account ----

    async def get_account(self) -> dict:
        """GET /v2/account → full account info."""
        client = await self.api_client()
        resp = await client.get("/account")
        resp.raise_for_status()
        return resp.json()

    async def get_account_value(self) -> float:
        """Return portfolio equity as float."""
        acct = await self.get_account()
        return float(acct.get("equity", 0))

    # ---- Market Data ----

    async def get_snapshots(self, symbols: list[str]) -> dict[str, dict]:
        """
        Batch stock snapshots via Alpaca data API.

        GET /v2/stocks/snapshots?symbols=AAPL,MSFT,...&feed={settings.alpaca.stock_feed}
        Returns {symbol: {last, bid, ask, volume, ...}}
        Batches into chunks of 100 (Alpaca limit).
        """
        all_results = {}
        chunk_size = 100
        feed = settings.alpaca.stock_feed

        for i in range(0, len(symbols), chunk_size):
            chunk = symbols[i : i + chunk_size]
            symbols_str = ",".join(chunk)

            try:
                data_client = await self.data_client()
                resp = await data_client.get(
                    "/v2/stocks/snapshots",
                    params={"symbols": symbols_str, "feed": feed},
                )
                if resp.status_code != 200:
                    logger.warning(f"Alpaca snapshots error: {resp.status_code} {resp.text[:200]}")
                    continue

                data = resp.json()
                for sym, snap in data.items():
                    trade = snap.get("latestTrade", {})
                    quote = snap.get("latestQuote", {})
                    daily = snap.get("dailyBar", {})
                    prev = snap.get("prevDailyBar", {})

                    last = trade.get("p", 0) or daily.get("c", 0) or prev.get("c", 0)
                    bid = quote.get("bp")
                    ask = quote.get("ap")
                    vol = daily.get("v", 0)
                    spread = (ask - bid) if (ask and bid and ask > 0 and bid > 0) else None

                    # During pre-market, dailyBar = yesterday's completed session.
                    # prevDailyBar = two days ago. Use dailyBar.c as prev_close so
                    # gap calculations compare against the actual prior close, not T-2.
                    prev_close_val = daily.get("c") or prev.get("c")

                    if last and last > 0:
                        all_results[sym] = {
                            "ticker": sym,
                            "contract": None,
                            "last": float(last),
                            "bid": float(bid) if bid else None,
                            "ask": float(ask) if ask else None,
                            "volume": int(vol) if vol else 0,
                            "spread": spread,
                            "day_open": float(daily.get("o")) if daily.get("o") else None,
                            "day_high": float(daily.get("h")) if daily.get("h") else None,
                            "day_low": float(daily.get("l")) if daily.get("l") else None,
                            "prev_close": float(prev_close_val) if prev_close_val else None,
                            "source": f"alpaca:{feed}",
                        }

            except Exception as e:
                logger.error(f"Alpaca snapshot batch failed: {e}")

        logger.info(f"Alpaca snapshots: {len(all_results)}/{len(symbols)} tickers priced")
        return all_results

    async def get_indicators(self, symbol: str) -> dict[str, float]:
        """Fetch RSI-14, MACD histogram, and ADX-14 from Alpaca's indicator API.

        Used as a fallback when local bar history is insufficient for
        compute_confirming_indicators() (<35 bars).  Returns {} on any failure
        so the caller can gracefully degrade without blocking a trade.

        Note: Alpaca uses standard EMA smoothing (α=2/15) rather than Wilder's
        (α=1/14).  For RSI ≥/≤ 50 thresholds the difference is ~2–3 points —
        only relevant when RSI sits exactly at 50, which is the least actionable
        case anyway.
        """
        result: dict[str, float] = {}
        try:
            client = await self.data_client()
            feed = settings.alpaca.stock_feed

            rsi_resp, macd_resp, adx_resp = await asyncio.gather(
                client.get(
                    f"/v2/stocks/{symbol}/indicators/rsi",
                    params={"timeframe": "1Day", "period": 14, "limit": 1, "feed": feed},
                ),
                client.get(
                    f"/v2/stocks/{symbol}/indicators/macd",
                    params={
                        "timeframe": "1Day",
                        "fast_period": 12,
                        "slow_period": 26,
                        "signal_period": 9,
                        "limit": 1,
                        "feed": feed,
                    },
                ),
                client.get(
                    f"/v2/stocks/{symbol}/indicators/adx",
                    params={"timeframe": "1Day", "period": 14, "limit": 1, "feed": feed},
                ),
                return_exceptions=True,
            )

            if not isinstance(rsi_resp, Exception) and rsi_resp.status_code == 200:
                rsi_data = rsi_resp.json()
                rsi_values = rsi_data.get("values", []) if isinstance(rsi_data, dict) else []
                if rsi_values:
                    result["rsi_14"] = float(rsi_values[0].get("value", 50.0))

            if not isinstance(macd_resp, Exception) and macd_resp.status_code == 200:
                macd_data = macd_resp.json()
                macd_values = macd_data.get("values", []) if isinstance(macd_data, dict) else []
                if macd_values:
                    v = macd_values[0]
                    macd_line = float(v.get("macd", 0.0))
                    signal_line = float(v.get("signal", 0.0))
                    result["macd_histogram"] = macd_line - signal_line

            if not isinstance(adx_resp, Exception) and adx_resp.status_code == 200:
                adx_data = adx_resp.json()
                adx_values = adx_data.get("values", []) if isinstance(adx_data, dict) else []
                if adx_values:
                    result["adx_14"] = float(adx_values[0].get("value", 0.0))

        except Exception as e:
            logger.debug("Alpaca indicator fetch failed for %s: %s", symbol, e)

        return result

    # ---- Positions ----

    async def get_positions(self) -> list[dict]:
        """GET /v2/positions → list of position dicts."""
        client = await self.api_client()
        resp = await client.get("/positions")
        resp.raise_for_status()
        return resp.json()

    # ---- Orders ----

    async def place_order(
        self,
        symbol: str,
        qty: int,
        side: str = "buy",
        order_type: str = "market",
        limit_price: float | None = None,
        time_in_force: str = "day",
    ) -> dict:
        """
        POST /v2/orders → place a stock order.

        Args:
            symbol: Stock ticker (e.g., "AAPL")
            qty: Number of shares
            side: "buy" or "sell"
            order_type: "market" or "limit"
            limit_price: Required if order_type is "limit"
            time_in_force: "day", "gtc", "ioc"
        """
        payload = {
            "symbol": symbol,
            "qty": str(qty),
            "side": side,
            "type": order_type,
            "time_in_force": time_in_force,
        }
        if order_type == "limit" and limit_price:
            payload["limit_price"] = str(round(limit_price, 2))

        logger.info(
            f"Alpaca order: {side} {qty} {symbol} @ {order_type} "
            f"{'$'+str(limit_price) if limit_price else ''}"
        )

        client = await self.api_client()
        resp = await client.post("/orders", json=payload)
        if resp.status_code not in (200, 201):
            logger.error(f"Alpaca order failed: {resp.status_code} {resp.text[:300]}")
            resp.raise_for_status()

        order = resp.json()
        logger.info(f"Alpaca order placed: id={order['id'][:8]}... status={order['status']}")
        return order

    async def get_order(self, order_id: str) -> dict:
        """GET /v2/orders/{order_id} → order status."""
        client = await self.api_client()
        resp = await client.get(f"/orders/{order_id}")
        resp.raise_for_status()
        return resp.json()

    async def cancel_order(self, order_id: str) -> bool:
        """DELETE /v2/orders/{order_id} → cancel unfilled order."""
        client = await self.api_client()
        resp = await client.delete(f"/orders/{order_id}")
        if resp.status_code in (200, 204):
            logger.info(f"Alpaca order cancelled: {order_id[:8]}...")
            return True
        logger.warning(f"Alpaca cancel failed: {resp.status_code} {resp.text[:200]}")
        return False

    async def wait_for_fill(self, order_id: str, timeout_sec: float = 30) -> tuple[bool, float]:
        """
        Poll order until filled or timeout.

        Returns (filled: bool, avg_fill_price: float).
        """
        elapsed = 0.0
        poll_interval = 0.5

        while elapsed < timeout_sec:
            order = await self.get_order(order_id)
            status = order.get("status", "")

            if status == "filled":
                avg_price = float(order.get("filled_avg_price", 0))
                filled_qty = order.get("filled_qty", order.get("qty", "?"))
                logger.info(
                    f"Alpaca fill: {order['symbol']} {order['side']} "
                    f"{filled_qty}@${avg_price:.2f}"
                )
                return True, avg_price

            if status in ("cancelled", "expired", "rejected"):
                logger.warning(f"Alpaca order {status}: {order_id[:8]}...")
                return False, 0.0

            await asyncio.sleep(poll_interval)
            elapsed += poll_interval

        logger.warning(f"Alpaca fill timeout after {timeout_sec}s: {order_id[:8]}...")
        return False, 0.0


# ---- Singleton ----
alpaca = AlpacaConnector()
