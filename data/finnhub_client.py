"""
Finnhub.io client — analyst ratings, earnings calendar, company profiles.

Free tier: 60 calls/min.  No paid subscription needed.

Usage:
    from data.finnhub_client import finnhub

    consensus = await finnhub.get_analyst_consensus("AAPL")
    earnings  = await finnhub.get_earnings_calendar("AAPL")
    profile   = await finnhub.get_company_profile("AAPL")
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Optional

import aiohttp

from config.settings import settings

logger = logging.getLogger(__name__)


class FinnhubClient:
    """Finnhub.io API client with rate limiting."""

    def __init__(self):
        self._session: Optional[aiohttp.ClientSession] = None
        self._last_call_time: float = 0.0
        self._min_interval: float = 60.0 / max(settings.finnhub.rate_limit_per_min, 1)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def _rate_limited_get(self, endpoint: str, params: dict = None) -> dict | list:
        """GET with rate limiting and error handling."""
        elapsed = time.time() - self._last_call_time
        if elapsed < self._min_interval:
            await asyncio.sleep(self._min_interval - elapsed)

        params = params or {}
        params["token"] = settings.finnhub.api_key
        url = f"{settings.finnhub.base_url}/api/v1{endpoint}"

        session = await self._get_session()
        self._last_call_time = time.time()

        try:
            async with session.get(url, params=params) as resp:
                if resp.status == 200:
                    return await resp.json()
                elif resp.status == 429:
                    logger.warning("Finnhub rate limit hit — backing off 60s")
                    await asyncio.sleep(60)
                    return await self._rate_limited_get(endpoint, params)
                else:
                    logger.error(f"Finnhub API error {resp.status}: {await resp.text()}")
                    return {}
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.error(f"Finnhub request failed: {e}")
            return {}

    # ----------------------------------------------------------------
    # Analyst data
    # ----------------------------------------------------------------

    async def get_analyst_consensus(self, ticker: str) -> dict:
        """
        Get analyst recommendation trends.

        Returns:
            {
                "buy": int, "hold": int, "sell": int,
                "strong_buy": int, "strong_sell": int,
                "target_high": float, "target_low": float,
                "target_mean": float,
            }
        """
        # Recommendation trends
        recs = await self._rate_limited_get(
            "/stock/recommendation", {"symbol": ticker}
        )

        result = {
            "strong_buy": 0, "buy": 0, "hold": 0,
            "sell": 0, "strong_sell": 0,
            "target_high": 0.0, "target_low": 0.0, "target_mean": 0.0,
        }

        if isinstance(recs, list) and recs:
            latest = recs[0]  # most recent period
            result["strong_buy"] = latest.get("strongBuy", 0)
            result["buy"] = latest.get("buy", 0)
            result["hold"] = latest.get("hold", 0)
            result["sell"] = latest.get("sell", 0)
            result["strong_sell"] = latest.get("strongSell", 0)

        # Price target
        target = await self._rate_limited_get(
            "/stock/price-target", {"symbol": ticker}
        )
        if isinstance(target, dict):
            result["target_high"] = target.get("targetHigh", 0.0)
            result["target_low"] = target.get("targetLow", 0.0)
            result["target_mean"] = target.get("targetMean", 0.0)

        return result

    async def get_earnings_calendar(self, ticker: str) -> list[dict]:
        """
        Get upcoming and recent earnings dates.

        Returns list of:
            {"date": "2026-04-25", "eps_estimate": 1.23, "eps_actual": None,
             "revenue_estimate": 1234567890, "quarter": "Q1 2026"}
        """
        today = datetime.utcnow().strftime("%Y-%m-%d")
        future = (datetime.utcnow() + timedelta(days=90)).strftime("%Y-%m-%d")

        data = await self._rate_limited_get(
            "/calendar/earnings",
            {"symbol": ticker, "from": today, "to": future},
        )

        results = []
        earnings = data.get("earningsCalendar", []) if isinstance(data, dict) else []
        for entry in earnings:
            results.append({
                "date": entry.get("date", ""),
                "eps_estimate": entry.get("epsEstimate"),
                "eps_actual": entry.get("epsActual"),
                "revenue_estimate": entry.get("revenueEstimate"),
                "quarter": f"Q{entry.get('quarter', '?')} {entry.get('year', '')}",
            })
        return results

    async def get_company_profile(self, ticker: str) -> dict:
        """
        Get company profile: sector, market cap, industry, etc.

        Returns:
            {"name": str, "sector": str, "industry": str,
             "market_cap": float, "exchange": str, "ipo_date": str}
        """
        data = await self._rate_limited_get(
            "/stock/profile2", {"symbol": ticker}
        )
        if not isinstance(data, dict) or not data:
            return {}

        return {
            "name": data.get("name", ""),
            "sector": data.get("finnhubIndustry", ""),
            "industry": data.get("finnhubIndustry", ""),
            "market_cap": data.get("marketCapitalization", 0.0) * 1_000_000,  # Finnhub returns in millions
            "exchange": data.get("exchange", ""),
            "ipo_date": data.get("ipo", ""),
            "logo": data.get("logo", ""),
            "country": data.get("country", ""),
        }

    async def get_social_sentiment(self, ticker: str) -> dict:
        """
        Get social media sentiment (Reddit + Twitter).

        Returns:
            {"reddit_mentions": int, "reddit_score": float,
             "twitter_mentions": int, "twitter_score": float}
        """
        data = await self._rate_limited_get(
            "/stock/social-sentiment", {"symbol": ticker}
        )
        result = {
            "reddit_mentions": 0, "reddit_score": 0.0,
            "twitter_mentions": 0, "twitter_score": 0.0,
        }
        if not isinstance(data, dict):
            return result

        reddit = data.get("reddit", [])
        twitter = data.get("twitter", [])

        if reddit:
            latest = reddit[-1] if reddit else {}
            result["reddit_mentions"] = latest.get("mention", 0)
            result["reddit_score"] = latest.get("score", 0.0)

        if twitter:
            latest = twitter[-1] if twitter else {}
            result["twitter_mentions"] = latest.get("mention", 0)
            result["twitter_score"] = latest.get("score", 0.0)

        return result

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()


# ---- Singleton ----
finnhub = FinnhubClient()
