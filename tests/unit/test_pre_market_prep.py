from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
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
        "market_outlook": {
            "direction": "bullish",
            "confidence": "medium",
            "drivers": [
                "ETF fallback positive (+0.4% prev-day avg)",
                "UW context: AAPL bullish A/72",
            ],
            "component_scores": {"macro": 0.8, "news": 0.0, "uw": 0.6, "total": 1.4},
            "uw_headline": "AAPL bullish A/72",
        },
        "stale_data": {"items": []},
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

    assert "MARKET OUTLOOK" in text
    assert "Predicted direction: 🟢 BULLISH (medium)" in text
    assert "Weights: macro +0.80 | news +0.00 | UW +0.60 | total +1.40" in text
    assert "STALE DATA CHECK" in text
    assert "No stale data flags in the morning briefing inputs" in text
    assert "NEWS + FLOW CONTEXT" in text
    assert "UW: AAPL bullish A/72" in text
    assert "UW NEXT-SESSION PREP BOARD (CONTEXT ONLY)" in text
    assert "AAPL" in text
    assert "Snapshot persisted for later review" in text


def test_build_market_outlook_prefers_macro_news_and_uw_bias():
    import scripts.pre_market_prep as pmp

    briefing = {
        "macro": {
            "premarket_etf": {
                "SPY": {"price": 500.0, "prev_close": 504.0, "change_pct": -0.8},
                "QQQ": {"price": 430.0, "prev_close": 434.3, "change_pct": -1.0},
                "IWM": {"price": 200.0, "prev_close": 201.0, "change_pct": -0.5},
            },
            "vix_stale": False,
        },
        "news": [
            {
                "ticker": "SPY",
                "headline_count": 2,
                "sentiment": -0.6,
                "top_headline": "Risk-off weekend headlines",
            },
            {
                "ticker": "QQQ",
                "headline_count": 1,
                "sentiment": -0.3,
                "top_headline": "Tech under pressure",
            },
        ],
        "uw_next_session_prep": {
            "enabled": True,
            "board": [
                {
                    "symbol": "SPY",
                    "index_macro_proxy": True,
                    "bullish_bearish_bias": "bearish",
                    "directional_confidence": "medium",
                    "uw_prep_score": 78,
                    "uw_trust_tier": "A",
                    "stale_flow_flag": False,
                }
            ],
        },
        "stale_data": {"items": []},
    }

    outlook = pmp._build_market_outlook(briefing)

    assert outlook["direction"] == "bearish"
    assert outlook["confidence"] in {"medium", "high"}
    assert outlook["component_scores"]["macro"] < 0
    assert outlook["component_scores"]["news"] < 0
    assert outlook["component_scores"]["uw"] < 0
    assert "UW context" in " | ".join(outlook["drivers"])


def test_build_stale_data_report_collects_vix_watchlist_and_uw_flags():
    import scripts.pre_market_prep as pmp

    briefing = {
        "macro": {"vix_stale": True},
        "readiness": {"stale": ["AAPL", "MSFT", "NVDA", "TSLA"]},
        "uw_next_session_prep": {
            "enabled": True,
            "board": [
                {"symbol": "SPY", "stale_flow_flag": True},
                {"symbol": "QQQ", "stale_flow_flag": True},
            ],
        },
    }

    stale = pmp._build_stale_data_report(briefing)

    assert stale["has_stale"] is True
    assert "VIX CSV stale" in stale["items"]
    assert any("watchlist stale: AAPL, MSFT, NVDA (+1)" == item for item in stale["items"])
    assert any("UW flow aging/stale: SPY, QQQ" == item for item in stale["items"])


def test_read_vix_cache_marks_old_rows_stale(tmp_path):
    import scripts.pre_market_prep as pmp

    vix_path = tmp_path / "vix_history.csv"
    vix_path.write_text("date,close\n2026-03-31,28.57\n", encoding="utf-8")

    value, stale, as_of = pmp._read_vix_cache(vix_path, today=date(2026, 4, 6))

    assert value == 28.57
    assert stale is True
    assert as_of == "2026-03-31"


def test_read_vix_cache_accepts_cboe_date_format(tmp_path):
    import scripts.pre_market_prep as pmp

    vix_path = tmp_path / "vix_history.csv"
    vix_path.write_text("date,close\n04/02/2026,23.87\n", encoding="utf-8")

    value, stale, as_of = pmp._read_vix_cache(vix_path, today=date(2026, 4, 6))

    assert value == 23.87
    assert stale is False
    assert as_of == "04/02/2026"


@pytest.mark.asyncio
async def test_load_or_refresh_vix_value_refreshes_stale_cache(monkeypatch, tmp_path):
    import scripts.pre_market_prep as pmp

    vix_path = tmp_path / "vix_history.csv"
    vix_path.write_text("date,close\n2026-03-31,28.57\n", encoding="utf-8")

    refresh_calls = {"count": 0}

    def fake_refresh(path, *, today):
        refresh_calls["count"] += 1
        path.write_text("date,close\n2026-04-02,24.12\n", encoding="utf-8")
        return True

    monkeypatch.setattr(pmp, "_refresh_vix_cache_from_yfinance", fake_refresh)

    value, stale = await pmp._load_or_refresh_vix_value(vix_path, today=date(2026, 4, 6))

    assert refresh_calls["count"] == 1
    assert value == 24.12
    assert stale is False


@pytest.mark.asyncio
async def test_load_or_refresh_vix_value_uses_cboe_when_yfinance_fails(monkeypatch, tmp_path):
    import scripts.pre_market_prep as pmp

    vix_path = tmp_path / "vix_history.csv"
    vix_path.write_text("date,close\n2026-03-31,28.57\n", encoding="utf-8")

    def fake_yfinance_refresh(path, *, today):
        return False

    def fake_cboe_refresh(path):
        path.write_text("date,close\n2026-04-06,23.44\n", encoding="utf-8")
        return True

    monkeypatch.setattr(pmp, "_refresh_vix_cache_from_yfinance", fake_yfinance_refresh)
    monkeypatch.setattr(pmp, "_refresh_vix_cache_from_cboe", fake_cboe_refresh)

    value, stale = await pmp._load_or_refresh_vix_value(vix_path, today=date(2026, 4, 6))

    assert value == 23.44
    assert stale is False
