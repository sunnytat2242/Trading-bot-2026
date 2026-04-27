#!/usr/bin/env python3
"""
Interactive Telegram bot — receives commands, runs analysis, replies.

Runs as a standalone process alongside the trading bot.
Does NOT modify any trading state — read-only analysis.

Commands:
    /analyze TSLA  — Minervini + technicals for a ticker
    /trade TSLA    — trade if it passes the full bot pipeline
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
import csv
import logging
import math
import sys
from datetime import UTC, datetime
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
from core.clock import market_clock
from core.models import Bar, Direction, OptionType, Regime, RiskState, Signal, Timeframe
from data.brokers import active_broker
from data.finnhub_client import finnhub
from data.polygon_client import polygon
from db.connection import db
from execution.order_manager import order_manager
from features.technical import compute_technical_features
from risk.drawdown_tracker import drawdown_tracker
from risk.pdt_counter import pdt_counter
from risk.portfolio_risk import OpenPosition, portfolio_risk
from strategy.ai_verdict import ai_verdict
from strategy.macro_filter import macro_filter
from strategy.minervini_filter import check_stage2, check_stage4
from strategy.portfolio_constructor import portfolio_constructor
from strategy.regime_classifier import regime_classifier
from strategy.signal_gate import signal_gate

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def _parse_allowed_chat_id(raw_value: object) -> int | None:
    if raw_value in {None, ""}:
        return None
    try:
        return int(str(raw_value).strip())
    except (TypeError, ValueError):
        logger.warning("Ignoring invalid TELEGRAM_CHAT_ID value for telegram bot import")
        return None


# Only respond to messages from our chat
ALLOWED_CHAT_ID = _parse_allowed_chat_id(settings.telegram.chat_id)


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
            o, h, lo, c = (
                float(row["open"]),
                float(row["high"]),
                float(row["low"]),
                float(row["close"]),
            )
            if any(math.isnan(x) for x in (o, h, lo, c)):
                continue
            v = row["volume"]
            vol = int(v) if v is not None and not math.isnan(v) else 0
            bars.append(
                Bar(
                    instrument_id=instrument_id,
                    ticker=ticker,
                    timeframe=Timeframe.D1,
                    bar_time=row["bar_time"],
                    open=o,
                    high=h,
                    low=lo,
                    close=c,
                    volume=vol,
                )
            )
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
            o = float(
                row[("Open", ticker)] if isinstance(row.index, pd.MultiIndex) else row["Open"]
            )
            h = float(
                row[("High", ticker)] if isinstance(row.index, pd.MultiIndex) else row["High"]
            )
            lo = float(row[("Low", ticker)] if isinstance(row.index, pd.MultiIndex) else row["Low"])
            c = float(
                row[("Close", ticker)] if isinstance(row.index, pd.MultiIndex) else row["Close"]
            )
            v_raw = (
                row[("Volume", ticker)] if isinstance(row.index, pd.MultiIndex) else row["Volume"]
            )
            v = int(v_raw) if not math.isnan(v_raw) else 0
            if any(math.isnan(x) for x in (o, h, lo, c)):
                continue
            bars.append(
                Bar(
                    instrument_id=0,
                    ticker=ticker,
                    timeframe=Timeframe.D1,
                    bar_time=dt.to_pydatetime().replace(tzinfo=UTC),
                    open=o,
                    high=h,
                    low=lo,
                    close=c,
                    volume=v,
                )
            )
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
from core.ai_budget import check_daily_budget, get_daily_cost, log_api_usage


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
    analyst_consensus: dict | None = None,
    earnings_calendar: list | None = None,
    company_profile: dict | None = None,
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
                elif isinstance(v, int | float):
                    fund_lines.append(f"  {k}: {v:,.2f}")
                else:
                    fund_lines.append(f"  {k}: {v}")
        fund_text = "\n".join(fund_lines) if fund_lines else "  No fundamentals available"

        news_text = (
            "\n".join(f"  - {h}" for h in news_headlines[:5])
            if news_headlines
            else "  No recent news"
        )

        sentiment_label = (
            "Bullish"
            if sentiment_score > 0.3
            else "Bearish"
            if sentiment_score < -0.3
            else "Neutral"
        )

        # Build analyst consensus section
        analyst_text = "  No analyst data available"
        if analyst_consensus and any(v for v in analyst_consensus.values()):
            a = analyst_consensus
            analyst_lines = []
            total_recs = (
                a.get("strong_buy", 0)
                + a.get("buy", 0)
                + a.get("hold", 0)
                + a.get("sell", 0)
                + a.get("strong_sell", 0)
            )
            if total_recs > 0:
                analyst_lines.append(
                    f"  Ratings ({total_recs} analysts): Strong Buy {a.get('strong_buy', 0)} | Buy {a.get('buy', 0)} | Hold {a.get('hold', 0)} | Sell {a.get('sell', 0)} | Strong Sell {a.get('strong_sell', 0)}"
                )
            if a.get("target_mean", 0) > 0:
                upside = ((a["target_mean"] - price) / price) * 100
                analyst_lines.append(
                    f"  Price Target: ${a['target_low']:.0f} — ${a['target_mean']:.0f} — ${a['target_high']:.0f} (upside: {upside:+.1f}%)"
                )
            analyst_text = "\n".join(analyst_lines) if analyst_lines else analyst_text

        # Build earnings section
        earnings_text = "  No upcoming earnings"
        if earnings_calendar:
            earn_lines = []
            for e in earnings_calendar[:3]:
                est = (
                    f"EPS est: ${e['eps_estimate']:.2f}"
                    if e.get("eps_estimate")
                    else "EPS est: N/A"
                )
                earn_lines.append(f"  {e.get('date', '?')} ({e.get('quarter', '?')}) — {est}")
            earnings_text = "\n".join(earn_lines)

        # Build company profile section
        profile_text = ""
        if company_profile and company_profile.get("name"):
            p = company_profile
            mcap = p.get("market_cap", 0)
            mcap_str = (
                f"${mcap / 1e9:.1f}B"
                if mcap >= 1e9
                else f"${mcap / 1e6:.0f}M"
                if mcap >= 1e6
                else "N/A"
            )
            profile_text = f"\nCOMPANY: {p.get('name', ticker)} | Sector: {p.get('sector', 'N/A')} | Market Cap: {mcap_str} | Exchange: {p.get('exchange', 'N/A')}\n"

        prompt = f"""You are a senior equity/options analyst. Analyze {ticker} at ${price:.2f} using ALL the data below.
Be concise and actionable. Use 5-8 sentences max.
{profile_text}
TECHNICAL ANALYSIS:
{technical_summary}

FUNDAMENTALS:
{fund_text}

ANALYST CONSENSUS:
{analyst_text}

UPCOMING EARNINGS:
{earnings_text}

NEWS SENTIMENT: {sentiment_label} ({sentiment_score:+.2f})
Recent Headlines:
{news_text}

Provide:
1. CONVICTION (Strong Buy / Buy / Neutral / Sell / Strong Sell) with combined score 0-100
2. KEY INSIGHT — the single most important factor right now
3. RISK — the biggest risk to watch (factor in earnings proximity, analyst disagreement)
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


import json as _json


async def log_bot_message(
    chat_id: int,
    message_text: str,
    command: str = "",
    ticker: str = "",
    direction: str = "outgoing",
    ai_model: str = None,
    input_tokens: int = None,
    output_tokens: int = None,
    cost_usd: float = None,
    polygon_data: dict = None,
    finnhub_data: dict = None,
    technical_data: dict = None,
):
    """Log outgoing (or incoming) bot messages to DB for analysis."""
    try:
        await db.execute(
            """INSERT INTO bot_message_log
               (chat_id, command, ticker, direction, message_text,
                ai_model, input_tokens, output_tokens, cost_usd,
                polygon_data, finnhub_data, technical_data)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)""",
            chat_id,
            command,
            ticker,
            direction,
            message_text[:10000],
            ai_model,
            input_tokens,
            output_tokens,
            cost_usd,
            _json.dumps(polygon_data) if polygon_data else None,
            _json.dumps(finnhub_data) if finnhub_data else None,
            _json.dumps(technical_data) if technical_data else None,
        )
    except Exception as e:
        logger.warning(f"Failed to log bot message: {e}")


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
        "/trade TSLA — Trade now if it passes the full bot pipeline\n"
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


async def _load_current_regime() -> tuple[Regime, float]:
    """Compute current regime from DB SPY bars + cached VIX history."""
    vix_path = Path(__file__).parent.parent / "data" / "vix_history.csv"
    vix_values: list[float] = []

    if vix_path.exists():

        def _read_vix() -> list[float]:
            with open(vix_path) as f:
                return [float(r["close"]) for r in csv.DictReader(f) if r.get("close")]

        vix_values = await asyncio.to_thread(_read_vix)

    vix_current = vix_values[-1] if vix_values else 20.0

    spy = await get_instrument("SPY")
    if not spy:
        return Regime.UNKNOWN, vix_current

    bars = await load_bars(spy["instrument_id"], "SPY")
    if len(bars) < 252:
        return Regime.UNKNOWN, vix_current

    features = compute_technical_features(bars) or {}
    adx = features.get("adx_14", 0.0)
    hurst = features.get("hurst", 0.5)
    closes = [b.close for b in bars[-6:]]
    returns = []
    for i in range(1, len(closes)):
        if closes[i - 1] > 0:
            returns.append((closes[i] - closes[i - 1]) / closes[i - 1])

    if vix_values:
        regime_classifier.seed_vix_history(vix_values[-252:])

    try:
        regime = await regime_classifier.classify(
            adx=adx,
            hurst=hurst,
            vix=vix_current,
            spy_daily_returns=returns,
        )
        return regime, vix_current
    except Exception as exc:
        logger.warning(f"Regime classification failed in /trade: {exc}")
        return Regime.UNKNOWN, vix_current


async def _build_trade_risk_state() -> RiskState:
    """Rebuild enough risk state for a one-off /trade decision."""
    await pdt_counter.load_state()
    await drawdown_tracker.load_from_db()

    account = await active_broker.get_account()
    drawdown_tracker.update(account.equity)

    positions = await active_broker.get_positions()
    return RiskState(
        account_value=account.equity,
        account_peak=drawdown_tracker.account_peak,
        drawdown_pct=drawdown_tracker.current_drawdown_pct,
        day_trade_count=pdt_counter.day_trade_count,
        swing_only_mode=pdt_counter.swing_only_mode,
        open_positions=len(positions),
    )


async def _enrich_trade_candidate(ticker: str, price: float) -> dict:
    """Fetch the same external enrichment the main bot uses."""
    try:
        news_task = polygon.get_news(ticker, limit=5)
        sentiment_task = polygon.get_sentiment_score(ticker)
        analyst_task = finnhub.get_analyst_consensus(ticker)
        earnings_task = finnhub.get_earnings_calendar(ticker)

        news, sentiment, analyst, earnings = await asyncio.gather(
            news_task,
            sentiment_task,
            analyst_task,
            earnings_task,
            return_exceptions=True,
        )

        headlines = (
            [a.get("title", "") for a in news if isinstance(a, dict)]
            if not isinstance(news, Exception)
            else []
        )
        return {
            "ticker": ticker,
            "price": price,
            "news_headlines": headlines[:10],
            "sentiment_score": float(sentiment) if not isinstance(sentiment, Exception) else 0.0,
            "analyst_consensus": analyst if isinstance(analyst, dict) else {},
            "earnings_calendar": earnings if isinstance(earnings, list) else [],
        }
    except Exception as exc:
        logger.warning(f"Trade enrichment failed for {ticker}: {exc}")
        return {
            "ticker": ticker,
            "price": price,
            "news_headlines": [],
            "sentiment_score": 0.0,
            "analyst_consensus": {},
            "earnings_calendar": [],
        }


async def _evaluate_trade_request(ticker: str) -> dict:
    """Run the full trading pipeline for one ticker and optionally execute it."""
    if settings.trade_mode != "stocks":
        return {
            "ok": False,
            "stage": "mode",
            "reason": f"/trade currently supports stocks mode only (trade_mode={settings.trade_mode})",
        }

    if settings.mode != "paper":
        return {
            "ok": False,
            "stage": "mode",
            "reason": f"/trade is blocked outside paper mode (mode={settings.mode})",
        }

    if not market_clock.is_tradeable():
        return {
            "ok": False,
            "stage": "clock",
            "reason": "Market is not in a tradeable window right now",
        }

    inst = await get_instrument(ticker)
    if not inst:
        return {
            "ok": False,
            "stage": "universe",
            "reason": f"{ticker} is not in the DB universe yet. Use /add {ticker} first.",
        }

    if not active_broker.is_connected:
        connected = await active_broker.connect()
        if not connected:
            return {
                "ok": False,
                "stage": "broker",
                "reason": f"Could not connect to broker ({active_broker.__class__.__name__})",
            }

    bars = await load_bars(inst["instrument_id"], ticker)
    if len(bars) < 252:
        return {
            "ok": False,
            "stage": "bars",
            "reason": f"{ticker} only has {len(bars)} bars in DB (need 252+)",
        }

    snapshots = await active_broker.get_snapshots([ticker])
    snapshot = snapshots.get(ticker)
    price = snapshot.last if snapshot and snapshot.last and snapshot.last > 0 else bars[-1].close
    if not price or price <= 0:
        return {
            "ok": False,
            "stage": "price",
            "reason": f"Could not get a usable live price for {ticker}",
        }

    features = compute_technical_features(bars)
    if not features:
        return {
            "ok": False,
            "stage": "features",
            "reason": f"Could not compute technical features for {ticker}",
        }

    stage2_pass, stage2_fail = check_stage2(bars)
    stage4_pass, stage4_fail = check_stage4(bars)
    if stage2_pass:
        direction = Direction.LONG
        option_type = OptionType.CALL
    elif stage4_pass:
        direction = Direction.SHORT
        option_type = OptionType.PUT
    else:
        fail_reason = (
            "; ".join(stage2_fail[:1] + stage4_fail[:1]) or "failed Minervini Stage 2 and Stage 4"
        )
        return {"ok": False, "stage": "minervini", "reason": fail_reason}

    current_regime, vix = await _load_current_regime()
    risk_state = await _build_trade_risk_state()
    enrichment = await _enrich_trade_candidate(ticker, price)

    _sector_rows = await db.fetch("SELECT ticker, gics_sector FROM instruments")
    _sector_map = {r["ticker"]: (r["gics_sector"] or "") for r in _sector_rows}
    broker_positions = await active_broker.get_positions()
    open_positions = [
        OpenPosition(
            ticker=p.symbol, gics_sector=_sector_map.get(p.symbol, ""), beta=1.0, contracts=1
        )
        for p in broker_positions
    ]
    portfolio_constructor.update_held_tickers({p.symbol for p in broker_positions})
    portfolio_risk.update_positions(
        [
            OpenPosition(
                ticker=p.symbol,
                gics_sector=_sector_map.get(p.symbol, ""),
                beta=1.0,
                contracts=1,
            )
            for p in broker_positions
        ]
    )

    sig = Signal(
        instrument_id=inst["instrument_id"],
        ticker=ticker,
        direction=direction,
        option_type=option_type,
        strike=round(price),
        expiry=None,
        dte=21,
        ml_confidence=0.65,
        confirming_indicators=[
            k
            for k, v in features.items()
            if k in ("rsi_14", "macd_histogram", "adx_14", "volume_surge") and v is not None
        ],
        expected_return=features.get("atr_14", 0.0) * 2 if features.get("atr_14") else None,
        risk_score=0.5,
        execution_cost=0.02,
        alpha_score=0.0,
        regime=current_regime,
        fingerprint={
            "stage2": stage2_pass,
            "stage4": stage4_pass,
            "gics_sector": _sector_map.get(ticker, ""),
            "beta": 1.0,
        },
        signal_time=datetime.now(UTC),
    )

    gate_result = await signal_gate.evaluate(sig, bars, risk_state, open_positions)
    if not gate_result.passed:
        return {
            "ok": False,
            "stage": "signal_gate",
            "reason": gate_result.reason,
            "details": gate_result.checks_failed,
        }

    verdict = await ai_verdict.evaluate(
        ticker=ticker,
        price=price,
        technicals=features,
        fundamentals=enrichment.get("analyst_consensus", {}),
        news_headlines=enrichment.get("news_headlines", []),
        sentiment_score=enrichment.get("sentiment_score", 0.0),
        analyst_consensus=enrichment.get("analyst_consensus", {}),
        earnings_calendar=enrichment.get("earnings_calendar", []),
        regime=current_regime.name if current_regime else "UNKNOWN",
        signal_gate_checks=gate_result.checks_passed,
    )
    if verdict.conviction < settings.ai_verdict.min_conviction:
        return {
            "ok": False,
            "stage": "ai_verdict",
            "reason": f"AI rejected {ticker}: conviction {verdict.conviction}% < {settings.ai_verdict.min_conviction}%",
            "details": [verdict.reasoning or verdict.key_risk or "no reasoning returned"],
        }

    sig.ml_confidence = verdict.conviction / 100.0

    macro_result = await macro_filter.check(current_regime, vix, ticker)
    if not macro_result.allowed:
        return {"ok": False, "stage": "macro_filter", "reason": macro_result.reason}

    account_value = (await active_broker.get_account()).equity
    allocations = await portfolio_constructor.construct([(sig, verdict)], risk_state, account_value)
    if not allocations:
        return {
            "ok": False,
            "stage": "allocation",
            "reason": f"{ticker} passed checks but did not receive a portfolio allocation",
        }

    allocation = allocations[0]
    risk_budget = allocation.allocated_risk_budget * macro_result.size_multiplier
    if risk_budget <= 0:
        return {
            "ok": False,
            "stage": "allocation",
            "reason": f"{ticker} risk budget became zero after macro sizing",
        }

    stop_distance = price * 0.05
    shares = max(1, int(risk_budget / stop_distance))
    max_shares = int((account_value * 0.10) / price)
    shares = min(shares, max_shares)
    if shares <= 0:
        return {
            "ok": False,
            "stage": "sizing",
            "reason": f"{ticker} position sizing resolved to 0 shares",
        }

    order_result = await order_manager.execute_stock_entry(
        signal=sig, shares=shares, current_price=price
    )
    if not order_result.success:
        return {
            "ok": False,
            "stage": "execution",
            "reason": f"Order not filled: {order_result.reason}",
            "order_result": order_result,
        }

    return {
        "ok": True,
        "ticker": ticker,
        "signal": sig,
        "price": price,
        "shares": shares,
        "trade_id": order_result.trade_id,
        "fill_price": order_result.fill_price,
        "allocation": allocation,
        "verdict": verdict,
        "macro_result": macro_result,
    }


async def cmd_analyze(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Analyze a single ticker: Minervini filter + technical features."""
    if not auth_check(update):
        return

    if not context.args:
        await update.message.reply_text("Usage: /analyze TSLA")
        return

    ticker = context.args[0].upper()
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"Analyzing {ticker}...")

    # Log incoming command
    await log_bot_message(
        chat_id, f"/analyze {ticker}", command="/analyze", ticker=ticker, direction="incoming"
    )

    # Try DB first, fall back to yfinance for any ticker
    live_fetch = False
    inst = await get_instrument(ticker)
    if inst:
        bars = await load_bars(inst["instrument_id"], ticker)
    else:
        bars = []

    if len(bars) < 252:
        await update.message.reply_text(
            f"{ticker} not in DB or insufficient data. Fetching from yfinance..."
        )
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
            lines.append(
                f"  Hurst: {hurst:.3f} ({'trending' if hurst > 0.55 else 'mean-rev' if hurst < 0.45 else 'random'})"
            )
            lines.append(f"  BB %B: {bb_pct:.2f}")
            lines.append(f"  Vol surge: {vol_surge:.1f}x")
            lines.append(f"  EMA alignment: {ema_align:.2f}")

            lines.append("")

            # Suggested action
            if s2_pass and macd > macd_sig and rsi < 70:
                lines.append("<b>Suggestion: CALL candidate</b>")
                atm = round(price / 5) * 5
                lines.append(f"  Strikes: ATM {atm} | OTM {atm + 5}")
                lines.append("  DTE: 14-30 days")
            elif s4_pass and macd < macd_sig and rsi > 30:
                lines.append("<b>Suggestion: PUT candidate</b>")
                atm = round(price / 5) * 5
                lines.append(f"  Strikes: ATM {atm} | OTM {atm - 5}")
                lines.append("  DTE: 14-30 days")
            else:
                lines.append("<b>No clear setup — watch only</b>")

        source = "live yfinance data" if live_fetch else "daily close from DB"
        lines.append(f"\n<i>Based on {source}, not real-time</i>")
        technical_msg = "\n".join(lines)
        await update.message.reply_text(technical_msg, parse_mode="HTML")

        # Log technical analysis reply
        await log_bot_message(
            chat_id,
            technical_msg,
            command="/analyze",
            ticker=ticker,
            technical_data=features if features else None,
        )

        # ---- AI-Powered Analysis ----
        if settings.anthropic.enabled and settings.anthropic.api_key:
            ok, spent, limit = await check_daily_budget()
            if not ok:
                await update.message.reply_text(
                    f"⚠️ Daily AI budget reached (${spent:.2f}/${limit:.2f}). Resets at midnight."
                )
            else:
                await update.message.reply_text(
                    f"🤖 Running AI analysis... (${spent:.2f}/${limit:.2f} today)"
                )

                # Gather all data in parallel
                technical_summary = "\n".join(lines[1:])  # skip title line

                fundamentals = fetch_fundamentals(ticker)

                # Fetch Polygon + Finnhub data in parallel
                async def _fetch_polygon():
                    try:
                        articles = await polygon.get_news(ticker, limit=5)
                        headlines = [a.get("title", "") for a in articles if a.get("title")]
                        score = await polygon.get_sentiment_score(ticker)
                        return headlines, score
                    except Exception:
                        return [], 0.0

                async def _fetch_finnhub():
                    result = {"analyst": {}, "earnings": [], "profile": {}}
                    try:
                        if settings.finnhub.api_key:
                            a, e, p = await asyncio.gather(
                                finnhub.get_analyst_consensus(ticker),
                                finnhub.get_earnings_calendar(ticker),
                                finnhub.get_company_profile(ticker),
                            )
                            result["analyst"] = a
                            result["earnings"] = e
                            result["profile"] = p
                    except Exception:
                        pass
                    return result

                (news_headlines, sentiment_score), finnhub_data = await asyncio.gather(
                    _fetch_polygon(), _fetch_finnhub()
                )

                # Run AI synthesis
                ai_result = await ai_analyze(
                    ticker=ticker,
                    price=price,
                    technical_summary=technical_summary,
                    fundamentals=fundamentals,
                    news_headlines=news_headlines,
                    sentiment_score=sentiment_score,
                    analyst_consensus=finnhub_data["analyst"],
                    earnings_calendar=finnhub_data["earnings"],
                    company_profile=finnhub_data["profile"],
                )

                ai_lines = [
                    f"<b>🤖 AI Agent Analysis: {esc(ticker)}</b>",
                    "",
                    esc(ai_result),
                ]
                ai_msg_text = f"🤖 AI Agent Analysis: {ticker}\n\n{ai_result}"
                try:
                    await update.message.reply_text("\n".join(ai_lines), parse_mode="HTML")
                except Exception:
                    # Fallback to plain text if HTML parsing fails
                    await update.message.reply_text(ai_msg_text)

                # Log AI analysis with all enrichment data
                await log_bot_message(
                    chat_id,
                    ai_msg_text,
                    command="/analyze_ai",
                    ticker=ticker,
                    ai_model=settings.anthropic.model,
                    polygon_data={
                        "news_headlines": news_headlines,
                        "sentiment_score": sentiment_score,
                    },
                    finnhub_data=finnhub_data,
                )

    except Exception as e:
        logger.exception(f"Error analyzing {ticker}")
        await update.message.reply_text(f"Error analyzing {ticker}: {esc(str(e))}")


async def cmd_trade(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Trade a single ticker if it passes the full live pipeline."""
    if not auth_check(update):
        return

    if not context.args:
        await update.message.reply_text("Usage: /trade TSLA")
        return

    ticker = context.args[0].upper()
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"Running full trade check for {ticker}...")
    await log_bot_message(
        chat_id, f"/trade {ticker}", command="/trade", ticker=ticker, direction="incoming"
    )

    try:
        result = await _evaluate_trade_request(ticker)
        if result.get("ok"):
            allocation = result["allocation"]
            verdict = result["verdict"]
            signal = result["signal"]
            msg = (
                f"<b>✅ Trade Executed: {esc(ticker)}</b>\n\n"
                f"Direction: {esc(signal.direction.name)} STOCK\n"
                f"Shares: {result['shares']}\n"
                f"Entry est: ${result['price']:.2f}\n"
                f"Fill: ${result['fill_price']:.2f}\n"
                f"Trade ID: {result['trade_id']}\n"
                f"AI Conviction: {verdict.conviction}%\n"
                f"Risk Budget: ${allocation.allocated_risk_budget:.2f}\n"
                f"Allocation: {esc(allocation.reason)}\n"
                f"Macro: {esc(result['macro_result'].reason)}"
            )
            await update.message.reply_text(msg, parse_mode="HTML")
            await log_bot_message(chat_id, msg, command="/trade", ticker=ticker)
            return

        details = result.get("details") or []
        detail_text = ""
        if details:
            detail_text = "\n" + "\n".join(f"  - {esc(str(item))}" for item in details[:3])
        msg = (
            f"<b>⛔ Not Trading: {esc(ticker)}</b>\n\n"
            f"Stage: {esc(result.get('stage', 'unknown'))}\n"
            f"Reason: {esc(result.get('reason', 'blocked'))}"
            f"{detail_text}"
        )
        await update.message.reply_text(msg, parse_mode="HTML")
        await log_bot_message(chat_id, msg, command="/trade", ticker=ticker)
    except Exception as e:
        logger.exception(f"Error trading {ticker}")
        await update.message.reply_text(f"Error trading {ticker}: {esc(str(e))}")


async def cmd_deep(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Run deep AI research agent on a ticker."""
    if not auth_check(update):
        return

    if not context.args:
        await update.message.reply_text("Usage: /deep TSLA")
        return

    ticker = context.args[0].upper()
    chat_id = update.effective_chat.id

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

    # Log incoming command
    await log_bot_message(
        chat_id, f"/deep {ticker}", command="/deep", ticker=ticker, direction="incoming"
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

        result = await asyncio.to_thread(run_deep_agent, ticker, progress_callback, loop)

        # Send the result, splitting if needed
        chunks = split_message(result)
        for i, chunk in enumerate(chunks):
            header = f"<b>🔬 Deep Research: {esc(ticker)}</b>\n\n" if i == 0 else ""
            try:
                await update.message.reply_text(f"{header}{esc(chunk)}", parse_mode="HTML")
            except Exception:
                await update.message.reply_text(
                    f"{'Deep Research: ' + ticker + chr(10) + chr(10) if i == 0 else ''}{chunk}"
                )

        # Log deep analysis result
        await log_bot_message(
            chat_id,
            result,
            command="/deep",
            ticker=ticker,
            ai_model=settings.anthropic.model,
        )

    except Exception as e:
        logger.exception(f"Error in deep analysis of {ticker}")
        await update.message.reply_text(f"Deep analysis error: {esc(str(e))}")


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Run full opportunity scan."""
    if not auth_check(update):
        return

    await update.message.reply_text("🔍 Running full scan...")

    instruments = await db.fetch("SELECT instrument_id, ticker FROM instruments ORDER BY ticker")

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
                score = sum(
                    [
                        1 if 50 < rsi < 70 else 0,
                        1 if macd > macd_sig else 0,
                        1 if adx > 25 else 0,
                    ]
                )
                bullish.append((ticker, price, score))

            s4, _ = check_stage4(bars)
            if s4:
                score = sum(
                    [
                        1 if 30 < rsi < 50 else 0,
                        1 if macd < macd_sig else 0,
                        1 if adx > 25 else 0,
                    ]
                )
                bearish.append((ticker, price, score))
        except Exception:
            continue

    bullish.sort(key=lambda x: x[2], reverse=True)
    bearish.sort(key=lambda x: x[2], reverse=True)

    lines = ["<b>📊 Scan Results</b>", ""]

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

        def _read_vix_rows() -> list[dict]:
            with open(vix_path) as f:
                return list(csv.DictReader(f))

        rows = await asyncio.to_thread(_read_vix_rows)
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

                def _read_vix_for_regime() -> list[float]:
                    with open(vix_path_obj) as f:
                        return [float(r["close"]) for r in csv.DictReader(f) if r.get("close")]

                vix_values = await asyncio.to_thread(_read_vix_for_regime)
                regime_classifier.seed_vix_history(vix_values[-252:])

                adx = features.get("adx_14", 0)
                hurst = features.get("hurst", 0.5)
                closes = [b.close for b in bars[-6:]]
                returns = [
                    (closes[i] - closes[i - 1]) / closes[i - 1] for i in range(1, len(closes))
                ]

                result = await regime_classifier.classify(
                    adx=adx,
                    hurst=hurst,
                    vix=float(vix_current),
                    spy_daily_returns=returns,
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
    latest = (
        latest_bar["latest"].strftime("%Y-%m-%d") if latest_bar and latest_bar["latest"] else "N/A"
    )

    lines = [
        "<b>🤖 System Status</b>",
        "",
        f"Instruments: {instrument_count}",
        f"Total bars: {bar_count:,}",
        f"Feature vectors: {feature_count}",
        f"Latest bar date: {latest}",
        "IBKR: ❌ Waiting for Pro activation",
        "Mode: Paper trading",
        "",
        f"<i>Updated: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}</i>",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_watchlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show all tickers currently in Stage 2 or Stage 4."""
    if not auth_check(update):
        return

    await update.message.reply_text("📋 Building watchlist...")

    instruments = await db.fetch("SELECT instrument_id, ticker FROM instruments ORDER BY ticker")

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
            ticker,
            ticker,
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
                    iid,
                    ticker,
                    bar.bar_time,
                    bar.open,
                    bar.high,
                    bar.low,
                    bar.close,
                    bar.volume,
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
                    iid,
                    json.dumps(features),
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
        "<b>💰 AI Spend Today</b>",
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


# ================================================================
# Review Agent Commands
# ================================================================

_DEFAULT_REVIEW_AGENT_ROOT = (
    Path(__file__).parent.parent.parent / "review_agent--2026" / "review_agent--2026"
)
_REVIEW_AGENT_ROOT = Path(
    str(getattr(settings.telegram, "review_agent_root", None) or _DEFAULT_REVIEW_AGENT_ROOT)
).expanduser()


def _latest_report_date() -> str | None:
    report_root = _REVIEW_AGENT_ROOT / "reports"
    date_dirs = sorted(report_root.glob("20*"), reverse=True)
    return date_dirs[0].name if date_dirs else None


async def cmd_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send the latest daily strategy report to Telegram."""
    if not auth_check(update):
        return

    date = _latest_report_date()
    if not date:
        await update.message.reply_text("No reports found.")
        return

    report_path = _REVIEW_AGENT_ROOT / "reports" / date / "daily_strategy_report.md"
    if not report_path.exists():
        await update.message.reply_text(f"Report for {date} not found.")
        return

    import html as _html

    report_md = report_path.read_text()
    section_icons = {
        "Summary": "📊",
        "Biggest Mistake": "🔴",
        "Missed Opportunity": "🟡",
        "Recommendation": "💡",
        "Risk": "⚠️",
        "Exit Quality": "📈",
    }
    lines = report_md.splitlines()
    out = [f"📊 <b>Daily Review — {date}</b>\n"]
    current_section = None
    for line in lines:
        if line.startswith("## "):
            current_section = line[3:].strip()
            icon = section_icons.get(current_section, "•")
            out.append(f"\n{icon} <b>{_html.escape(current_section)}</b>")
        elif line.startswith("# "):
            pass
        elif line.startswith("- "):
            out.append(f"  • {_html.escape(line[2:])}")
        elif line.startswith("**") and current_section == "Exit Quality":
            out.append(_html.escape(line))
        elif line.strip():
            if current_section in ("Recommendation", "Risk"):
                out.append(f"<i>{_html.escape(line)}</i>")
            else:
                out.append(_html.escape(line))

    text = "\n".join(out)
    if len(text) > 4000:
        text = text[:4000].rsplit("\n", 1)[0] + "\n…"

    await update.message.reply_text(text, parse_mode="HTML")


async def cmd_gates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show rolling gate performance summary."""
    if not auth_check(update):
        return

    import sys as _sys

    _sys.path.insert(0, str(_REVIEW_AGENT_ROOT / "src"))
    try:
        from strategy_lab.rolling_context import format_for_prompt, load_rolling_context

        ctx = load_rolling_context(_REVIEW_AGENT_ROOT / "reports")
        text = format_for_prompt(ctx)
        if len(text) > 4000:
            text = text[:4000].rsplit("\n", 1)[0] + "\n…"
        await update.message.reply_text(f"<pre>{text}</pre>", parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Error loading gate history: {e}")


async def cmd_expectancy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show rolling expectancy trend across all available days."""
    if not auth_check(update):
        return

    import sys as _sys

    _sys.path.insert(0, str(_REVIEW_AGENT_ROOT / "src"))
    try:
        from strategy_lab.rolling_context import load_rolling_context

        ctx = load_rolling_context(_REVIEW_AGENT_ROOT / "reports", lookback=30)
        history = ctx.get("daily_trend", [])

        if not history:
            await update.message.reply_text("No history available yet.")
            return

        import html as _html

        lines = ["📈 <b>Expectancy Trend</b>\n"]
        for d in history:
            n = d["sample_size"]
            er = d["expectancy_r"]
            trades = d["trades"]
            conf = "🟢" if n >= 15 else ("🟡" if n >= 5 else "🔴")
            lines.append(
                f"{conf} <b>{_html.escape(d['date'])}</b>: "
                f"{er:+.2f}R (n={trades}), win={d['win_rate']:.0%}, miss={d['miss_rate']:.0%}"
            )

        total = sum(d["trades"] for d in history)
        lines.append(f"\n<i>Total trades in window: {total}. 🔴=n&lt;5, 🟡=n&lt;15, 🟢=n≥15</i>")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")


async def cmd_approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Approve a gate proposal by ID: /approve <proposal-id>"""
    if ALLOWED_CHAT_ID is None:
        await update.message.reply_text("⛔ /approve requires TELEGRAM_CHAT_ID to be configured.")
        return
    if not auth_check(update):
        return

    import sys as _sys

    _sys.path.insert(0, str(_REVIEW_AGENT_ROOT / "src"))
    try:
        from strategy_lab.gate_proposals import load_proposals, save_proposals
    except ImportError:
        await update.message.reply_text("⚠️ review_agent module not available in this environment.")
        return

    args = context.args
    if not args:
        await update.message.reply_text("Usage: /approve <proposal-id>")
        return

    proposal_id = args[0]
    proposals = load_proposals(_REVIEW_AGENT_ROOT / "reports")
    found = False
    for p in proposals:
        if p.get("id") == proposal_id and p.get("status") == "pending":
            p["status"] = "approved"
            found = True
            break

    if not found:
        await update.message.reply_text(f"Proposal '{proposal_id}' not found or already actioned.")
        return

    save_proposals(_REVIEW_AGENT_ROOT / "reports", proposals)
    p = next(p for p in proposals if p["id"] == proposal_id)
    import html as _html

    await update.message.reply_text(
        f"✅ Approved: <code>{_html.escape(p['config_field'])}</code> "
        f"{p['current_value']} → <b>{p['recommended_value']}</b>\n"
        f"<i>Apply this change manually in the trading bot config.</i>",
        parse_mode="HTML",
    )


async def cmd_dismiss(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Dismiss a gate proposal by ID: /dismiss <proposal-id>"""
    if ALLOWED_CHAT_ID is None:
        await update.message.reply_text("⛔ /dismiss requires TELEGRAM_CHAT_ID to be configured.")
        return
    if not auth_check(update):
        return

    import sys as _sys

    _sys.path.insert(0, str(_REVIEW_AGENT_ROOT / "src"))
    try:
        from strategy_lab.gate_proposals import load_proposals, save_proposals
    except ImportError:
        await update.message.reply_text("⚠️ review_agent module not available in this environment.")
        return

    args = context.args
    if not args:
        await update.message.reply_text("Usage: /dismiss <proposal-id>")
        return

    proposal_id = args[0]
    proposals = load_proposals(_REVIEW_AGENT_ROOT / "reports")
    found = False
    for p in proposals:
        if p.get("id") == proposal_id and p.get("status") == "pending":
            p["status"] = "dismissed"
            found = True
            break

    if not found:
        await update.message.reply_text(f"Proposal '{proposal_id}' not found or already actioned.")
        return

    save_proposals(_REVIEW_AGENT_ROOT / "reports", proposals)
    await update.message.reply_text(f"❌ Dismissed proposal {proposal_id}.")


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
        f"Chat ID: {chat_id} ✅\n" "I respond to commands only. Try /help"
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
        Application.builder().token(token).post_init(post_init).post_shutdown(post_shutdown).build()
    )

    # Register command handlers
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("start", cmd_help))
    app.add_handler(CommandHandler("analyze", cmd_analyze))
    app.add_handler(CommandHandler("trade", cmd_trade))
    app.add_handler(CommandHandler("deep", cmd_deep))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("regime", cmd_regime))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("watchlist", cmd_watchlist))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("spend", cmd_spend))
    # Review agent commands
    app.add_handler(CommandHandler("review", cmd_review))
    app.add_handler(CommandHandler("gates", cmd_gates))
    app.add_handler(CommandHandler("expectancy", cmd_expectancy))
    app.add_handler(CommandHandler("approve", cmd_approve))
    app.add_handler(CommandHandler("dismiss", cmd_dismiss))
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
