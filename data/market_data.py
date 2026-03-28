"""
Three-stage market data pipeline.

Stage 1 — Snapshot scan (0 persistent lines, covers 40-50 underlyings)
Stage 2 — Brief Greeks streaming for top 5-8 candidates
Stage 3 — Persistent streaming for final 3 trade candidates

Critical constraint: snapshot mode (reqMktData(snapshot=True)) cannot
return Greeks (generic tick 100). Greeks require streaming mode.
This is why Stage 2 exists.

Usage:
    from data.market_data import market_data_pipeline

    candidates = await market_data_pipeline.run_scan_cycle()
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from ib_insync import Contract, Option, Stock, Ticker

from config.settings import settings
from core.models import OptionQuote, Timeframe
from data.brokers import BrokerCapabilityError, active_broker
from data.ibkr_connector import ibkr
from db.connection import db
from strategy.options_policy import resolve_options_policy

logger = logging.getLogger(__name__)

_IBKR_ANALYSIS_CONNECT_COOLDOWN_SEC = 300


def _resolve_active_option_scan_profile() -> dict[str, float | int]:
    if settings.trade_mode == "options":
        policy = resolve_options_policy(settings_obj=settings)
        return {
            "min_dte": policy.min_dte,
            "max_dte": policy.max_dte,
            "preferred_dte_min": policy.preferred_dte_min,
            "preferred_dte_max": policy.preferred_dte_max,
            "delta_min": policy.delta_min,
            "delta_max": policy.delta_max,
            "max_spread_pct": policy.max_spread_pct,
            "max_spread_abs_floor": policy.max_spread_abs_floor,
            "max_spread_abs_mid_multiplier": policy.max_spread_abs_mid_multiplier,
        }

    return {
        "min_dte": settings.options.min_dte,
        "max_dte": settings.options.preferred_dte_max,
        "preferred_dte_min": settings.options.preferred_dte_min,
        "preferred_dte_max": settings.options.preferred_dte_max,
        "delta_min": settings.options.delta_min,
        "delta_max": settings.options.delta_max,
        "max_spread_pct": settings.options.max_spread_pct,
        "max_spread_abs_floor": settings.options.max_spread_abs,
        "max_spread_abs_mid_multiplier": 0.0,
    }


class MarketDataPipeline:
    """
    Three-stage market data architecture.

    Respects the 100-line IBKR data limit:
    - Stage 1 snapshots consume 0 persistent lines
    - Stage 2 streams are cancelled after Greeks populate (~1s each)
    - Stage 3 holds lines open for duration of trade (max 3)
    """

    def __init__(self):
        self._persistent_streams: dict[int, Ticker] = {}  # conId → Ticker
        self._bar_aggregators: dict[str, _BarAggregator] = {}
        self._ibkr_analysis_broker = None
        self._last_ibkr_analysis_connect_attempt: datetime | None = None

    def _is_alpaca_execution_broker(self) -> bool:
        """True when Alpaca is the active execution broker."""
        from data.brokers.alpaca import AlpacaBroker

        return isinstance(active_broker, AlpacaBroker)

    def _build_snapshot_rows(self, raw: dict) -> list[dict]:
        """Normalize broker snapshots into the pipeline's common row shape."""
        return [
            {
                "ticker": snap.symbol,
                "last": snap.last,
                "bid": snap.bid,
                "ask": snap.ask,
                "volume": snap.volume,
                "spread": snap.spread,
                "day_open": getattr(snap, "day_open", None),
                "prev_close": getattr(snap, "prev_close", None),
                "vwap": getattr(snap, "vwap", None),
            }
            for snap in raw.values()
        ]

    async def _get_ibkr_analysis_broker(self):
        """
        Opportunistically use IBKR for analysis when Alpaca is the execution broker.

        This keeps Alpaca in charge of stock execution while allowing richer
        IBKR scanner and snapshot data when TWS is available. Failures are
        cooled down so we do not spam reconnect attempts every cycle.
        """
        if not self._is_alpaca_execution_broker():
            return None

        # For Alpaca-managed workflows, keep analysis fully on Alpaca.
        # Re-introducing IBKR here causes subscription noise and masks the
        # actual broker-specific issues we want to validate.
        return None

        now = datetime.now(UTC)
        if (
            self._last_ibkr_analysis_connect_attempt is not None
            and (now - self._last_ibkr_analysis_connect_attempt).total_seconds()
            < _IBKR_ANALYSIS_CONNECT_COOLDOWN_SEC
            and not ibkr.ib.isConnected()
        ):
            return None

        if self._ibkr_analysis_broker is None:
            from data.brokers.ibkr import IBKRBroker

            self._ibkr_analysis_broker = IBKRBroker()

        if ibkr.ib.isConnected():
            return self._ibkr_analysis_broker

        self._last_ibkr_analysis_connect_attempt = now
        try:
            connected = await self._ibkr_analysis_broker.connect()
            if connected:
                logger.info("Stage 0/1: IBKR analysis path enabled alongside Alpaca execution")
                return self._ibkr_analysis_broker
        except Exception as e:
            logger.warning(f"IBKR analysis connect attempt failed: {e}")

        return None

    # ================================================================
    # Stage 0 — Scanner discovery (replaces static watchlist)
    # ================================================================

    _SCANNER_CONFIGS: list[dict] = [
        {
            "scanCode": "TOP_PERC_GAIN",
            "description": "top % gainers (momentum)",
            "numberOfRows": 50,
        },
        {
            "scanCode": "HIGH_VS_13W_HL",
            "description": "unusual volume vs 13-week range",
            "numberOfRows": 50,
        },
        {
            "scanCode": "HOT_BY_VOLUME",
            "description": "high relative volume",
            "numberOfRows": 50,
        },
    ]

    async def stage0_scanner_discovery(self) -> list[str]:
        details = await self.stage0_scanner_discovery_details()
        return details["tickers"]

    async def stage0_scanner_discovery_details(self) -> dict[str, object]:
        """
        Use IBKR reqScannerSubscription() to discover candidates.

        Runs 3 scanner types:
          1. TOP_PERC_GAIN  -- top % gainers (momentum)
          2. HIGH_VS_13W_HL -- unusual volume vs 13-week range
          3. HOT_BY_VOLUME  -- high relative volume

        Returns deduplicated ticker list (up to ~150 tickers).
        Each scanner subscription is cancelled after results (0 persistent
        data lines consumed).

        Falls back to empty list on failure so the caller can use a static
        watchlist instead.
        """
        all_tickers: set[str] = set()
        source_bucket_counts: dict[str, int] = {}
        scanner_broker = await self._get_ibkr_analysis_broker() or active_broker

        for cfg in self._SCANNER_CONFIGS:
            scan_code = cfg["scanCode"]
            source_key = scan_code.lower()
            try:
                logger.info(
                    f"Stage 0: requesting scanner '{scan_code}' "
                    f"({cfg['description']}) via {scanner_broker.__class__.__name__}"
                )

                results = await scanner_broker.scan(
                    scan_type=scan_code,
                    number_of_rows=cfg["numberOfRows"],
                )

                source_tickers: set[str] = set()
                for item in results:
                    if item.symbol:
                        all_tickers.add(item.symbol)
                        source_tickers.add(item.symbol)

                count = len(source_tickers)
                source_bucket_counts[source_key] = count

                logger.info(f"Stage 0: scanner '{scan_code}' returned {count} tickers")

            except BrokerCapabilityError as e:
                source_bucket_counts[source_key] = 0
                logger.warning(
                    f"Stage 0: scanner '{scan_code}' not supported by "
                    f"{scanner_broker.__class__.__name__}: {e}"
                )
                continue
            except Exception as e:
                source_bucket_counts[source_key] = 0
                logger.error(
                    f"Stage 0: scanner '{scan_code}' failed via "
                    f"{scanner_broker.__class__.__name__}: {e}"
                )
                continue

        ticker_list = sorted(all_tickers)
        logger.info(
            f"Stage 0 complete: {len(ticker_list)} unique tickers "
            f"from {len(self._SCANNER_CONFIGS)} scanners"
        )
        return {
            "tickers": ticker_list,
            "source_bucket_counts": source_bucket_counts,
        }

    # ================================================================
    # Stage 1 — Snapshot scan
    # ================================================================

    async def stage1_snapshot_scan(self, tickers: list[str]) -> list[dict]:
        """
        Snapshot scan for up to 50 underlyings.

        Routes to Alpaca REST (single batch call) when enabled,
        otherwise falls back to IBKR brief-streaming.

        Returns list of dicts with price, volume, spread for ranking.
        """
        if self._is_alpaca_execution_broker():
            analysis_broker = await self._get_ibkr_analysis_broker()
            if analysis_broker is not None:
                return await self._stage1_ibkr_preferred(tickers, analysis_broker)
            return await self._stage1_alpaca(tickers)
        return await self._stage1_ibkr(tickers)

    async def _stage1_ibkr_preferred(self, tickers: list[str], analysis_broker) -> list[dict]:
        """Prefer IBKR snapshots for analysis, then fill gaps from Alpaca."""
        scan_size = settings.ibkr.snapshot_scan_size
        merged: dict[str, dict] = {}

        logger.info(
            f"Stage 1 (Hybrid): Prefer IBKR snapshots for {len(tickers)} tickers, "
            f"fallback to Alpaca for misses, in batches of {scan_size}"
        )

        for start in range(0, len(tickers), scan_size):
            symbols = tickers[start : start + scan_size]
            ibkr_rows: list[dict] = []
            try:
                ibkr_raw = await analysis_broker.get_snapshots(symbols)
                ibkr_rows = self._build_snapshot_rows(ibkr_raw)
            except Exception as e:
                logger.warning(f"Stage 1 (Hybrid): IBKR snapshot fetch failed: {e}")

            batch_rows = {
                row["ticker"]: row for row in ibkr_rows if row.get("last") and row["last"] > 0
            }
            missing = [symbol for symbol in symbols if symbol not in batch_rows]

            if missing:
                logger.info(
                    f"Stage 1 (Hybrid): {len(missing)} tickers missing from IBKR, "
                    "falling back to Alpaca"
                )
                alpaca_rows = await self._stage1_alpaca(missing)
                for row in alpaca_rows:
                    if row.get("last") and row["last"] > 0:
                        batch_rows[row["ticker"]] = row

            for symbol in symbols:
                if symbol in batch_rows:
                    merged[symbol] = batch_rows[symbol]

        results = [merged[symbol] for symbol in tickers if symbol in merged]
        logger.info(
            f"Stage 1 complete: {len(results)}/{len(tickers)} snapshots "
            "(IBKR preferred, Alpaca fallback)"
        )
        return results

    async def _stage1_alpaca(self, tickers: list[str]) -> list[dict]:
        """Alpaca REST snapshots in batches so all candidates get priced."""
        scan_size = settings.ibkr.snapshot_scan_size
        results: list[dict] = []

        logger.info(
            f"Stage 1 (Alpaca): Scanning {len(tickers)} tickers via REST snapshots "
            f"in batches of {scan_size}"
        )
        for start in range(0, len(tickers), scan_size):
            symbols = tickers[start : start + scan_size]
            try:
                raw = await active_broker.get_snapshots(symbols)
            except Exception as e:
                logger.warning(
                    "Stage 1 (Alpaca): snapshot batch failed for %s tickers starting at %s: %s",
                    len(symbols),
                    start,
                    e,
                )
                continue
            results.extend(self._build_snapshot_rows(raw))

        logger.info(f"Stage 1 complete: {len(results)}/{len(tickers)} snapshots (Alpaca)")
        return results

    async def _stage1_ibkr(self, tickers: list[str]) -> list[dict]:
        """IBKR brief-streaming fallback for Stage 1."""
        import math

        results = []
        scan_size = settings.ibkr.snapshot_scan_size
        settle_sec = 2.0

        logger.info(
            f"Stage 1 (IBKR): Scanning {min(len(tickers), scan_size)} tickers via brief-stream"
        )

        def _safe(v: float) -> float | None:
            if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
                return None
            return v

        batch_size = 10
        for batch_start in range(0, min(len(tickers), scan_size), batch_size):
            batch = tickers[batch_start : batch_start + batch_size]
            streams = []

            for ticker_str in batch:
                try:
                    contract = Stock(ticker_str, "SMART", "USD")
                    ibkr.ib.qualifyContracts(contract)
                    tick = ibkr.ib.reqMktData(contract, snapshot=False)
                    streams.append((ticker_str, contract, tick))
                except Exception as e:
                    logger.debug(f"Stream start failed for {ticker_str}: {e}")

            await asyncio.sleep(settle_sec)

            for ticker_str, contract, tick in streams:
                try:
                    last = _safe(tick.last) or _safe(tick.close)
                    bid = _safe(tick.bid)
                    ask = _safe(tick.ask)
                    vol = _safe(tick.volume)
                    ibkr.ib.cancelMktData(tick)

                    if last and last > 0:
                        results.append(
                            {
                                "ticker": ticker_str,
                                "contract": contract,
                                "last": last,
                                "bid": bid,
                                "ask": ask,
                                "volume": vol,
                                "spread": (ask - bid)
                                if (ask is not None and bid is not None)
                                else None,
                            }
                        )
                except Exception as e:
                    logger.debug(f"Stream harvest failed for {ticker_str}: {e}")
                    try:
                        ibkr.ib.cancelMktData(tick)
                    except Exception:
                        pass

        logger.info(f"Stage 1 complete: {len(results)}/{len(tickers)} snapshots (IBKR)")
        return results

    # ================================================================
    # Stage 2 — Greeks streaming for top candidates
    # ================================================================

    async def stage2_greeks_stream(
        self,
        candidates: list[dict],
        max_candidates: int = None,
    ) -> list[OptionQuote]:
        """
        Brief streaming for Greeks on top candidates.

        snapshot=True CANNOT return generic tick types including Greeks
        (tick 100). Greeks require streaming mode. Each stream is held
        briefly (~1s) then cancelled to release the data line.

        Returns qualified OptionQuotes with populated Greeks.
        """
        max_candidates = max_candidates or settings.ibkr.greeks_stream_size
        settle_time = settings.ibkr.greeks_settle_sec
        qualified = []

        logger.info(
            f"Stage 2: Streaming Greeks for {min(len(candidates), max_candidates)} candidates"
        )

        for candidate in candidates[:max_candidates]:
            try:
                # Get option chain parameters (no data lines consumed)
                contract = candidate["contract"]
                chains = ibkr.ib.reqSecDefOptParams(
                    contract.symbol, "", contract.secType, contract.conId
                )

                if not chains:
                    continue

                # Select promising strikes based on DTE and delta range
                strikes = await self._select_promising_strikes(candidate, chains)

                for strike_contract in strikes:
                    # Check data line availability
                    if ibkr.data_lines_available <= 0:
                        logger.warning("Data line limit — stopping Stage 2 early")
                        return qualified

                    # Stream with Greeks (genericTickList='100')
                    ticker = ibkr.ib.reqMktData(
                        strike_contract,
                        snapshot=False,
                        genericTickList="100",
                    )
                    req_id = ticker.contract.conId or id(ticker)
                    ibkr.register_data_line(req_id, f"Greeks: {strike_contract.localSymbol}")

                    # Wait for Greeks to populate
                    await asyncio.sleep(settle_time)

                    # Extract Greeks and build OptionQuote
                    quote = self._ticker_to_option_quote(ticker, candidate["ticker"])

                    # Cancel stream — release data line
                    ibkr.ib.cancelMktData(ticker)
                    ibkr.release_data_line(req_id)

                    if quote and self._passes_qualification(quote):
                        qualified.append(quote)

            except Exception as e:
                logger.error(f"Stage 2 failed for {candidate.get('ticker', '?')}: {e}")
                continue

        logger.info(f"Stage 2 complete: {len(qualified)} options qualified")
        return qualified

    # ================================================================
    # Stage 3 — Persistent streaming for trade candidates
    # ================================================================

    async def stage3_persistent_stream(
        self,
        top_quotes: list[OptionQuote],
        max_streams: int = None,
    ) -> list[Ticker]:
        """
        Hold live streams open for final trade candidates.

        These consume persistent data lines for the duration of the trade.
        Max 3 by default — configurable.
        """
        max_streams = max_streams or settings.ibkr.persistent_stream_size
        active = []

        logger.info(
            f"Stage 3: Persistent streaming for top {min(len(top_quotes), max_streams)} contracts"
        )

        for quote in top_quotes[:max_streams]:
            if ibkr.data_lines_available <= 0:
                logger.warning("Data line limit — cannot add more persistent streams")
                break

            try:
                # Build contract from quote data
                # (In production, we'd store the qualified Contract object from Stage 2)
                from ib_insync import Option

                contract = Option(
                    quote.ticker,
                    quote.expiry.strftime("%Y%m%d"),
                    quote.strike,
                    "C" if quote.option_type.value == "call" else "P",
                    "SMART",
                )
                ibkr.ib.qualifyContracts(contract)

                ticker = ibkr.ib.reqMktData(
                    contract,
                    snapshot=False,
                    genericTickList="100,101,106",  # Greeks + shortable + IV
                )

                con_id = contract.conId or id(ticker)
                ibkr.register_data_line(con_id, f"Live: {contract.localSymbol}")
                self._persistent_streams[con_id] = ticker
                active.append(ticker)

                logger.info(f"Persistent stream started: {contract.localSymbol}")

            except Exception as e:
                logger.error(f"Stage 3 stream failed for {quote.ticker}: {e}")

        logger.info(
            f"Stage 3 active: {len(active)} streams, "
            f"{ibkr.data_lines_used} total data lines in use"
        )
        return active

    async def cancel_persistent_stream(self, con_id: int) -> None:
        """Release a persistent stream when trade is closed or no longer needed."""
        ticker = self._persistent_streams.pop(con_id, None)
        if ticker:
            ibkr.ib.cancelMktData(ticker)
            ibkr.release_data_line(con_id)
            logger.info(f"Cancelled persistent stream for conId={con_id}")

    async def cancel_all_persistent(self) -> None:
        """Cancel all persistent streams (used during shutdown or crisis)."""
        for con_id in list(self._persistent_streams.keys()):
            await self.cancel_persistent_stream(con_id)

    # ================================================================
    # Full scan cycle
    # ================================================================

    async def run_scan_cycle(
        self,
        watchlist: list[str],
        use_scanner: bool = True,
    ) -> list[OptionQuote]:
        """
        Run complete scan pipeline:
        0. (optional) Discover tickers via IBKR scanner
        1. Snapshot all tickers
        2. Rank and stream Greeks for top candidates
        3. Return qualified options for signal evaluation

        Stage 3 persistent streaming is started separately when
        a trade is actually being considered.

        Args:
            watchlist: Static fallback ticker list.
            use_scanner: If True, run Stage 0 scanner discovery first.
                Scanner results are merged with the static watchlist.
                If scanner returns nothing, falls back to watchlist alone.
        """
        # Stage 0: Scanner discovery (optional)
        tickers = list(watchlist)  # defensive copy
        if use_scanner:
            try:
                discovered = await self.stage0_scanner_discovery()
                if discovered:
                    # Merge: scanner results + static watchlist, deduplicated
                    merged = set(discovered) | set(watchlist)
                    tickers = sorted(merged)
                    logger.info(
                        f"Merged {len(discovered)} scanner tickers with "
                        f"{len(watchlist)} watchlist tickers → {len(tickers)} total"
                    )
            except Exception as e:
                logger.error(f"Scanner discovery failed, falling back to static watchlist: {e}")

        # Stage 1: Snapshot
        snapshots = await self.stage1_snapshot_scan(tickers)

        # Rank by signal potential (basic ranking — enhanced in Phase 2 with features)
        ranked = self._rank_candidates(snapshots)

        # Stage 2: Greeks
        qualified = await self.stage2_greeks_stream(ranked)

        # Store snapshots to DB
        await self._store_option_snapshots(qualified)

        return qualified

    # ================================================================
    # Internal helpers
    # ================================================================

    async def _select_promising_strikes(self, candidate: dict, chains: list) -> list[Contract]:
        """Select option strikes by DTE and delta range.

        Picks ATM strikes in the preferred DTE window (14-30 days).
        Returns up to 2 Option contracts for streaming.
        """
        from datetime import date

        price = candidate.get("snap", {}).get("last", 0)
        if not price or not chains:
            return []

        ticker = candidate.get("ticker", candidate.get("snap", {}).get("ticker", ""))
        direction = candidate.get("direction")
        right = "C" if str(direction) in ("Direction.LONG", "LONG") else "P"

        profile = _resolve_active_option_scan_profile()
        min_dte = int(profile["min_dte"])
        max_dte = int(profile["max_dte"])
        preferred_min = int(profile["preferred_dte_min"])
        preferred_max = int(profile["preferred_dte_max"])

        today = date.today()
        results = []

        for chain in chains:
            exchange = chain.exchange
            for exp_str in sorted(chain.expirations):
                try:
                    exp_date = datetime.strptime(exp_str, "%Y%m%d").date()
                except ValueError:
                    continue

                dte = (exp_date - today).days
                if dte < min_dte or dte > max_dte:
                    continue

                # Prefer 14-30 DTE window
                in_preferred = preferred_min <= dte <= preferred_max

                # Find ATM strike (closest to current price)
                strikes = sorted(chain.strikes, key=lambda s: abs(s - price))
                atm_strikes = strikes[:2]  # ATM and one adjacent

                for strike in atm_strikes:
                    contract = Option(
                        symbol=ticker,
                        lastTradeDateOrContractMonth=exp_str,
                        strike=strike,
                        right=right,
                        exchange=exchange or "SMART",
                    )
                    results.append((contract, dte, in_preferred, abs(strike - price)))

        # Sort: prefer in-window, then closest to ATM, then shortest DTE
        results.sort(key=lambda x: (not x[2], x[3], x[1]))

        # Return top 2 contracts
        return [r[0] for r in results[:2]]

    def _ticker_to_option_quote(self, ticker: Ticker, underlying_ticker: str) -> OptionQuote | None:
        """Convert ib_insync Ticker to our OptionQuote model."""
        try:
            if not ticker.bid or not ticker.ask:
                return None

            return OptionQuote(
                instrument_id=0,  # looked up from DB
                ticker=underlying_ticker,
                snapshot_time=datetime.now(UTC),
                expiry=ticker.contract.lastTradeDateOrContractMonth
                if hasattr(ticker, "contract")
                else None,
                strike=ticker.contract.strike if hasattr(ticker, "contract") else 0,
                option_type=ticker.contract.right if hasattr(ticker, "contract") else "C",
                bid=ticker.bid or 0,
                ask=ticker.ask or 0,
                mid=(ticker.bid + ticker.ask) / 2 if ticker.bid and ticker.ask else 0,
                last=ticker.last,
                volume=ticker.volume or 0,
                open_interest=0,  # populated from delayed data
                implied_vol=ticker.modelGreeks.impliedVol if ticker.modelGreeks else 0,
                delta=ticker.modelGreeks.delta if ticker.modelGreeks else 0,
                gamma=ticker.modelGreeks.gamma if ticker.modelGreeks else 0,
                theta=ticker.modelGreeks.theta if ticker.modelGreeks else 0,
                vega=ticker.modelGreeks.vega if ticker.modelGreeks else 0,
                underlying_price=ticker.modelGreeks.undPrice if ticker.modelGreeks else 0,
            )
        except Exception as e:
            logger.error(f"Failed to convert ticker to OptionQuote: {e}")
            return None

    def _passes_qualification(self, quote: OptionQuote) -> bool:
        """Check if an option quote passes basic qualification filters."""
        profile = _resolve_active_option_scan_profile()
        effective_max_spread_abs = max(
            float(profile["max_spread_abs_floor"]),
            quote.mid * float(profile["max_spread_abs_mid_multiplier"]),
        )
        return (
            abs(quote.delta) >= float(profile["delta_min"])
            and abs(quote.delta) <= float(profile["delta_max"])
            and quote.dte >= int(profile["min_dte"])
            and quote.dte <= int(profile["max_dte"])
            and quote.spread_pct <= float(profile["max_spread_pct"])
            and quote.spread <= effective_max_spread_abs
        )

    def _rank_candidates(self, snapshots: list[dict]) -> list[dict]:
        """
        Rank snapshot candidates for Stage 2 promotion.

        Basic ranking: volume surge + price movement from stored bars.
        Enhanced in Phase 2 with ML features.
        """
        # TODO: Implement ranking logic using stored bars for context
        # For now, sort by volume (higher = more interesting)
        return sorted(
            [s for s in snapshots if s.get("volume") and s["volume"] > 0],
            key=lambda x: x["volume"],
            reverse=True,
        )

    async def _store_option_snapshots(self, quotes: list[OptionQuote]) -> None:
        """Persist option snapshots to DB for historical analysis."""
        if not quotes:
            return
        try:
            await db.executemany(
                """
                INSERT INTO option_snapshots (
                    instrument_id, snapshot_time, expiry, strike, option_type,
                    bid, ask, mid, last, volume, open_interest,
                    implied_vol, delta, gamma, theta, vega,
                    iv_rank, underlying_price, source
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19)
                """,
                [
                    (
                        q.instrument_id,
                        q.snapshot_time,
                        q.expiry,
                        q.strike,
                        q.option_type.value,
                        q.bid,
                        q.ask,
                        q.mid,
                        q.last,
                        q.volume,
                        q.open_interest,
                        q.implied_vol,
                        q.delta,
                        q.gamma,
                        q.theta,
                        q.vega,
                        q.iv_rank,
                        q.underlying_price,
                        q.source,
                    )
                    for q in quotes
                ],
            )
            logger.debug(f"Stored {len(quotes)} option snapshots")
        except Exception as e:
            logger.error(f"Failed to store option snapshots: {e}")


class _BarAggregator:
    """Aggregates live ticks into OHLCV bars for a specific timeframe."""

    def __init__(self, ticker: str, timeframe: Timeframe):
        self.ticker = ticker
        self.timeframe = timeframe
        self._current_bar: dict | None = None

    # TODO: Implement tick aggregation into bars
    # - Track open/high/low/close/volume for current period
    # - Emit completed bar when period boundary crossed
    # - Handle partial bars at market open/close


# ---- Singleton ----
market_data_pipeline = MarketDataPipeline()
