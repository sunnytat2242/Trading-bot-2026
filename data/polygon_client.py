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

import aiohttp

from config.settings import settings

logger = logging.getLogger(__name__)


class PolygonClient:
    """Polygon.io API client with rate limiting."""

    def __init__(self):
        self._session: aiohttp.ClientSession | None = None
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
        logger.info(
            f"Polygon request start: {url} params={{{', '.join(sorted(k for k in params.keys() if k != 'apiKey'))}}}"
        )

        async with session.get(url, params=params) as resp:
            if resp.status == 200:
                logger.info(f"Polygon request ok: {url}")
                return await resp.json()
            elif resp.status == 429:
                logger.warning("Polygon rate limit hit — skipping request for now")
                return {}
            else:
                logger.error(f"Polygon API error {resp.status}: {await resp.text()}")
                return {}

    def _sentiment_from_news(self, ticker: str, news: list[dict]) -> float:
        """Compute a simple sentiment score from already-fetched Polygon news."""
        if not news:
            return 0.0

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

        # Fallback: keyword-based sentiment from titles/descriptions
        POSITIVE = {
            "surge",
            "soar",
            "rally",
            "gain",
            "beat",
            "upgrade",
            "bullish",
            "growth",
            "record",
            "profit",
            "strong",
            "outperform",
            "buy",
            "breakout",
            "momentum",
            "raise",
            "exceed",
            "optimism",
            "boom",
            "upside",
            "positive",
            "recovery",
            "high",
            "jump",
            "advance",
        }
        NEGATIVE = {
            "drop",
            "fall",
            "crash",
            "loss",
            "miss",
            "downgrade",
            "bearish",
            "decline",
            "weak",
            "underperform",
            "sell",
            "warning",
            "cut",
            "plunge",
            "risk",
            "fear",
            "concern",
            "slump",
            "lawsuit",
            "recall",
            "downside",
            "negative",
            "recession",
            "low",
            "tumble",
            "retreat",
        }

        keyword_scores = []
        for article in news:
            text = (article.get("title", "") + " " + article.get("description", "")).lower()
            words = set(text.split())
            pos = len(words & POSITIVE)
            neg = len(words & NEGATIVE)
            total = pos + neg
            if total > 0:
                keyword_scores.append((pos - neg) / total)

        if keyword_scores:
            return sum(keyword_scores) / len(keyword_scores)
        return 0.0

    async def get_news(self, ticker: str, limit: int = 10) -> list[dict]:
        """Fetch recent news articles for a ticker."""
        url = f"{settings.polygon.base_url}/v2/reference/news"
        data = await self._rate_limited_get(
            url,
            {
                "ticker": ticker,
                "limit": limit,
                "order": "desc",
                "sort": "published_utc",
            },
        )
        return data.get("results", [])

    async def get_sentiment_score(self, ticker: str) -> float:
        """
        Simple sentiment score from recent news (-1.0 to 1.0).

        Uses Polygon's sentiment field if available,
        otherwise falls back to keyword-based scoring.
        """
        news = await self.get_news(ticker, limit=5)
        return self._sentiment_from_news(ticker, news)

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
        data = await self._rate_limited_get(
            url,
            {
                "adjusted": "true",
                "sort": "asc",
                "limit": 50000,
            },
        )
        return data.get("results", [])

    async def get_previous_close(self, ticker: str) -> dict:
        """
        Get previous day's OHLCV and the close-to-close change vs the day before.

        Returns dict with:
            close, open, high, low, volume  — yesterday's bar
            prev_prev_close                 — the day before yesterday's close
            close_to_close_pct              — (close / prev_prev_close - 1) * 100
        """
        from datetime import date, timedelta

        # Fetch the last 2 trading-day bars to compute close-to-close change.
        today = date.today()
        start = (today - timedelta(days=7)).isoformat()  # wide enough to cross weekends
        end = today.isoformat()
        url = f"{settings.polygon.base_url}/v2/aggs/ticker/{ticker}/range/1/day/{start}/{end}"
        data = await self._rate_limited_get(url, {"adjusted": "true", "sort": "asc", "limit": "10"})
        results = data.get("results", [])
        if len(results) >= 2:
            prev = results[-1]
            prev_prev = results[-2]
            prev_close = float(prev.get("c", 0.0))
            prev_prev_close = float(prev_prev.get("c", 0.0))
            close_to_close_pct = (
                ((prev_close / prev_prev_close) - 1.0) * 100.0 if prev_prev_close > 0 else 0.0
            )
            return {
                "close": prev_close,
                "open": float(prev.get("o", 0.0)),
                "high": float(prev.get("h", 0.0)),
                "low": float(prev.get("l", 0.0)),
                "volume": int(prev.get("v", 0)),
                "prev_prev_close": prev_prev_close,
                "close_to_close_pct": round(close_to_close_pct, 2),
            }
        if len(results) == 1:
            r = results[0]
            return {
                "close": float(r.get("c", 0.0)),
                "open": float(r.get("o", 0.0)),
                "high": float(r.get("h", 0.0)),
                "low": float(r.get("l", 0.0)),
                "volume": int(r.get("v", 0)),
                "prev_prev_close": 0.0,
                "close_to_close_pct": 0.0,
            }
        return {}

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()


# ---- Singleton ----
polygon = PolygonClient()
