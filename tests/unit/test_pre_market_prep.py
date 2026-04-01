from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import chain, repeat
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_phase_prepare_scan_readiness_enrolls_and_backfills(monkeypatch):
    import scripts.pre_market_prep as pmp

    now_utc = datetime.now(UTC)
    current_ids = {"READY": 1, "NEW": None, "STALE": 3}
    bar_state = {
        1: {"cnt": 260, "last_bar": now_utc},
        2: {"cnt": 0, "last_bar": None},
        3: {"cnt": 260, "last_bar": now_utc - timedelta(days=30)},
    }

    async def fake_get_instrument_id(ticker: str):
        return current_ids.get(ticker)

    async def fake_ensure_instrument(ticker: str):
        if current_ids.get(ticker) is None:
            current_ids[ticker] = 2
        return current_ids[ticker]

    async def fake_fetchrow(query: str, instrument_id: int):
        return bar_state[instrument_id]

    async def fake_backfill_daily(tickers: list[str], concurrency: int = 4):
        assert set(tickers) == {"NEW", "STALE"}
        for ticker in tickers:
            instrument_id = current_ids[ticker]
            bar_state[instrument_id] = {"cnt": 260, "last_bar": now_utc}
        return {"tickers": 2, "bars": 520, "errors": 0}

    monkeypatch.setattr(pmp, "_get_instrument_id", fake_get_instrument_id)
    monkeypatch.setattr(pmp, "_ensure_instrument", fake_ensure_instrument)
    monkeypatch.setattr(pmp.db, "fetchrow", AsyncMock(side_effect=fake_fetchrow))
    monkeypatch.setattr(pmp, "_load_bars_for_ticker", AsyncMock(return_value=[]))
    monkeypatch.setattr(pmp.backfill, "backfill_daily", AsyncMock(side_effect=fake_backfill_daily))

    result = await pmp._phase_prepare_scan_readiness(
        ["READY", "NEW", "STALE"],
        source_bucket_counts={"top_perc_gain": 2},
    )

    assert result["total"] == 3
    assert result["instrument_created"] == 1
    assert result["backfill_requested"] == 2
    assert result["backfilled_tickers"] == 2
    assert result["backfill_deferred"] == 0
    assert result["ready_after"] == 3
    assert result["warming_after"] == 0
    assert result["source_bucket_counts"] == {"top_perc_gain": 2}


@pytest.mark.asyncio
async def test_phase_prepare_scan_readiness_defers_backfill_when_budget_exhausted(monkeypatch):
    import scripts.pre_market_prep as pmp

    now_utc = datetime.now(UTC)
    current_ids = {"AAPL": 1, "MSFT": 2, "NVDA": 3}
    bar_state = {
        1: {"cnt": 0, "last_bar": None},
        2: {"cnt": 0, "last_bar": None},
        3: {"cnt": 0, "last_bar": None},
    }
    monotonic_values = chain([0.0, 0.0, 2.0], repeat(2.0))

    async def fake_get_instrument_id(ticker: str):
        return current_ids[ticker]

    async def fake_fetchrow(query: str, instrument_id: int):
        return bar_state[instrument_id]

    async def fake_backfill_daily(tickers: list[str], concurrency: int = 4):
        ticker = tickers[0]
        instrument_id = current_ids[ticker]
        bar_state[instrument_id] = {"cnt": 260, "last_bar": now_utc}
        return {"tickers": 1, "bars": 260, "errors": 0}

    monkeypatch.setattr(pmp, "_get_instrument_id", fake_get_instrument_id)
    monkeypatch.setattr(pmp.db, "fetchrow", AsyncMock(side_effect=fake_fetchrow))
    monkeypatch.setattr(pmp, "_load_bars_for_ticker", AsyncMock(return_value=[]))
    monkeypatch.setattr(pmp.backfill, "backfill_daily", AsyncMock(side_effect=fake_backfill_daily))
    monkeypatch.setattr(pmp, "_monotonic", lambda: next(monotonic_values))
    monkeypatch.setattr(pmp.settings.scheduler, "scan_prep_backfill_batch_size", 1)

    result = await pmp._phase_prepare_scan_readiness(
        ["AAPL", "MSFT", "NVDA"],
        time_budget_sec=1,
    )

    assert result["backfilled_tickers"] == 1
    assert result["backfill_deferred"] == 2
    assert result["ready_after"] == 1
    assert result["warming_after"] == 2


@pytest.mark.asyncio
async def test_format_briefing_includes_uw_next_session_board():
    import scripts.pre_market_prep as pmp

    briefing = {
        "date": "Tuesday Mar 31, 2026",
        "health": {"db": "ok", "ibkr": "ok", "polygon": "ok", "finnhub": "ok"},
        "macro": {"vix": 20.0, "vix_stale": False, "futures": {}, "etf_context": {}},
        "earnings": [],
        "gaps": [],
        "uw_next_session_prep": {
            "enabled": True,
            "context_only": True,
            "message": "ok",
            "snapshot_path": "/tmp/uw_next_session_prep_20260331.json",
            "board": [
                {
                    "symbol": "AAPL",
                    "uw_trust_tier": "A",
                    "uw_prep_score": 72,
                    "dominant_side": "ask",
                    "session_label": "regular_confirmed",
                    "notes": ["regular-hours flow present", "tide aligned"],
                }
            ],
        },
        "top10": [],
        "news": [],
        "analysts": [],
        "readiness": {"total": 0, "ready": 0, "stale": [], "insufficient": [], "bar_counts": {}},
        "scan_prep": {
            "ready_after": 0,
            "total": 0,
            "instrument_created": 0,
            "backfilled_tickers": 0,
            "backfill_requested": 0,
        },
    }

    text = await pmp.format_briefing(briefing)

    assert "UW NEXT-SESSION PREP BOARD (CONTEXT ONLY)" in text
    assert "AAPL" in text
    assert "Snapshot persisted for later review" in text
