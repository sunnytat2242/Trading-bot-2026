"""
Shared test fixtures for integration tests.

Provides:
- test_db: real PostgreSQL connection with fresh schema
- fresh_event_bus: clean EventBus per test
- sample_bars / sample_options: synthetic market data
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

# Ensure project root and tests dir are on sys.path
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from fixtures.synthetic_data import (
    TEST_INSTRUMENTS,
    generate_bars,
    generate_option_quotes,
)

from config.settings import settings
from core.events import EventBus

# ── Cross-test isolation ──────────────────────────────────────


@pytest.fixture(autouse=True)
def _force_alpaca_freshness_volume_source():
    """Force freshness_gate.live_volume_source to "alpaca" for all tests.

    Why: local settings.yaml may set live_volume_source=unusual_whales, which
    causes _apply_freshness_live_data_overrides (called inside run_full_scan_cycle)
    to call unusual_whales.get_stock_ohlc. That creates an aiohttp session bound
    to the current asyncio event loop. pytest-asyncio creates a new event loop per
    test, so subsequent tests inherit a stale session → "Event loop is closed".

    "alpaca" is the base default and takes the early-return path, making no
    external calls. Tests that explicitly test the unusual_whales path override
    this setting themselves (and mock get_stock_ohlc).
    """
    original = settings.freshness_gate.live_volume_source
    settings.freshness_gate.live_volume_source = "alpaca"
    yield
    settings.freshness_gate.live_volume_source = original


@pytest.fixture(autouse=True)
def _reset_regime_settings_for_tests():
    """Reset regime settings that active profiles (paper, alpaca-options) override.

    Why: alpaca-options sets use_absolute_vix_thresholds=True. Existing tests
    assume legacy percentile mode with downgrade off. Tests that need absolute
    mode or downgrade enable them explicitly via
    _temporary_absolute_vix_settings.
    """
    orig_abs = settings.regime.use_absolute_vix_thresholds
    orig_downgrade = settings.regime.vix_trend_downgrade_enabled
    orig_recovery = settings.regime.enable_recovery_regime
    settings.regime.use_absolute_vix_thresholds = False
    settings.regime.vix_trend_downgrade_enabled = False
    settings.regime.enable_recovery_regime = False
    yield
    settings.regime.use_absolute_vix_thresholds = orig_abs
    settings.regime.vix_trend_downgrade_enabled = orig_downgrade
    settings.regime.enable_recovery_regime = orig_recovery


@pytest.fixture(autouse=True)
def _reset_trade_expression_settings_for_tests():
    """Set trade_expression to shadow mode so the expression layer never hard-blocks signals.

    Why: classify_setup_state returns INVALID when bars_since_event < 0. The mocked
    _passes_freshness_gate returns an empty dict, so bars_since_event defaults to -1,
    causing expression_type="reject". With shadow_mode=False (default) and
    fail_closed_on_missing_inputs=True (default), this blocks the signal before
    fetch_live_option_quote is ever called — breaking all off-hours scan tests.

    Tests that explicitly test expression-layer blocking behavior set shadow_mode=False
    themselves (see test_credit_spread_scan_cycle.py), which overrides this fixture.
    """
    orig_shadow_mode = settings.trade_expression.shadow_mode
    settings.trade_expression.shadow_mode = True
    yield
    settings.trade_expression.shadow_mode = orig_shadow_mode


@pytest.fixture(autouse=True)
def _reset_ai_mode_settings_for_tests():
    """Reset approval-mode settings overridden by active local profiles."""
    orig_mech = settings.ai_verdict.paper_aggressive_mechanical_approval_enabled
    settings.ai_verdict.paper_aggressive_mechanical_approval_enabled = False
    yield
    settings.ai_verdict.paper_aggressive_mechanical_approval_enabled = orig_mech


@pytest.fixture(autouse=True)
def _reset_uw_settings_for_tests():
    """Reset UW feature flags that local paper profiles may enable."""
    orig_primary = settings.uw.enable_flow_primary_mode
    orig_override = settings.uw.enable_flow_override
    orig_recovery_probe = settings.uw.enable_recovery_probe_override
    settings.uw.enable_flow_primary_mode = False
    settings.uw.enable_flow_override = False
    settings.uw.enable_recovery_probe_override = False
    yield
    settings.uw.enable_flow_primary_mode = orig_primary
    settings.uw.enable_flow_override = orig_override
    settings.uw.enable_recovery_probe_override = orig_recovery_probe


@pytest.fixture(autouse=True)
def _reset_unusual_whales_client_for_tests():
    """Reset loop-bound UW client state between tests to avoid cross-loop leakage."""
    from services.unusual_whales_client import unusual_whales

    if unusual_whales._session is not None and not unusual_whales._session.closed:
        asyncio.run(unusual_whales.close())
    unusual_whales._session = None
    unusual_whales._rate_lock = asyncio.Lock()
    unusual_whales._last_call_time = 0.0
    yield
    if unusual_whales._session is not None and not unusual_whales._session.closed:
        asyncio.run(unusual_whales.close())
    unusual_whales._session = None
    unusual_whales._rate_lock = asyncio.Lock()
    unusual_whales._last_call_time = 0.0


# ── Database fixtures ─────────────────────────────────────────

REPO_ROOT = Path(__file__).parent.parent
TEST_COMPOSE_FILE = REPO_ROOT / "docker-compose.test.yml"


def _load_test_db_password() -> str:
    """Read the test DB password from environment, falling back to a safe local default."""
    pw = os.environ.get("TEST_DB_PASSWORD")
    if pw:
        return pw
    return "testpassword"


TEST_DB_CONFIG = {
    "host": os.environ.get("TEST_DB_HOST", "127.0.0.1"),
    "port": int(os.environ.get("TEST_DB_PORT", "55432")),
    "database": os.environ.get("TEST_DB_NAME", "trading_bot_test"),
    "user": os.environ.get("TEST_DB_USER", "bot"),
    "password": _load_test_db_password(),
}


async def _wait_for_test_db(timeout_sec: float = 30.0) -> None:
    """Wait until the test Postgres accepts connections."""
    started = time.time()
    last_error = None

    while time.time() - started < timeout_sec:
        try:
            conn = await asyncpg.connect(**TEST_DB_CONFIG)
            await conn.close()
            return
        except Exception as exc:  # pragma: no cover - retry path
            last_error = exc
            await asyncio.sleep(1.0)

    raise RuntimeError(
        f"Timed out waiting for test Postgres at "
        f"{TEST_DB_CONFIG['host']}:{TEST_DB_CONFIG['port']}"
    ) from last_error


@pytest.fixture(scope="session")
def test_db_container():
    """
    Start an isolated Postgres container for integration tests.

    Set TEST_DB_AUTO_START=0 to use an already-running database instead.
    """
    if os.environ.get("TEST_DB_AUTO_START", "1") == "0":
        yield
        return

    result = subprocess.run(
        ["docker", "compose", "-f", str(TEST_COMPOSE_FILE), "up", "-d"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise RuntimeError(
            "Failed to start the isolated test database via Docker. "
            "If Docker is already running elsewhere, set TEST_DB_AUTO_START=0 "
            "and provide TEST_DB_HOST/PORT/NAME/USER/PASSWORD. "
            f"Docker compose stderr: {stderr}"
        )

    try:
        asyncio.run(_wait_for_test_db())
        yield
    finally:
        subprocess.run(
            ["docker", "compose", "-f", str(TEST_COMPOSE_FILE), "down", "-v"],
            cwd=REPO_ROOT,
            check=False,
        )


@pytest.fixture
async def test_db(test_db_container):
    """
    Connect to the isolated PostgreSQL test database, create a fresh schema,
    and clean up after each test.
    """
    conn = await asyncpg.connect(**TEST_DB_CONFIG)

    # Read and execute schema
    schema_path = REPO_ROOT / "db" / "schema.sql"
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
            ON CONFLICT (ticker) DO NOTHING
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
            ON CONFLICT DO NOTHING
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
    mock.get_account_summary = AsyncMock(
        return_value={
            "NetLiquidation": "40000.00",
            "TotalCashValue": "35000.00",
        }
    )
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
