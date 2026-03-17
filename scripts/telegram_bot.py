#!/usr/bin/env python3
"""
Interactive Telegram bot — receives commands, runs analysis, replies.

Runs as a standalone process alongside the trading bot.
Does NOT modify any trading state — read-only analysis.

Commands:
    /analyze TSLA  — Minervini + technicals for a ticker
    /scan          — Full opportunity scan (Stage 2/4)
    /regime        — Current market regime
    /status        — DB stats and bot health
    /watchlist     — All tickers passing Stage 2 or 4
    /help          — List available commands

Usage:
    python scripts/telegram_bot.py
"""

from __future__ import annotations

import asyncio
import logging
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

import pandas as pd
import yfinance as yf

from config.settings import settings
from core.models import Bar, Timeframe
from data.polygon_client import polygon
from db.connection import db
from features.technical import compute_technical_features
from strategy.minervini_filter import check_stage2, check_stage4

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Only respond to messages from our chat
ALLOWED_CHAT_ID = int(settings.telegram.chat_id) if settings.telegram.chat_id else None


# ================================================================
# Helpers
# ================================================================

async def load_bars(instrument_id: int, ticker: str) -> list[Bar]:
    """Load daily bars from DB, skipping NaN rows."""
    rows = await db.fetch(
        """
        SELECT bar_time, open, high, low, close, volume
        FROM bars
        WHERE instrument_id = $1 AND timeframe = '1d'
        ORDER BY bar_time ASC
        """,
        instrument_id,
    )
    bars = []
    for row in rows:
        try:
            o, h, l, c = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
            if any(math.isnan(x) for x in (o, h, l, c)):
                continue
            v = row["volume"]
            vol = int(v) if v is not None and not math.isnan(v) else 0
            bars.append(Bar(
                instrument_id=instrument_id, ticker=ticker, timeframe=Timeframe.D1,
                bar_time=row["bar_time"], open=o, high=h, low=l, close=c, volume=vol,
            ))
        except (ValueError, TypeError):
            continue
    return bars


async def get_instrument(ticker: str) -> dict | None:
    """Look up instrument by ticker."""
    return await db.fetchrow(
        "SELECT instrument_id, ticker FROM instruments WHERE UPPER(ticker) = UPPER($1)",
        ticker.strip(),
    )


def fetch_bars_yfinance(ticker: str) -> list[Bar]:
    """Fetch ~2 years of daily bars from yfinance (no DB needed)."""
    df = yf.download(ticker, period="2y", progress=False)
    if df.empty:
        return []
    bars = []
    for dt, row in df.iterrows():
        try:
            # yfinance returns MultiIndex columns with ticker
            o = float(row[("Open", ticker)] if isinstance(row.index, pd.MultiIndex) else row["Open"])
            h = float(row[("High", ticker)] if isinstance(row.index, pd.MultiIndex) else row["High"])
            l = float(row[("Low", ticker)] if isinstance(row.index, pd.MultiIndex) else row["Low"])
            c = float(row[("Close", ticker)] if isinstance(row.index, pd.MultiIndex) else row["Close"])
            v_raw = row[("Volume", ticker)] if isinstance(row.index, pd.MultiIndex) else row["Volume"]
            v = int(v_raw) if not math.isnan(v_raw) else 0
            if any(math.isnan(x) for x in (o, h, l, c)):
                continue
            bars.append(Bar(
                instrument_id=0, ticker=ticker, timeframe=Timeframe.D1,
                bar_time=dt.to_pydatetime().replace(tzinfo=timezone.utc),
                open=o, high=h, low=l, close=c, volume=v,
            ))
        except (ValueError, TypeError, KeyError):
            continue
    return bars


def esc(text: str) -> str:
    """Escape HTML special characters for Telegram."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ================================================================
# Cost tracking — $5/day default cap
# ================================================================

# Pricing per 1M tokens (USD) — updated March 2026
# AI cost tracking — shared module
from core.ai_budget import MODEL_PRICING, compute_cost, get_daily_cost, check_daily_budget, log_api_usage


def fetch_fundamentals(ticker: str) -> dict:
    """Fetch fundamental data from yfinance (P/E, market cap, earnings, etc.)."""
    try:
        info = yf.Ticker(ticker).info
        return {
            "market_cap": info.get("marketCap"),
            "pe_ratio": info.get("trailingPE"),
            "forward_pe": info.get("forwardPE"),
            "eps": info.get("trailingEps"),
            "revenue_growth": info.get("revenueGrowth"),
            "profit_margin": info.get("profitMargins"),
            "debt_to_equity": info.get("debtToEquity"),
            "free_cash_flow": info.get("freeCashflow"),
            "dividend_yield": info.get("dividendYield"),
            "beta": info.get("beta"),
            "52w_high": info.get("fiftyTwoWeekHigh"),
            "52w_low": info.get("fiftyTwoWeekLow"),
            "avg_volume": info.get("averageVolume"),
            "short_ratio": info.get("shortRatio"),
            "sector": info.get("sector", "Unknown"),
            "industry": info.get("industry", "Unknown"),
        }
    except Exception as e:
        logger.warning(f"Could not fetch fundamentals for {ticker}: {e}")
        return {}


async def ai_analyze(
    ticker: str,
    price: float,
    technical_summary: str,
    fundamentals: dict,
    news_headlines: list[str],
    sentiment_score: float,
) -> str:
    """Use Claude API to synthesize all data into an actionable analysis."""
    if not settings.anthropic.enabled or not settings.anthropic.api_key:
        return "(AI analysis disabled — set ANTHROPIC_API_KEY in secrets.env)"

    try:
        import anthropic

        client = anthropic.Anthropic(api_key=settings.anthropic.api_key)

        # Build the context prompt
        fund_lines = []
        for k, v in fundamentals.items():
            if v is not None:
                if isinstance(v, float) and abs(v) < 1:
                    fund_lines.append(f"  {k}: {v:.2%}")
                elif isinstance(v, (int, float)):
                    fund_lines.append(f"  {k}: {v:,.2f}")
                else:
                    fund_lines.append(f"  {k}: {v}")
        fund_text = "\n".join(fund_lines) if fund_lines else "  No fundamentals available"

        news_text = "\n".join(f"  - {h}" for h in news_headlines[:5]) if news_headlines else "  No recent news"

        sentiment_label = (
            "Bullish" if sentiment_score > 0.3
            else "Bearish" if sentiment_score < -0.3
            else "Neutral"
        )

        prompt = f"""You are a senior equity analyst. Analyze {ticker} at ${price:.2f} using ALL the data below.
Be concise and actionable. Use 3-5 sentences max.

TECHNICAL ANALYSIS:
{technical_summary}

FUNDAMENTALS:
{fund_text}

NEWS SENTIMENT: {sentiment_label} ({sentiment_score:+.2f})
Recent Headlines:
{news_text}

Provide:
1. CONVICTION (Strong Buy / Buy / Neutral / Sell / Strong Sell) with combined score 0-100
2. KEY INSIGHT — the single most important factor right now
3. RISK — the biggest risk to watch
4. ACTION — specific recommendation (e.g., "Buy 30-DTE ATM calls" or "Wait for pullback to $X")
"""

        message = client.messages.create(
            model=settings.anthropic.model,
            max_tokens=settings.anthropic.max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )

        # Log token usage
        await log_api_usage(
            model=settings.anthropic.model,
            input_tokens=message.usage.input_tokens,
            output_tokens=message.usage.output_tokens,
            command="/analyze",
            ticker=ticker,
        )

        return message.content[0].text

    except Exception as e:
        logger.exception("AI analysis failed")
        return f"(AI analysis error: {e})"


def split_message(text: str, max_len: int = 4000) -> list[str]:
    """Split text into chunks that fit Telegram's 4096-char limit, breaking at newlines."""
    if len(text) <= max_len:
        return [text]
    chunks = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break
        split_at = text.rfind("\n", 0, max_len)
        if split_at == -1:
            split_at = max_len
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip("\n")
    return chunks


def auth_check(update: Update) -> bool:
    """Only respond to our authorized chat."""
    if ALLOWED_CHAT_ID and update.effective_chat.id != ALLOWED_CHAT_ID:
        logger.warning(f"Unauthorized chat: {update.effective_chat.id}")
        return False
    return True


# ================================================================
# Command handlers
# ================================================================

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not auth_check(update):
        return
    await update.message.reply_text(
        "<b>📊 Trading Bot Commands</b>\n\n"
        "/analyze TSLA — Minervini + technicals (any ticker)\n"
        "/deep TSLA — Deep AI research agent (30-60s)\n"
        "/add PLTR — Add ticker to DB permanently\n"
        "/scan — Full opportunity scan\n"
        "/regime — Current market regime\n"
        "/status — DB stats & health\n"
        "/watchlist — Stage 2/4 tickers\n"
        "/spend — Today's AI cost usage\n"
        "/help — This message",
        parse_mode="HTML",
    )


async def cmd_analyze(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Analyze a single ticker: Minervini filter + technical features."""
    if not auth_check(update):
        return

    if not context.args:
        await update.message.reply_text("Usage: /analyze TSLA")
        return

    ticker = context.args[0].upper()
    await update.message.reply_text(f"Analyzing {ticker}...")

    # Try DB first, fall back to yfinance for any ticker
    live_fetch = False
    inst = await get_instrument(ticker)
    if inst:
        bars = await load_bars(inst["instrument_id"], ticker)
    else:
        bars = []

    if len(bars) < 252:
        await update.message.reply_text(f"{ticker} not in DB or insufficient data. Fetching from yfinance...")
        bars = fetch_bars_yfinance(ticker)
        live_fetch = True
        if len(bars) < 252:
            await update.message.reply_text(
                f"{ticker}: only {len(bars)} bars from yfinance (need 252+). "
                "Ticker may be invalid or too new."
            )
            return

    try:
        price = bars[-1].close
        features = compute_technical_features(bars)

        # Minervini checks
        s2_pass, s2_fail = check_stage2(bars)
        s4_pass, s4_fail = check_stage4(bars)

        # Build response
        lines = [f"<b>Analysis: {esc(ticker)} @ {price:.2f}</b>", ""]

        # Minervini
        if s2_pass:
            lines.append("Stage 2 (Bullish) — PASS")
        else:
            lines.append("Stage 2 (Bullish) — FAIL")
            for f in s2_fail[:3]:
                lines.append(f"  - {esc(f)}")

        if s4_pass:
            lines.append("Stage 4 (Bearish) — PASS")
        else:
            lines.append("Stage 4 (Bearish) — FAIL")
            for f in s4_fail[:3]:
                lines.append(f"  - {esc(f)}")

        lines.append("")

        # Key technicals
        if features:
            rsi = features.get("rsi_14", 0)
            macd = features.get("macd", 0)
            macd_sig = features.get("macd_signal", 0)
            adx = features.get("adx_14", 0)
            hurst = features.get("hurst", 0)
            bb_pct = features.get("bb_pct_b", 0)
            vol_surge = features.get("volume_surge", 1)
            ema_align = features.get("ema_alignment_score", 0)

            lines.append("<b>Technical Indicators:</b>")
            lines.append(f"  RSI(14): {rsi:.1f}")
            lines.append(f"  MACD: {macd:.3f} ({'above' if macd > macd_sig else 'below'} signal)")
            lines.append(f"  ADX(14): {adx:.1f} ({'trending' if adx > 25 else 'no trend'})")
            lines.append(f"  Hurst: {hurst:.3f} ({'trending' if hurst > 0.55 else 'mean-rev' if hurst < 0.45 else 'random'})")
            lines.append(f"  BB %B: {bb_pct:.2f}")
            lines.append(f"  Vol surge: {vol_surge:.1f}x")
            lines.append(f"  EMA alignment: {ema_align:.2f}")

            lines.append("")

            # Suggested action
            if s2_pass and macd > macd_sig and rsi < 70:
                lines.append("<b>Suggestion: CALL candidate</b>")
                atm = round(price / 5) * 5
                lines.append(f"  Strikes: ATM {atm} | OTM {atm + 5}")
                lines.append(f"  DTE: 14-30 days")
            elif s4_pass and macd < macd_sig and rsi > 30:
                lines.append("<b>Suggestion: PUT candidate</b>")
                atm = round(price / 5) * 5
                lines.append(f"  Strikes: ATM {atm} | OTM {atm - 5}")
                lines.append(f"  DTE: 14-30 days")
            else:
                lines.append("<b>No clear setup — watch only</b>")

        source = "live yfinance data" if live_fetch else "daily close from DB"
        lines.append(f"\n<i>Based on {source}, not real-time</i>")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")

        # ---- AI-Powered Analysis ----
        if settings.anthropic.enabled and settings.anthropic.api_key:
            ok, spent, limit = await check_daily_budget()
            if not ok:
                await update.message.reply_text(
                    f"⚠️ Daily AI budget reached (${spent:.2f}/${limit:.2f}). Resets at midnight."
                )
            else:
                await update.message.reply_text(f"🤖 Running AI analysis... (${spent:.2f}/${limit:.2f} today)")

                # Gather all data in parallel
                technical_summary = "\n".join(lines[1:])  # skip title line

                fundamentals = fetch_fundamentals(ticker)

                # Fetch news + sentiment from Polygon
                try:
                    news_articles = await polygon.get_news(ticker, limit=5)
                    news_headlines = [a.get("title", "") for a in news_articles if a.get("title")]
                    sentiment_score = await polygon.get_sentiment_score(ticker)
                except Exception:
                    news_headlines = []
                    sentiment_score = 0.0

                # Run AI synthesis
                ai_result = await ai_analyze(
                    ticker=ticker,
                    price=price,
                    technical_summary=technical_summary,
                    fundamentals=fundamentals,
                    news_headlines=news_headlines,
                    sentiment_score=sentiment_score,
                )

                ai_lines = [
                    f"<b>🤖 AI Agent Analysis: {esc(ticker)}</b>",
                    "",
                    esc(ai_result),
                ]
                try:
                    await update.message.reply_text("\n".join(ai_lines), parse_mode="HTML")
                except Exception:
                    # Fallback to plain text if HTML parsing fails
                    await update.message.reply_text(
                        f"🤖 AI Agent Analysis: {ticker}\n\n{ai_result}"
                    )

    except Exception as e:
        logger.exception(f"Error analyzing {ticker}")
        await update.message.reply_text(f"Error analyzing {ticker}: {esc(str(e))}")


async def cmd_deep(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Run deep AI research agent on a ticker."""
    if not auth_check(update):
        return

    if not context.args:
        await update.message.reply_text("Usage: /deep TSLA")
        return

    ticker = context.args[0].upper()

    if not settings.anthropic.enabled or not settings.anthropic.api_key:
        await update.message.reply_text(
            "Deep analysis requires an Anthropic API key.\n"
            "Set ANTHROPIC_API_KEY in secrets.env and enabled: true in settings.yaml"
        )
        return

    ok, spent, limit = await check_daily_budget()
    if not ok:
        await update.message.reply_text(
            f"⚠️ Daily AI budget reached (${spent:.2f}/${limit:.2f}). Resets at midnight."
        )
        return

    await update.message.reply_text(
        f"🔬 Starting deep research on {esc(ticker)}...\n"
        f"This takes 30-60 seconds. (${spent:.2f}/${limit:.2f} today)",
        parse_mode="HTML",
    )

    try:
        from scripts.deep_agent import run_deep_agent

        loop = asyncio.get_running_loop()

        def progress_callback(msg: str):
            """Send progress updates from the agent thread to Telegram."""
            try:
                asyncio.run_coroutine_threadsafe(
                    update.message.reply_text(f"  {msg}"),
                    loop,
                )
            except Exception:
                pass

        result = await asyncio.to_thread(
            run_deep_agent, ticker, progress_callback, loop
        )

        # Send the result, splitting if needed
        chunks = split_message(result)
        for i, chunk in enumerate(chunks):
            header = f"<b>🔬 Deep Research: {esc(ticker)}</b>\n\n" if i == 0 else ""
            try:
                await update.message.reply_text(
                    f"{header}{esc(chunk)}", parse_mode="HTML"
                )
            except Exception:
                await update.message.reply_text(
                    f"{'Deep Research: ' + ticker + chr(10) + chr(10) if i == 0 else ''}{chunk}"
                )

    except Exception as e:
        logger.exception(f"Error in deep analysis of {ticker}")
        await update.message.reply_text(f"Deep analysis error: {esc(str(e))}")


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Run full opportunity scan."""
    if not auth_check(update):
        return

    await update.message.reply_text("🔍 Running full scan...")

    instruments = await db.fetch(
        "SELECT instrument_id, ticker FROM instruments ORDER BY ticker"
    )

    bullish, bearish = [], []

    for inst in instruments:
        ticker = inst["ticker"]
        try:
            bars = await load_bars(inst["instrument_id"], ticker)
            if len(bars) < 252:
                continue

            price = bars[-1].close
            features = compute_technical_features(bars)
            if not features:
                continue

            rsi = features.get("rsi_14", 50)
            macd = features.get("macd", 0)
            macd_sig = features.get("macd_signal", 0)
            adx = features.get("adx_14", 0)

            s2, _ = check_stage2(bars)
            if s2:
                score = sum([
                    1 if 50 < rsi < 70 else 0,
                    1 if macd > macd_sig else 0,
                    1 if adx > 25 else 0,
                ])
                bullish.append((ticker, price, score))

            s4, _ = check_stage4(bars)
            if s4:
                score = sum([
                    1 if 30 < rsi < 50 else 0,
                    1 if macd < macd_sig else 0,
                    1 if adx > 25 else 0,
                ])
                bearish.append((ticker, price, score))
        except Exception:
            continue

    bullish.sort(key=lambda x: x[2], reverse=True)
    bearish.sort(key=lambda x: x[2], reverse=True)

    lines = [f"<b>📊 Scan Results</b>", ""]

    if bullish:
        lines.append(f"<b>🟢 BULLISH ({len(bullish)}):</b>")
        for t, p, s in bullish[:7]:
            lines.append(f"  {t} @ {p:.2f} (score {s})")
    else:
        lines.append("🟢 No bullish setups")

    lines.append("")
    if bearish:
        lines.append(f"<b>🔴 BEARISH ({len(bearish)}):</b>")
        for t, p, s in bearish[:7]:
            lines.append(f"  {t} @ {p:.2f} (score {s})")
    else:
        lines.append("🔴 No bearish setups")

    lines.append(f"\n<i>Scanned {len(instruments)} tickers</i>")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_regime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show current market regime."""
    if not auth_check(update):
        return

    import csv
    vix_path = Path(__file__).parent.parent / "data" / "vix_history.csv"

    vix_current = "N/A"
    vix_percentile = "N/A"
    if vix_path.exists():
        with open(vix_path) as f:
            rows = list(csv.DictReader(f))
        if rows:
            values = [float(r["close"]) for r in rows if r.get("close")]
            vix_current = f"{values[-1]:.2f}"
            rank = sum(1 for v in values if v <= values[-1]) / len(values) * 100
            vix_percentile = f"{rank:.0f}th"

    # Get SPY features from DB
    spy = await get_instrument("SPY")
    adx_str, hurst_str = "N/A", "N/A"
    regime = "UNKNOWN"

    if spy:
        bars = await load_bars(spy["instrument_id"], "SPY")
        if len(bars) >= 252:
            features = compute_technical_features(bars)
            adx_str = f"{features.get('adx_14', 0):.1f}"
            hurst_str = f"{features.get('hurst', 0):.3f}"

            # Classify
            from strategy.regime_classifier import regime_classifier
            if vix_current != "N/A":
                vix_path_obj = Path(__file__).parent.parent / "data" / "vix_history.csv"
                with open(vix_path_obj) as f:
                    vix_values = [float(r["close"]) for r in csv.DictReader(f) if r.get("close")]
                regime_classifier.seed_vix_history(vix_values[-252:])

                adx = features.get("adx_14", 0)
                hurst = features.get("hurst", 0.5)
                closes = [b.close for b in bars[-6:]]
                returns = [(closes[i] - closes[i-1]) / closes[i-1] for i in range(1, len(closes))]

                result = await regime_classifier.classify(
                    adx=adx, hurst=hurst, vix=float(vix_current), spy_daily_returns=returns,
                )
                regime = result.value.upper()

    lines = [
        "<b>🌍 Market Regime</b>",
        "",
        f"Regime: <b>{regime}</b>",
        f"VIX: {vix_current} ({vix_percentile} percentile)",
        f"SPY ADX: {adx_str}",
        f"SPY Hurst: {hurst_str}",
        "",
    ]

    if regime == "CRISIS":
        lines.append("⛔ Position sizing: 0% (no new trades)")
    elif regime == "HIGH_VOL":
        lines.append("⚠️ Position sizing: 50% of normal")
    elif regime == "TRENDING":
        lines.append("🟢 Position sizing: 100% (full)")
    elif regime == "MEAN_REVERSION":
        lines.append("📊 Position sizing: 80%")
    elif regime == "LOW_VOL":
        lines.append("😴 Position sizing: 100% (full)")

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show DB stats and system health."""
    if not auth_check(update):
        return

    bar_count = await db.fetchval("SELECT COUNT(*) FROM bars") or 0
    instrument_count = await db.fetchval("SELECT COUNT(*) FROM instruments") or 0
    feature_count = await db.fetchval("SELECT COUNT(*) FROM feature_vectors") or 0

    latest_bar = await db.fetchrow(
        "SELECT MAX(bar_time) as latest FROM bars WHERE timeframe = '1d'"
    )
    latest = latest_bar["latest"].strftime("%Y-%m-%d") if latest_bar and latest_bar["latest"] else "N/A"

    lines = [
        "<b>🤖 System Status</b>",
        "",
        f"Instruments: {instrument_count}",
        f"Total bars: {bar_count:,}",
        f"Feature vectors: {feature_count}",
        f"Latest bar date: {latest}",
        f"IBKR: ❌ Waiting for Pro activation",
        f"Mode: Paper trading",
        "",
        f"<i>Updated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</i>",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_watchlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show all tickers currently in Stage 2 or Stage 4."""
    if not auth_check(update):
        return

    await update.message.reply_text("📋 Building watchlist...")

    instruments = await db.fetch(
        "SELECT instrument_id, ticker FROM instruments ORDER BY ticker"
    )

    stage2_list, stage4_list = [], []

    for inst in instruments:
        try:
            bars = await load_bars(inst["instrument_id"], inst["ticker"])
            if len(bars) < 252:
                continue
            s2, _ = check_stage2(bars)
            s4, _ = check_stage4(bars)
            if s2:
                stage2_list.append(f"{inst['ticker']} @ {bars[-1].close:.2f}")
            if s4:
                stage4_list.append(f"{inst['ticker']} @ {bars[-1].close:.2f}")
        except Exception:
            continue

    lines = ["<b>📋 Watchlist</b>", ""]
    lines.append(f"<b>🟢 Stage 2 (Bullish) — {len(stage2_list)}</b>")
    lines.extend(stage2_list if stage2_list else ["  None"])
    lines.append("")
    lines.append(f"<b>🔴 Stage 4 (Bearish) — {len(stage4_list)}</b>")
    lines.extend(stage4_list if stage4_list else ["  None"])

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Add a new ticker to the DB universe permanently."""
    if not auth_check(update):
        return

    if not context.args:
        await update.message.reply_text("Usage: /add PLTR")
        return

    ticker = context.args[0].upper()

    # Check if already exists
    inst = await get_instrument(ticker)
    if inst:
        await update.message.reply_text(f"{ticker} is already in the DB.")
        return

    await update.message.reply_text(f"Adding {ticker}... fetching 2 years of daily bars.")

    try:
        bars = fetch_bars_yfinance(ticker)
        if len(bars) < 50:
            await update.message.reply_text(
                f"Could not fetch data for {ticker}. Ticker may be invalid."
            )
            return

        # Insert instrument
        await db.execute(
            """
            INSERT INTO instruments (ticker, name, gics_sector, gics_industry)
            VALUES ($1, $2, 'Unknown', 'Unknown')
            ON CONFLICT (ticker) DO NOTHING
            """,
            ticker, ticker,
        )

        # Get instrument_id
        inst = await get_instrument(ticker)
        if not inst:
            await update.message.reply_text(f"Failed to insert {ticker} into instruments.")
            return

        iid = inst["instrument_id"]

        # Insert bars
        inserted = 0
        for bar in bars:
            try:
                await db.execute(
                    """
                    INSERT INTO bars (instrument_id, ticker, timeframe, bar_time,
                                      open, high, low, close, volume)
                    VALUES ($1, $2, '1d', $3, $4, $5, $6, $7, $8)
                    ON CONFLICT (instrument_id, timeframe, bar_time) DO NOTHING
                    """,
                    iid, ticker, bar.bar_time,
                    bar.open, bar.high, bar.low, bar.close, bar.volume,
                )
                inserted += 1
            except Exception:
                continue

        # Compute features if enough bars
        if inserted >= 252:
            db_bars = await load_bars(iid, ticker)
            features = compute_technical_features(db_bars)
            if features:
                import json
                await db.execute(
                    """
                    INSERT INTO feature_vectors (instrument_id, timeframe, feature_time, features)
                    VALUES ($1, '1d', NOW(), $2)
                    ON CONFLICT (instrument_id, timeframe, feature_time) DO UPDATE
                    SET features = $2
                    """,
                    iid, json.dumps(features),
                )

        await update.message.reply_text(
            f"{ticker} added: {inserted} bars stored.\n"
            f"Use /analyze {ticker} to see the analysis."
        )
    except Exception as e:
        logger.exception(f"Error adding {ticker}")
        await update.message.reply_text(f"Error adding {ticker}: {esc(str(e))}")


async def cmd_spend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show today's AI spending."""
    if not auth_check(update):
        return

    spent = await get_daily_cost()
    limit = settings.anthropic.daily_cost_limit_usd
    pct = (spent / limit * 100) if limit > 0 else 0

    # Get breakdown by command
    rows = await db.fetch(
        """SELECT command, COUNT(*) as calls,
                  SUM(input_tokens) as inp, SUM(output_tokens) as outp,
                  SUM(cost_usd) as cost
           FROM token_usage_log WHERE date = CURRENT_DATE
           GROUP BY command ORDER BY cost DESC"""
    )

    lines = [
        f"<b>💰 AI Spend Today</b>",
        "",
        f"Spent: ${spent:.4f} / ${limit:.2f} ({pct:.1f}%)",
        f"Remaining: ${max(0, limit - spent):.2f}",
        "",
    ]

    if rows:
        lines.append("<b>Breakdown:</b>")
        for r in rows:
            lines.append(
                f"  {r['command']}: {r['calls']} calls, "
                f"{int(r['inp']):,}+{int(r['outp']):,} tokens, ${float(r['cost']):.4f}"
            )
    else:
        lines.append("No AI calls today yet.")

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not auth_check(update):
        return
    await update.message.reply_text("Unknown command. Try /help")


async def plain_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle plain text messages — show chat ID for debugging."""
    chat_id = update.effective_chat.id
    logger.info(f"Plain text from chat_id={chat_id}: {update.message.text}")
    if ALLOWED_CHAT_ID and chat_id != ALLOWED_CHAT_ID:
        await update.message.reply_text(
            f"Your chat ID: {chat_id}\n"
            f"Authorized ID: {ALLOWED_CHAT_ID}\n"
            f"⚠️ Mismatch — update TELEGRAM_CHAT_ID in .env"
        )
        return
    await update.message.reply_text(
        f"Chat ID: {chat_id} ✅\n"
        "I respond to commands only. Try /help"
    )


# ================================================================
# Main
# ================================================================

async def post_init(app: Application):
    """Initialize DB after bot starts."""
    await db.init()
    logger.info("Database connected")


async def post_shutdown(app: Application):
    """Clean up DB on shutdown."""
    await db.close()
    logger.info("Database closed")


def main():
    token = settings.telegram.bot_token
    if not token:
        print("ERROR: TELEGRAM_BOT_TOKEN not set")
        sys.exit(1)

    logger.info("Starting Telegram command bot...")

    app = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # Register command handlers
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("start", cmd_help))
    app.add_handler(CommandHandler("analyze", cmd_analyze))
    app.add_handler(CommandHandler("deep", cmd_deep))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("regime", cmd_regime))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("watchlist", cmd_watchlist))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("spend", cmd_spend))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, plain_text))

    # Global error handler
    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
        logger.error(f"Unhandled exception: {context.error}", exc_info=context.error)
        if update and hasattr(update, "effective_message") and update.effective_message:
            try:
                await update.effective_message.reply_text(
                    f"⚠️ Internal error: {esc(str(context.error))}", parse_mode="HTML"
                )
            except Exception:
                await update.effective_message.reply_text(
                    f"Internal error: {str(context.error)[:200]}"
                )

    app.add_error_handler(error_handler)

    # Start polling (blocks until Ctrl+C)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
