from __future__ import annotations

import asyncio

from data.finnhub_client import finnhub
from data.polygon_client import polygon
from engine.whale_engine import whale_engine


class ResearchService:
    async def get_earnings_calendar(self, ticker: str) -> list[dict]:
        return await finnhub.get_earnings_calendar(ticker)

    async def enrich_candidate(self, ticker: str, price: float) -> dict:
        news_task = polygon.get_news(ticker, limit=5)
        analyst_task = finnhub.get_analyst_consensus(ticker)
        earnings_task = finnhub.get_earnings_calendar(ticker)
        whale_task = (
            whale_engine.fetch_enrichment(ticker)
            if whale_engine.should_fetch_enrichment()
            else asyncio.sleep(0, result=None)
        )

        news, analyst, earnings, whale_data = await asyncio.gather(
            news_task,
            analyst_task,
            earnings_task,
            whale_task,
            return_exceptions=True,
        )

        if isinstance(news, Exception):
            news = []
        if isinstance(analyst, Exception):
            analyst = {}
        if isinstance(earnings, Exception):
            earnings = []
        if isinstance(whale_data, Exception):
            whale_data = None

        sentiment = polygon._sentiment_from_news(
            ticker,
            news if isinstance(news, list) else [],
        )
        headlines = (
            [article.get("title", "") for article in news if isinstance(article, dict)]
            if isinstance(news, list)
            else []
        )

        enrichment = {
            "ticker": ticker,
            "price": price,
            "news_headlines": headlines[:10],
            "sentiment_score": float(sentiment),
            "analyst_consensus": analyst if isinstance(analyst, dict) else {},
            "earnings_calendar": earnings if isinstance(earnings, list) else [],
        }
        if isinstance(whale_data, dict) and whale_data:
            enrichment["whale_data"] = whale_data
        return enrichment

    async def close(self) -> None:
        await whale_engine.close()
        await polygon.close()
        await finnhub.close()


research_service = ResearchService()
