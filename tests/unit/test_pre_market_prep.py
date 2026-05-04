from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from itertools import chain, repeat
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_phase_macro_context_prefers_uw_for_etf_premarket_prices(monkeypatch):
    import scripts.pre_market_prep as pmp

    monkeypatch.setattr(pmp.settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(pmp.settings.unusual_whales, "api_key", "test-key")
    monkeypatch.setattr(
        pmp,
        "_load_or_refresh_vix_value",
        AsyncMock(return_value=(17.5, False)),
    )
    monkeypatch.setattr(
        pmp.alpaca,
        "get_snapshots",
        AsyncMock(
            return_value={
                "SPY": {"last": 708.55, "prev_close": 710.06, "source": "alpaca:iex"},
                "QQQ": {"last": 647.37, "prev_close": 648.73, "source": "alpaca:iex"},
                "IWM": {"last": 277.21, "prev_close": 275.76, "source": "alpaca:iex"},
            }
        ),
    )

    async def fake_get_stock_ohlc(
        symbol: str, candle_size: str, *, date: str | None = None, limit: int = 1
    ):
        assert candle_size == "1m"
        assert limit == 1
        if symbol == "SPY":
            return [
                {
                    "close": "711.60",
                    "start_time": "2026-04-21T12:00:00Z",
                    "end_time": "2026-04-21T12:01:00Z",
                    "market_time": "pr",
                }
            ]
        return []

    monkeypatch.setattr(
        pmp.unusual_whales,
        "get_stock_ohlc",
        AsyncMock(side_effect=fake_get_stock_ohlc),
    )

    result = await pmp._phase_macro_context()

    assert result["premarket_etf"]["SPY"]["price"] == 711.60
    assert result["premarket_etf"]["SPY"]["source"] == "unusual_whales:stock_ohlc_1m"
    assert result["premarket_etf"]["QQQ"]["price"] == 647.37
    assert result["premarket_etf"]["QQQ"]["source"] == "alpaca:iex"


@pytest.mark.asyncio
async def test_phase_pre_market_gaps_confirms_with_uw_and_suppresses_unconfirmed(monkeypatch):
    import scripts.pre_market_prep as pmp

    monkeypatch.setattr(pmp.settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(pmp.settings.unusual_whales, "api_key", "test-key")
    monkeypatch.setattr(
        pmp.alpaca,
        "get_snapshots",
        AsyncMock(
            return_value={
                "INTC": {"last": 65.72, "prev_close": 68.50, "source": "alpaca:iex"},
                "AGQ": {"last": 132.79, "prev_close": 138.12, "source": "alpaca:iex"},
                "ARM": {"last": 175.19, "prev_close": 166.74, "source": "alpaca:iex"},
            }
        ),
    )

    async def fake_get_stock_ohlc(
        symbol: str, candle_size: str, *, date: str | None = None, limit: int = 1
    ):
        assert candle_size == "1m"
        assert limit == 1
        if symbol == "INTC":
            return [
                {
                    "close": "64.95",
                    "start_time": "2026-04-21T12:10:00Z",
                    "end_time": "2026-04-21T12:11:00Z",
                    "market_time": "pr",
                }
            ]
        if symbol == "AGQ":
            return []
        if symbol == "ARM":
            return [
                {
                    "close": "175.10",
                    "start_time": "2026-04-21T12:10:00Z",
                    "end_time": "2026-04-21T12:11:00Z",
                    "market_time": "pr",
                }
            ]
        return []

    monkeypatch.setattr(
        pmp.unusual_whales,
        "get_stock_ohlc",
        AsyncMock(side_effect=fake_get_stock_ohlc),
    )

    gaps, meta = await pmp._phase_pre_market_gaps(["INTC", "AGQ", "ARM"])

    assert [gap["ticker"] for gap in gaps] == ["INTC", "ARM"]
    assert all(gap["source"] == "unusual_whales:stock_ohlc_1m" for gap in gaps)
    assert meta["source"] == "uw_confirmed"
    assert meta["suppressed_candidates"] == 1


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


@pytest.mark.asyncio
async def test_format_briefing_shows_etf_premarket_source_and_as_of():
    import scripts.pre_market_prep as pmp

    briefing = {
        "date": "Tuesday Apr 21, 2026",
        "health": {"db": "ok", "alpaca": "ok", "polygon": "ok", "finnhub": "ok"},
        "macro": {
            "vix": 17.5,
            "vix_stale": False,
            "premarket_etf": {
                "SPY": {
                    "price": 711.6,
                    "prev_close": 710.06,
                    "change_pct": 0.22,
                    "source": "unusual_whales:stock_ohlc_1m",
                    "as_of": "2026-04-21T12:01:00Z",
                },
                "QQQ": {
                    "price": 648.0,
                    "prev_close": 648.73,
                    "change_pct": -0.11,
                    "source": "unusual_whales:stock_ohlc_1m",
                    "as_of": "2026-04-21T12:01:00Z",
                },
                "IWM": {
                    "price": 274.5,
                    "prev_close": 275.76,
                    "change_pct": -0.46,
                    "source": "unusual_whales:stock_ohlc_1m",
                    "as_of": "2026-04-21T12:01:00Z",
                },
            },
        },
        "market_outlook": {},
        "stale_data": {"items": []},
        "earnings": [],
        "gaps": [],
        "uw_next_session_prep": {"enabled": False, "board": []},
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
    assert "Source: UW 1m pre-market bars" in text
    assert "As of: 2026-04-21T12:01:00Z" in text


@pytest.mark.asyncio
async def test_format_briefing_shows_confirmed_gap_source_and_as_of():
    import scripts.pre_market_prep as pmp

    briefing = {
        "date": "Tuesday Apr 21, 2026",
        "health": {"db": "ok", "alpaca": "ok", "polygon": "ok", "finnhub": "ok"},
        "macro": {"vix": 17.5, "vix_stale": False, "premarket_etf": {}},
        "market_outlook": {},
        "stale_data": {"items": []},
        "earnings": [],
        "gaps": [
            {
                "ticker": "INTC",
                "pre_market_price": 64.95,
                "prev_close": 68.50,
                "gap_pct": -5.2,
                "source": "unusual_whales:stock_ohlc_1m",
                "as_of": "2026-04-21T12:11:00Z",
            }
        ],
        "gap_meta": {"source": "uw_confirmed", "as_of": "2026-04-21T12:11:00Z"},
        "uw_next_session_prep": {"enabled": False, "board": []},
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

    assert "PRE-MARKET GAPS (>2%, confirmed)" in text
    assert "Source: UW 1m pre-market confirmations" in text
    assert "As of: 2026-04-21T12:11:00Z" in text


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


def test_build_market_outlook_dampens_narrow_single_name_news():
    import scripts.pre_market_prep as pmp

    briefing = {
        "macro": {
            "premarket_etf": {
                "SPY": {"price": 714.28, "prev_close": 713.94, "change_pct": 0.05},
                "QQQ": {"price": 665.44, "prev_close": 664.1, "change_pct": 0.20},
                "IWM": {"price": 277.10, "prev_close": 276.55, "change_pct": 0.20},
            },
            "vix_stale": False,
        },
        "news": [
            {
                "ticker": "AMZN",
                "headline_count": 1,
                "sentiment": 0.7,
                "top_headline": "Bullish Amazon opinion piece",
            },
            {
                "ticker": "AVGO",
                "headline_count": 1,
                "sentiment": 1.0,
                "top_headline": "Bullish Broadcom opinion piece",
            },
        ],
        "uw_next_session_prep": {
            "enabled": True,
            "message": "No actionable UW context",
            "board": [],
        },
        "stale_data": {"items": []},
    }

    outlook = pmp._build_market_outlook(briefing)

    assert outlook["direction"] == "bullish"
    assert outlook["confidence"] == "low"
    assert outlook["component_scores"]["news"] == 0.75
    assert outlook["component_scores"]["total"] < 1.25
    assert any("narrow single-name news" in driver for driver in outlook["drivers"])


def test_build_stale_data_report_flags_alpaca_iex_only_macro_source():
    import scripts.pre_market_prep as pmp

    briefing = {
        "macro": {"vix_stale": False},
        "macro_signal": {"source": "alpaca_iex_only"},
        "readiness": {"stale": []},
        "uw_next_session_prep": {"enabled": False, "board": []},
    }

    stale = pmp._build_stale_data_report(briefing)

    assert stale["has_stale"] is True
    assert any("IEX fallback" in item for item in stale["items"])


def test_build_stale_data_report_flags_macro_event_risk():
    import scripts.pre_market_prep as pmp

    briefing = {
        "macro": {
            "vix_stale": False,
            "event_risk": ["FOMC statement in 2 calendar day(s) (2026-04-29)"],
        },
        "macro_signal": {"source": "uw_premarket"},
        "readiness": {"stale": []},
        "uw_next_session_prep": {"enabled": False, "board": []},
    }

    stale = pmp._build_stale_data_report(briefing)

    assert stale["has_stale"] is True
    assert any(
        "macro event risk: FOMC statement in 2 calendar day" in item for item in stale["items"]
    )


def test_build_stale_data_report_flags_suppressed_gap_candidates():
    import scripts.pre_market_prep as pmp

    briefing = {
        "macro": {"vix_stale": False},
        "macro_signal": {"source": "uw_premarket"},
        "gap_meta": {"source": "suppressed_unconfirmed", "suppressed_candidates": 2},
        "readiness": {"stale": []},
        "uw_next_session_prep": {"enabled": False, "board": []},
    }

    stale = pmp._build_stale_data_report(briefing)

    assert stale["has_stale"] is True
    assert any("suppressed 2 unconfirmed" in item for item in stale["items"])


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
