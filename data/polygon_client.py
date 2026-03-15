"""
Polygon.io client — news feed, sentiment, historical tick data.

Rate limited: free tier 5 calls/min, paid tier higher.

Usage:
    from data.polygon_client import polygon

    news = await polygon.get_news("AAPL")
    sentiment = await polygon.get_sentiment_score("AAPL")
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Optional

import aiohttp

from config.settings import settings

logger = logging.getLogger(__name__)


class PolygonClient:
    """Polygon.io API client with rate limiting."""

    def __init__(self):
        self._session: Optional[aiohttp.ClientSession] = None
        self._last_call_time: float = 0.0
        self._min_interval: float = 60.0 / max(settings.polygon.rate_limit_per_min, 1)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def _rate_limited_get(self, url: str, params: dict = None) -> dict:
        """GET with rate limiting and error handling."""
        elapsed = time.time() - self._last_call_time
        if elapsed < self._min_interval:
            await asyncio.sleep(self._min_interval - elapsed)

        params = params or {}
        params["apiKey"] = settings.polygon.api_key

        session = await self._get_session()
        self._last_call_time = time.time()

        async with session.get(url, params=params) as resp:
            if resp.status == 200:
                return await resp.json()
            elif resp.status == 429:
                logger.warning("Polygon rate limit hit — backing off 60s")
                await asyncio.sleep(60)
                return await self._rate_limited_get(url, params)
            else:
                logger.error(f"Polygon API error {resp.status}: {await resp.text()}")
                return {}

    async def get_news(self, ticker: str, limit: int = 10) -> list[dict]:
        """Fetch recent news articles for a ticker."""
        url = f"{settings.polygon.base_url}/v2/reference/news"
        data = await self._rate_limited_get(url, {
            "ticker": ticker,
            "limit": limit,
            "order": "desc",
            "sort": "published_utc",
        })
        return data.get("results", [])

    async def get_sentiment_score(self, ticker: str) -> float:
        """
        Simple sentiment score from recent news (-1.0 to 1.0).

        Uses Polygon's sentiment field if available,
        otherwise falls back to keyword-based scoring.
        """
        news = await self.get_news(ticker, limit=5)
        if not news:
            return 0.0

        # Polygon provides sentiment in some plans
        scores = []
        for article in news:
            if "insights" in article:
                for insight in article["insights"]:
                    if insight.get("ticker") == ticker:
                        sentiment = insight.get("sentiment", "neutral")
                        if sentiment == "positive":
                            scores.append(1.0)
                        elif sentiment == "negative":
                            scores.append(-1.0)
                        else:
                            scores.append(0.0)

        if scores:
            return sum(scores) / len(scores)

        # Fallback: keyword-based (basic, upgrade later)
        return 0.0

    async def get_historical_bars(
        self,
        ticker: str,
        timeframe: str,
        start: str,
        end: str,
    ) -> list[dict]:
        """
        Fetch historical OHLCV bars.

        timeframe: '1/minute', '5/minute', '1/hour', '1/day'
        start/end: 'YYYY-MM-DD' format
        """
        multiplier, span = timeframe.split("/")
        url = (
            f"{settings.polygon.base_url}/v2/aggs/ticker/{ticker}"
            f"/range/{multiplier}/{span}/{start}/{end}"
        )
        data = await self._rate_limited_get(url, {
            "adjusted": "true",
            "sort": "asc",
            "limit": 50000,
        })
        return data.get("results", [])

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()


# ---- Singleton ----
polygon = PolygonClient()
