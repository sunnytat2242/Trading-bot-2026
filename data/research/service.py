from __future__ import annotations

import asyncio

from data.finnhub_client import finnhub
from data.polygon_client import polygon


class ResearchService:
    async def get_earnings_calendar(self, ticker: str) -> list[dict]:
        return await finnhub.get_earnings_calendar(ticker)

    async def enrich_candidate(self, ticker: str, price: float) -> dict:
        news_task = polygon.get_news(ticker, limit=5)
        analyst_task = finnhub.get_analyst_consensus(ticker)
        earnings_task = finnhub.get_earnings_calendar(ticker)

        news, analyst, earnings = await asyncio.gather(
            news_task,
            analyst_task,
            earnings_task,
            return_exceptions=True,
        )

        if isinstance(news, Exception):
            news = []
        if isinstance(analyst, Exception):
            analyst = {}
        if isinstance(earnings, Exception):
            earnings = []

        sentiment = polygon._sentiment_from_news(
            ticker,
            news if isinstance(news, list) else [],
        )
        headlines = [
            article.get("title", "")
            for article in news
            if isinstance(article, dict)
        ] if isinstance(news, list) else []

        return {
            "ticker": ticker,
            "price": price,
            "news_headlines": headlines[:10],
            "sentiment_score": float(sentiment),
            "analyst_consensus": analyst if isinstance(analyst, dict) else {},
            "earnings_calendar": earnings if isinstance(earnings, list) else [],
        }

    async def close(self) -> None:
        await polygon.close()
        await finnhub.close()


research_service = ResearchService()
