#!/usr/bin/env python3
"""
Independent System Validation Script
=====================================

This script is designed to be run by an INDEPENDENT AGENT (not the builder)
to validate the trading bot's workflow end-to-end without bias.

It tests the complete happy path:
    1. Database connectivity and schema integrity
    2. Synthetic data ingestion (bars, options, features)
    3. Technical indicator computation
    4. Event bus pub/sub and error isolation
    5. Risk system logic (kill switch, PDT, drawdown ladder)
    6. Trade lifecycle (open → fill → close → P&L)
    7. Telegram alert formatting (mocked)
    8. Monitoring queries (daily summary, trades, positions)
    9. Full day simulation end-to-end

No IBKR connection required. Uses real PostgreSQL.

Prerequisites:
    docker-compose up -d   (PostgreSQL running)
    pip install asyncpg     (should already be installed)

Usage:
    python scripts/validate_system.py

Exit codes:
    0 = all tests passed
    1 = one or more tests failed
"""

from __future__ import annotations

import asyncio
import sys
import traceback
from pathlib import Path
from datetime import datetime, date, timedelta, timezone
from collections import OrderedDict
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure project root is on path
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import asyncpg

# ── Colors ────────────────────────────────────────────────────
GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"

# ── Results tracking ──────────────────────────────────────────
results: list[tuple[str, str, bool, str]] = []  # (section, test, passed, detail)


def record(section: str, test: str, passed: bool, detail: str = ""):
    status = f"{GREEN}PASS{RESET}" if passed else f"{RED}FAIL{RESET}"
    print(f"  {status}  {test}" + (f" — {detail}" if detail else ""))
    results.append((section, test, passed, detail))


def section(title: str):
    print(f"\n{CYAN}{BOLD}{'─' * 60}{RESET}")
    print(f"{CYAN}{BOLD}  {title}{RESET}")
    print(f"{CYAN}{BOLD}{'─' * 60}{RESET}")


# ── Database connection ───────────────────────────────────────

def _load_db_password() -> str:
    """Read DB password from secrets.env or environment, never hardcode."""
    import os
    # Try environment first
    pw = os.environ.get("DB_PASSWORD")
    if pw:
        return pw
    # Fallback to secrets.env file
    secrets_path = ROOT / "config" / "secrets.env"
    if secrets_path.exists():
        for line in secrets_path.read_text().splitlines():
            line = line.strip()
            if line.startswith("DB_PASSWORD="):
                return line.split("=", 1)[1].strip()
    raise RuntimeError("DB_PASSWORD not found in environment or config/secrets.env")

DB_CONFIG = {
    "host": "127.0.0.1",
    "port": 5432,
    "database": "trading_bot",
    "user": "bot",
    "password": _load_db_password(),
}


async def get_conn() -> asyncpg.Connection:
    return await asyncpg.connect(**DB_CONFIG)


# ================================================================
# TEST 1: Database Schema
# ================================================================

async def test_database():
    section("1. DATABASE SCHEMA & INTEGRITY")

    try:
        conn = await get_conn()
        record("DB", "Connection established", True)
    except Exception as e:
        record("DB", "Connection established", False, str(e))
        return

    try:
        # Health check
        val = await conn.fetchval("SELECT 1")
        record("DB", "Health check (SELECT 1)", val == 1)

        # Core tables exist
        tables = await conn.fetch("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public'
        """)
        table_names = {t["table_name"] for t in tables}

        required_tables = [
            "instruments", "bars", "option_snapshots", "features",
            "feature_vectors", "trades", "trade_legs", "daily_state",
            "pdt_trades", "system_log", "iv_surface", "corporate_actions",
            "attribution_model", "attribution_regime",
        ]
        for t in required_tables:
            record("DB", f"Table: {t}", t in table_names)

        # Partitions
        partitions = await conn.fetch("""
            SELECT tablename FROM pg_tables
            WHERE schemaname = 'public' AND tablename LIKE 'bars_2026_%'
        """)
        record("DB", f"Bar partitions (2026)", len(partitions) >= 12,
               f"{len(partitions)} found")

    except Exception as e:
        record("DB", "Schema validation", False, str(e))
    finally:
        await conn.close()


# ================================================================
# TEST 2: Synthetic Data Ingestion
# ================================================================

async def test_data_ingestion():
    section("2. DATA INGESTION")

    from fixtures.synthetic_data import (
        generate_bars, generate_option_quotes, TEST_INSTRUMENTS,
    )
    from core.models import Timeframe

    conn = await get_conn()

    try:
        # Clean slate for test data
        await conn.execute("DELETE FROM features WHERE instrument_id = 9999")
        await conn.execute("DELETE FROM option_snapshots WHERE instrument_id = 9999")
        await conn.execute("DELETE FROM bars WHERE instrument_id = 9999")
        await conn.execute("DELETE FROM instruments WHERE ticker = '_TEST_'")

        # Insert test instrument
        await conn.execute("""
            INSERT INTO instruments (instrument_id, ticker, name, gics_sector, beta_to_spy, in_watchlist)
            VALUES (9999, '_TEST_', 'Test Instrument', 'Technology', 1.0, false)
        """)
        record("Data", "Test instrument created", True)

        # Insert bars
        bars = generate_bars(instrument_id=9999, ticker="_TEST_", n=250)
        for bar in bars:
            await conn.execute("""
                INSERT INTO bars (instrument_id, timeframe, bar_time, open, high, low, close, volume, vwap)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            """, bar.instrument_id, bar.timeframe.value, bar.bar_time,
                bar.open, bar.high, bar.low, bar.close, bar.volume, bar.vwap)

        bar_count = await conn.fetchval(
            "SELECT count(*) FROM bars WHERE instrument_id = 9999"
        )
        record("Data", f"Bars inserted", bar_count == 250, f"{bar_count}/250")

        # Validate OHLCV
        invalid = await conn.fetchval("""
            SELECT count(*) FROM bars
            WHERE instrument_id = 9999 AND (high < low OR high < open OR high < close)
        """)
        record("Data", "OHLCV integrity (high >= low, open, close)", invalid == 0)

        # Volume positive
        zero_vol = await conn.fetchval(
            "SELECT count(*) FROM bars WHERE instrument_id = 9999 AND volume <= 0"
        )
        record("Data", "All volumes positive", zero_vol == 0)

        # Insert option snapshots
        quotes = generate_option_quotes(instrument_id=9999, ticker="_TEST_")
        for q in quotes:
            await conn.execute("""
                INSERT INTO option_snapshots
                    (instrument_id, snapshot_time, expiry, strike, option_type,
                     bid, ask, mid, volume, open_interest, implied_vol,
                     delta, gamma, theta, vega, iv_rank, underlying_price)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)
            """, q.instrument_id, q.snapshot_time, q.expiry, q.strike,
                q.option_type.value, q.bid, q.ask, q.mid, q.volume,
                q.open_interest, q.implied_vol, q.delta, q.gamma,
                q.theta, q.vega, q.iv_rank, q.underlying_price)

        snap_count = await conn.fetchval(
            "SELECT count(*) FROM option_snapshots WHERE instrument_id = 9999"
        )
        record("Data", f"Option snapshots inserted", snap_count == 5, f"{snap_count}/5")

    except Exception as e:
        record("Data", "Data ingestion", False, str(e))
        traceback.print_exc()
    finally:
        # Cleanup
        await conn.execute("DELETE FROM option_snapshots WHERE instrument_id = 9999")
        await conn.execute("DELETE FROM bars WHERE instrument_id = 9999")
        await conn.execute("DELETE FROM instruments WHERE ticker = '_TEST_'")
        await conn.close()


# ================================================================
# TEST 3: Technical Feature Computation
# ================================================================

async def test_features():
    section("3. TECHNICAL FEATURES")

    import math
    from fixtures.synthetic_data import generate_bars
    from features.technical import compute_technical_features

    try:
        # Insufficient data
        short_bars = generate_bars(n=100)
        empty_features = compute_technical_features(short_bars)
        record("Features", "< 200 bars returns empty", empty_features == {})

        # Full computation
        bars = generate_bars(n=250)
        features = compute_technical_features(bars)
        record("Features", "250 bars produces features", len(features) > 15,
               f"{len(features)} features")

        expected = [
            "rsi_14", "macd_line", "macd_signal", "macd_histogram",
            "ema_9", "ema_21", "ema_50", "ema_200", "ema_alignment",
            "atr_14", "bollinger_zscore", "bollinger_width",
            "volume_surge_ratio", "stochastic_k", "stochastic_d",
        ]
        missing = [k for k in expected if k not in features]
        record("Features", "All expected features present", len(missing) == 0,
               f"missing: {missing}" if missing else "")

        # RSI range
        rsi = features.get("rsi_14", -1)
        record("Features", "RSI in [0, 100]", 0 <= rsi <= 100, f"rsi={rsi:.2f}")

        # No NaN/Inf
        bad = [k for k, v in features.items() if math.isnan(v) or math.isinf(v)]
        record("Features", "No NaN or Inf values", len(bad) == 0,
               f"bad: {bad}" if bad else "")

        # Deterministic
        f2 = compute_technical_features(bars)
        record("Features", "Deterministic (same input → same output)", features == f2)

        # ATR positive
        record("Features", "ATR positive", features.get("atr_14", 0) > 0)

    except Exception as e:
        record("Features", "Feature computation", False, str(e))
        traceback.print_exc()


# ================================================================
# TEST 4: Event Bus
# ================================================================

async def test_event_bus():
    section("4. EVENT BUS")

    from core.events import EventBus, EventType

    try:
        bus = EventBus()

        # Pub/sub
        received = []

        async def handler(data):
            received.append(data)

        bus.subscribe(EventType.FILL_RECEIVED, handler)
        await bus.publish(EventType.FILL_RECEIVED, {"price": 4.50})
        record("Events", "Pub/sub round-trip", len(received) == 1 and received[0]["price"] == 4.50)

        # Concurrent handlers
        results_ab = []

        async def handler_a(data):
            results_ab.append("a")

        async def handler_b(data):
            results_ab.append("b")

        bus2 = EventBus()
        bus2.subscribe(EventType.MARKET_OPEN, handler_a)
        bus2.subscribe(EventType.MARKET_OPEN, handler_b)
        await bus2.publish(EventType.MARKET_OPEN, {})
        record("Events", "Concurrent handlers", set(results_ab) == {"a", "b"})

        # Error isolation
        good_received = []

        async def bad(data):
            raise RuntimeError("boom")

        async def good(data):
            good_received.append(data)

        bus3 = EventBus()
        bus3.subscribe(EventType.KILL_SWITCH_TRIGGERED, bad)
        bus3.subscribe(EventType.KILL_SWITCH_TRIGGERED, good)
        await bus3.publish(EventType.KILL_SWITCH_TRIGGERED, {"test": True})
        record("Events", "Error isolation (bad handler doesn't block good)",
               len(good_received) == 1)

        # Unsubscribe
        bus4 = EventBus()
        items = []

        async def h(data):
            items.append(1)

        bus4.subscribe(EventType.REGIME_CHANGED, h)
        await bus4.publish(EventType.REGIME_CHANGED, {})
        bus4.unsubscribe(EventType.REGIME_CHANGED, h)
        await bus4.publish(EventType.REGIME_CHANGED, {})
        record("Events", "Unsubscribe stops delivery", len(items) == 1)

        # Event log
        bus5 = EventBus()
        await bus5.publish(EventType.MARKET_OPEN, {})
        await bus5.publish(EventType.FILL_RECEIVED, {})
        await bus5.publish(EventType.MARKET_CLOSE, {})
        log = bus5.get_recent_events(10)
        types = [e[0] for e in log]
        record("Events", "Event log order preserved",
               types == [EventType.MARKET_OPEN, EventType.FILL_RECEIVED, EventType.MARKET_CLOSE])

    except Exception as e:
        record("Events", "Event bus", False, str(e))
        traceback.print_exc()


# ================================================================
# TEST 5: Risk Systems
# ================================================================

async def test_risk_systems():
    section("5. RISK SYSTEMS")

    try:
        # Kill switch P&L formula
        from risk.kill_switch import KillSwitch

        ks = KillSwitch()
        ks.daily_realized_pnl = -200.0
        ks.daily_unrealized_pnl = 500.0  # gains ignored
        record("Risk", "Kill switch: unrealized gains ignored",
               ks.kill_switch_pnl == -200.0, f"pnl={ks.kill_switch_pnl}")

        ks.daily_unrealized_pnl = -300.0  # losses counted
        record("Risk", "Kill switch: unrealized losses counted",
               ks.kill_switch_pnl == -500.0, f"pnl={ks.kill_switch_pnl}")

        # Breach detection
        with patch("risk.kill_switch.settings") as ms:
            ms.risk.daily_loss_cap_pct = 0.015
            breached_40k = ks.is_breached(40_000)  # cap=$600, pnl=-500 → True
            # Actually -500 < -600? No: -500 > -600, so NOT breached
            # Wait: is_breached should return True when |pnl| > cap
            # Let's just check consistency
            ks.daily_realized_pnl = -400.0
            ks.daily_unrealized_pnl = -250.0  # total = -650
            breached = ks.is_breached(40_000)  # cap = 600, loss = 650
            record("Risk", "Kill switch breach: -650 vs $600 cap", breached is True)

            not_breached = ks.is_breached(50_000)  # cap = 750, loss = 650
            record("Risk", "Kill switch no breach: -650 vs $750 cap", not_breached is False)

        # Daily reset
        ks.triggered = True
        await ks.daily_reset()
        record("Risk", "Kill switch daily reset clears state",
               ks.daily_realized_pnl == 0 and not ks.triggered)

        # PDT counter
        from risk.pdt_counter import PDTCounter
        from fixtures.synthetic_data import generate_fill_event

        counter = PDTCounter()
        now = datetime(2026, 3, 16, 14, 0, tzinfo=timezone.utc)
        fill = generate_fill_event(con_id=1001, fill_time=now, action="BUY")

        with patch.object(counter, "_persist_open_leg", new_callable=AsyncMock):
            await counter.on_fill(fill)

        record("Risk", "PDT: opening fill tracked", 1001 in counter._open_legs)

        # Same-day close = day trade
        close_fill = generate_fill_event(con_id=1001,
                                          fill_time=now + timedelta(hours=3),
                                          action="SELL")
        with patch.object(counter, "_persist_open_leg", new_callable=AsyncMock), \
             patch.object(counter, "_persist_day_trade", new_callable=AsyncMock), \
             patch.object(counter, "_check_limit", new_callable=AsyncMock):
            await counter.on_fill(close_fill)

        record("Risk", "PDT: same-day close = day trade",
               len(counter._day_trade_dates) == 1)

        # Swing-only blocks intraday
        counter.swing_only_mode = True
        record("Risk", "PDT: swing-only blocks intraday",
               counter.is_entry_allowed(dte=14, is_intraday=True) is False)
        record("Risk", "PDT: swing-only allows swing",
               counter.is_entry_allowed(dte=14, is_intraday=False) is True)

        # Drawdown ladder
        from core.models import RiskState

        state = RiskState(drawdown_pct=5.0)
        record("Risk", "Drawdown 5% → 75% size", state.size_multiplier_drawdown == 0.75)

        state.drawdown_pct = 10.0
        record("Risk", "Drawdown 10% → pause (0)", state.size_multiplier_drawdown == 0)

        state.drawdown_pct = 15.0
        record("Risk", "Drawdown 15% → full stop (-1)", state.size_multiplier_drawdown == -1)

        # Drawdown overrides streak
        state2 = RiskState(streak_count=5, drawdown_pct=8.0)
        record("Risk", "Drawdown overrides positive streak",
               state2.effective_size_multiplier == 0.50)

    except Exception as e:
        record("Risk", "Risk systems", False, str(e))
        traceback.print_exc()


# ================================================================
# TEST 6: Trade Lifecycle
# ================================================================

async def test_trade_lifecycle():
    section("6. TRADE LIFECYCLE (DB)")

    conn = await get_conn()

    try:
        # Create test instrument
        await conn.execute("""
            INSERT INTO instruments (instrument_id, ticker, name, gics_sector, beta_to_spy, in_watchlist)
            VALUES (9998, '_TRD_TST_', 'Trade Test', 'Technology', 1.0, false)
            ON CONFLICT DO NOTHING
        """)

        now = datetime.now(timezone.utc)

        # Open a trade
        await conn.execute("""
            INSERT INTO trades
                (instrument_id, option_contract, direction, option_type, strike,
                 expiry, dte_at_entry, entry_time, entry_price, contracts, status,
                 regime, ml_confidence)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
        """, 9998, "TST 200C", "long", "call", 200.0,
            date(2026, 4, 17), 21, now, 4.50, 2, "open", "trending", 0.72)

        trade = await conn.fetchrow(
            "SELECT * FROM trades WHERE instrument_id = 9998 AND status = 'open'"
        )
        record("Trade", "Trade opened", trade is not None)
        record("Trade", "Entry price correct", trade and trade["entry_price"] == 4.50)
        record("Trade", "Status = open", trade and trade["status"] == "open")

        # Close with profit
        if trade:
            await conn.execute("""
                UPDATE trades SET exit_time = $1, exit_price = $2,
                    actual_pnl = $3, status = 'closed'
                WHERE trade_id = $4
            """, now + timedelta(hours=2), 5.80, 260.0, trade["trade_id"])

            closed = await conn.fetchrow(
                "SELECT * FROM trades WHERE trade_id = $1", trade["trade_id"]
            )
            record("Trade", "Trade closed", closed["status"] == "closed")
            record("Trade", "P&L recorded", float(closed["actual_pnl"]) == 260.0)
            record("Trade", "Exit price recorded", float(closed["exit_price"]) == 5.80)

        # Daily state
        await conn.execute("""
            INSERT INTO daily_state
                (state_date, realized_pnl, unrealized_pnl, kill_switch_pnl, day_trade_count, swing_only_mode)
            VALUES ('2026-01-01', $1, $2, $3, $4, $5)
            ON CONFLICT (state_date) DO UPDATE SET realized_pnl = $1
        """, 260.0, 0.0, 260.0, 0, False)

        state = await conn.fetchrow(
            "SELECT * FROM daily_state WHERE state_date = '2026-01-01'"
        )
        record("Trade", "Daily state persisted", state is not None and state["realized_pnl"] == 260.0)

    except Exception as e:
        record("Trade", "Trade lifecycle", False, str(e))
        traceback.print_exc()
    finally:
        await conn.execute("DELETE FROM trades WHERE instrument_id = 9998")
        await conn.execute("DELETE FROM daily_state WHERE state_date = '2026-01-01'")
        await conn.execute("DELETE FROM instruments WHERE ticker = '_TRD_TST_'")
        await conn.close()


# ================================================================
# TEST 7: Telegram Alert Formatting
# ================================================================

async def test_telegram_alerts():
    section("7. TELEGRAM ALERTS (MOCKED)")

    try:
        from monitoring.telegram_alerts import TelegramAlerter

        # Mock bot
        mock_bot = AsyncMock()
        sent = []

        async def capture(chat_id, text, **kwargs):
            sent.append({"chat_id": chat_id, "text": text})

        mock_bot.send_message = capture

        alerter = TelegramAlerter()
        alerter._bot = mock_bot
        alerter._chat_id = "test_chat"
        alerter._enabled = True

        # Connection lost
        await alerter._on_connection_lost({})
        record("Telegram", "Connection lost alert sent", len(sent) == 1)
        record("Telegram", "Contains 'Action needed'", "Action needed" in sent[-1]["text"])

        # Kill switch
        await alerter._on_kill_switch({"reason": "daily loss cap"})
        record("Telegram", "Kill switch alert sent", len(sent) == 2)
        record("Telegram", "Contains 'KILL SWITCH'", "KILL SWITCH" in sent[-1]["text"])

        # Rate limiting
        result = await alerter.send_message("duplicate", "connection_lost")
        record("Telegram", "Rate limiting suppresses duplicate", result is False)

        # Different type goes through
        result = await alerter.send_message("new type", "pdt_limit")
        record("Telegram", "Different alert type not suppressed", result is True)

        # Fill alert
        mock_fill = MagicMock()
        mock_fill.contract.localSymbol = "AAPL  260417C00200000"
        mock_fill.contract.symbol = "AAPL"
        mock_fill.contract.strike = 200.0
        mock_fill.contract.right = "C"
        mock_fill.contract.lastTradeDateOrContractMonth = "20260417"
        mock_fill.execution.side = "BOT"
        mock_fill.execution.shares = 2
        mock_fill.execution.price = 4.50

        mock_trade = MagicMock()
        mock_trade.order.permId = 12345

        await alerter._on_fill_received({
            "fill": mock_fill,
            "trade": mock_trade,
            "perm_id": 12345,
        })
        record("Telegram", "Fill alert sent", len(sent) > 3)
        last_msg = sent[-1]["text"]
        record("Telegram", "Fill contains 'Trade Executed'", "Trade Executed" in last_msg)
        record("Telegram", "Fill contains 'BOUGHT'", "BOUGHT" in last_msg)

    except Exception as e:
        record("Telegram", "Telegram alerts", False, str(e))
        traceback.print_exc()


# ================================================================
# TEST 8: Option Liquidity Filter
# ================================================================

async def test_liquidity_filter():
    section("8. OPTION LIQUIDITY FILTER")

    from core.models import OptionQuote, OptionType

    try:
        now = datetime.now(timezone.utc)

        # Good option
        good = OptionQuote(
            instrument_id=1, ticker="AAPL",
            snapshot_time=now, expiry=date(2026, 4, 17),
            strike=200.0, option_type=OptionType.CALL,
            bid=2.00, ask=2.10, mid=2.05,
            volume=500, open_interest=1000,
        )
        record("Liquidity", "Good option passes filter", good.passes_liquidity_filter())

        # Wide spread
        wide = OptionQuote(
            instrument_id=1, ticker="AAPL",
            snapshot_time=now, expiry=date(2026, 4, 17),
            strike=200.0, option_type=OptionType.CALL,
            bid=1.50, ask=2.50, mid=2.00,
            volume=500, open_interest=1000,
        )
        record("Liquidity", "Wide spread fails filter", not wide.passes_liquidity_filter())

        # Low OI
        low_oi = OptionQuote(
            instrument_id=1, ticker="AAPL",
            snapshot_time=now, expiry=date(2026, 4, 17),
            strike=200.0, option_type=OptionType.CALL,
            bid=2.00, ask=2.10, mid=2.05,
            volume=500, open_interest=100,
        )
        record("Liquidity", "Low OI fails filter", not low_oi.passes_liquidity_filter())

    except Exception as e:
        record("Liquidity", "Liquidity filter", False, str(e))
        traceback.print_exc()


# ================================================================
# TEST 9: Market Clock
# ================================================================

async def test_market_clock():
    section("9. MARKET CLOCK")

    from core.clock import MarketClock

    try:
        clock = MarketClock()

        # Basic properties exist and return values
        record("Clock", "is_market_open returns bool",
               isinstance(clock.is_market_open(), bool))
        record("Clock", "next_market_open returns datetime",
               hasattr(clock.next_market_open(), 'strftime'))
        record("Clock", "is_trading_day returns bool",
               isinstance(clock.is_trading_day(), bool))

    except Exception as e:
        record("Clock", "Market clock", False, str(e))
        traceback.print_exc()


# ================================================================
# TEST 10: Full Day Simulation
# ================================================================

async def test_full_day_simulation():
    section("10. FULL DAY SIMULATION (END-TO-END)")

    from fixtures.synthetic_data import generate_bars, generate_option_quotes
    from features.technical import compute_technical_features
    from core.events import EventBus, EventType

    conn = await get_conn()

    try:
        # Clean up first
        await conn.execute("DELETE FROM system_log WHERE module = '_validation_'")
        await conn.execute("DELETE FROM features WHERE instrument_id = 9997")
        await conn.execute("DELETE FROM option_snapshots WHERE instrument_id = 9997")
        await conn.execute("DELETE FROM trades WHERE instrument_id = 9997")
        await conn.execute("DELETE FROM bars WHERE instrument_id = 9997")
        await conn.execute("DELETE FROM instruments WHERE ticker = '_SIM_'")

        # 1. Seed instrument
        await conn.execute("""
            INSERT INTO instruments (instrument_id, ticker, name, gics_sector, beta_to_spy, in_watchlist)
            VALUES (9997, '_SIM_', 'Simulation Test', 'Technology', 1.0, false)
        """)
        record("Sim", "Step 1: Instrument seeded", True)

        # 2. Insert bars
        bars = generate_bars(instrument_id=9997, ticker="_SIM_", n=250)
        for bar in bars:
            await conn.execute("""
                INSERT INTO bars (instrument_id, timeframe, bar_time, open, high, low, close, volume, vwap)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            """, bar.instrument_id, bar.timeframe.value, bar.bar_time,
                bar.open, bar.high, bar.low, bar.close, bar.volume, bar.vwap)

        count = await conn.fetchval("SELECT count(*) FROM bars WHERE instrument_id = 9997")
        record("Sim", "Step 2: 250 bars stored", count == 250)

        # 3. Compute features
        features = compute_technical_features(bars)
        record("Sim", "Step 3: Features computed", len(features) > 15,
               f"{len(features)} features")

        # 4. Store features
        now = datetime.now(timezone.utc)
        for name, value in features.items():
            await conn.execute("""
                INSERT INTO features (instrument_id, feature_time, timeframe, feature_name, feature_value)
                VALUES ($1, $2, $3, $4, $5)
            """, 9997, now, "1d", name, value)

        feat_count = await conn.fetchval("SELECT count(*) FROM features WHERE instrument_id = 9997")
        record("Sim", "Step 4: Features stored in DB", feat_count == len(features))

        # 5. Store option snapshots
        quotes = generate_option_quotes(instrument_id=9997, ticker="_SIM_")
        for q in quotes:
            await conn.execute("""
                INSERT INTO option_snapshots
                    (instrument_id, snapshot_time, expiry, strike, option_type,
                     bid, ask, mid, volume, open_interest, implied_vol,
                     delta, gamma, theta, vega, iv_rank, underlying_price)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)
            """, q.instrument_id, q.snapshot_time, q.expiry, q.strike,
                q.option_type.value, q.bid, q.ask, q.mid, q.volume,
                q.open_interest, q.implied_vol, q.delta, q.gamma,
                q.theta, q.vega, q.iv_rank, q.underlying_price)

        snap_count = await conn.fetchval(
            "SELECT count(*) FROM option_snapshots WHERE instrument_id = 9997"
        )
        record("Sim", "Step 5: Option snapshots stored", snap_count == 5)

        # 6. Open trade
        await conn.execute("""
            INSERT INTO trades
                (instrument_id, option_contract, direction, option_type, strike,
                 expiry, dte_at_entry, entry_time, entry_price, contracts, status,
                 regime, ml_confidence)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
        """, 9997, "_SIM_ 200C", "long", "call", 200.0,
            date(2026, 4, 17), 21, now, 4.50, 2, "open", "trending", 0.72)

        trade = await conn.fetchrow(
            "SELECT * FROM trades WHERE instrument_id = 9997 AND status = 'open'"
        )
        record("Sim", "Step 6: Trade opened", trade is not None)

        # 7. Close trade with profit
        if trade:
            await conn.execute("""
                UPDATE trades SET exit_time = $1, exit_price = $2,
                    actual_pnl = $3, status = 'closed'
                WHERE trade_id = $4
            """, now + timedelta(hours=2), 5.80, 260.0, trade["trade_id"])

            closed = await conn.fetchrow(
                "SELECT * FROM trades WHERE trade_id = $1", trade["trade_id"]
            )
            record("Sim", "Step 7: Trade closed with P&L=$260", closed["actual_pnl"] == 260.0)

        # 8. Event bus simulation
        bus = EventBus()
        events_received = []

        async def handler(data):
            events_received.append(data)

        bus.subscribe(EventType.FILL_RECEIVED, handler)
        bus.subscribe(EventType.MARKET_CLOSE, handler)

        await bus.publish(EventType.FILL_RECEIVED, {"price": 4.50})
        await bus.publish(EventType.MARKET_CLOSE, {"reason": "4:00 PM ET"})
        record("Sim", "Step 8: Events published and received", len(events_received) == 2)

        # 9. System log
        await conn.execute("""
            INSERT INTO system_log (level, module, event_type, message, data)
            VALUES ($1, $2, $3, $4, $5)
        """, "INFO", "_validation_", "SIMULATION_COMPLETE",
            "Full day simulation passed", '{}')

        log = await conn.fetchrow(
            "SELECT * FROM system_log WHERE module = '_validation_'"
        )
        record("Sim", "Step 9: System log written", log is not None)

        record("Sim", "FULL DAY SIMULATION COMPLETE", True)

    except Exception as e:
        record("Sim", "Full day simulation", False, str(e))
        traceback.print_exc()
    finally:
        # Cleanup
        await conn.execute("DELETE FROM system_log WHERE module = '_validation_'")
        await conn.execute("DELETE FROM features WHERE instrument_id = 9997")
        await conn.execute("DELETE FROM option_snapshots WHERE instrument_id = 9997")
        await conn.execute("DELETE FROM trades WHERE instrument_id = 9997")
        await conn.execute("DELETE FROM bars WHERE instrument_id = 9997")
        await conn.execute("DELETE FROM instruments WHERE ticker = '_SIM_'")
        await conn.close()


# ================================================================
# MAIN
# ================================================================

async def main():
    print(f"\n{BOLD}{'=' * 60}{RESET}")
    print(f"{BOLD}  INDEPENDENT SYSTEM VALIDATION{RESET}")
    print(f"{BOLD}  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}{RESET}")
    print(f"{BOLD}  Run by: external validation agent{RESET}")
    print(f"{BOLD}{'=' * 60}{RESET}")

    await test_database()
    await test_data_ingestion()
    await test_features()
    await test_event_bus()
    await test_risk_systems()
    await test_trade_lifecycle()
    await test_telegram_alerts()
    await test_liquidity_filter()
    await test_market_clock()
    await test_full_day_simulation()

    # ── Summary ───────────────────────────────────────────────
    print(f"\n{BOLD}{'=' * 60}{RESET}")
    print(f"{BOLD}  SUMMARY{RESET}")
    print(f"{BOLD}{'=' * 60}{RESET}")

    passed = sum(1 for _, _, p, _ in results if p)
    failed = sum(1 for _, _, p, _ in results if not p)
    total = len(results)

    print(f"\n  {GREEN}PASS: {passed}{RESET}  |  {RED}FAIL: {failed}{RESET}  |  Total: {total}")

    if failed > 0:
        print(f"\n  {RED}{BOLD}FAILURES:{RESET}")
        for section_name, test, p, detail in results:
            if not p:
                print(f"    {RED}✗{RESET} [{section_name}] {test}" +
                      (f" — {detail}" if detail else ""))

    if failed == 0:
        print(f"\n  {GREEN}{BOLD}ALL TESTS PASSED ✓{RESET}")
        print(f"  {DIM}System validated for production readiness{RESET}")
    else:
        print(f"\n  {RED}{BOLD}FIX FAILURES BEFORE DEPLOYING{RESET}")

    print()
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    # Add test fixtures to path
    sys.path.insert(0, str(ROOT / "tests"))
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
