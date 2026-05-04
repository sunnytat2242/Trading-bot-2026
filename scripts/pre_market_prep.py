"""
Pre-Market Intelligence Gathering — 9-phase briefing before market open.

Gathers system health, macro context (with pre-market ETF prices & key levels), earnings,
news, analyst data, pre-market gaps, watchlist readiness, top-10 trending
stocks with AI analysis and technical levels, then sends formatted HTML
summary via Telegram.

Usage (standalone):
    python scripts/pre_market_prep.py

Usage (imported):
    from scripts.pre_market_prep import run, send_briefing

    briefing = await run()
    await send_briefing(briefing)
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import asyncio
import csv
import json
import logging
import re as _re
import time as time_module
import urllib.request
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import anthropic
import telegram
import yfinance as yf

from config.settings import settings
from core.ai_budget import check_daily_budget, compute_cost, log_api_usage
from core.clock import market_clock
from core.models import Bar
from data.alpaca_connector import alpaca
from data.finnhub_client import finnhub
from data.historical import backfill
from data.market import market_data_provider
from data.polygon_client import polygon
from db.connection import db
from features.technical import compute_technical_features
from monitoring.telegram_text import sanitize_telegram_text
from scripts.uw_next_session_prep import generate_uw_next_session_prep
from services.unusual_whales_client import unusual_whales
from strategy.macro_filter import _FOMC_DATES, macro_filter
from strategy.minervini_filter import check_stage2, check_stage4

logger = logging.getLogger(__name__)

ET = ZoneInfo("US/Eastern")
PROJECT_ROOT = Path(__file__).parent.parent
_READINESS_MAX_BAR_AGE_DAYS = 10
_CBOE_VIX_HISTORY_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
_INDEX_MACRO_TICKERS = frozenset({"SPY", "QQQ", "IWM"})
_NEAR_FOMC_CAUTION_DAYS = 2

# ── Ticker → company name fragments for headline relevance filtering ──────────
# Polygon's news API sometimes returns tangentially-related articles that are
# not actually about the queried company. We clear a headline when neither the
# ticker symbol nor any of these known aliases appears in the headline text.
# Short tickers (≤ 2 chars like BA, V, C) are excluded from the symbol check
# because they match too many incidental words; only aliases are used for those.
_TICKER_COMPANY_ALIASES: dict[str, list[str]] = {
    "AAPL": ["apple"],
    "MSFT": ["microsoft"],
    "GOOGL": ["google", "alphabet"],
    "GOOG": ["google", "alphabet"],
    "AMZN": ["amazon"],
    "NVDA": ["nvidia"],
    "META": ["meta", "facebook", "instagram", "whatsapp"],
    "TSLA": ["tesla"],
    "AVGO": ["broadcom"],
    "ORCL": ["oracle"],
    "CRM": ["salesforce"],
    "JPM": ["jpmorgan", "jp morgan", "chase"],
    "BAC": ["bank of america", "bofa", "merrill"],
    "GS": ["goldman sachs", "goldman"],
    "MS": ["morgan stanley"],
    "BLK": ["blackrock"],
    "WFC": ["wells fargo"],
    "AXP": ["american express", "amex"],
    "JNJ": ["johnson & johnson", "johnson and johnson", "j&j"],
    "UNH": ["unitedhealth", "united health"],
    "LLY": ["eli lilly", "lilly"],
    "ABBV": ["abbvie"],
    "MRK": ["merck"],
    "PFE": ["pfizer"],
    "TMO": ["thermo fisher"],
    "ABT": ["abbott"],
    "AMGN": ["amgen"],
    "BMY": ["bristol", "bristol-myers"],
    "HD": ["home depot"],
    "COST": ["costco"],
    "WMT": ["walmart"],
    "MCD": ["mcdonald"],
    "NKE": ["nike"],
    "DIS": ["disney"],
    "BA": ["boeing"],
    "CAT": ["caterpillar"],
    "HON": ["honeywell"],
    "XOM": ["exxon"],
    "CVX": ["chevron"],
    "COP": ["conocophillips", "conoco"],
    "SLB": ["schlumberger", "slb"],
    "AMD": ["advanced micro", "amd"],
    "NFLX": ["netflix"],
    "PYPL": ["paypal"],
    "COIN": ["coinbase"],
    "V": ["visa"],
    "MA": ["mastercard"],
    "C": ["citigroup", "citi"],
    "GE": ["general electric"],
    "SPY": ["s&p 500", "s&p500", "spdr"],
    "QQQ": ["nasdaq", "invesco qqq"],
    "IWM": ["russell 2000", "ishares"],
}

# Tickers too short to match safely against headline words (BA matches "debate", etc.)
_SHORT_TICKER_ALIAS_ONLY: frozenset[str] = frozenset({"BA", "V", "C", "MS", "GS"})

# ── Expanded universe for Top 10 scanning ─────────────────────────
# When watchlist is small, we scan these major tickers for trending signals.
SCAN_UNIVERSE = [
    # Mega-cap tech
    "AAPL",
    "MSFT",
    "GOOGL",
    "AMZN",
    "NVDA",
    "META",
    "TSLA",
    "AVGO",
    "ORCL",
    "CRM",
    # Financials
    "JPM",
    "V",
    "MA",
    "BAC",
    "GS",
    "MS",
    "BLK",
    "C",
    "WFC",
    "AXP",
    # Healthcare
    "JNJ",
    "UNH",
    "LLY",
    "ABBV",
    "MRK",
    "PFE",
    "TMO",
    "ABT",
    "AMGN",
    "BMY",
    # Consumer / Industrial
    "HD",
    "COST",
    "WMT",
    "MCD",
    "NKE",
    "DIS",
    "BA",
    "CAT",
    "GE",
    "HON",
    # Energy / Materials
    "XOM",
    "CVX",
    "COP",
    "SLB",
    "LIN",
    "APD",
    "FCX",
    "NEM",
    # Semis
    "AMD",
    "INTC",
    "QCOM",
    "MU",
    "AMAT",
    "LRCX",
    "KLAC",
    "MRVL",
]


# ── Helpers ────────────────────────────────────────────────────────


async def _get_watchlist_tickers() -> list[str]:
    """Fetch watchlist tickers from DB."""
    rows = await db.fetch(
        "SELECT ticker FROM instruments WHERE in_watchlist = true ORDER BY ticker"
    )
    return [r["ticker"] for r in rows]


async def _get_scan_tickers() -> list[str]:
    """
    Build expanded scan list: watchlist + SCAN_UNIVERSE (deduplicated).
    This ensures Top 10 can draw from a broader pool.
    """
    watchlist = await _get_watchlist_tickers()
    seen = set(watchlist)
    expanded = list(watchlist)
    for t in SCAN_UNIVERSE:
        if t not in seen:
            expanded.append(t)
            seen.add(t)
    return expanded


def _dedupe_tickers(tickers: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for ticker in tickers:
        if ticker and ticker not in seen:
            deduped.append(ticker)
            seen.add(ticker)
    return deduped


async def _get_instrument_id(ticker: str) -> int | None:
    """Resolve ticker to instrument_id."""
    return await db.fetchval("SELECT instrument_id FROM instruments WHERE ticker = $1", ticker)


async def _ensure_instrument(ticker: str) -> int | None:
    """Ensure instrument exists in DB, create if needed. Return instrument_id."""
    inst_id = await _get_instrument_id(ticker)
    if inst_id is not None:
        return inst_id
    try:
        inst_id = await db.fetchval(
            "INSERT INTO instruments (ticker, name, gics_sector, gics_industry, in_watchlist) "
            "VALUES ($1, $1, 'Unknown', 'Unknown', false) "
            "ON CONFLICT (ticker) DO UPDATE SET name = EXCLUDED.name "
            "RETURNING instrument_id",
            ticker,
        )
        return inst_id
    except Exception as e:
        logger.warning(f"Failed to create instrument for {ticker}: {e}")
        return None


async def _get_db_daily_bar_coverage(instrument_id: int) -> tuple[int, datetime | None]:
    """Return (count, most_recent_bar_time) from the local daily-bar cache."""
    row = await db.fetchrow(
        "SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar "
        "FROM bars WHERE instrument_id = $1 AND timeframe = '1d'",
        instrument_id,
    )
    count = int(row["cnt"] or 0) if row else 0
    last_bar = row["last_bar"] if row else None
    return count, last_bar


async def _resolve_daily_bar_coverage(
    ticker: str,
    *,
    instrument_id: int,
    min_bars: int,
    stale_after: datetime | None = None,
) -> tuple[int, datetime | None, str]:
    """
    Resolve daily-bar readiness using DB first, then live broker bars if needed.

    Returns (count, last_bar_time, source), where source is "db" or "api".
    """
    count, last_bar = await _get_db_daily_bar_coverage(instrument_id)
    has_fresh_db = stale_after is None or (last_bar is not None and last_bar >= stale_after)
    if count >= min_bars and has_fresh_db:
        return count, last_bar, "db"

    try:
        bars = await _load_bars_for_ticker(ticker)
    except Exception as exc:
        logger.debug("Daily-bar coverage API fallback failed for %s: %s", ticker, exc)
        bars = []
    if bars:
        return len(bars), bars[-1].bar_time, "api"

    return count, last_bar, "db"


async def _load_prev_close_map(tickers: list[str]) -> dict[str, float]:
    """Fetch prior closes from the live broker snapshot feed when available."""
    resolved: dict[str, float] = {}
    tickers = _dedupe_tickers(tickers)
    if not tickers:
        return resolved

    try:
        from data.execution import execution_broker

        snapshots = await execution_broker.get_snapshots(tickers)
        for ticker, snapshot in snapshots.items():
            prev_close = float(getattr(snapshot, "prev_close", 0.0) or 0.0)
            if prev_close > 0:
                resolved[ticker] = prev_close
    except Exception as exc:
        logger.debug("Live prev-close lookup failed for gap scan: %s", exc)

    return resolved


def _safe_text(text: str) -> str:
    """Remove Unicode surrogates that break Telegram's HTTP layer."""
    return sanitize_telegram_text(text)


def _monotonic() -> float:
    """Indirection for monotonic time to keep tests from patching the global time module."""
    return time_module.monotonic()


# ══════════════════════════════════════════════════════════════════
# Phase 1: System Health
# ══════════════════════════════════════════════════════════════════


async def _phase_system_health() -> dict:
    """Test DB, Alpaca, Polygon API, and Finnhub API connectivity."""
    result = {"db": "fail", "alpaca": "fail", "polygon": "fail", "finnhub": "fail"}

    # DB
    try:
        val = await db.fetchval("SELECT 1")
        if val == 1:
            result["db"] = "ok"
    except Exception as e:
        logger.warning(f"Phase 1 — DB check failed: {e}")

    # Alpaca (snapshot ping)
    try:
        snaps = await alpaca.get_snapshots(["SPY"])
        if snaps.get("SPY"):
            result["alpaca"] = "ok"
    except Exception as e:
        logger.warning(f"Phase 1 — Alpaca check failed: {e}")

    # Polygon
    try:
        news = await polygon.get_news("AAPL", limit=1)
        if isinstance(news, list):
            result["polygon"] = "ok"
    except Exception as e:
        logger.warning(f"Phase 1 — Polygon check failed: {e}")

    # Finnhub
    try:
        profile = await finnhub.get_company_profile("AAPL")
        if isinstance(profile, dict):
            result["finnhub"] = "ok"
    except Exception as e:
        logger.warning(f"Phase 1 — Finnhub check failed: {e}")

    return result


# ══════════════════════════════════════════════════════════════════
# Phase 2: Macro Context + Futures
# ══════════════════════════════════════════════════════════════════


def _read_vix_cache(vix_path: Path, *, today: date) -> tuple[float, bool, str | None]:
    """Read the cached VIX file and return (value, is_stale, as_of_date)."""
    if not vix_path.exists():
        return 0.0, True, None

    csv_text = vix_path.read_text(encoding="utf-8")
    reader = csv.DictReader(csv_text.splitlines())
    rows = list(reader)
    last_row = rows[-1] if rows else None
    if not last_row or "close" not in last_row:
        return 0.0, True, None

    try:
        vix_raw = float(last_row["close"])
    except (TypeError, ValueError):
        return 0.0, True, None

    vix_date_str = str(last_row.get("date", "") or "").strip()
    if not vix_date_str:
        return vix_raw, False, None

    vix_date: date | None = None
    for parser in (date.fromisoformat, lambda value: datetime.strptime(value, "%m/%d/%Y").date()):
        try:
            vix_date = parser(vix_date_str)
            break
        except ValueError:
            continue
    if vix_date is None:
        return vix_raw, False, vix_date_str

    days_old = (today - vix_date).days
    return vix_raw, days_old > 4, vix_date_str


def _refresh_vix_cache_from_yfinance(vix_path: Path, *, today: date) -> bool:
    """Download recent VIX history and refresh the local cache."""
    start = today - timedelta(days=400)
    end = today + timedelta(days=1)
    vix_df = yf.download(
        "^VIX",
        start=start.isoformat(),
        end=end.isoformat(),
        progress=False,
        auto_adjust=False,
        threads=False,
    )
    if vix_df.empty:
        return False

    if hasattr(vix_df.columns, "levels") and len(vix_df.columns.levels) > 1:
        vix_df.columns = vix_df.columns.get_level_values(0)

    output_lines = ["date,close"]
    for idx, row_data in vix_df.iterrows():
        try:
            close = float(row_data["Close"])
        except (TypeError, ValueError, KeyError):
            continue
        output_lines.append(f"{idx.strftime('%Y-%m-%d')},{close:.2f}")

    if len(output_lines) <= 1:
        return False

    vix_path.parent.mkdir(parents=True, exist_ok=True)
    vix_path.write_text("\n".join(output_lines) + "\n", encoding="utf-8")
    return True


def _refresh_vix_cache_from_cboe(vix_path: Path) -> bool:
    """Download the official Cboe VIX historical CSV and rewrite the local cache."""
    with urllib.request.urlopen(_CBOE_VIX_HISTORY_URL, timeout=20) as resp:  # noqa: S310
        raw_csv = resp.read().decode("utf-8")

    reader = csv.DictReader(raw_csv.splitlines())
    output_lines = ["date,close"]
    for row in reader:
        date_value = str(row.get("DATE", "") or row.get("date", "")).strip()
        close_value = row.get("CLOSE", row.get("close"))
        if not date_value or close_value in (None, ""):
            continue
        try:
            close = float(close_value)
        except (TypeError, ValueError):
            continue
        output_lines.append(f"{date_value},{close:.2f}")

    if len(output_lines) <= 1:
        return False

    vix_path.parent.mkdir(parents=True, exist_ok=True)
    vix_path.write_text("\n".join(output_lines) + "\n", encoding="utf-8")
    return True


async def _load_or_refresh_vix_value(vix_path: Path, *, today: date) -> tuple[float, bool]:
    """Return a fresh-enough VIX close, refreshing the cache when needed."""
    try:
        vix, vix_stale, vix_date_str = await asyncio.to_thread(
            _read_vix_cache, vix_path, today=today
        )
    except Exception as exc:
        logger.warning(f"Phase 2 — VIX read failed: {exc}")
        vix, vix_stale, vix_date_str = 0.0, True, None

    if not vix_stale and vix > 0.0:
        return vix, False

    if vix_date_str:
        logger.warning(
            "Phase 2 — VIX CSV is stale (%s), attempting refresh from yfinance",
            vix_date_str,
        )
    else:
        logger.warning(
            "Phase 2 — VIX cache missing or unreadable, attempting refresh from yfinance"
        )

    try:
        refreshed = await asyncio.to_thread(_refresh_vix_cache_from_yfinance, vix_path, today=today)
    except Exception as exc:
        logger.warning(f"Phase 2 — VIX refresh failed: {exc}")
        refreshed = False

    if not refreshed:
        logger.warning("Phase 2 — yfinance VIX refresh failed, trying official Cboe CSV fallback")
        try:
            refreshed = await asyncio.to_thread(_refresh_vix_cache_from_cboe, vix_path)
        except Exception as exc:
            logger.warning(f"Phase 2 — Cboe VIX refresh failed: {exc}")
            refreshed = False

    if not refreshed:
        return vix, True

    try:
        refreshed_vix, refreshed_stale, refreshed_date = await asyncio.to_thread(
            _read_vix_cache, vix_path, today=today
        )
    except Exception as exc:
        logger.warning(f"Phase 2 — VIX reread after refresh failed: {exc}")
        return vix, True

    if refreshed_stale or refreshed_vix <= 0.0:
        if refreshed_date:
            logger.warning(
                "Phase 2 — VIX refresh completed but cache still stale at %s", refreshed_date
            )
        return refreshed_vix, True

    logger.info("Phase 2 — VIX cache refreshed successfully (%s)", refreshed_date or "latest")
    return refreshed_vix, False


async def _phase_macro_context() -> dict:
    """
    Check FOMC, early close, VIX level, and fetch SPY/QQQ/IWM pre-market
    snapshots from Alpaca for live directional context.
    """
    today = market_clock.today_et()

    fomc_today = macro_filter._is_fomc_day(today)
    future_fomc_dates = sorted(d for d in _FOMC_DATES if d >= today)
    next_fomc_date = future_fomc_dates[0] if future_fomc_dates else None
    fomc_days_until = (next_fomc_date - today).days if next_fomc_date is not None else None
    event_risk: list[str] = []
    if fomc_days_until is not None and 0 <= fomc_days_until <= _NEAR_FOMC_CAUTION_DAYS:
        if fomc_days_until == 0:
            event_risk.append(f"FOMC statement today ({next_fomc_date.isoformat()})")
        else:
            event_risk.append(
                f"FOMC statement in {fomc_days_until} calendar day(s) "
                f"({next_fomc_date.isoformat()})"
            )
    early_close = market_clock.is_early_close(today)

    vix_path = PROJECT_ROOT / "data" / "vix_history.csv"
    vix, vix_stale = await _load_or_refresh_vix_value(vix_path, today=today)

    premarket_etf: dict[str, dict] = {}
    etf_symbols = ["SPY", "QQQ", "IWM"]
    try:
        snaps = await alpaca.get_snapshots(etf_symbols)
        uw_rows: dict[str, list[dict]] = {}

        async def _fetch_uw_latest_row(symbol: str) -> tuple[str, list[dict]]:
            rows = await unusual_whales.get_stock_ohlc(
                symbol,
                "1m",
                date=today.isoformat(),
                limit=1,
            )
            return symbol, rows

        if settings.unusual_whales.enabled and settings.unusual_whales.api_key:
            try:
                uw_results = await asyncio.gather(
                    *[_fetch_uw_latest_row(symbol) for symbol in etf_symbols],
                    return_exceptions=True,
                )
                for item in uw_results:
                    if isinstance(item, Exception):
                        continue
                    symbol, rows = item
                    uw_rows[symbol] = rows
            except Exception as e:
                logger.warning("Phase 2 — UW ETF pre-market fetch failed: %s", e)

        for etf in etf_symbols:
            snap = snaps.get(etf, {})
            prev_close = snap.get("prev_close", 0.0) or 0.0
            if prev_close <= 0:
                continue

            price = float(snap.get("last", 0.0) or 0.0)
            source = str(snap.get("source") or "alpaca")
            as_of = ""

            rows = uw_rows.get(etf) or []
            if rows:
                row = rows[0]
                market_time = str(row.get("market_time") or "").strip().lower()
                uw_close = float(row.get("close") or 0.0)
                if market_time == "pr" and uw_close > 0:
                    price = uw_close
                    source = "unusual_whales:stock_ohlc_1m"
                    as_of = str(row.get("end_time") or row.get("start_time") or "")

            if price > 0:
                change_pct = (price / prev_close - 1.0) * 100.0
                premarket_etf[etf] = {
                    "price": round(price, 2),
                    "prev_close": round(prev_close, 2),
                    "change_pct": round(change_pct, 2),
                    "source": source,
                    "as_of": as_of,
                }
    except Exception as e:
        logger.warning("Phase 2 — Alpaca pre-market snapshot failed: %s", e)

    return {
        "fomc_today": fomc_today,
        "fomc_next_date": next_fomc_date.isoformat() if next_fomc_date else "",
        "fomc_days_until": fomc_days_until,
        "event_risk": event_risk,
        "early_close": early_close,
        "vix": vix,
        "vix_stale": vix_stale,
        "premarket_etf": premarket_etf,
    }


# ══════════════════════════════════════════════════════════════════
# Phase 3: Earnings Today
# ══════════════════════════════════════════════════════════════════


async def _phase_earnings_today(watchlist: list[str]) -> list[dict]:
    """
    Check which watchlist tickers report earnings today.
    Finnhub rate limit: 60/min — batch 30 at a time with 30s gap.
    """
    today_str = datetime.now(ET).strftime("%Y-%m-%d")
    earnings_today: list[dict] = []

    # Process in batches of 30
    batch_size = 30
    for i in range(0, len(watchlist), batch_size):
        if i > 0:
            logger.info("Phase 3 — rate limit pause (30s)")
            await asyncio.sleep(30)

        batch = watchlist[i : i + batch_size]
        tasks = [finnhub.get_earnings_calendar(ticker) for ticker in batch]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for ticker, res in zip(batch, results, strict=False):
            if isinstance(res, Exception):
                logger.warning(f"Phase 3 — earnings check failed for {ticker}: {res}")
                continue
            if not isinstance(res, list):
                continue
            for entry in res:
                if entry.get("date") == today_str:
                    earnings_today.append(
                        {
                            "ticker": ticker,
                            "time": entry.get("hour", "--") or "--",
                        }
                    )

    return earnings_today


# ══════════════════════════════════════════════════════════════════
# Phase 4: Overnight News
# ══════════════════════════════════════════════════════════════════


async def _phase_overnight_news(scan_tickers: list[str]) -> list[dict]:
    """
    Fetch recent news and sentiment for top N tickers.
    Polygon rate limit: 5/min — process sequentially with 12s delay.
    """
    top_n = getattr(settings.scheduler, "news_scan_top_n", 20)
    tickers = scan_tickers[:top_n]

    # Cutoff: yesterday 4 PM ET
    now_et = datetime.now(ET)
    cutoff = (now_et - timedelta(days=1)).replace(hour=16, minute=0, second=0, microsecond=0)
    cutoff_str = cutoff.strftime("%Y-%m-%dT%H:%M:%S")

    news_results: list[dict] = []

    for idx, ticker in enumerate(tickers):
        if idx > 0:
            await asyncio.sleep(12)  # conservative Polygon rate limit

        try:
            articles = await polygon.get_news(ticker, limit=3)

            # Filter to articles published since cutoff
            recent = []
            top_headline = ""
            for a in articles:
                pub = a.get("published_utc", "")
                if pub >= cutoff_str:
                    recent.append(a)
                    if not top_headline:
                        top_headline = a.get("title", "")

            if not recent:
                continue

            # Get sentiment (this makes another API call, wait for rate limit)
            await asyncio.sleep(12)
            sentiment = await polygon.get_sentiment_score(ticker)

            news_results.append(
                {
                    "ticker": ticker,
                    "headline_count": len(recent),
                    "sentiment": round(sentiment, 2),
                    "top_headline": top_headline[:120],
                }
            )
        except Exception as e:
            logger.warning(f"Phase 4 — news failed for {ticker}: {e}")

    # Pass 1 — relevance filter: clear headlines that don't mention the company.
    # Polygon's /v2/reference/news endpoint is ticker-tagged but not always on-topic
    # (e.g. a query for "BA" may return "Evolve Founder Shayla King…" or a query
    # for "BAC" may return an Avis Budget Group story).  We clear the displayed
    # headline when neither the ticker symbol nor any known company alias appears
    # in the headline text. Sentiment scores are kept — they come from a separate
    # ticker-specific Polygon ML call and remain valid regardless of headline relevance.
    for item in news_results:
        h = item["top_headline"].lower().strip()
        if not h:
            continue
        ticker = item["ticker"]
        aliases = _TICKER_COMPANY_ALIASES.get(ticker, [])
        # For very short tickers (BA, V, C…) only check aliases to avoid false
        # positives — "ba" appears in "debate", "v" appears almost everywhere.
        use_ticker_match = ticker not in _SHORT_TICKER_ALIAS_ONLY
        ticker_found = use_ticker_match and ticker.lower() in h
        alias_found = any(alias in h for alias in aliases)
        if not ticker_found and not alias_found:
            item["top_headline"] = ""
            item["headline_count"] = max(0, item["headline_count"] - 1)

    # Pass 2 — deduplication: same headline appearing across multiple tickers means
    # Polygon returned the same article for different queries. Keep it only for the
    # first (highest-ranked) ticker; clear for subsequent ones.
    seen_headlines: set[str] = set()
    for item in news_results:
        h = item["top_headline"].lower().strip()
        if not h:
            continue
        if h in seen_headlines:
            item["top_headline"] = ""
            item["headline_count"] = max(0, item["headline_count"] - 1)
        else:
            seen_headlines.add(h)

    return news_results


# ══════════════════════════════════════════════════════════════════
# Phase 5: Analyst Changes
# ══════════════════════════════════════════════════════════════════


async def _phase_analyst_consensus(scan_tickers: list[str]) -> list[dict]:
    """
    Get analyst consensus for top 20 scan tickers.
    Finnhub: 60/min — batch 30 at a time.
    """
    tickers = scan_tickers[:20]
    results: list[dict] = []

    batch_size = 30
    for i in range(0, len(tickers), batch_size):
        if i > 0:
            await asyncio.sleep(30)

        batch = tickers[i : i + batch_size]
        tasks = [finnhub.get_analyst_consensus(ticker) for ticker in batch]
        batch_results = await asyncio.gather(*tasks, return_exceptions=True)

        for ticker, res in zip(batch, batch_results, strict=False):
            if isinstance(res, Exception):
                logger.warning(f"Phase 5 — analyst data failed for {ticker}: {res}")
                continue
            if not isinstance(res, dict):
                continue

            buy = res.get("buy", 0) + res.get("strong_buy", 0)
            hold = res.get("hold", 0)
            sell = res.get("sell", 0) + res.get("strong_sell", 0)
            total = buy + hold + sell

            if total > 0:
                buy_pct = round(buy / total * 100)
                results.append(
                    {
                        "ticker": ticker,
                        "buy": buy,
                        "hold": hold,
                        "sell": sell,
                        "buy_pct": buy_pct,
                    }
                )

    return results


# ══════════════════════════════════════════════════════════════════
# Phase 6: Pre-Market Gaps
# ══════════════════════════════════════════════════════════════════


async def _phase_pre_market_gaps(scan_tickers: list[str]) -> tuple[list[dict], dict[str, object]]:
    """
    Screen pre-market gap candidates from Alpaca, then confirm displayed rows with a
    higher-confidence live source before publishing them.
    """
    gap_threshold = getattr(settings.scheduler, "gap_threshold_pct", 2.0)
    gaps: list[dict] = []
    gap_meta: dict[str, object] = {
        "source": "none",
        "as_of": "",
        "candidate_count": 0,
        "confirmation_attempted": 0,
        "suppressed_candidates": 0,
    }
    scan_batch = scan_tickers[:30]
    confirmation_limit = 8

    try:
        snaps = await alpaca.get_snapshots(scan_batch)
    except Exception as e:
        logger.warning("Phase 6 — Alpaca gap snapshot failed: %s", e)
        return gaps, gap_meta

    candidates: list[dict[str, object]] = []
    for ticker in scan_batch:
        snap = snaps.get(ticker)
        if not snap:
            continue
        pre_price = snap.get("last", 0.0) or 0.0
        prev_close = snap.get("prev_close", 0.0) or 0.0
        if pre_price <= 0 or prev_close <= 0:
            continue
        gap_pct = ((pre_price - prev_close) / prev_close) * 100.0
        if abs(gap_pct) >= gap_threshold:
            candidates.append(
                {
                    "ticker": ticker,
                    "pre_market_price": round(pre_price, 2),
                    "prev_close": round(prev_close, 2),
                    "gap_pct": round(gap_pct, 1),
                    "source": str(snap.get("source") or "alpaca"),
                    "as_of": "",
                }
            )

    candidates.sort(key=lambda g: abs(float(g["gap_pct"])), reverse=True)
    gap_meta["candidate_count"] = len(candidates)
    if not candidates:
        return gaps, gap_meta

    confirmation_candidates = candidates[:confirmation_limit]
    gap_meta["confirmation_attempted"] = len(confirmation_candidates)

    uw_rows: dict[str, list[dict]] = {}

    async def _fetch_uw_latest_row(symbol: str) -> tuple[str, list[dict]]:
        rows = await unusual_whales.get_stock_ohlc(
            symbol,
            "1m",
            date=market_clock.today_et().isoformat(),
            limit=1,
        )
        return symbol, rows

    if settings.unusual_whales.enabled and settings.unusual_whales.api_key:
        try:
            uw_results = await asyncio.gather(
                *[_fetch_uw_latest_row(str(item["ticker"])) for item in confirmation_candidates],
                return_exceptions=True,
            )
            for item in uw_results:
                if isinstance(item, Exception):
                    continue
                symbol, rows = item
                uw_rows[symbol] = rows
        except Exception as e:
            logger.warning("Phase 6 — UW gap confirmation failed: %s", e)

    suppressed = 0
    seen_sources: set[str] = set()
    gap_as_of: list[str] = []
    for candidate in confirmation_candidates:
        ticker = str(candidate["ticker"])
        prev_close = float(candidate["prev_close"])
        price = 0.0
        source = ""
        as_of = ""

        rows = uw_rows.get(ticker) or []
        if rows:
            row = rows[0]
            market_time = str(row.get("market_time") or "").strip().lower()
            uw_close = float(row.get("close") or 0.0)
            if market_time == "pr" and uw_close > 0:
                price = uw_close
                source = "unusual_whales:stock_ohlc_1m"
                as_of = str(row.get("end_time") or row.get("start_time") or "")

        if price <= 0:
            candidate_source = str(candidate.get("source") or "")
            if candidate_source and candidate_source != "alpaca:iex":
                price = float(candidate["pre_market_price"])
                source = candidate_source
                as_of = str(candidate.get("as_of") or "")

        if price <= 0:
            suppressed += 1
            continue

        gap_pct = ((price - prev_close) / prev_close) * 100.0
        if abs(gap_pct) < gap_threshold:
            continue

        seen_sources.add(source)
        if as_of:
            gap_as_of.append(as_of)
        gaps.append(
            {
                "ticker": ticker,
                "pre_market_price": round(price, 2),
                "prev_close": round(prev_close, 2),
                "gap_pct": round(gap_pct, 1),
                "source": source,
                "as_of": as_of,
            }
        )

    gaps.sort(key=lambda g: abs(g["gap_pct"]), reverse=True)
    gap_meta["suppressed_candidates"] = suppressed + max(
        0, len(candidates) - len(confirmation_candidates)
    )
    if any(src.startswith("unusual_whales") for src in seen_sources):
        gap_meta["source"] = "uw_confirmed"
    elif seen_sources:
        gap_meta["source"] = "alpaca_confirmed"
    elif gap_meta["candidate_count"]:
        gap_meta["source"] = "suppressed_unconfirmed"
    if gap_as_of:
        gap_meta["as_of"] = max(gap_as_of)
    return gaps, gap_meta


# ══════════════════════════════════════════════════════════════════
# Phase 7: Watchlist Readiness
# ══════════════════════════════════════════════════════════════════


async def _phase_watchlist_readiness(watchlist: list[str]) -> dict:
    """
    Check each watchlist ticker for sufficient bars and freshness.
    Stale = last bar > 2 trading days ago.  Insufficient = < 50 daily bars.
    Note: 252 bars needed for full Minervini, but 50 is enough for basic
    technical analysis (RSI, EMA, etc.). Uses live broker history as a valid
    fallback when the local DB cache is cold or stale.
    """
    stale: list[str] = []
    insufficient: list[str] = []
    ready_count = 0
    bar_counts: dict[str, int] = {}

    # Compute stale cutoff: 2 trading days ago
    today = market_clock.today_et()
    stale_cutoff = market_clock.rolling_trading_days(2, today)
    stale_cutoff_dt = datetime.combine(stale_cutoff, datetime.min.time(), tzinfo=UTC)

    for ticker in watchlist:
        try:
            inst_id = await _get_instrument_id(ticker)
            if inst_id is None:
                insufficient.append(ticker)
                bar_counts[ticker] = 0
                continue

            count, last_bar, _ = await _resolve_daily_bar_coverage(
                ticker,
                instrument_id=inst_id,
                min_bars=50,
                stale_after=stale_cutoff_dt,
            )
            bar_counts[ticker] = count

            is_ready = True

            if count < 50:  # Lowered from 252 — enough for basic TA
                insufficient.append(ticker)
                is_ready = False

            if last_bar is not None:
                last_date = last_bar.date() if hasattr(last_bar, "date") else last_bar
                if last_date < stale_cutoff:
                    stale.append(ticker)
                    is_ready = False
            elif count > 0:
                stale.append(ticker)
                is_ready = False

            if is_ready:
                ready_count += 1

        except Exception as e:
            logger.warning(f"Phase 7 — readiness check failed for {ticker}: {e}")
            insufficient.append(ticker)
            bar_counts[ticker] = 0

    return {
        "total": len(watchlist),
        "ready": ready_count,
        "stale": stale,
        "insufficient": insufficient,
        "bar_counts": bar_counts,
    }


async def _phase_prepare_scan_readiness(
    scan_tickers: list[str],
    *,
    source_bucket_counts: dict[str, int] | None = None,
    time_budget_sec: int | None = None,
) -> dict:
    """
    Ensure discovered scan names have enough daily bars available before the open.

    Prefers live broker history when the DB cache is cold, then falls back to
    explicit backfill only for symbols still missing warmup after the API check.
    """
    warmup_bars = settings.data.feature_warmup_bars
    stale_cutoff = datetime.now(UTC) - timedelta(days=_READINESS_MAX_BAR_AGE_DAYS)
    instrument_created = 0
    backfill_targets: list[str] = []
    instrument_ids: dict[str, int] = {}
    coverage_by_ticker: dict[str, tuple[int, datetime | None]] = {}

    for ticker in scan_tickers:
        existing_id = await _get_instrument_id(ticker)
        inst_id = existing_id
        if inst_id is None:
            inst_id = await _ensure_instrument(ticker)
            if inst_id is not None:
                instrument_created += 1
        if inst_id is None:
            continue
        instrument_ids[ticker] = inst_id

        count, last_bar, _ = await _resolve_daily_bar_coverage(
            ticker,
            instrument_id=inst_id,
            min_bars=warmup_bars,
            stale_after=stale_cutoff,
        )
        coverage_by_ticker[ticker] = (count, last_bar)
        if count < warmup_bars or last_bar is None or last_bar < stale_cutoff:
            backfill_targets.append(ticker)

    backfill_targets = _dedupe_tickers(backfill_targets)
    backfill_stats = {"tickers": 0, "bars": 0, "errors": 0}
    backfill_deferred = 0
    deadline = _monotonic() + max(0, time_budget_sec) if time_budget_sec is not None else None
    backfill_batch_size = max(1, settings.scheduler.scan_prep_backfill_batch_size)
    for start in range(0, len(backfill_targets), backfill_batch_size):
        if deadline is not None and _monotonic() >= deadline:
            backfill_deferred = len(backfill_targets) - start
            break
        batch = backfill_targets[start : start + backfill_batch_size]
        batch_stats = await backfill.backfill_daily(batch, concurrency=4)
        backfill_stats["tickers"] += int(batch_stats.get("tickers", 0) or 0)
        backfill_stats["bars"] += int(batch_stats.get("bars", 0) or 0)
        backfill_stats["errors"] += int(batch_stats.get("errors", 0) or 0)

    for ticker in backfill_targets:
        inst_id = instrument_ids.get(ticker)
        if inst_id is None:
            continue
        coverage_by_ticker[ticker] = await _get_db_daily_bar_coverage(inst_id)

    ready_after = 0
    warming_examples: list[str] = []
    for ticker in scan_tickers:
        inst_id = instrument_ids.get(ticker)
        if inst_id is None:
            warming_examples.append(f"{ticker}(instrument_missing)")
            continue

        count, last_bar = coverage_by_ticker.get(ticker, (0, None))
        if count < warmup_bars:
            warming_examples.append(f"{ticker}({count}d)")
            continue
        if last_bar is None or last_bar < stale_cutoff:
            warming_examples.append(f"{ticker}(stale)")
            continue
        ready_after += 1

    return {
        "total": len(scan_tickers),
        "source_bucket_counts": dict(source_bucket_counts or {}),
        "instrument_created": instrument_created,
        "backfill_requested": len(backfill_targets),
        "backfilled_tickers": int(backfill_stats.get("tickers", 0) or 0),
        "backfilled_bars": int(backfill_stats.get("bars", 0) or 0),
        "backfill_errors": int(backfill_stats.get("errors", 0) or 0),
        "backfill_deferred": backfill_deferred,
        "ready_after": ready_after,
        "warming_after": len(warming_examples),
        "warming_examples": warming_examples[:8],
    }


def _direction_from_score(score: float) -> str:
    if score >= 0.75:
        return "bullish"
    if score <= -0.75:
        return "bearish"
    return "neutral"


def _score_from_direction(direction: str) -> float:
    if direction == "bullish":
        return 1.0
    if direction == "bearish":
        return -1.0
    return 0.0


def _confidence_from_score(score: float, *, stale_items: int = 0, signal_count: int = 0) -> str:
    magnitude = abs(score)
    if magnitude >= 2.4 and signal_count >= 2:
        confidence = "high"
    elif magnitude >= 1.25 and signal_count >= 1:
        confidence = "medium"
    else:
        confidence = "low"

    if stale_items <= 0:
        return confidence
    if confidence == "high":
        return "medium"
    if confidence == "medium":
        return "low"
    return confidence


def _summarize_macro_signal(macro: dict[str, object]) -> dict[str, object]:
    premarket_etf = macro.get("premarket_etf", {})

    changes: list[float] = []
    source = "none"
    if isinstance(premarket_etf, dict) and premarket_etf:
        sources = {
            str(payload.get("source") or "")
            for payload in premarket_etf.values()
            if isinstance(payload, dict)
        }
        if any(src.startswith("unusual_whales") for src in sources):
            source = "uw_premarket"
        elif sources and all(src == "alpaca:iex" for src in sources):
            source = "alpaca_iex_only"
        else:
            source = "alpaca_premarket"
        for sym in ("SPY", "QQQ", "IWM"):
            payload = premarket_etf.get(sym)
            if isinstance(payload, dict):
                changes.append(float(payload.get("change_pct", 0.0) or 0.0))

    if not changes:
        return {
            "direction": "neutral",
            "score": 0.0,
            "summary": "macro tape unavailable",
            "source": source,
        }

    avg_change = sum(changes) / len(changes)
    score = max(min(avg_change / 0.35, 2.0), -2.0)
    direction = _direction_from_score(score)
    if direction == "bullish":
        summary = f"SPY/QQQ/IWM pre-mkt ({avg_change:+.1f}% avg)"
    elif direction == "bearish":
        summary = f"SPY/QQQ/IWM pre-mkt risk-off ({avg_change:+.1f}% avg)"
    else:
        summary = f"SPY/QQQ/IWM pre-mkt mixed ({avg_change:+.1f}% avg)"

    return {
        "direction": direction,
        "score": round(score, 2),
        "summary": summary,
        "source": source,
    }


def _summarize_news_signal(news: list[dict[str, object]]) -> dict[str, object]:
    if not news:
        return {"direction": "neutral", "score": 0.0, "summary": "overnight news quiet"}

    weighted_sum = 0.0
    total_weight = 0.0
    highlights: list[str] = []
    headline_tickers: set[str] = set()
    for item in news:
        headline = str(item.get("top_headline") or "").strip()
        sentiment = float(item.get("sentiment", 0.0) or 0.0)
        headline_count = max(int(item.get("headline_count", 0) or 0), 1)
        ticker = str(item.get("ticker") or "").strip().upper()
        weight = float(headline_count)
        if ticker in {"SPY", "QQQ", "IWM"}:
            weight *= 2.0
        if headline:
            headline_tickers.add(ticker)
            weighted_sum += sentiment * weight
            total_weight += weight
            if len(highlights) < 2:
                highlights.append(f"{ticker} {sentiment:+.1f}")

    if total_weight <= 0:
        return {"direction": "neutral", "score": 0.0, "summary": "overnight news mixed"}

    avg_sentiment = weighted_sum / total_weight
    score = max(min(avg_sentiment * 2.5, 1.5), -1.5)
    has_index_news = bool(headline_tickers & _INDEX_MACRO_TICKERS)
    if headline_tickers and not has_index_news:
        if len(headline_tickers) <= 2:
            score = max(min(score, 0.75), -0.75)
        elif len(headline_tickers) <= 4:
            score = max(min(score, 1.1), -1.1)
    direction = _direction_from_score(score)
    if direction == "bullish":
        summary = f"news tone supportive ({avg_sentiment:+.2f})"
    elif direction == "bearish":
        summary = f"news tone cautious ({avg_sentiment:+.2f})"
    else:
        summary = f"news tone mixed ({avg_sentiment:+.2f})"
    if highlights:
        summary += f" | {'; '.join(highlights)}"
    if headline_tickers and not has_index_news and len(headline_tickers) <= 2:
        summary += " | narrow single-name news"

    return {
        "direction": direction,
        "score": round(score, 2),
        "summary": summary,
    }


def _summarize_uw_signal(uw_prep: dict[str, object]) -> dict[str, object]:
    if not uw_prep.get("enabled"):
        return {
            "direction": "neutral",
            "score": 0.0,
            "summary": "UW prep disabled",
            "headline": "UW prep disabled",
            "stale_symbols": [],
        }

    board = [item for item in uw_prep.get("board", []) if isinstance(item, dict)]
    if not board:
        message = str(uw_prep.get("message") or "No actionable UW context")
        return {
            "direction": "neutral",
            "score": 0.0,
            "summary": message,
            "headline": message,
            "stale_symbols": [],
        }

    focus = [
        item
        for item in board
        if bool(item.get("index_macro_proxy"))
        or str(item.get("symbol") or "").upper() in {"SPY", "QQQ", "IWM", "SPX", "SPXW"}
    ]
    if not focus:
        focus = board[:2]

    score = 0.0
    stale_symbols: list[str] = []
    headline_parts: list[str] = []
    for item in focus:
        symbol = str(item.get("symbol") or "?").upper()
        bias = str(item.get("bullish_bearish_bias") or "mixed")
        confidence = str(item.get("directional_confidence") or "context_only")
        stale = bool(item.get("stale_flow_flag"))
        if stale:
            stale_symbols.append(symbol)

        weight = 1.0 + min(float(item.get("uw_prep_score", 0) or 0.0), 100.0) / 100.0
        weight *= {
            "high": 1.0,
            "medium": 0.8,
            "low": 0.55,
            "context_only": 0.35,
        }.get(confidence, 0.45)
        if stale:
            weight *= 0.35
        score += _score_from_direction(bias) * weight

        trust_tier = str(item.get("uw_trust_tier") or "?")
        prep_score = int(item.get("uw_prep_score", 0) or 0)
        suffix = " stale" if stale else ""
        headline_parts.append(f"{symbol} {bias} {trust_tier}/{prep_score}{suffix}")

    direction = _direction_from_score(score)
    return {
        "direction": direction,
        "score": round(score, 2),
        "summary": "UW context: " + " | ".join(headline_parts[:2]),
        "headline": " | ".join(headline_parts[:2]),
        "stale_symbols": stale_symbols,
    }


def _build_stale_data_report(briefing: dict[str, object]) -> dict[str, object]:
    items: list[str] = []

    macro = briefing.get("macro", {})
    if isinstance(macro, dict) and macro.get("vix_stale"):
        items.append("VIX CSV stale")
    if isinstance(macro, dict):
        for item in macro.get("event_risk", []):
            message = str(item).strip()
            if message:
                items.append(f"macro event risk: {message}")

    macro_signal = briefing.get("macro_signal", {})
    if isinstance(macro_signal, dict) and macro_signal.get("source") == "none":
        items.append("macro: Alpaca pre-market snapshot unavailable — no live directional data")
    elif isinstance(macro_signal, dict) and macro_signal.get("source") == "alpaca_iex_only":
        items.append(
            "macro: ETF pulse using Alpaca IEX fallback — pre-market tape may be incomplete"
        )

    gap_meta = briefing.get("gap_meta", {})
    if isinstance(gap_meta, dict):
        if gap_meta.get("source") == "suppressed_unconfirmed":
            suppressed = int(gap_meta.get("suppressed_candidates", 0) or 0)
            if suppressed > 0:
                items.append(f"gaps: suppressed {suppressed} unconfirmed pre-market rows")

    readiness = briefing.get("readiness", {})
    if isinstance(readiness, dict):
        stale = [str(t).upper() for t in readiness.get("stale", []) if str(t).strip()]
        if stale:
            preview = ", ".join(stale[:3])
            suffix = f" (+{len(stale) - 3})" if len(stale) > 3 else ""
            items.append(f"watchlist stale: {preview}{suffix}")

    uw_prep = briefing.get("uw_next_session_prep", {})
    if isinstance(uw_prep, dict) and uw_prep.get("enabled"):
        stale_symbols: list[str] = []
        for item in uw_prep.get("board", []):
            if not isinstance(item, dict):
                continue
            if bool(item.get("stale_flow_flag")):
                stale_symbols.append(str(item.get("symbol") or "?").upper())
        if stale_symbols:
            preview = ", ".join(stale_symbols[:3])
            suffix = f" (+{len(stale_symbols) - 3})" if len(stale_symbols) > 3 else ""
            items.append(f"UW flow aging/stale: {preview}{suffix}")

    return {
        "has_stale": bool(items),
        "items": items,
    }


def _build_market_outlook(briefing: dict[str, object]) -> dict[str, object]:
    macro_signal = _summarize_macro_signal(dict(briefing.get("macro", {})))
    briefing["macro_signal"] = macro_signal  # expose source so stale check can read it
    # Rebuild stale report now that macro_signal.source is known (ETF fallback detection).
    briefing["stale_data"] = _build_stale_data_report(briefing)
    news_signal = _summarize_news_signal(list(briefing.get("news", [])))
    uw_signal = _summarize_uw_signal(dict(briefing.get("uw_next_session_prep", {})))
    stale_report = dict(briefing.get("stale_data", {}))
    stale_items = list(stale_report.get("items", []))

    total_score = (
        float(macro_signal.get("score", 0.0) or 0.0)
        + float(news_signal.get("score", 0.0) or 0.0)
        + float(uw_signal.get("score", 0.0) or 0.0)
    )
    direction = _direction_from_score(total_score)
    signal_count = sum(
        1
        for signal in (macro_signal, news_signal, uw_signal)
        if str(signal.get("direction") or "neutral") != "neutral"
    )
    confidence = _confidence_from_score(
        total_score,
        stale_items=len(stale_items),
        signal_count=signal_count,
    )
    drivers = [
        str(macro_signal.get("summary") or "").strip(),
        str(news_signal.get("summary") or "").strip(),
        str(uw_signal.get("summary") or "").strip(),
    ]
    component_scores = {
        "macro": round(float(macro_signal.get("score", 0.0) or 0.0), 2),
        "news": round(float(news_signal.get("score", 0.0) or 0.0), 2),
        "uw": round(float(uw_signal.get("score", 0.0) or 0.0), 2),
        "total": round(total_score, 2),
    }

    return {
        "direction": direction,
        "confidence": confidence,
        "score": round(total_score, 2),
        "drivers": [driver for driver in drivers if driver][:3],
        "component_scores": component_scores,
        "uw_headline": str(uw_signal.get("headline") or "").strip(),
        "stale_data_count": len(stale_items),
    }


def _persist_morning_market_bias(briefing: dict[str, object]) -> None:
    """Persist the briefing's directional bias for intraday index execution guards."""
    outlook = briefing.get("market_outlook", {})
    if not isinstance(outlook, dict):
        return
    output_path = PROJECT_ROOT / settings.index_reaction.corridor_morning_bias_path
    generated_at = datetime.now(UTC)
    uw_score = 0.0
    component_scores = outlook.get("component_scores", {})
    if isinstance(component_scores, dict):
        uw_score = float(component_scores.get("uw", 0.0) or 0.0)
    macro = briefing.get("macro", {})
    premarket_etf = macro.get("premarket_etf", {}) if isinstance(macro, dict) else {}
    payload = {
        "date": generated_at.astimezone(ET).date().isoformat(),
        "generated_at": generated_at.isoformat(),
        "direction": str(outlook.get("direction") or "neutral").lower(),
        "confidence": str(outlook.get("confidence") or "low").lower(),
        "score": float(outlook.get("score", 0.0) or 0.0),
        "component_scores": component_scores if isinstance(component_scores, dict) else {},
        "drivers": list(outlook.get("drivers", []))
        if isinstance(outlook.get("drivers"), list)
        else [],
        "uw_actionable": abs(uw_score) > 0.0,
        "uw_headline": str(outlook.get("uw_headline") or ""),
        "stale_data_count": int(outlook.get("stale_data_count", 0) or 0),
        "premarket_etf": premarket_etf if isinstance(premarket_etf, dict) else {},
    }
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = output_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(output_path)
        logger.info("Persisted morning market bias to %s", output_path)
    except Exception as exc:
        logger.warning("Unable to persist morning market bias: %s", exc)


# ══════════════════════════════════════════════════════════════════
# Phase 8: Top 10 Trending Stocks
# ══════════════════════════════════════════════════════════════════


def _compute_trending_score(
    ticker: str,
    briefing: dict,
    technicals: dict,
    stage2_pass: bool,
    stage4_pass: bool,
) -> tuple[float, dict]:
    """
    Composite trending score (0–100) from pre-market data + technicals.
    Returns (score, breakdown_dict) for transparency.

    Scoring breakdown:
        Pre-market gap magnitude:   0–20 pts
        News sentiment:             0–20 pts
        Analyst buy ratio:          0–15 pts
        RSI momentum:               0–15 pts
        EMA alignment:              0–10 pts
        Minervini stage:            0–10 pts
        Volume surge:               0–10 pts
    """
    score = 0.0
    breakdown = {}

    # 1. Pre-market gap (0-20): bigger absolute gap = more interesting
    gap_score = 0.0
    for g in briefing.get("gaps", []):
        if g["ticker"] == ticker:
            gap = min(abs(g["gap_pct"]), 10.0)
            gap_score = gap * 2.0
            break
    score += gap_score
    if gap_score > 0:
        breakdown["gap"] = round(gap_score, 1)

    # 2. News sentiment (0-20): strong positive or negative = trending
    news_score = 0.0
    for n in briefing.get("news", []):
        if n["ticker"] == ticker:
            sent = n["sentiment"]
            if sent > 0:
                news_score = min(sent, 1.0) * 20.0
            else:
                news_score = min(abs(sent), 1.0) * 10.0
            if n["headline_count"] >= 3:
                news_score += 3.0
            break
    score += news_score
    if news_score > 0:
        breakdown["news"] = round(news_score, 1)

    # 3. Analyst consensus (0-15): high buy ratio
    analyst_score = 0.0
    for a in briefing.get("analysts", []):
        if a["ticker"] == ticker:
            total = a["buy"] + a["hold"] + a["sell"]
            if total > 0:
                buy_ratio = a["buy"] / total
                analyst_score = buy_ratio * 15.0
            break
    score += analyst_score
    if analyst_score > 0:
        breakdown["analyst"] = round(analyst_score, 1)

    # 4. RSI momentum (0-15): extremes are interesting
    rsi_score = 0.0
    rsi = technicals.get("rsi_14", 50.0)
    if rsi >= 60:
        rsi_score = min((rsi - 50) / 30, 1.0) * 15.0
    elif rsi <= 40:
        rsi_score = min((50 - rsi) / 30, 1.0) * 10.0
    score += rsi_score
    if rsi_score > 0:
        breakdown["rsi"] = round(rsi_score, 1)

    # 5. EMA alignment (0-10): strong trend = interesting
    ema_score = abs(technicals.get("ema_alignment", 0.0)) * 10.0
    score += ema_score
    if ema_score > 0:
        breakdown["ema"] = round(ema_score, 1)

    # 6. Minervini stage (0-10): stage 2 or 4 = confirmed trend
    stage_score = 10.0 if (stage2_pass or stage4_pass) else 0.0
    score += stage_score
    if stage_score > 0:
        breakdown["stage"] = round(stage_score, 1)

    # 7. Volume surge (0-10): unusual volume = attention
    vol_score = 0.0
    vol_surge = technicals.get("volume_surge_ratio", 1.0)
    if vol_surge > 1.0:
        vol_score = min((vol_surge - 1.0), 3.0) * 3.33
    score += vol_score
    if vol_score > 0:
        breakdown["volume"] = round(vol_score, 1)

    return round(min(score, 100.0), 1), breakdown


def _compute_technical_levels(bars: list[Bar]) -> dict:
    """
    Compute key support/resistance levels and price context from daily bars.
    Returns dict with levels for display.
    """
    if len(bars) < 20:
        return {}

    closes = [b.close for b in bars]
    highs = [b.high for b in bars]
    lows = [b.low for b in bars]
    current = closes[-1]

    # Recent high/low (20-day)
    high_20 = max(highs[-20:])
    low_20 = min(lows[-20:])

    # 50-day high/low if available
    high_50 = max(highs[-50:]) if len(bars) >= 50 else high_20

    # Simple support/resistance from pivot points
    recent_high = max(highs[-5:])
    recent_low = min(lows[-5:])
    pivot = (recent_high + recent_low + current) / 3
    r1 = 2 * pivot - recent_low
    s1 = 2 * pivot - recent_high

    # EMAs
    ema_9 = closes[-1]  # fallback
    ema_21 = closes[-1]
    if len(closes) >= 9:
        ema_9 = sum(closes[-9:]) / 9
    if len(closes) >= 21:
        ema_21 = sum(closes[-21:]) / 21

    # Distance from 52w high (if we have enough data)
    if len(bars) >= 252:
        high_52w = max(highs[-252:])
        pct_from_high = round((current - high_52w) / high_52w * 100, 1)
    else:
        high_52w = high_50
        pct_from_high = round((current - high_50) / high_50 * 100, 1) if high_50 else 0

    return {
        "price": round(current, 2),
        "support": round(s1, 2),
        "resistance": round(r1, 2),
        "range_20d": f"${low_20:.2f}-${high_20:.2f}",
        "ema_9": round(ema_9, 2),
        "ema_21": round(ema_21, 2),
        "pct_from_high": pct_from_high,
    }


async def _load_bars_for_ticker(ticker: str) -> list[Bar]:
    """
    Load daily bars for technical analysis.

    Strategy: Alpaca REST API first (always fresh, no prior backfill needed),
    fall back to DB if Alpaca is unavailable.  When Alpaca succeeds, bars are
    written back to the DB in the background so Phase 7 readiness checks pass
    on subsequent runs and the DB cache warms up naturally.
    """
    inst_id = await _get_instrument_id(ticker)
    if inst_id is None:
        return []

    # ── 1. Try Alpaca first (API-first, no prior backfill required) ───────────
    try:
        from data.execution import execution_broker

        end = datetime.now(UTC)
        start = end - timedelta(days=400)  # ~280 trading days
        broker_bars = await execution_broker.get_bars(ticker, "1Day", start, end, limit=300)

        if len(broker_bars) >= 20:
            bars = [
                Bar(
                    instrument_id=inst_id,
                    ticker=ticker,
                    timeframe="1d",
                    bar_time=b.timestamp,
                    open=b.open,
                    high=b.high,
                    low=b.low,
                    close=b.close,
                    volume=b.volume,
                )
                for b in broker_bars  # Alpaca returns oldest-first
            ]
            # Write-through cache: persist to DB so readiness checks pass next run.
            # Fire-and-forget — don't block the briefing on this.
            asyncio.create_task(_cache_bars_to_db(inst_id, bars))
            return bars

    except Exception as e:
        logger.debug("Alpaca bars unavailable for %s, falling back to DB: %s", ticker, e)

    # ── 2. Fall back to DB (populated by full_backfill.py or prior runs) ──────
    rows = await db.fetch(
        "SELECT bar_time, open, high, low, close, volume "
        "FROM bars WHERE instrument_id = $1 AND timeframe = '1d' "
        "ORDER BY bar_time ASC LIMIT 300",
        inst_id,
    )
    return [
        Bar(
            instrument_id=inst_id,
            ticker=ticker,
            timeframe="1d",
            bar_time=r["bar_time"],
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
            volume=int(r["volume"]),
        )
        for r in rows
    ]


async def _cache_bars_to_db(instrument_id: int, bars: list[Bar]) -> None:
    """Write-through cache: persist Alpaca bars to DB so readiness checks pass.

    Alpaca is canonical for daily bars — its prices match the live broker feed
    and option strikes. Delete any pre-existing same-date bar from another
    source (e.g. a stale yfinance backfill that wrote 00:00 UTC vs Alpaca's
    04:00 UTC) before inserting, otherwise the unique constraint on bar_time
    misses the dup and HV calculations break.
    """
    try:
        await db.executemany(
            """
            WITH purge AS (
                DELETE FROM bars
                WHERE instrument_id = $1 AND timeframe = '1d'
                  AND source <> 'alpaca'
                  AND bar_time >= date_trunc('day', $2::timestamptz)
                  AND bar_time <  date_trunc('day', $2::timestamptz) + INTERVAL '1 day'
                RETURNING 1
            )
            INSERT INTO bars (instrument_id, timeframe, bar_time,
                open, high, low, close, volume, source, adj_factor)
            VALUES ($1, '1d', $2, $3, $4, $5, $6, $7, 'alpaca', 1.0)
            ON CONFLICT (instrument_id, timeframe, bar_time) DO NOTHING
            """,
            [(instrument_id, b.bar_time, b.open, b.high, b.low, b.close, b.volume) for b in bars],
        )
        logger.debug("Cached %d bars for instrument_id=%d", len(bars), instrument_id)
    except Exception as e:
        logger.debug("Bar cache write failed for instrument_id=%d: %s", instrument_id, e)


async def _ai_top10_summary(ranked: list[dict]) -> list[dict]:
    """
    Run a single lightweight Claude call to get brief analysis
    for each of the top trending stocks.

    Returns the same list with an 'ai_take' field added to each entry.
    """
    ok, spent, limit = await check_daily_budget()
    if not ok:
        logger.warning(
            f"Phase 8 — AI budget exceeded (${spent:.2f}/${limit:.2f}), skipping AI summaries"
        )
        for item in ranked:
            item["ai_take"] = "Budget limit reached"
        return ranked

    # Build compact context for Claude
    stocks_text = []
    for i, item in enumerate(ranked, 1):
        parts = [f"{i}. {item['ticker']} (score: {item['score']})"]

        if item.get("gap_pct"):
            parts.append(f"gap: {item['gap_pct']:+.1f}%")
        if item.get("sentiment") is not None:
            parts.append(f"sentiment: {item['sentiment']:+.2f}")
        if item.get("rsi"):
            parts.append(f"RSI: {item['rsi']:.0f}")
        if item.get("ema_alignment") is not None:
            parts.append(f"EMA align: {item['ema_alignment']:+.2f}")
        if item.get("stage"):
            parts.append(f"stage: {item['stage']}")
        if item.get("analyst_buy_pct") is not None:
            parts.append(f"analyst buy%: {item['analyst_buy_pct']:.0f}%")
        if item.get("headline"):
            parts.append(f"news: {item['headline']}")
        if item.get("levels"):
            lvl = item["levels"]
            parts.append(f"price: ${lvl.get('price', 0)}")
            parts.append(f"S: ${lvl.get('support', 0)} R: ${lvl.get('resistance', 0)}")

        stocks_text.append(" | ".join(parts))

    prompt = (
        "You are a pre-market trading analyst. For each stock below, "
        "give a ONE-LINE actionable take (max 20 words). Include: "
        "bullish/bearish/neutral lean, key driver, and a specific level to watch.\n\n"
        + "\n".join(stocks_text)
        + "\n\nReturn ONLY a valid JSON array of strings, one per stock in order. "
        'Example: ["Bullish above $150, earnings beat driving gap up", ...]\n'
        "No markdown, no code fences, just the raw JSON array."
    )

    model = "claude-sonnet-4-20250514"
    try:
        api_key = settings.anthropic.api_key
        # Resolve env var if needed
        if api_key.startswith("${"):
            env_var = api_key.strip("${}")
            api_key = os.environ.get(env_var, "")
        if not api_key:
            # Try secrets.env
            secrets_path = PROJECT_ROOT / "config" / "secrets.env"
            if secrets_path.exists():
                for line in secrets_path.read_text().splitlines():
                    if line.startswith("ANTHROPIC_API_KEY="):
                        api_key = line.split("=", 1)[1].strip()
                        break

        if not api_key:
            logger.warning("Phase 8 — No Anthropic API key found, skipping AI summaries")
            for item in ranked:
                item["ai_take"] = "API key missing"
            return ranked

        client = anthropic.AsyncAnthropic(api_key=api_key)
        message = await client.messages.create(
            model=model,
            max_tokens=800,
            messages=[{"role": "user", "content": prompt}],
        )

        raw_text = message.content[0].text.strip()
        # Strip markdown code fences if present
        cleaned = _re.sub(r"^```(?:json)?\s*", "", raw_text)
        cleaned = _re.sub(r"\s*```$", "", cleaned).strip()
        takes = json.loads(cleaned)

        input_tokens = message.usage.input_tokens
        output_tokens = message.usage.output_tokens

        await log_api_usage(
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            command="pre_market_top10",
            ticker="TOP10",
        )

        cost = compute_cost(model, input_tokens, output_tokens)
        logger.info(f"Phase 8 — AI top10 cost: ${cost:.4f} ({input_tokens}+{output_tokens} tokens)")

        for i, item in enumerate(ranked):
            if i < len(takes):
                item["ai_take"] = _safe_text(str(takes[i]))
            else:
                item["ai_take"] = "—"

    except json.JSONDecodeError as e:
        logger.warning(f"Phase 8 — AI JSON parse failed: {e}. Raw: {raw_text[:200]}")
        # Fallback: try to split by newlines
        try:
            lines = [
                line.strip().strip('"').strip("- ") for line in raw_text.split("\n") if line.strip()
            ]
            for i, item in enumerate(ranked):
                if i < len(lines):
                    item["ai_take"] = _safe_text(lines[i])
                else:
                    item["ai_take"] = "—"
        except Exception:
            for item in ranked:
                item["ai_take"] = "AI parse error"

    except Exception as e:
        logger.warning(f"Phase 8 — AI summary failed: {e}")
        for item in ranked:
            item["ai_take"] = "AI unavailable"

    return ranked


async def _phase_top10_trending(
    scan_tickers: list[str],
    briefing: dict,
) -> list[dict]:
    """
    Score all scan tickers, rank by composite trending score,
    return top 10 with AI analysis and technical levels.

    Uses data already gathered in Phases 3-7 plus daily technicals.
    """
    scored: list[dict] = []

    # Skip tickers reporting earnings today (they're risky to trade)
    earnings_tickers = {e["ticker"] for e in briefing.get("earnings", [])}

    for ticker in scan_tickers:
        if ticker in earnings_tickers:
            continue

        try:
            # Load bars and compute technicals
            bars = await _load_bars_for_ticker(ticker)

            # If bars < 20, we can't compute meaningful technical context yet.
            if len(bars) < 20:
                continue

            # Fix: skip penny stocks — they're not optionable and distort the list
            last_price = bars[-1].close
            if last_price < 10.0:
                continue

            technicals = compute_technical_features(bars)

            # Minervini stage
            stage2_pass, _ = check_stage2(bars) if len(bars) >= 252 else (False, [])
            stage4_pass, _ = check_stage4(bars) if len(bars) >= 252 else (False, [])

            # Compute composite score with transparency
            score, breakdown = _compute_trending_score(
                ticker, briefing, technicals, stage2_pass, stage4_pass
            )

            if score < 3.0:
                continue  # skip very low-interest tickers

            # Technical levels
            levels = _compute_technical_levels(bars) if len(bars) >= 20 else {}

            # Determine stage label
            if stage2_pass:
                stage = "Stage 2"
            elif stage4_pass:
                stage = "Stage 4"
            else:
                stage = ""

            entry = {
                "ticker": ticker,
                "score": score,
                "breakdown": breakdown,
                "stage": stage,
                "rsi": technicals.get("rsi_14"),
                "ema_alignment": technicals.get("ema_alignment"),
                "volume_surge": technicals.get("volume_surge_ratio"),
                "gap_pct": None,
                "sentiment": None,
                "headline": None,
                "analyst_buy_pct": None,
                "levels": levels,
                "price": levels.get("price") or (bars[-1].close if bars else None),
                "bar_count": len(bars),
            }

            # Fill in gap data
            for g in briefing.get("gaps", []):
                if g["ticker"] == ticker:
                    entry["gap_pct"] = g["gap_pct"]
                    break

            # Fill in news data
            for n in briefing.get("news", []):
                if n["ticker"] == ticker:
                    entry["sentiment"] = n["sentiment"]
                    entry["headline"] = n.get("top_headline", "")
                    break

            # Fill in analyst data
            for a in briefing.get("analysts", []):
                if a["ticker"] == ticker:
                    entry["analyst_buy_pct"] = a.get("buy_pct")
                    break

            scored.append(entry)

        except Exception as e:
            logger.warning(f"Phase 8 — scoring failed for {ticker}: {e}")

    # Sort by score descending, take top 10
    scored.sort(key=lambda x: x["score"], reverse=True)
    top10 = scored[:10]

    # Always refresh prices AND S/R levels from Polygon for all top 10 items.
    # DB bar closes can be days old; Polygon's /prev endpoint returns the most
    # recent completed trading day, which is much fresher than stale DB data.
    # We recompute floor-pivot S/R (R1/S1) from the fresh prev-day OHLC so the
    # briefing never shows support/resistance levels that lag the live price.
    for item in top10:
        try:
            await asyncio.sleep(12)  # Polygon rate limit
            prev = await polygon.get_previous_close(item["ticker"])
            if prev and isinstance(prev, dict) and prev.get("close"):
                fresh_price = round(float(prev["close"]), 2)
                item["price"] = fresh_price
                # Recompute pivot S/R from fresh prev-day OHLC (classic floor pivot).
                # This replaces stale DB-bar levels with levels anchored to recent prices.
                high_price = float(prev.get("high") or fresh_price)
                low_price = float(prev.get("low") or fresh_price)
                close_price = fresh_price
                if high_price > 0 and low_price > 0 and high_price >= low_price:
                    pivot = (high_price + low_price + close_price) / 3
                    fresh_r1 = round(2 * pivot - low_price, 2)
                    fresh_s1 = round(2 * pivot - high_price, 2)
                    if item.get("levels"):
                        item["levels"]["price"] = fresh_price
                        item["levels"]["support"] = fresh_s1
                        item["levels"]["resistance"] = fresh_r1
                    else:
                        item["levels"] = {
                            "price": fresh_price,
                            "support": fresh_s1,
                            "resistance": fresh_r1,
                        }
        except Exception as e:
            logger.warning(f"Phase 8 — Polygon price refresh failed for {item['ticker']}: {e}")

    # Run AI analysis on top 10
    if top10:
        top10 = await _ai_top10_summary(top10)

    return top10


# ══════════════════════════════════════════════════════════════════
# Main entry points
# ══════════════════════════════════════════════════════════════════


async def run() -> dict:
    """
    Run all phases of pre-market intelligence gathering.
    Returns a structured briefing dict. Each phase is independent —
    partial failures are logged and do not block other phases.
    """
    owns_db = False
    if not db.is_initialized:
        await db.init()
        owns_db = True

    try:
        briefing: dict = {
            "timestamp": datetime.now(ET).isoformat(),
            "date": datetime.now(ET).strftime("%A %b %d, %Y"),
        }

        # Phase 1: System Health
        try:
            briefing["health"] = await _phase_system_health()
            logger.info("Phase 1 (System Health) complete")
        except Exception as e:
            logger.warning(f"Phase 1 (System Health) failed: {e}")
            briefing["health"] = {
                "db": "fail",
                "alpaca": "fail",
                "polygon": "fail",
                "finnhub": "fail",
            }

        # Phase 2: Macro Context
        try:
            briefing["macro"] = await _phase_macro_context()
            logger.info("Phase 2 (Macro Context) complete")
        except Exception as e:
            logger.warning(f"Phase 2 (Macro Context) failed: {e}")
            briefing["macro"] = {
                "fomc_today": False,
                "early_close": False,
                "vix": 0.0,
                "premarket_etf": {},
            }

        try:
            scanner_details = await market_data_provider.stage0_scanner_discovery_details()
            scanner_tickers = list(scanner_details.get("tickers", []))
            source_bucket_counts = dict(scanner_details.get("source_bucket_counts", {}))
        except Exception as e:
            logger.warning(f"Failed to load scanner universe for prep: {e}")
            scanner_tickers = []
            source_bucket_counts = {}

        # Get scan tickers (watchlist first, then live actives, then seeded expansion)
        watchlist: list[str] = []
        seeded_scan_tickers: list[str] = []
        try:
            watchlist = await _get_watchlist_tickers()
        except Exception as e:
            logger.warning(f"Failed to fetch watchlist tickers: {e}")
        try:
            seeded_scan_tickers = await _get_scan_tickers()
        except Exception as e:
            logger.warning(f"Failed to fetch seeded scan tickers: {e}")

        if watchlist or seeded_scan_tickers or scanner_tickers:
            scan_tickers = _dedupe_tickers(watchlist + scanner_tickers + seeded_scan_tickers)
        else:
            scan_tickers = _dedupe_tickers(SCAN_UNIVERSE[:20])

        # Phase 2B: Scan readiness prep for all likely live-scan names
        try:
            briefing["scan_prep"] = await _phase_prepare_scan_readiness(
                scan_tickers,
                source_bucket_counts=source_bucket_counts,
                time_budget_sec=settings.scheduler.scan_prep_budget_min * 60,
            )
            logger.info(
                "Phase 2B (Scan Prep) complete — %s/%s ready after prep",
                briefing["scan_prep"]["ready_after"],
                briefing["scan_prep"]["total"],
            )
        except Exception as e:
            logger.warning(f"Phase 2B (Scan Prep) failed: {e}")
            briefing["scan_prep"] = {
                "total": len(scan_tickers),
                "source_bucket_counts": source_bucket_counts,
                "instrument_created": 0,
                "backfill_requested": 0,
                "backfilled_tickers": 0,
                "backfilled_bars": 0,
                "backfill_errors": 1,
                "backfill_deferred": 0,
                "ready_after": 0,
                "warming_after": len(scan_tickers),
                "warming_examples": [],
            }

        # Phase 3: Earnings Today (watchlist only)
        try:
            briefing["earnings"] = await _phase_earnings_today(watchlist)
            logger.info(
                f"Phase 3 (Earnings) complete — {len(briefing['earnings'])} tickers reporting"
            )
        except Exception as e:
            logger.warning(f"Phase 3 (Earnings) failed: {e}")
            briefing["earnings"] = []

        # Phase 4: Overnight News (expanded scan)
        try:
            briefing["news"] = await _phase_overnight_news(scan_tickers)
            logger.info(f"Phase 4 (News) complete — {len(briefing['news'])} tickers with news")
        except Exception as e:
            logger.warning(f"Phase 4 (News) failed: {e}")
            briefing["news"] = []

        # Phase 5: Analyst Consensus (expanded scan)
        try:
            briefing["analysts"] = await _phase_analyst_consensus(scan_tickers)
            logger.info(f"Phase 5 (Analysts) complete — {len(briefing['analysts'])} tickers")
        except Exception as e:
            logger.warning(f"Phase 5 (Analysts) failed: {e}")
            briefing["analysts"] = []

        # Phase 6: Pre-Market Gaps (expanded scan)
        try:
            briefing["gaps"], briefing["gap_meta"] = await _phase_pre_market_gaps(scan_tickers)
            logger.info(f"Phase 6 (Gaps) complete — {len(briefing['gaps'])} significant gaps")
        except Exception as e:
            logger.warning(f"Phase 6 (Gaps) failed: {e}")
            briefing["gaps"] = []
            briefing["gap_meta"] = {
                "source": "none",
                "as_of": "",
                "candidate_count": 0,
                "confirmation_attempted": 0,
                "suppressed_candidates": 0,
            }

        # Phase 6B: UW Next-Session Prep (display only)
        try:
            briefing["uw_next_session_prep"] = await generate_uw_next_session_prep(
                scan_tickers,
                prep_date=datetime.now(ET).date(),
                now_et=datetime.now(ET),
            )
            logger.info(
                "Phase 6B (UW Prep) complete — %s board entries",
                len(briefing["uw_next_session_prep"].get("board", [])),
            )
        except Exception as e:
            logger.warning(f"Phase 6B (UW Prep) failed: {e}")
            briefing["uw_next_session_prep"] = {
                "enabled": bool(settings.uw.next_session_prep_enabled),
                "context_only": True,
                "message": "UW prep unavailable",
                "board": [],
                "snapshot_path": None,
            }

        # Phase 7: Watchlist Readiness (watchlist only)
        try:
            briefing["readiness"] = await _phase_watchlist_readiness(watchlist)
            logger.info(
                f"Phase 7 (Readiness) complete — {briefing['readiness']['ready']}/{briefing['readiness']['total']} ready"
            )
        except Exception as e:
            logger.warning(f"Phase 7 (Readiness) failed: {e}")
            briefing["readiness"] = {
                "total": len(watchlist),
                "ready": 0,
                "stale": [],
                "insufficient": [],
                "bar_counts": {},
            }

        # Phase 8: Top 10 Trending Stocks (expanded scan)
        # Wrapped in a 120s timeout — Polygon free tier is 5 req/min so fetching
        # prev-day data for 10 stocks takes ~2 min at most. If it hangs longer
        # (silent API stall), we skip it and send the briefing without Top 10
        # rather than never sending at all.
        try:
            briefing["top10"] = await asyncio.wait_for(
                _phase_top10_trending(scan_tickers, briefing),
                timeout=120,
            )
            logger.info(
                f"Phase 8 (Top 10) complete — {len(briefing['top10'])} trending stocks ranked"
            )
        except TimeoutError:
            logger.warning(
                "Phase 8 (Top 10) timed out after 120s — sending briefing without Top 10"
            )
            briefing["top10"] = []
        except Exception as e:
            logger.warning(f"Phase 8 (Top 10) failed: {e}")
            briefing["top10"] = []

        briefing["stale_data"] = _build_stale_data_report(briefing)
        briefing["market_outlook"] = _build_market_outlook(briefing)
        _persist_morning_market_bias(briefing)

        return briefing
    finally:
        if owns_db:
            try:
                await db.close()
            except Exception:
                pass


async def format_briefing(briefing: dict) -> str:
    """Format briefing dict into HTML Telegram message."""
    lines: list[str] = []

    # ── Header ──
    lines.append("<b>MORNING BRIEFING</b>")
    lines.append(f"{briefing.get('date', 'Unknown')}")
    lines.append("")

    # ── System Status (compact) ──
    h = briefing.get("health", {})

    def _status_label(status: str | None) -> str:
        return "OK" if status == "ok" else "FAIL"

    lines.append(
        f"<b>STATUS</b> DB:{_status_label(h.get('db'))} "
        f"Alpaca:{_status_label(h.get('alpaca'))} "
        f"Poly:{_status_label(h.get('polygon'))} "
        f"Finn:{_status_label(h.get('finnhub'))}"
    )
    lines.append("")

    # ── Market Pulse ──
    m = briefing.get("macro", {})
    vix = m.get("vix", 0.0)
    vix_stale = m.get("vix_stale", False)
    premarket_etf = m.get("premarket_etf", {})

    lines.append("<b>MARKET PULSE</b>")
    if vix_stale or vix == 0.0:
        lines.append("  VIX: N/A (stale — update data/vix_history.csv)")
    else:
        vix_emoji = "🟢" if vix < 18 else ("🟡" if vix < 25 else "🔴")
        lines.append(f"  VIX: {vix_emoji} {vix:.1f}")

    if premarket_etf:
        etf_parts = []
        pulse_sources = set()
        pulse_as_of = []
        for sym in ["SPY", "QQQ", "IWM"]:
            if sym in premarket_etf:
                e = premarket_etf[sym]
                arrow = "+" if e["change_pct"] >= 0 else ""
                etf_parts.append(f"{sym} ${e['price']} ({arrow}{e['change_pct']:.1f}%)")
                pulse_sources.add(str(e.get("source") or ""))
                if e.get("as_of"):
                    pulse_as_of.append(str(e.get("as_of")))
        if etf_parts:
            lines.append(f"  Pre-mkt: {' | '.join(etf_parts)}")
        if pulse_sources:
            if any(src.startswith("unusual_whales") for src in pulse_sources):
                lines.append("  Source: UW 1m pre-market bars")
            elif pulse_sources == {"alpaca:iex"}:
                lines.append("  Source: Alpaca IEX snapshot (degraded pre-market coverage)")
        if pulse_as_of:
            lines.append(f"  As of: {max(pulse_as_of)}")
    else:
        lines.append("  Pre-mkt: unavailable")

    events = []
    if m.get("fomc_today"):
        events.append("FOMC DAY")
    if m.get("early_close"):
        events.append("EARLY CLOSE")
    if events:
        lines.append(f"  Events: {', '.join(events)}")
    for event in m.get("event_risk", []):
        if event:
            lines.append(f"  Caution: {event}")
    lines.append("")

    # ── Market Outlook ──
    outlook = briefing.get("market_outlook", {})
    if outlook:
        direction = str(outlook.get("direction") or "neutral")
        confidence = str(outlook.get("confidence") or "low")
        direction_emoji = {"bullish": "🟢", "bearish": "🔴", "neutral": "⚪"}.get(direction, "⚪")
        lines.append("<b>MARKET OUTLOOK</b>")
        lines.append(f"  Predicted direction: {direction_emoji} {direction.upper()} ({confidence})")
        component_scores = outlook.get("component_scores", {})
        if component_scores:
            macro_score = float(component_scores.get("macro", 0.0) or 0.0)
            news_score = float(component_scores.get("news", 0.0) or 0.0)
            uw_score = float(component_scores.get("uw", 0.0) or 0.0)
            total_score = float(component_scores.get("total", 0.0) or 0.0)
            lines.append(
                "  Weights: "
                f"macro {macro_score:+.2f} | "
                f"news {news_score:+.2f} | "
                f"UW {uw_score:+.2f} | "
                f"total {total_score:+.2f}"
            )
        drivers = [str(item).strip() for item in outlook.get("drivers", []) if str(item).strip()]
        if drivers:
            lines.append(f"  Drivers: {' | '.join(drivers[:3])}")
        lines.append("")

    # ── Stale Data Check ──
    stale_data = briefing.get("stale_data", {})
    stale_items = [str(item).strip() for item in stale_data.get("items", []) if str(item).strip()]
    lines.append("<b>STALE DATA CHECK</b>")
    if stale_items:
        for item in stale_items[:5]:
            lines.append(f"  {item}")
    else:
        lines.append("  No stale data flags in the morning briefing inputs")
    lines.append("")

    # ── Earnings Today ──
    earnings = briefing.get("earnings", [])
    if earnings:
        lines.append("<b>EARNINGS TODAY (AVOID)</b>")
        parts = []
        for e in earnings:
            t = e.get("time", "--").upper()
            if t in ("bmo", "BMO"):
                t = "BMO"
            elif t in ("amc", "AMC"):
                t = "AMC"
            else:
                t = "--"
            parts.append(f"{e['ticker']} ({t})")
        lines.append(f"  {' | '.join(parts)}")
        lines.append("")

    # ── Pre-Market Gaps ──
    gaps = briefing.get("gaps", [])
    gap_meta = briefing.get("gap_meta", {})
    if gaps:
        lines.append(
            f"<b>PRE-MARKET GAPS (>{settings.scheduler.gap_threshold_pct:.0f}%, confirmed)</b>"
        )
        for g in gaps[:5]:
            icon = "🟢" if g["gap_pct"] > 0 else "🔴"
            sign = "+" if g["gap_pct"] > 0 else ""
            lines.append(
                f"  {icon} {g['ticker']}: {sign}{g['gap_pct']:.1f}% "
                f"(${g['pre_market_price']:.2f} vs ${g['prev_close']:.2f})"
            )
        if isinstance(gap_meta, dict):
            source = str(gap_meta.get("source") or "")
            if source == "uw_confirmed":
                lines.append("  Source: UW 1m pre-market confirmations")
            elif source == "alpaca_confirmed":
                lines.append("  Source: Alpaca confirmed pre-market feed")
            as_of = str(gap_meta.get("as_of") or "")
            if as_of:
                lines.append(f"  As of: {as_of}")
        lines.append("")

    # ── UW Next Session Prep (context only) ──
    uw_prep = briefing.get("uw_next_session_prep", {})
    if uw_prep.get("enabled"):
        lines.append("<b>UW NEXT-SESSION PREP BOARD (CONTEXT ONLY)</b>")
        board = uw_prep.get("board", [])
        if board:
            for item in board[:5]:
                reasons = ", ".join(item.get("notes", [])[:2]) or "context only"
                cautions = ", ".join(item.get("caution_flags", [])[:2])
                lines.append(
                    "  "
                    f"<b>{item.get('symbol', '?')}</b> "
                    f"Tier {item.get('uw_trust_tier', '?')} "
                    f"({int(item.get('uw_prep_score', 0) or 0)}) | "
                    f"{item.get('usage_mode', 'display_only')} | "
                    f"{item.get('session_label', 'unknown')} | "
                    f"{reasons}"
                )
                if cautions:
                    lines.append(f"    cautions: {cautions}")
            if uw_prep.get("snapshot_path"):
                lines.append("  Snapshot persisted for later review")
        else:
            lines.append(f"  {uw_prep.get('message', 'No actionable UW context')}")
        lines.append("")

    # ── Top 10 Trending (Main Feature) ──
    top10 = briefing.get("top10", [])
    if top10:
        lines.append("<b>TOP 10 STOCKS TO WATCH</b>")
        for i, t in enumerate(top10, 1):
            ticker = t["ticker"]
            score = t["score"]
            price = t.get("price")

            # Score breakdown for transparency
            bd = t.get("breakdown", {})
            bd_parts = [f"{k}:{v}" for k, v in sorted(bd.items(), key=lambda x: -x[1])]
            bd_str = " ".join(bd_parts[:3]) if bd_parts else ""

            # Price and levels
            levels = t.get("levels", {})
            price_str = f"${price:.2f}" if price else "n/a"

            # Header line: rank, ticker, score, price
            lines.append(f"  <b>{i}. {ticker}</b> ({score:.0f}pts) {price_str}")

            # Levels line
            if levels:
                s = levels.get("support", 0)
                r = levels.get("resistance", 0)
                pct = levels.get("pct_from_high", 0)
                lines.append(f"     S:${s:.0f} R:${r:.0f} | {pct:+.0f}% from high | {bd_str}")
            elif bd_str:
                lines.append(f"     Signals: {bd_str}")

            # AI take
            ai_take = t.get("ai_take", "")
            if ai_take and ai_take not in (
                "—",
                "AI unavailable",
                "AI parse error",
                "API key missing",
            ):
                lines.append(f"     {ai_take}")

        lines.append("")

    # ── Overnight News + UW Flow Context (compact) ──
    news = briefing.get("news", [])
    news_with_headline = [n for n in news if n.get("top_headline", "").strip()]
    uw_headline = str(outlook.get("uw_headline") or "").strip() if outlook else ""
    if news_with_headline or uw_headline:
        lines.append("<b>NEWS + FLOW CONTEXT</b>")
        if uw_headline:
            lines.append(f"  UW: {uw_headline}")
        for n in news_with_headline[:8]:
            sign = "+" if n["sentiment"] >= 0 else ""
            emoji = "🟢" if n["sentiment"] > 0.1 else ("🔴" if n["sentiment"] < -0.1 else "⚪")
            headline = n.get("top_headline", "")[:60]
            lines.append(f"  {emoji} {n['ticker']} ({sign}{n['sentiment']:.1f}) {headline}")
        lines.append("")

    # ── Analyst Consensus (compact) ──
    analysts = briefing.get("analysts", [])
    if analysts:
        top = sorted(analysts, key=lambda a: a["buy"], reverse=True)[:5]
        lines.append("<b>ANALYST CONSENSUS</b>")
        for a in top:
            bar_len = a["buy_pct"] // 10  # visual bar
            bar = "█" * int(bar_len) + "░" * (10 - int(bar_len))
            lines.append(
                f"  {a['ticker']}: {bar} {a['buy_pct']}% Buy ({a['buy']}B/{a['hold']}H/{a['sell']}S)"
            )
        lines.append("")

    # ── Watchlist Status (compact) ──
    r = briefing.get("readiness", {})
    total = r.get("total", 0)
    ready = r.get("ready", 0)
    stale = r.get("stale", [])
    insufficient = r.get("insufficient", [])
    bar_counts = r.get("bar_counts", {})

    lines.append("<b>DATA STATUS</b>")
    line = f"  {ready}/{total} watchlist tickers ready"
    if insufficient:
        details = [f"{t}({bar_counts.get(t, 0)}d)" for t in insufficient[:5]]
        line += f" | Need data: {', '.join(details)}"
    if stale:
        line += f" | Stale: {', '.join(stale[:3])}"
    lines.append(line)

    prep = briefing.get("scan_prep", {})
    if prep:
        prep_line = (
            f"  Scan prep: {prep.get('ready_after', 0)}/{prep.get('total', 0)} ready"
            f" | Created {prep.get('instrument_created', 0)}"
            f" | Backfilled {prep.get('backfilled_tickers', 0)}/{prep.get('backfill_requested', 0)}"
        )
        if prep.get("backfill_deferred", 0):
            prep_line += f" | Deferred {prep.get('backfill_deferred', 0)}"
        warming_examples = prep.get("warming_examples", [])
        if warming_examples:
            prep_line += f" | Still warming: {', '.join(warming_examples[:4])}"
        lines.append(prep_line)

    text = "\n".join(lines)
    return _safe_text(text)


async def send_briefing(briefing: dict):
    """Format and send morning briefing via Telegram."""
    if not settings.telegram.enabled:
        logger.info("Telegram disabled — skipping briefing send")
        return

    if not settings.telegram.bot_token or not settings.telegram.chat_id:
        logger.warning("Telegram bot_token or chat_id not configured — skipping send")
        return

    text = await format_briefing(briefing)
    safe_text = sanitize_telegram_text(text)

    try:
        bot = telegram.Bot(token=settings.telegram.bot_token)
        # Telegram message limit is 4096 chars
        if len(safe_text) > 4000:
            # Split at a blank line near the middle
            mid = len(safe_text) // 2
            split_pos = safe_text.rfind("\n\n", 0, mid + 500)
            if split_pos == -1:
                split_pos = 4000
            await bot.send_message(
                chat_id=settings.telegram.chat_id,
                text=safe_text[:split_pos],
                parse_mode="HTML",
            )
            await bot.send_message(
                chat_id=settings.telegram.chat_id,
                text=safe_text[split_pos:],
                parse_mode="HTML",
            )
        else:
            await bot.send_message(
                chat_id=settings.telegram.chat_id,
                text=safe_text,
                parse_mode="HTML",
            )
        logger.info("Morning briefing sent via Telegram")
    except Exception as e:
        logger.error(f"Failed to send briefing via Telegram: {e}")


# ══════════════════════════════════════════════════════════════════
# Standalone execution
# ══════════════════════════════════════════════════════════════════


async def main():
    """Standalone runner: init DB, run all phases, print and send."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    )

    logger.info("Pre-market prep starting...")

    # Load secrets.env into environment
    secrets_path = PROJECT_ROOT / "config" / "secrets.env"
    if secrets_path.exists():
        for line in secrets_path.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                key, val = line.split("=", 1)
                os.environ.setdefault(key.strip(), val.strip())

    # Init DB
    try:
        await db.init()
    except Exception as e:
        logger.error(f"DB init failed: {e}")

    try:
        briefing = await run()

        # Print to stdout
        text = await format_briefing(briefing)
        print()
        print(text)
        print()

        # Send to Telegram if configured
        await send_briefing(briefing)

    finally:
        try:
            await polygon.close()
        except Exception:
            pass
        try:
            await finnhub.close()
        except Exception:
            pass
        try:
            await db.close()
        except Exception:
            pass

    logger.info("Pre-market prep complete")


if __name__ == "__main__":
    import nest_asyncio

    nest_asyncio.apply()
    asyncio.run(main())
