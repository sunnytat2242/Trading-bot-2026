from __future__ import annotations

import asyncio

import pytest

from config.settings import settings
from data.historical import HistoricalBackfill


@pytest.mark.asyncio
async def test_backfill_daily_times_out_per_ticker(monkeypatch):
    worker = HistoricalBackfill()
    original_timeout = settings.data.daily_backfill_timeout_sec
    settings.data.daily_backfill_timeout_sec = 1

    async def slow_fetch(_ticker: str):
        await asyncio.sleep(1.1)
        return []

    monkeypatch.setattr(worker, "_fetch_yfinance_daily", slow_fetch)

    try:
        stats = await worker.backfill_daily(["AAPL"], concurrency=1)
    finally:
        settings.data.daily_backfill_timeout_sec = original_timeout

    assert stats == {"tickers": 0, "bars": 0, "errors": 1}
