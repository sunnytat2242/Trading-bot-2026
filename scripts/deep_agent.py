#!/usr/bin/env python3
"""
Deep Research Agent — Claude tool-use agent for comprehensive equity research.

Uses Anthropic's tool_use feature to let Claude autonomously decide what data
to fetch and in what order, producing a thorough research report.

Called from the Telegram bot's /deep command. Runs in a background thread
to avoid blocking the event loop.

Usage:
    from scripts.deep_agent import run_deep_agent
    result = await asyncio.to_thread(run_deep_agent, "TSLA", callback, loop)
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import requests
import yfinance as yf
import pandas as pd

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import settings
from core.models import Bar, Timeframe
from features.technical import compute_technical_features
from strategy.minervini_filter import check_stage2, check_stage4
from data.polygon_client import polygon

logger = logging.getLogger(__name__)


# ================================================================
# Tool Definitions (Anthropic tool_use schema)
# ================================================================

TOOLS = [
    {
        "name": "get_technical_analysis",
        "description": (
            "Get comprehensive technical indicators for a stock: RSI(14), MACD, "
            "ADX(14), Hurst exponent, Bollinger Bands %B, volume surge ratio, "
            "EMA alignment score, and Minervini Stage 2 (bullish) / Stage 4 (bearish) "
            "trend template classification. Uses 2 years of daily price data."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker symbol (e.g., TSLA)"}
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_fundamentals",
        "description": (
            "Get fundamental data for a stock: P/E ratio (trailing and forward), "
            "market cap, EPS, revenue growth, profit margin, debt-to-equity ratio, "
            "free cash flow, dividend yield, beta, 52-week high/low, average volume, "
            "short ratio, sector, and industry classification."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker symbol"}
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_news_sentiment",
        "description": (
            "Get recent news headlines and aggregate sentiment score from Polygon.io. "
            "Returns up to 10 recent articles with titles and publication dates, "
            "plus a sentiment score from -1.0 (very bearish) to +1.0 (very bullish). "
            "Uses keyword-based scoring when Polygon sentiment data is unavailable."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker symbol"}
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_analyst_ratings",
        "description": (
            "Get recent Wall Street analyst recommendations (buy/hold/sell distribution) "
            "and the latest upgrades/downgrades with firm names and date changes. "
            "Useful for gauging institutional sentiment and consensus direction."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker symbol"}
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_insider_activity",
        "description": (
            "Get recent insider transactions: stock purchases, sales, and option "
            "exercises by company officers and directors. Shows transaction dates, "
            "insider names, transaction types, share counts, and dollar values. "
            "Heavy insider buying can signal confidence; heavy selling may indicate risk."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker symbol"}
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "get_earnings_info",
        "description": (
            "Get upcoming earnings date, recent quarterly earnings history with "
            "actual vs estimated EPS, earnings surprise percentages, and forward "
            "EPS estimates. Critical for assessing event risk and growth trajectory."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker symbol"}
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "search_sec_filings",
        "description": (
            "Search recent SEC EDGAR filings (10-K annual reports, 10-Q quarterly "
            "reports, 8-K material events, etc.) from the last 90 days. Returns "
            "filing titles, dates, and form types. Useful for detecting material "
            "events, restatements, management changes, or regulatory issues."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker symbol"},
                "filing_type": {
                    "type": "string",
                    "description": "Filter by form type: '10-K', '10-Q', '8-K', or 'all'",
                    "default": "all",
                },
            },
            "required": ["ticker"],
        },
    },
]


# ================================================================
# Tool Implementations
# ================================================================

def _fetch_bars(ticker: str) -> list[Bar]:
    """Fetch ~2 years of daily bars from yfinance."""
    df = yf.download(ticker, period="2y", progress=False)
    if df.empty:
        return []
    bars = []
    for dt, row in df.iterrows():
        try:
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


def tool_get_technical_analysis(ticker: str) -> str:
    """Run full technical analysis on a ticker."""
    try:
        bars = _fetch_bars(ticker)
        if len(bars) < 252:
            return f"Insufficient data for {ticker}: only {len(bars)} bars (need 252+)"

        price = bars[-1].close
        features = compute_technical_features(bars)
        s2_pass, s2_fail = check_stage2(bars)
        s4_pass, s4_fail = check_stage4(bars)

        lines = [f"{ticker} @ ${price:.2f}"]
        lines.append(f"Stage 2 (Bullish): {'PASS' if s2_pass else 'FAIL'}")
        if not s2_pass and s2_fail:
            lines.extend(f"  - {f}" for f in s2_fail[:3])
        lines.append(f"Stage 4 (Bearish): {'PASS' if s4_pass else 'FAIL'}")
        if not s4_pass and s4_fail:
            lines.extend(f"  - {f}" for f in s4_fail[:3])

        if features:
            lines.append(f"RSI(14): {features.get('rsi_14', 0):.1f}")
            macd = features.get("macd", 0)
            macd_sig = features.get("macd_signal", 0)
            lines.append(f"MACD: {macd:.3f} ({'above' if macd > macd_sig else 'below'} signal)")
            lines.append(f"ADX(14): {features.get('adx_14', 0):.1f}")
            lines.append(f"Hurst: {features.get('hurst', 0):.3f}")
            lines.append(f"BB %B: {features.get('bb_pct_b', 0):.2f}")
            lines.append(f"Volume surge: {features.get('volume_surge', 1):.1f}x")
            lines.append(f"EMA alignment: {features.get('ema_alignment_score', 0):.2f}")
            lines.append(f"ATR(14): {features.get('atr_14', 0):.2f}")

        return "\n".join(lines)
    except Exception as e:
        return f"Error analyzing {ticker}: {e}"


def tool_get_fundamentals(ticker: str) -> str:
    """Get fundamental data from yfinance."""
    try:
        info = yf.Ticker(ticker).info
        items = {
            "Market Cap": info.get("marketCap"),
            "P/E (Trailing)": info.get("trailingPE"),
            "P/E (Forward)": info.get("forwardPE"),
            "EPS (Trailing)": info.get("trailingEps"),
            "Revenue Growth": info.get("revenueGrowth"),
            "Profit Margin": info.get("profitMargins"),
            "Debt/Equity": info.get("debtToEquity"),
            "Free Cash Flow": info.get("freeCashflow"),
            "Dividend Yield": info.get("dividendYield"),
            "Beta": info.get("beta"),
            "52W High": info.get("fiftyTwoWeekHigh"),
            "52W Low": info.get("fiftyTwoWeekLow"),
            "Avg Volume": info.get("averageVolume"),
            "Short Ratio": info.get("shortRatio"),
            "Sector": info.get("sector", "Unknown"),
            "Industry": info.get("industry", "Unknown"),
            "Target Mean Price": info.get("targetMeanPrice"),
            "Recommendation": info.get("recommendationKey"),
        }
        lines = [f"Fundamentals for {ticker}:"]
        for k, v in items.items():
            if v is not None:
                if isinstance(v, float):
                    if "Growth" in k or "Margin" in k or "Yield" in k:
                        lines.append(f"  {k}: {v:.2%}")
                    elif v > 1_000_000_000:
                        lines.append(f"  {k}: ${v / 1e9:.1f}B")
                    elif v > 1_000_000:
                        lines.append(f"  {k}: ${v / 1e6:.1f}M")
                    else:
                        lines.append(f"  {k}: {v:.2f}")
                elif isinstance(v, int):
                    lines.append(f"  {k}: {v:,}")
                else:
                    lines.append(f"  {k}: {v}")
        return "\n".join(lines) if len(lines) > 1 else f"No fundamental data available for {ticker}"
    except Exception as e:
        return f"Error fetching fundamentals for {ticker}: {e}"


def tool_get_news_sentiment(ticker: str, event_loop: asyncio.AbstractEventLoop) -> str:
    """Get news headlines and sentiment from Polygon (async, called from sync thread)."""
    try:
        async def _fetch():
            articles = await polygon.get_news(ticker, limit=10)
            score = await polygon.get_sentiment_score(ticker)
            return articles, score

        future = asyncio.run_coroutine_threadsafe(_fetch(), event_loop)
        articles, score = future.result(timeout=30)

        label = "Bullish" if score > 0.3 else "Bearish" if score < -0.3 else "Neutral"
        lines = [f"News Sentiment for {ticker}: {label} ({score:+.2f})"]
        if articles:
            lines.append(f"Recent headlines ({len(articles)} articles):")
            for a in articles[:10]:
                title = a.get("title", "No title")
                date = a.get("published_utc", "")[:10]
                lines.append(f"  [{date}] {title}")
        else:
            lines.append("  No recent news found")
        return "\n".join(lines)
    except Exception as e:
        return f"Error fetching news for {ticker}: {e}"


def tool_get_analyst_ratings(ticker: str) -> str:
    """Get analyst recommendations and upgrades/downgrades."""
    try:
        t = yf.Ticker(ticker)
        lines = [f"Analyst Ratings for {ticker}:"]

        # Recommendations summary
        try:
            recs = t.recommendations
            if recs is not None and not recs.empty:
                recent = recs.tail(10)
                lines.append("Recent Recommendations:")
                for _, row in recent.iterrows():
                    period = str(row.get("period", ""))
                    firm = str(row.get("firm", "Unknown"))
                    grade = str(row.get("strongBuy", row.get("toGrade", "")))
                    lines.append(f"  {period} | {firm}: {grade}")
            else:
                lines.append("  No recommendations data available")
        except Exception:
            lines.append("  Recommendations data unavailable")

        # Upgrades/downgrades
        try:
            upgrades = t.upgrades_downgrades
            if upgrades is not None and not upgrades.empty:
                recent_ud = upgrades.tail(5)
                lines.append("Recent Upgrades/Downgrades:")
                for idx, row in recent_ud.iterrows():
                    date = str(idx)[:10] if hasattr(idx, 'strftime') else str(idx)[:10]
                    firm = str(row.get("Firm", "Unknown"))
                    to_grade = str(row.get("ToGrade", ""))
                    from_grade = str(row.get("FromGrade", ""))
                    action = str(row.get("Action", ""))
                    lines.append(f"  {date} | {firm}: {action} {from_grade} -> {to_grade}")
            else:
                lines.append("  No upgrades/downgrades data available")
        except Exception:
            lines.append("  Upgrades/downgrades data unavailable")

        return "\n".join(lines)
    except Exception as e:
        return f"Error fetching analyst ratings for {ticker}: {e}"


def tool_get_insider_activity(ticker: str) -> str:
    """Get recent insider transactions."""
    try:
        t = yf.Ticker(ticker)
        lines = [f"Insider Activity for {ticker}:"]

        try:
            insiders = t.insider_transactions
            if insiders is not None and not insiders.empty:
                recent = insiders.head(10)
                for _, row in recent.iterrows():
                    date = str(row.get("startDate", row.get("Start Date", "")))[:10]
                    name = str(row.get("insider", row.get("Insider", "Unknown")))
                    txn = str(row.get("transaction", row.get("Transaction", "")))
                    shares = row.get("shares", row.get("Shares", 0))
                    value = row.get("value", row.get("Value", 0))
                    shares_str = f"{int(shares):,}" if shares else "N/A"
                    value_str = f"${int(value):,}" if value else "N/A"
                    lines.append(f"  {date} | {name}: {txn} {shares_str} shares ({value_str})")
            else:
                lines.append("  No insider transaction data available")
        except Exception:
            lines.append("  Insider transaction data unavailable")

        return "\n".join(lines)
    except Exception as e:
        return f"Error fetching insider activity for {ticker}: {e}"


def tool_get_earnings_info(ticker: str) -> str:
    """Get earnings dates, history, and estimates."""
    try:
        t = yf.Ticker(ticker)
        info = t.info
        lines = [f"Earnings Info for {ticker}:"]

        # Forward/trailing EPS
        trailing_eps = info.get("trailingEps")
        forward_eps = info.get("forwardEps")
        if trailing_eps:
            lines.append(f"  Trailing EPS: ${trailing_eps:.2f}")
        if forward_eps:
            lines.append(f"  Forward EPS: ${forward_eps:.2f}")

        earnings_growth = info.get("earningsQuarterlyGrowth")
        if earnings_growth is not None:
            lines.append(f"  Quarterly Earnings Growth: {earnings_growth:.2%}")

        # Earnings dates
        try:
            cal = t.calendar
            if cal is not None:
                if isinstance(cal, pd.DataFrame) and not cal.empty:
                    lines.append(f"  Calendar: {cal.to_string()}")
                elif isinstance(cal, dict):
                    for k, v in cal.items():
                        lines.append(f"  {k}: {v}")
        except Exception:
            pass

        # Earnings history
        try:
            earnings_dates = t.earnings_dates
            if earnings_dates is not None and not earnings_dates.empty:
                lines.append("Recent Earnings History:")
                recent = earnings_dates.head(8)
                for idx, row in recent.iterrows():
                    date = str(idx)[:10]
                    eps_est = row.get("EPS Estimate", None)
                    eps_act = row.get("Reported EPS", None)
                    surprise = row.get("Surprise(%)", None)
                    parts = [f"  {date}"]
                    if eps_est is not None:
                        parts.append(f"Est: ${eps_est:.2f}")
                    if eps_act is not None:
                        parts.append(f"Act: ${eps_act:.2f}")
                    if surprise is not None:
                        parts.append(f"Surprise: {surprise:+.1f}%")
                    lines.append(" | ".join(parts))
        except Exception:
            lines.append("  Earnings history unavailable")

        return "\n".join(lines)
    except Exception as e:
        return f"Error fetching earnings for {ticker}: {e}"


def tool_search_sec_filings(ticker: str, filing_type: str = "all") -> str:
    """Search SEC EDGAR for recent filings."""
    try:
        end_date = datetime.now().strftime("%Y-%m-%d")
        start_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")

        params = {
            "q": f'"{ticker}"',
            "dateRange": "custom",
            "startdt": start_date,
            "enddt": end_date,
        }
        if filing_type and filing_type != "all":
            params["forms"] = filing_type

        headers = {"User-Agent": "TradingBot/1.0 (tradingbot@example.com)"}
        url = "https://efts.sec.gov/LATEST/search-index"

        resp = requests.get(url, params=params, headers=headers, timeout=15)
        if resp.status_code != 200:
            return f"SEC EDGAR returned status {resp.status_code}"

        data = resp.json()
        hits = data.get("hits", {}).get("hits", [])

        if not hits:
            return f"No SEC filings found for {ticker} in the last 90 days"

        lines = [f"SEC Filings for {ticker} (last 90 days):"]
        for hit in hits[:10]:
            source = hit.get("_source", {})
            form = source.get("form_type", "Unknown")
            filed = source.get("file_date", "Unknown")
            name = source.get("display_names", [source.get("entity_name", "Unknown")])
            if isinstance(name, list):
                name = name[0] if name else "Unknown"
            title = source.get("display_date_filed", filed)
            lines.append(f"  [{filed}] {form}: {name}")

        return "\n".join(lines)
    except Exception as e:
        return f"Error searching SEC filings for {ticker}: {e}"


# ================================================================
# Tool Dispatcher
# ================================================================

TOOL_NAMES_TO_PROGRESS = {
    "get_technical_analysis": "Analyzing technical indicators...",
    "get_fundamentals": "Fetching fundamental data...",
    "get_news_sentiment": "Checking news sentiment...",
    "get_analyst_ratings": "Reviewing analyst ratings...",
    "get_insider_activity": "Scanning insider transactions...",
    "get_earnings_info": "Checking earnings calendar...",
    "search_sec_filings": "Searching SEC filings...",
}


def execute_tool(
    name: str,
    inputs: dict,
    event_loop: asyncio.AbstractEventLoop,
) -> str:
    """Dispatch a tool call to its implementation."""
    ticker = inputs.get("ticker", "")

    if name == "get_technical_analysis":
        return tool_get_technical_analysis(ticker)
    elif name == "get_fundamentals":
        return tool_get_fundamentals(ticker)
    elif name == "get_news_sentiment":
        return tool_get_news_sentiment(ticker, event_loop)
    elif name == "get_analyst_ratings":
        return tool_get_analyst_ratings(ticker)
    elif name == "get_insider_activity":
        return tool_get_insider_activity(ticker)
    elif name == "get_earnings_info":
        return tool_get_earnings_info(ticker)
    elif name == "search_sec_filings":
        filing_type = inputs.get("filing_type", "all")
        return tool_search_sec_filings(ticker, filing_type)
    else:
        return f"Unknown tool: {name}"


# ================================================================
# System Prompt
# ================================================================

SYSTEM_PROMPT = """You are a senior equity research analyst performing pre-trade due diligence.

Your job is to research a stock thoroughly using the available tools, then produce a comprehensive
research report with an actionable recommendation.

RESEARCH APPROACH:
1. Start with technical analysis and fundamentals to establish the baseline picture.
2. Check news sentiment for recent catalysts or emerging risks.
3. Review analyst ratings to gauge Wall Street consensus.
4. Check insider activity for institutional confidence signals.
5. Review earnings info to assess event risk and growth trajectory.
6. Search SEC filings if anything looks unusual (recent 8-K, restatements, etc.).

You don't have to call every tool — use your judgment. If technicals show a clear setup and
fundamentals confirm, you may skip SEC filings. If something looks concerning, dig deeper.

You have a maximum of 10 tool calls total, so prioritize the most informative ones.

OUTPUT FORMAT (your final response after all research):
1. CONVICTION: Strong Buy / Buy / Neutral / Sell / Strong Sell (score 0-100)
2. BULL CASE: 2-3 sentences on why this could work
3. BEAR CASE: 2-3 sentences on the main risks
4. CATALYSTS: Upcoming events that could move the stock
5. KEY RISKS: Specific risks to monitor
6. TRADE PLAN: Entry strategy, stop loss level, profit target, position sizing suggestion,
   and recommended DTE if options-based

Be specific with numbers — don't say "good valuation", say "P/E of 18x vs sector avg 25x".
"""


# ================================================================
# Agent Loop
# ================================================================

def run_deep_agent(
    ticker: str,
    on_progress: Callable[[str], None],
    event_loop: asyncio.AbstractEventLoop,
    max_iterations: int = 10,
) -> str:
    """
    Run the deep research agent loop.

    Args:
        ticker: Stock ticker to research.
        on_progress: Callback for progress updates (called from this thread).
        event_loop: The bot's asyncio event loop (for async tool calls).
        max_iterations: Max tool calls before forcing a summary.

    Returns:
        The agent's final research report as a string.
    """
    import anthropic

    if not settings.anthropic.api_key:
        return "Error: ANTHROPIC_API_KEY not set in secrets.env"

    model = settings.anthropic.deep_model or settings.anthropic.model
    max_tokens = settings.anthropic.deep_max_tokens

    client = anthropic.Anthropic(api_key=settings.anthropic.api_key)

    messages = [
        {
            "role": "user",
            "content": (
                f"Perform deep research on {ticker}. Use the available tools to gather "
                f"technical, fundamental, sentiment, and institutional data. Then produce "
                f"a comprehensive research report with a clear recommendation."
            ),
        }
    ]

    for iteration in range(max_iterations):
        try:
            response = client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=SYSTEM_PROMPT,
                tools=TOOLS,
                messages=messages,
            )
        except Exception as e:
            logger.exception("Deep agent API call failed")
            return f"AI agent error: {e}"

        # Track tokens
        total_input = getattr(response.usage, "input_tokens", 0)
        total_output = getattr(response.usage, "output_tokens", 0)

        # Log this iteration's usage
        try:
            from scripts.telegram_bot import log_api_usage
            future = asyncio.run_coroutine_threadsafe(
                log_api_usage(model, total_input, total_output, "/deep", ticker),
                event_loop,
            )
            future.result(timeout=5)
        except Exception:
            pass  # Don't fail the agent if logging fails

        # Check if Claude is done
        if response.stop_reason == "end_turn":
            # Extract text from response
            text_parts = []
            for block in response.content:
                if hasattr(block, "text"):
                    text_parts.append(block.text)
            return "\n".join(text_parts) if text_parts else "Agent produced no output."

        # Handle tool calls
        if response.stop_reason == "tool_use":
            tool_results = []
            for block in response.content:
                if block.type == "tool_use":
                    tool_name = block.name
                    tool_input = block.input
                    tool_id = block.id

                    # Send progress update
                    progress_msg = TOOL_NAMES_TO_PROGRESS.get(
                        tool_name, f"Running {tool_name}..."
                    )
                    try:
                        on_progress(progress_msg)
                    except Exception:
                        pass  # Don't fail the agent if progress update fails

                    # Execute the tool
                    logger.info(f"Deep agent calling tool: {tool_name}({tool_input})")
                    result = execute_tool(tool_name, tool_input, event_loop)

                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": tool_id,
                        "content": result,
                    })

            # Append assistant response and tool results to conversation
            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": tool_results})
        else:
            # Unexpected stop reason
            logger.warning(f"Unexpected stop_reason: {response.stop_reason}")
            break

    # Max iterations reached — force a final summary
    on_progress("Compiling final report...")
    messages.append({
        "role": "user",
        "content": (
            "You've reached the research limit. Please compile your findings into "
            "the final research report now, using whatever data you've gathered so far."
        ),
    })

    try:
        final = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=SYSTEM_PROMPT,
            messages=messages,
        )
        text_parts = []
        for block in final.content:
            if hasattr(block, "text"):
                text_parts.append(block.text)
        return "\n".join(text_parts) if text_parts else "Agent produced no output."
    except Exception as e:
        return f"Error in final summary: {e}"
