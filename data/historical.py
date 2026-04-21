"""
Historical data backfill — seeds the database with past OHLCV and IV surface data.

Idempotent — can be re-run without duplicating data.

Sources:
    - yfinance: daily OHLCV (2 years), reliable and free
    - Polygon.io: intraday bars if available on plan
    - IBKR: historical bars for tickers not covered above
    - CBOE DataShop / Polygon.io: IV surface history

Usage:
    python scripts/seed_historical.py
"""

from __future__ import annotations

import asyncio
import logging
import math
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from config.settings import settings
from core.models import Bar, Timeframe
from data.normalizer import normalizer
from db.connection import db

logger = logging.getLogger(__name__)


@contextmanager
def _suppress_yfinance_error_noise():
    """Temporarily silence yfinance's noisy internal logger during warmup fetches."""
    yf_logger = logging.getLogger("yfinance")
    original_level = yf_logger.level
    original_disabled = yf_logger.disabled
    try:
        yf_logger.disabled = True
        yf_logger.setLevel(logging.CRITICAL)
        yield
    finally:
        yf_logger.disabled = original_disabled
        yf_logger.setLevel(original_level)


def _coerce_yfinance_row_float(row_data, column: str) -> float | None:
    """Read a numeric value from a yfinance row, handling Series-shaped cells."""
    raw_value = row_data[column]
    if hasattr(raw_value, "iloc"):
        if len(raw_value) == 0:
            return None
        raw_value = raw_value.iloc[0]
    try:
        return float(raw_value)
    except (TypeError, ValueError):
        return None


class HistoricalBackfill:
    """Backfill historical OHLCV and IV surface data."""

    async def backfill_daily(self, tickers: list[str], concurrency: int = 4) -> dict:
        """
        Backfill 2 years of daily OHLCV bars for all tickers.

        Primary source: yfinance (adjusted close available).
        """
        stats = {"tickers": 0, "bars": 0, "errors": 0}
        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def _backfill_one(ticker: str) -> tuple[int, int, int]:
            async with semaphore:
                try:
                    bars = await asyncio.wait_for(
                        self._fetch_yfinance_daily(ticker),
                        timeout=settings.data.daily_backfill_timeout_sec,
                    )
                    if not bars:
                        return 0, 0, 0
                    stored = await normalizer.store_bars(bars)
                    logger.info(f"Backfilled {stored} daily bars for {ticker}")
                    return 1, stored, 0
                except TimeoutError:
                    logger.error(
                        "Failed to backfill %s: timed out after %ss",
                        ticker,
                        settings.data.daily_backfill_timeout_sec,
                    )
                    return 0, 0, 1
                except Exception as e:
                    logger.error(f"Failed to backfill {ticker}: {e}")
                    return 0, 0, 1

        batch_size = max(1, concurrency)
        for start in range(0, len(tickers), batch_size):
            batch = tickers[start : start + batch_size]
            results = await asyncio.gather(*(_backfill_one(ticker) for ticker in batch))
            for tickers_done, bars_done, errors_done in results:
                stats["tickers"] += tickers_done
                stats["bars"] += bars_done
                stats["errors"] += errors_done

        return stats

    async def backfill_intraday(self, tickers: list[str]) -> dict:
        """
        Backfill 6 months of 1h bars + 30 days of 5m bars.

        Source: Polygon.io or IBKR historical.
        """
        # TODO: Implement intraday backfill
        # - 1h bars: 6 months for all watchlist tickers
        # - 5m bars: 30 days for top 10 streaming tickers
        return {"status": "not_implemented"}

    async def backfill_iv_surface(self, tickers: list[str]) -> dict:
        """
        Backfill 1 year of weekly IV surface snapshots for top tickers.

        Source: CBOE DataShop or Polygon.io historical options.
        Required for backtesting stops across IV regimes (Quant R2 #1).
        """
        # TODO: Implement IV surface backfill
        return {"status": "not_implemented"}

    async def _fetch_yfinance_daily(self, ticker: str) -> list[Bar]:
        """Fetch daily bars from yfinance."""
        import yfinance as yf

        years = settings.data.historical_daily_years
        end = datetime.now(UTC)
        start = end - timedelta(days=years * 365)

        # Look up instrument_id
        row = await db.fetchrow("SELECT instrument_id FROM instruments WHERE ticker = $1", ticker)
        if not row:
            logger.warning(f"Ticker {ticker} not in instruments table")
            return []

        instrument_id = row["instrument_id"]

        # yfinance fetch (blocking — run in executor)
        loop = asyncio.get_event_loop()
        with _suppress_yfinance_error_noise():
            df = await loop.run_in_executor(
                None,
                lambda: yf.download(ticker, start=start, end=end, progress=False),
            )

        if df.empty:
            return []

        bars = []
        for idx, row_data in df.iterrows():
            open_price = _coerce_yfinance_row_float(row_data, "Open")
            high_price = _coerce_yfinance_row_float(row_data, "High")
            low_price = _coerce_yfinance_row_float(row_data, "Low")
            close_price = _coerce_yfinance_row_float(row_data, "Close")
            volume = _coerce_yfinance_row_float(row_data, "Volume")
            if any(v is None for v in (open_price, high_price, low_price, close_price, volume)):
                continue
            if not all(
                math.isfinite(v) for v in (open_price, high_price, low_price, close_price, volume)
            ):
                continue
            bars.append(
                Bar(
                    instrument_id=instrument_id,
                    ticker=ticker,
                    timeframe=Timeframe.D1,
                    bar_time=idx.to_pydatetime().replace(tzinfo=UTC),
                    open=open_price,
                    high=high_price,
                    low=low_price,
                    close=close_price,
                    volume=int(volume),
                    source="yfinance",
                )
            )
        return bars

    async def run_data_quality_checks(self, tickers: list[str]) -> dict:
        """
        Post-backfill quality checks.

        - No gaps > 1 bar in daily data (excluding weekends/holidays)
        - No negative prices
        - No zero volumes on trading days
        - Adjustment factors consistent with known splits
        """
        # TODO: Implement quality checks
        return {"status": "not_implemented"}


# ---- Module-level runner ----
backfill = HistoricalBackfill()


async def main():
    """Run full backfill sequence."""
    await db.init()

    # Get watchlist tickers
    rows = await db.fetch("SELECT ticker FROM instruments WHERE in_watchlist = true")
    tickers = [r["ticker"] for r in rows]

    if not tickers:
        # Fall back to all instruments
        rows = await db.fetch("SELECT ticker FROM instruments")
        tickers = [r["ticker"] for r in rows]

    logger.info(f"Starting backfill for {len(tickers)} tickers")

    # Daily bars
    daily_stats = await backfill.backfill_daily(tickers)
    logger.info(f"Daily backfill: {daily_stats}")

    # Intraday bars
    intraday_stats = await backfill.backfill_intraday(tickers[:10])
    logger.info(f"Intraday backfill: {intraday_stats}")

    # IV surface for top tickers
    iv_tickers = tickers[: settings.data.iv_surface_tickers]
    iv_stats = await backfill.backfill_iv_surface(iv_tickers)
    logger.info(f"IV surface backfill: {iv_stats}")

    await db.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
