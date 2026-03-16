#!/usr/bin/env python3
"""
Option opportunity scanner — runs without IBKR.

Scans all tickers with backfilled daily bars, runs Minervini filter +
technical features, and sends potential trade setups to Telegram.

Usage:
    python scripts/scan_opportunities.py
"""

import asyncio
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import settings
from core.models import Bar, Timeframe
from db.connection import db
from features.technical import compute_technical_features
from strategy.minervini_filter import check_stage2, check_stage4

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Telegram config
TG_TOKEN = settings.telegram.bot_token
TG_CHAT = settings.telegram.chat_id


def send_telegram(text: str) -> bool:
    """Send a message via Telegram bot."""
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={
                "chat_id": TG_CHAT,
                "text": text,
                "parse_mode": "HTML",
            },
            timeout=10,
        )
        return resp.status_code == 200
    except Exception as e:
        logger.error(f"Telegram send failed: {e}")
        return False


async def load_bars(instrument_id: int, ticker: str) -> list[Bar]:
    """Load daily bars from DB for a given instrument."""
    rows = await db.fetch(
        """
        SELECT bar_time, open, high, low, close, volume
        FROM bars
        WHERE instrument_id = $1 AND timeframe = '1d'
        ORDER BY bar_time ASC
        """,
        instrument_id,
    )
    import math
    bars = []
    for row in rows:
        try:
            o, h, l, c = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
            v = row["volume"]
            # Skip rows with NaN prices
            if any(math.isnan(x) for x in (o, h, l, c)):
                continue
            vol = int(v) if v is not None and not math.isnan(v) else 0
            bars.append(Bar(
                instrument_id=instrument_id,
                ticker=ticker,
                timeframe=Timeframe.D1,
                bar_time=row["bar_time"],
                open=o, high=h, low=l, close=c, volume=vol,
            ))
        except (ValueError, TypeError):
            continue
    return bars


def estimate_option_strikes(price: float, direction: str) -> dict:
    """
    Estimate ATM/OTM option strikes and target DTE.

    Without IBKR we can't get live chains, but we can estimate
    reasonable strikes based on current price.
    """
    # Round to nearest $5 for strikes
    atm = round(price / 5) * 5

    if direction == "CALL":
        strikes = {
            "ATM": atm,
            "Slightly OTM": atm + 5,
            "OTM": atm + 10,
        }
    else:
        strikes = {
            "ATM": atm,
            "Slightly OTM": atm - 5,
            "OTM": atm - 10,
        }

    return strikes


async def scan():
    """Main scan: check all tickers for Stage 2/4 setups."""
    await db.init()

    # Get all instruments
    instruments = await db.fetch(
        "SELECT instrument_id, ticker FROM instruments ORDER BY ticker"
    )

    logger.info(f"Scanning {len(instruments)} tickers...")

    bullish_setups = []
    bearish_setups = []
    scan_errors = []

    for inst in instruments:
        ticker = inst["ticker"]
        instrument_id = inst["instrument_id"]

        try:
            bars = await load_bars(instrument_id, ticker)
            if len(bars) < 252:
                continue

            price = bars[-1].close

            # Run technical features
            features = compute_technical_features(bars)
            if not features:
                continue

            rsi = features.get("rsi_14", 50)
            macd = features.get("macd", 0)
            macd_signal = features.get("macd_signal", 0)
            adx = features.get("adx_14", 0)
            bb_pct = features.get("bb_pct_b", 0.5)
            vol_surge = features.get("volume_surge", 1.0)

            # Check Stage 2 (bullish)
            s2_pass, s2_reasons = check_stage2(bars)
            if s2_pass:
                # Score the setup (higher = better)
                score = 0
                signals = []

                if rsi > 50 and rsi < 70:
                    score += 1
                    signals.append(f"RSI={rsi:.0f}")
                if macd > macd_signal:
                    score += 1
                    signals.append("MACD bullish cross")
                if adx > 25:
                    score += 1
                    signals.append(f"ADX={adx:.0f} (trending)")
                if vol_surge > 1.5:
                    score += 1
                    signals.append(f"Vol surge {vol_surge:.1f}x")
                if bb_pct > 0.5:
                    score += 0.5
                    signals.append(f"BB%={bb_pct:.2f}")

                strikes = estimate_option_strikes(price, "CALL")
                bullish_setups.append({
                    "ticker": ticker,
                    "price": price,
                    "score": score,
                    "signals": signals,
                    "strikes": strikes,
                    "rsi": rsi,
                    "adx": adx,
                    "macd_bullish": macd > macd_signal,
                })

            # Check Stage 4 (bearish)
            s4_pass, s4_reasons = check_stage4(bars)
            if s4_pass:
                score = 0
                signals = []

                if rsi < 50 and rsi > 30:
                    score += 1
                    signals.append(f"RSI={rsi:.0f}")
                if macd < macd_signal:
                    score += 1
                    signals.append("MACD bearish cross")
                if adx > 25:
                    score += 1
                    signals.append(f"ADX={adx:.0f} (trending)")
                if vol_surge > 1.5:
                    score += 1
                    signals.append(f"Vol surge {vol_surge:.1f}x")
                if bb_pct < 0.5:
                    score += 0.5
                    signals.append(f"BB%={bb_pct:.2f}")

                strikes = estimate_option_strikes(price, "PUT")
                bearish_setups.append({
                    "ticker": ticker,
                    "price": price,
                    "score": score,
                    "signals": signals,
                    "strikes": strikes,
                    "rsi": rsi,
                    "adx": adx,
                })

        except Exception as e:
            scan_errors.append(f"{ticker}: {e}")
            logger.error(f"Error scanning {ticker}: {e}")

    # Sort by score (best first)
    bullish_setups.sort(key=lambda x: x["score"], reverse=True)
    bearish_setups.sort(key=lambda x: x["score"], reverse=True)

    # Build Telegram message
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"<b>📊 Option Opportunity Scan</b>", f"<i>{now}</i>", ""]

    # Top 5 bullish
    if bullish_setups:
        lines.append(f"<b>🟢 BULLISH (Stage 2) — {len(bullish_setups)} tickers</b>")
        for setup in bullish_setups[:5]:
            t = setup["ticker"]
            p = setup["price"]
            s = setup["score"]
            sigs = ", ".join(setup["signals"]) if setup["signals"] else "trend only"
            strikes = setup["strikes"]
            lines.append(
                f"\n<b>${t}</b> @ ${p:.2f}  (score: {s:.1f})"
            )
            lines.append(f"  Signals: {sigs}")
            lines.append(
                f"  CALL strikes: ATM ${strikes['ATM']:.0f} | "
                f"OTM ${strikes['Slightly OTM']:.0f} / ${strikes['OTM']:.0f}"
            )
            lines.append(f"  DTE target: 14-30 days")
    else:
        lines.append("<b>🟢 BULLISH:</b> No Stage 2 setups found")

    lines.append("")

    # Top 5 bearish
    if bearish_setups:
        lines.append(f"<b>🔴 BEARISH (Stage 4) — {len(bearish_setups)} tickers</b>")
        for setup in bearish_setups[:5]:
            t = setup["ticker"]
            p = setup["price"]
            s = setup["score"]
            sigs = ", ".join(setup["signals"]) if setup["signals"] else "trend only"
            strikes = setup["strikes"]
            lines.append(
                f"\n<b>${t}</b> @ ${p:.2f}  (score: {s:.1f})"
            )
            lines.append(f"  Signals: {sigs}")
            lines.append(
                f"  PUT strikes: ATM ${strikes['ATM']:.0f} | "
                f"OTM ${strikes['Slightly OTM']:.0f} / ${strikes['OTM']:.0f}"
            )
            lines.append(f"  DTE target: 14-30 days")
    else:
        lines.append("<b>🔴 BEARISH:</b> No Stage 4 setups found")

    lines.append("")
    lines.append(
        f"<i>Scanned {len(instruments)} tickers | "
        f"{len(bullish_setups)} bullish | {len(bearish_setups)} bearish | "
        f"{len(scan_errors)} errors</i>"
    )
    lines.append("<i>⚠️ Estimated strikes — verify with live chain when IBKR active</i>")

    message = "\n".join(lines)

    # Print to console
    print(message.replace("<b>", "").replace("</b>", "").replace("<i>", "").replace("</i>", ""))
    print()

    # Send to Telegram
    if TG_TOKEN and TG_CHAT:
        ok = send_telegram(message)
        if ok:
            logger.info("✓ Scan results sent to Telegram")
        else:
            logger.error("✗ Failed to send to Telegram")
    else:
        logger.warning("Telegram not configured — results printed to console only")

    await db.close()


if __name__ == "__main__":
    asyncio.run(scan())
