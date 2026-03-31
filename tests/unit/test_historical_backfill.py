from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pandas as pd
import pytest

from config.settings import settings
from data.historical import HistoricalBackfill
from db.connection import db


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


@pytest.mark.asyncio
async def test_fetch_yfinance_daily_handles_series_shaped_cells(monkeypatch):
    worker = HistoricalBackfill()

    async def fake_fetchrow(_query: str, ticker: str):
        assert ticker == "IREZ"
        return {"instrument_id": 123}

    index = pd.to_datetime(["2026-03-27", "2026-03-28"])
    columns = pd.MultiIndex.from_tuples(
        [
            ("Open", "IREZ"),
            ("High", "IREZ"),
            ("Low", "IREZ"),
            ("Close", "IREZ"),
            ("Volume", "IREZ"),
        ]
    )
    frame = pd.DataFrame(
        [
            [10.0, 10.5, 9.9, 10.2, 1000],
            [10.2, 10.7, 10.1, 10.6, 1500],
        ],
        index=index,
        columns=columns,
    )

    monkeypatch.setattr(db, "fetchrow", fake_fetchrow)
    monkeypatch.setitem(
        __import__("sys").modules,
        "yfinance",
        SimpleNamespace(download=lambda *args, **kwargs: frame),
    )

    bars = await worker._fetch_yfinance_daily("IREZ")

    assert len(bars) == 2
    assert bars[0].instrument_id == 123
    assert bars[0].ticker == "IREZ"
    assert bars[0].open == 10.0
    assert bars[1].close == 10.6
    assert bars[1].volume == 1500
