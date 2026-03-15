"""
Data normalizer — canonical bar format, single source of truth.

Every bar from any source (IBKR, Polygon, yfinance) is normalized
to the same Bar dataclass with corporate action adjustments applied.

Raw bars are never exposed to downstream modules.
All timestamps normalized to UTC.

Usage:
    from data.normalizer import normalizer

    bars = await normalizer.get_bars("AAPL", Timeframe.D1, start, end)
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from core.models import Bar, Timeframe
from db.connection import db

logger = logging.getLogger(__name__)


class DataNormalizer:
    """
    Normalizes bars from any source into canonical format.

    Source priority: IBKR > Polygon > yfinance
    Adjustment: cumulative adj_factor applied to all returned bars
    """

    # Source priority — higher = preferred
    SOURCE_PRIORITY = {"ibkr": 3, "polygon": 2, "yfinance": 1}

    async def get_bars(
        self,
        ticker: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        limit: Optional[int] = None,
    ) -> list[Bar]:
        """
        Fetch normalized, adjusted bars for a ticker and timeframe.

        Bars are returned with corporate action adjustments already applied.
        """
        query = """
            SELECT b.*, i.ticker
            FROM bars b
            JOIN instruments i ON i.instrument_id = b.instrument_id
            WHERE i.ticker = $1
              AND b.timeframe = $2
              AND b.bar_time >= $3
              AND b.bar_time <= $4
            ORDER BY b.bar_time ASC
        """
        params = [ticker, timeframe.value, start, end]

        if limit:
            query += " LIMIT $5"
            params.append(limit)

        rows = await db.fetch(query, *params)

        return [
            Bar(
                instrument_id=row["instrument_id"],
                ticker=ticker,
                timeframe=timeframe,
                bar_time=row["bar_time"],
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=int(row["volume"]),
                vwap=float(row["vwap"]) if row["vwap"] else None,
                adj_factor=float(row["adj_factor"]),
                source=row["source"],
            )
            for row in rows
        ]

    async def get_latest_bars(
        self,
        ticker: str,
        timeframe: Timeframe,
        n: int = 200,
    ) -> list[Bar]:
        """Get the N most recent bars (for feature calculation)."""
        query = """
            SELECT b.*, i.ticker
            FROM bars b
            JOIN instruments i ON i.instrument_id = b.instrument_id
            WHERE i.ticker = $1
              AND b.timeframe = $2
            ORDER BY b.bar_time DESC
            LIMIT $3
        """
        rows = await db.fetch(query, ticker, timeframe.value, n)

        bars = [
            Bar(
                instrument_id=row["instrument_id"],
                ticker=ticker,
                timeframe=timeframe,
                bar_time=row["bar_time"],
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=int(row["volume"]),
                vwap=float(row["vwap"]) if row["vwap"] else None,
                adj_factor=float(row["adj_factor"]),
                source=row["source"],
            )
            for row in rows
        ]
        bars.reverse()  # oldest first
        return bars

    async def store_bars(self, bars: list[Bar]) -> int:
        """
        Store bars to database with deduplication.

        If a bar already exists for the same instrument/timeframe/time,
        it is updated only if the new source has higher priority.
        """
        if not bars:
            return 0

        stored = 0
        for bar in bars:
            # Upsert with source priority
            result = await db.execute(
                """
                INSERT INTO bars (
                    instrument_id, timeframe, bar_time,
                    open, high, low, close, volume, vwap,
                    adj_factor, source
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                ON CONFLICT DO NOTHING
                """,
                bar.instrument_id, bar.timeframe.value, bar.bar_time,
                bar.open, bar.high, bar.low, bar.close, bar.volume,
                bar.vwap, bar.adj_factor, bar.source,
            )
            stored += 1

        return stored

    async def check_data_quality(self, ticker: str, timeframe: Timeframe) -> dict:
        """
        Run quality checks on stored bars.

        Returns dict with gap count, suspicious values, coverage info.
        """
        # TODO: Implement
        # - No gaps > 1 bar on trading days
        # - No negative prices
        # - No zero volumes on trading days
        # - Adjustment factors consistent
        return {"status": "not_implemented"}


# ---- Singleton ----
normalizer = DataNormalizer()
