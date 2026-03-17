"""
Pre-Market Intelligence Gathering — 7-phase briefing before market open.

Gathers system health, macro context, earnings, news, analyst data,
pre-market gaps, and watchlist readiness into a structured briefing dict.
Sends formatted HTML summary via Telegram.

Usage (standalone):
    python scripts/pre_market_prep.py

Usage (imported):
    from scripts.pre_market_prep import run, send_briefing

    briefing = await run()
    await send_briefing(briefing)
"""

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import asyncio
import csv
import logging
import socket
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import telegram

from config.settings import settings
from core.clock import market_clock
from data.finnhub_client import finnhub
from data.polygon_client import polygon
from db.connection import db
from strategy.macro_filter import macro_filter

logger = logging.getLogger(__name__)

ET = ZoneInfo("US/Eastern")
PROJECT_ROOT = Path(__file__).parent.parent


# ── Helpers ────────────────────────────────────────────────────────


async def _get_watchlist_tickers() -> list[str]:
    """Fetch watchlist tickers from DB."""
    rows = await db.fetch(
        "SELECT ticker FROM instruments WHERE in_watchlist = true ORDER BY ticker"
    )
    return [r["ticker"] for r in rows]


async def _get_instrument_id(ticker: str) -> int | None:
    """Resolve ticker to instrument_id."""
    return await db.fetchval(
        "SELECT instrument_id FROM instruments WHERE ticker = $1", ticker
    )


# ══════════════════════════════════════════════════════════════════
# Phase 1: System Health
# ══════════════════════════════════════════════════════════════════


async def _phase_system_health() -> dict:
    """Test DB, IBKR port, Polygon API, and Finnhub API connectivity."""
    result = {"db": "fail", "ibkr": "fail", "polygon": "fail", "finnhub": "fail"}

    # DB
    try:
        val = await db.fetchval("SELECT 1")
        if val == 1:
            result["db"] = "ok"
    except Exception as e:
        logger.warning(f"Phase 1 — DB check failed: {e}")

    # IBKR port reachability (TCP socket test only)
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(3)
        err = sock.connect_ex(("127.0.0.1", 7497))
        sock.close()
        if err == 0:
            result["ibkr"] = "ok"
    except Exception as e:
        logger.warning(f"Phase 1 — IBKR port check failed: {e}")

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
# Phase 2: Macro Context
# ══════════════════════════════════════════════════════════════════


async def _phase_macro_context() -> dict:
    """Check FOMC, early close, and current VIX level."""
    today = market_clock.today_et()

    fomc_today = macro_filter._is_fomc_day(today)
    early_close = market_clock.is_early_close(today)

    # Read VIX from last row of data/vix_history.csv
    vix = 0.0
    vix_path = PROJECT_ROOT / "data" / "vix_history.csv"
    try:
        with open(vix_path, "r") as f:
            reader = csv.DictReader(f)
            last_row = None
            for last_row in reader:
                pass
            if last_row and "close" in last_row:
                vix = float(last_row["close"])
    except Exception as e:
        logger.warning(f"Phase 2 — VIX read failed: {e}")

    return {"fomc_today": fomc_today, "early_close": early_close, "vix": vix}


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

        for ticker, res in zip(batch, results):
            if isinstance(res, Exception):
                logger.warning(f"Phase 3 — earnings check failed for {ticker}: {res}")
                continue
            if not isinstance(res, list):
                continue
            for entry in res:
                if entry.get("date") == today_str:
                    # Finnhub doesn't always give BMO/AMC; default to "--"
                    earnings_today.append({
                        "ticker": ticker,
                        "time": entry.get("hour", "--") or "--",
                    })

    return earnings_today


# ══════════════════════════════════════════════════════════════════
# Phase 4: Overnight News
# ══════════════════════════════════════════════════════════════════


async def _phase_overnight_news(watchlist: list[str]) -> list[dict]:
    """
    Fetch recent news and sentiment for top N watchlist tickers.
    Polygon rate limit: 5/min — process sequentially with 12s delay.
    """
    top_n = getattr(settings.scheduler, "news_scan_top_n", 20)
    tickers = watchlist[:top_n]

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

            news_results.append({
                "ticker": ticker,
                "headline_count": len(recent),
                "sentiment": round(sentiment, 2),
                "top_headline": top_headline[:120],
            })
        except Exception as e:
            logger.warning(f"Phase 4 — news failed for {ticker}: {e}")

    return news_results


# ══════════════════════════════════════════════════════════════════
# Phase 5: Analyst Changes
# ══════════════════════════════════════════════════════════════════


async def _phase_analyst_consensus(watchlist: list[str]) -> list[dict]:
    """
    Get analyst consensus for top 20 watchlist tickers.
    Finnhub: 60/min — batch 30 at a time.
    """
    tickers = watchlist[:20]
    results: list[dict] = []

    # Process in batches of 30 (here max 20, so single batch)
    batch_size = 30
    for i in range(0, len(tickers), batch_size):
        if i > 0:
            await asyncio.sleep(30)

        batch = tickers[i : i + batch_size]
        tasks = [finnhub.get_analyst_consensus(ticker) for ticker in batch]
        batch_results = await asyncio.gather(*tasks, return_exceptions=True)

        for ticker, res in zip(batch, batch_results):
            if isinstance(res, Exception):
                logger.warning(f"Phase 5 — analyst data failed for {ticker}: {res}")
                continue
            if not isinstance(res, dict):
                continue

            buy = res.get("buy", 0) + res.get("strong_buy", 0)
            hold = res.get("hold", 0)
            sell = res.get("sell", 0) + res.get("strong_sell", 0)

            if buy + hold + sell > 0:
                results.append({
                    "ticker": ticker,
                    "buy": buy,
                    "hold": hold,
                    "sell": sell,
                    "target_high": res.get("target_high", 0.0),
                    "target_low": res.get("target_low", 0.0),
                    "target_mean": res.get("target_mean", 0.0),
                })

    return results


# ══════════════════════════════════════════════════════════════════
# Phase 6: Pre-Market Gaps
# ══════════════════════════════════════════════════════════════════


async def _phase_pre_market_gaps(watchlist: list[str]) -> list[dict]:
    """
    Connect to IBKR, get pre-market prices, compare to last close.
    Flag gaps > threshold. Disconnects IBKR when done.
    """
    from ib_insync import IB, Stock

    gap_threshold = getattr(settings.scheduler, "gap_threshold_pct", 2.0)
    client_id = getattr(settings.scheduler, "pre_market_client_id", 2)
    gaps: list[dict] = []

    ib = IB()
    try:
        await ib.connectAsync("127.0.0.1", 7497, clientId=client_id, timeout=10)
    except Exception as e:
        logger.warning(f"Phase 6 — IBKR connect failed: {e}")
        return gaps

    try:
        for ticker in watchlist:
            try:
                # Get last close from DB
                inst_id = await _get_instrument_id(ticker)
                if inst_id is None:
                    continue

                prev_close = await db.fetchval(
                    "SELECT close FROM bars WHERE instrument_id = $1 "
                    "ORDER BY bar_time DESC LIMIT 1",
                    inst_id,
                )
                if prev_close is None or prev_close <= 0:
                    continue

                # Request pre-market snapshot
                contract = Stock(ticker, "SMART", "USD")
                ib.qualifyContracts(contract)
                tick = ib.reqMktData(contract, snapshot=True)
                await asyncio.sleep(2)  # wait for snapshot

                pre_price = tick.last or tick.close or 0.0
                ib.cancelMktData(contract)

                if pre_price <= 0:
                    continue

                gap_pct = ((pre_price - float(prev_close)) / float(prev_close)) * 100

                if abs(gap_pct) >= gap_threshold:
                    gaps.append({
                        "ticker": ticker,
                        "pre_market_price": round(pre_price, 2),
                        "prev_close": round(float(prev_close), 2),
                        "gap_pct": round(gap_pct, 1),
                    })

            except Exception as e:
                logger.warning(f"Phase 6 — gap check failed for {ticker}: {e}")

    finally:
        ib.disconnect()

    # Sort by absolute gap descending
    gaps.sort(key=lambda g: abs(g["gap_pct"]), reverse=True)
    return gaps


# ══════════════════════════════════════════════════════════════════
# Phase 7: Watchlist Readiness
# ══════════════════════════════════════════════════════════════════


async def _phase_watchlist_readiness(watchlist: list[str]) -> dict:
    """
    Check each watchlist ticker for sufficient bars and freshness.
    Stale = last bar > 2 trading days ago.  Insufficient = < 252 bars.
    """
    stale: list[str] = []
    insufficient: list[str] = []
    ready_count = 0

    # Compute stale cutoff: 2 trading days ago
    today = market_clock.today_et()
    stale_cutoff = market_clock.rolling_trading_days(2, today)

    for ticker in watchlist:
        try:
            inst_id = await _get_instrument_id(ticker)
            if inst_id is None:
                insufficient.append(ticker)
                continue

            row = await db.fetchrow(
                "SELECT COUNT(*) AS cnt, MAX(bar_time) AS last_bar "
                "FROM bars WHERE instrument_id = $1",
                inst_id,
            )

            cnt = row["cnt"] if row else 0
            last_bar = row["last_bar"] if row else None

            is_ready = True

            if cnt < 252:
                insufficient.append(ticker)
                is_ready = False

            if last_bar is not None:
                # last_bar might be datetime or date
                last_date = (
                    last_bar.date() if hasattr(last_bar, "date") else last_bar
                )
                if last_date < stale_cutoff:
                    stale.append(ticker)
                    is_ready = False
            elif cnt > 0:
                # Has bars but MAX returned None — shouldn't happen, flag stale
                stale.append(ticker)
                is_ready = False

            if is_ready:
                ready_count += 1

        except Exception as e:
            logger.warning(f"Phase 7 — readiness check failed for {ticker}: {e}")
            insufficient.append(ticker)

    return {
        "total": len(watchlist),
        "ready": ready_count,
        "stale": stale,
        "insufficient": insufficient,
    }


# ══════════════════════════════════════════════════════════════════
# Main entry points
# ══════════════════════════════════════════════════════════════════


async def run() -> dict:
    """
    Run all 7 phases of pre-market intelligence gathering.
    Returns a structured briefing dict. Each phase is independent —
    partial failures are logged and do not block other phases.
    """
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
        briefing["health"] = {"db": "fail", "ibkr": "fail", "polygon": "fail", "finnhub": "fail"}

    # Phase 2: Macro Context
    try:
        briefing["macro"] = await _phase_macro_context()
        logger.info("Phase 2 (Macro Context) complete")
    except Exception as e:
        logger.warning(f"Phase 2 (Macro Context) failed: {e}")
        briefing["macro"] = {"fomc_today": False, "early_close": False, "vix": 0.0}

    # Get watchlist for remaining phases
    try:
        watchlist = await _get_watchlist_tickers()
    except Exception as e:
        logger.warning(f"Failed to fetch watchlist: {e}")
        watchlist = []

    # Phase 3: Earnings Today
    try:
        briefing["earnings"] = await _phase_earnings_today(watchlist)
        logger.info(f"Phase 3 (Earnings) complete — {len(briefing['earnings'])} tickers reporting")
    except Exception as e:
        logger.warning(f"Phase 3 (Earnings) failed: {e}")
        briefing["earnings"] = []

    # Phase 4: Overnight News
    try:
        briefing["news"] = await _phase_overnight_news(watchlist)
        logger.info(f"Phase 4 (News) complete — {len(briefing['news'])} tickers with news")
    except Exception as e:
        logger.warning(f"Phase 4 (News) failed: {e}")
        briefing["news"] = []

    # Phase 5: Analyst Consensus
    try:
        briefing["analysts"] = await _phase_analyst_consensus(watchlist)
        logger.info(f"Phase 5 (Analysts) complete — {len(briefing['analysts'])} tickers")
    except Exception as e:
        logger.warning(f"Phase 5 (Analysts) failed: {e}")
        briefing["analysts"] = []

    # Phase 6: Pre-Market Gaps
    try:
        briefing["gaps"] = await _phase_pre_market_gaps(watchlist)
        logger.info(f"Phase 6 (Gaps) complete — {len(briefing['gaps'])} significant gaps")
    except Exception as e:
        logger.warning(f"Phase 6 (Gaps) failed: {e}")
        briefing["gaps"] = []

    # Phase 7: Watchlist Readiness
    try:
        briefing["readiness"] = await _phase_watchlist_readiness(watchlist)
        logger.info(f"Phase 7 (Readiness) complete — {briefing['readiness']['ready']}/{briefing['readiness']['total']} ready")
    except Exception as e:
        logger.warning(f"Phase 7 (Readiness) failed: {e}")
        briefing["readiness"] = {"total": len(watchlist), "ready": 0, "stale": [], "insufficient": []}

    return briefing


async def format_briefing(briefing: dict) -> str:
    """Format briefing dict into HTML Telegram message."""
    lines: list[str] = []

    # Header
    lines.append(f"\u2600\ufe0f <b>MORNING BRIEFING \u2014 {briefing.get('date', 'Unknown')}</b>")
    lines.append("")

    # System Status
    h = briefing.get("health", {})
    status_map = lambda s: "\u2705" if s == "ok" else "\u274c"
    lines.append("<b>SYSTEM STATUS</b>")
    lines.append(
        f"  DB: {status_map(h.get('db'))} | "
        f"IBKR: {status_map(h.get('ibkr'))} | "
        f"Polygon: {status_map(h.get('polygon'))} | "
        f"Finnhub: {status_map(h.get('finnhub'))}"
    )
    lines.append("")

    # Market Context
    m = briefing.get("macro", {})
    fomc = "Yes" if m.get("fomc_today") else "No"
    early = "Yes" if m.get("early_close") else "No"
    vix = m.get("vix", 0.0)
    lines.append("<b>MARKET CONTEXT</b>")
    lines.append(f"  VIX: {vix:.1f} | FOMC: {fomc} | Early Close: {early}")
    lines.append("")

    # Earnings Today
    earnings = briefing.get("earnings", [])
    if earnings:
        lines.append("<b>\u26a0\ufe0f EARNINGS TODAY (AVOID)</b>")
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

    # Overnight News
    news = briefing.get("news", [])
    if news:
        lines.append("<b>\ud83d\udcf0 OVERNIGHT NEWS</b>")
        for n in news:
            sign = "+" if n["sentiment"] >= 0 else ""
            lines.append(
                f"  {n['ticker']}: {sign}{n['sentiment']:.1f} sentiment "
                f"({n['headline_count']} article{'s' if n['headline_count'] != 1 else ''})"
            )
        lines.append("")

    # Pre-Market Gaps
    gaps = briefing.get("gaps", [])
    if gaps:
        lines.append(f"<b>\ud83d\udcca PRE-MARKET GAPS (>{settings.scheduler.gap_threshold_pct:.0f}%)</b>")
        for g in gaps:
            icon = "\ud83d\udfe2" if g["gap_pct"] > 0 else "\ud83d\udd34"
            sign = "+" if g["gap_pct"] > 0 else ""
            lines.append(
                f"  {icon} {g['ticker']}: {sign}{g['gap_pct']:.1f}% "
                f"(${g['pre_market_price']:.2f} vs ${g['prev_close']:.2f})"
            )
        lines.append("")

    # Analyst Consensus
    analysts = briefing.get("analysts", [])
    if analysts:
        # Sort by buy count descending, show top 5
        top = sorted(analysts, key=lambda a: a["buy"], reverse=True)[:5]
        lines.append("<b>\ud83c\udfe6 ANALYST CONSENSUS (top movers)</b>")
        for a in top:
            lines.append(
                f"  {a['ticker']}: {a['buy']} Buy / {a['hold']} Hold / {a['sell']} Sell "
                f"\u2014 Target ${a['target_mean']:.2f}"
            )
        lines.append("")

    # Watchlist Readiness
    r = briefing.get("readiness", {})
    total = r.get("total", 0)
    ready = r.get("ready", 0)
    stale = r.get("stale", [])
    insufficient = r.get("insufficient", [])
    lines.append("<b>\ud83d\udccb WATCHLIST</b>")
    line = f"  {ready}/{total} tickers ready"
    if stale:
        line += f" | Stale: {', '.join(stale)}"
    if insufficient:
        line += f" | Insufficient: {', '.join(insufficient[:5])}"
        if len(insufficient) > 5:
            line += f" (+{len(insufficient) - 5} more)"
    lines.append(line)

    return "\n".join(lines)


async def send_briefing(briefing: dict):
    """Format and send morning briefing via Telegram."""
    if not settings.telegram.enabled:
        logger.info("Telegram disabled — skipping briefing send")
        return

    if not settings.telegram.bot_token or not settings.telegram.chat_id:
        logger.warning("Telegram bot_token or chat_id not configured — skipping send")
        return

    text = await format_briefing(briefing)

    try:
        bot = telegram.Bot(token=settings.telegram.bot_token)
        # Telegram message limit is 4096 chars
        if len(text) > 4000:
            # Split at a blank line near the middle
            mid = len(text) // 2
            split_pos = text.rfind("\n\n", 0, mid + 500)
            if split_pos == -1:
                split_pos = 4000
            await bot.send_message(
                chat_id=settings.telegram.chat_id,
                text=text[:split_pos],
                parse_mode="HTML",
            )
            await bot.send_message(
                chat_id=settings.telegram.chat_id,
                text=text[split_pos:],
                parse_mode="HTML",
            )
        else:
            await bot.send_message(
                chat_id=settings.telegram.chat_id,
                text=text,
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

    # Init DB
    try:
        await db.init()
    except Exception as e:
        logger.error(f"DB init failed: {e}")
        # Continue — Phase 1 will report DB as failed

    try:
        briefing = await run()

        # Print to stdout
        text = await format_briefing(briefing)
        print()
        print(text.encode("utf-8", errors="replace").decode("utf-8"))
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
