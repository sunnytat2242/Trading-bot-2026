"""
Synthetic data generators for integration tests.

Produces deterministic, realistic market data for testing
the full trading bot workflow without IBKR or live feeds.
"""

from __future__ import annotations

import math
import random
from datetime import datetime, date, timedelta, timezone
from typing import Optional

from core.models import Bar, OptionQuote, Timeframe, OptionType


def generate_bars(
    instrument_id: int = 1,
    ticker: str = "AAPL",
    n: int = 250,
    base_price: float = 200.0,
    seed: int = 42,
) -> list[Bar]:
    """
    Generate N synthetic OHLCV bars with realistic price movement.

    Uses a random walk with slight upward drift and mean reversion.
    Deterministic via seed for reproducible tests.
    """
    rng = random.Random(seed)
    bars = []
    price = base_price
    # Start on a known trading day (Friday Jan 2, 2026 — 9:30 AM ET)
    bar_time = datetime(2026, 1, 2, 14, 30, tzinfo=timezone.utc)

    for i in range(n):
        # Advance one trading day for each bar after the first
        if i > 0:
            bar_time += timedelta(days=1)
            while bar_time.weekday() >= 5:
                bar_time += timedelta(days=1)

        # Random walk with slight upward drift + mean reversion
        drift = 0.0002  # slight bullish bias
        mean_rev = (base_price - price) / base_price * 0.01
        daily_return = drift + mean_rev + rng.gauss(0, 0.015)

        open_price = price
        close_price = price * (1 + daily_return)

        # Intraday range
        range_pct = abs(daily_return) + rng.uniform(0.002, 0.012)
        if close_price >= open_price:
            high = max(open_price, close_price) * (1 + rng.uniform(0, range_pct / 2))
            low = min(open_price, close_price) * (1 - rng.uniform(0, range_pct / 3))
        else:
            high = max(open_price, close_price) * (1 + rng.uniform(0, range_pct / 3))
            low = min(open_price, close_price) * (1 - rng.uniform(0, range_pct / 2))

        volume = int(rng.gauss(5_000_000, 1_500_000))
        volume = max(100_000, volume)

        # Approximate VWAP
        vwap = (high + low + close_price) / 3

        bars.append(Bar(
            instrument_id=instrument_id,
            ticker=ticker,
            timeframe=Timeframe.D1,
            bar_time=bar_time,
            open=round(open_price, 4),
            high=round(high, 4),
            low=round(low, 4),
            close=round(close_price, 4),
            volume=volume,
            vwap=round(vwap, 4),
        ))

        price = close_price

    return bars


def generate_option_quotes(
    instrument_id: int = 1,
    ticker: str = "AAPL",
    underlying_price: float = 200.0,
    n: int = 5,
    seed: int = 42,
) -> list[OptionQuote]:
    """
    Generate N synthetic option quotes with valid Greeks.

    Creates a spread of strikes around the underlying price,
    with realistic bid/ask, Greeks, and volume.
    """
    rng = random.Random(seed)
    quotes = []
    now = datetime.now(timezone.utc)
    expiry = (now + timedelta(days=21)).date()  # ~3 weeks out

    for i in range(n):
        # Strike ladder: ATM ± 5 increments
        strike = round(underlying_price + (i - n // 2) * 5, 2)
        moneyness = (underlying_price - strike) / underlying_price

        # Delta approximation based on moneyness
        delta = max(0.10, min(0.90, 0.50 + moneyness * 3))

        # Mid price based on delta (higher delta = more expensive)
        mid = max(0.50, underlying_price * 0.02 * delta + rng.uniform(-0.20, 0.20))
        spread = round(rng.uniform(0.03, 0.12), 4)
        bid = round(mid - spread / 2, 4)
        ask = round(mid + spread / 2, 4)
        mid = round((bid + ask) / 2, 4)

        quotes.append(OptionQuote(
            instrument_id=instrument_id,
            ticker=ticker,
            snapshot_time=now,
            expiry=expiry,
            strike=strike,
            option_type=OptionType.CALL,
            bid=bid,
            ask=ask,
            mid=mid,
            volume=rng.randint(200, 5000),
            open_interest=rng.randint(1000, 20000),
            implied_vol=round(rng.uniform(0.20, 0.45), 6),
            delta=round(delta, 6),
            gamma=round(rng.uniform(0.01, 0.05), 6),
            theta=round(-rng.uniform(0.02, 0.10), 6),
            vega=round(rng.uniform(0.05, 0.20), 6),
            iv_rank=round(rng.uniform(20, 80), 2),
            underlying_price=underlying_price,
        ))

    return quotes


def generate_fill_event(
    con_id: int,
    fill_time: datetime,
    action: str = "BUY",
    price: float = 4.50,
    quantity: int = 1,
    ticker: str = "AAPL",
) -> dict:
    """
    Generate a fill event dict matching the format expected by
    pdt_counter.on_fill() and kill_switch.on_fill().
    """
    return {
        "con_id": con_id,
        "time": fill_time,
        "action": action,
        "ticker": ticker,
        "price": price,
        "quantity": quantity,
        "perm_id": con_id * 1000 + int(fill_time.timestamp()) % 1000,
    }


# Pre-built test instruments for seeding the DB
TEST_INSTRUMENTS = [
    {"ticker": "AAPL", "name": "Apple Inc.", "gics_sector": "Technology", "beta_to_spy": 1.2},
    {"ticker": "MSFT", "name": "Microsoft Corp.", "gics_sector": "Technology", "beta_to_spy": 1.1},
    {"ticker": "GOOGL", "name": "Alphabet Inc.", "gics_sector": "Communication Services", "beta_to_spy": 1.15},
    {"ticker": "JPM", "name": "JPMorgan Chase", "gics_sector": "Financials", "beta_to_spy": 1.05},
    {"ticker": "JNJ", "name": "Johnson & Johnson", "gics_sector": "Health Care", "beta_to_spy": 0.65},
]
