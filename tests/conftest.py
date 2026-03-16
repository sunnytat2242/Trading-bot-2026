"""
Shared test fixtures for integration tests.

Provides:
- test_db: real PostgreSQL connection with fresh schema
- fresh_event_bus: clean EventBus per test
- sample_bars / sample_options: synthetic market data
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from datetime import datetime, date, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import asyncpg

# Ensure project root and tests dir are on sys.path
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from core.events import EventBus, EventType
from core.clock import MarketClock
from core.models import Timeframe
from fixtures.synthetic_data import (
    generate_bars,
    generate_option_quotes,
    generate_fill_event,
    TEST_INSTRUMENTS,
)


# ── Database fixtures ─────────────────────────────────────────

def _load_test_db_password() -> str:
    """Read DB password from secrets.env or environment."""
    import os
    pw = os.environ.get("DB_PASSWORD")
    if pw:
        return pw
    secrets_path = Path(__file__).parent.parent / "config" / "secrets.env"
    if secrets_path.exists():
        for line in secrets_path.read_text().splitlines():
            line = line.strip()
            if line.startswith("DB_PASSWORD="):
                return line.split("=", 1)[1].strip()
    return ""  # will fail at connect time with clear error

TEST_DB_CONFIG = {
    "host": "127.0.0.1",
    "port": 5432,
    "database": "trading_bot",
    "user": "bot",
    "password": _load_test_db_password(),
}


@pytest.fixture
async def test_db():
    """
    Connect to the real PostgreSQL database, create a fresh schema,
    and clean up after each test.

    Requires: docker-compose up -d (PostgreSQL running on port 5432)
    """
    conn = await asyncpg.connect(**TEST_DB_CONFIG)

    # Read and execute schema
    schema_path = Path(__file__).parent.parent / "db" / "schema.sql"
    schema_sql = schema_path.read_text()

    # Drop and recreate all tables for a clean slate
    await conn.execute("DROP SCHEMA public CASCADE")
    await conn.execute("CREATE SCHEMA public")
    await conn.execute(schema_sql)

    yield conn

    # Cleanup
    await conn.close()


@pytest.fixture
async def seeded_db(test_db):
    """test_db with 5 test instruments pre-seeded."""
    for inst in TEST_INSTRUMENTS:
        await test_db.execute(
            """
            INSERT INTO instruments (ticker, name, gics_sector, beta_to_spy, in_watchlist)
            VALUES ($1, $2, $3, $4, true)
            """,
            inst["ticker"],
            inst["name"],
            inst["gics_sector"],
            inst["beta_to_spy"],
        )
    return test_db


@pytest.fixture
async def db_with_bars(seeded_db):
    """seeded_db with 250 synthetic bars for AAPL."""
    bars = generate_bars(instrument_id=1, ticker="AAPL", n=250)
    for bar in bars:
        await seeded_db.execute(
            """
            INSERT INTO bars (instrument_id, timeframe, bar_time, open, high, low, close, volume, vwap)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            """,
            bar.instrument_id,
            bar.timeframe.value,
            bar.bar_time,
            bar.open,
            bar.high,
            bar.low,
            bar.close,
            bar.volume,
            bar.vwap,
        )
    return seeded_db


# ── Event bus fixture ─────────────────────────────────────────

@pytest.fixture
def fresh_event_bus():
    """A clean EventBus instance for each test (not the global singleton)."""
    return EventBus()


# ── Data fixtures ─────────────────────────────────────────────

@pytest.fixture
def sample_bars():
    """250 synthetic AAPL bars — enough for all technical indicators."""
    return generate_bars(instrument_id=1, ticker="AAPL", n=250)


@pytest.fixture
def sample_options():
    """5 synthetic AAPL option quotes with valid Greeks."""
    return generate_option_quotes(instrument_id=1, ticker="AAPL")


# ── Mock fixtures ─────────────────────────────────────────────

@pytest.fixture
def mock_ibkr():
    """Mock IBKR connector that returns canned data."""
    mock = MagicMock()
    mock.connect = AsyncMock(return_value=True)
    mock.disconnect = AsyncMock()
    mock.get_account_value = AsyncMock(return_value=40_000.0)
    mock.get_account_summary = AsyncMock(return_value={
        "NetLiquidation": "40000.00",
        "TotalCashValue": "35000.00",
    })
    mock.ib = MagicMock()
    mock.ib.isConnected = MagicMock(return_value=True)
    mock.state = MagicMock()
    mock.state.connected = True
    return mock


@pytest.fixture
def mock_telegram_bot():
    """Mock Telegram bot that captures sent messages."""
    bot = AsyncMock()
    bot.sent_messages = []

    async def capture_send(chat_id, text, **kwargs):
        bot.sent_messages.append({"chat_id": chat_id, "text": text, **kwargs})

    bot.send_message = capture_send
    return bot
