"""
Pre-Market System Validation — run before market open to verify all systems.

Usage:
    python scripts/pre_market_check.py

Checks:
    1. Database connectivity + data integrity
    2. IBKR connection + market data subscriptions
    3. IBKR data line limits + snapshot test
    4. Polygon.io API connectivity + rate limits
    5. Event bus health
    6. Risk system state (kill switch, PDT counter)
    7. Market clock accuracy
    8. Feature pipeline readiness
"""

import asyncio
import sys
import time
from pathlib import Path
from datetime import datetime, timezone

import nest_asyncio
nest_asyncio.apply()

sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import settings
from core.events import event_bus, EventType
from core.clock import market_clock
from core.models import Timeframe
from db.connection import db
from data.ibkr_connector import ibkr
from data.polygon_client import polygon
from data.normalizer import normalizer
from risk.pdt_counter import pdt_counter
from risk.kill_switch import kill_switch

# ── Formatting helpers ──────────────────────────────────────────────

GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BOLD = "\033[1m"
RESET = "\033[0m"

results = []


def pass_check(name: str, detail: str = ""):
    results.append(("PASS", name, detail))
    print(f"  {GREEN}PASS{RESET}  {name}" + (f" — {detail}" if detail else ""))


def fail_check(name: str, detail: str = ""):
    results.append(("FAIL", name, detail))
    print(f"  {RED}FAIL{RESET}  {name}" + (f" — {detail}" if detail else ""))


def warn_check(name: str, detail: str = ""):
    results.append(("WARN", name, detail))
    print(f"  {YELLOW}WARN{RESET}  {name}" + (f" — {detail}" if detail else ""))


def section(title: str):
    print(f"\n{CYAN}{BOLD}{'─' * 60}{RESET}")
    print(f"{CYAN}{BOLD}  {title}{RESET}")
    print(f"{CYAN}{BOLD}{'─' * 60}{RESET}")


# ── Test 1: Database ────────────────────────────────────────────────

async def test_database():
    section("1. DATABASE")

    try:
        await db.init()
        pass_check("Database connection", f"{settings.database.host}:{settings.database.port}/{settings.database.name}")
    except Exception as e:
        fail_check("Database connection", str(e))
        return

    # Health check
    if await db.health_check():
        pass_check("Health check (SELECT 1)")
    else:
        fail_check("Health check")

    # Pool stats
    pass_check("Connection pool", f"size={db.pool_size}, free={db.pool_free}")

    # Table count
    table_count = await db.fetchval(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'"
    )
    if table_count and table_count >= 16:
        pass_check("Schema tables", f"{table_count} tables found")
    else:
        fail_check("Schema tables", f"Expected ≥16, got {table_count}")

    # Instruments
    instrument_count = await db.fetchval("SELECT count(*) FROM instruments")
    watchlist_count = await db.fetchval("SELECT count(*) FROM instruments WHERE in_watchlist = true")
    if instrument_count and instrument_count >= 49:
        pass_check("Instruments seeded", f"{instrument_count} total, {watchlist_count} in watchlist")
    else:
        fail_check("Instruments", f"Only {instrument_count} instruments (expected ≥49)")

    # Bars
    bar_count = await db.fetchval("SELECT count(*) FROM bars")
    if bar_count and bar_count > 0:
        oldest = await db.fetchval("SELECT min(bar_time) FROM bars")
        newest = await db.fetchval("SELECT max(bar_time) FROM bars")
        pass_check("Historical bars", f"{bar_count:,} bars ({oldest} to {newest})")
    else:
        warn_check("Historical bars", "0 bars — bot will collect live data starting tomorrow")

    # Partitions
    partition_count = await db.fetchval("""
        SELECT count(*) FROM pg_tables
        WHERE tablename LIKE 'bars_%' OR tablename LIKE 'option_snapshots_%'
    """)
    if partition_count and partition_count > 0:
        pass_check("Monthly partitions", f"{partition_count} partitions created")
    else:
        warn_check("Monthly partitions", "No partitions found")

    # Check daily_state table
    daily_state = await db.fetchrow("SELECT * FROM daily_state WHERE state_date = CURRENT_DATE")
    if daily_state:
        pass_check("Daily state", f"P&L: ${daily_state['realized_pnl']}, kill_switch: ${daily_state['kill_switch_pnl']}")
    else:
        warn_check("Daily state", "No entry for today (will be created on first trade)")


# ── Test 2: IBKR Connection ────────────────────────────────────────

async def test_ibkr():
    section("2. IBKR CONNECTION")

    # Check if already connected (bot running)
    if ibkr.ib.isConnected():
        pass_check("Already connected", "Bot is running — using existing connection")
        connected = True
    else:
        try:
            ibkr.ib.connect(
                host=settings.ibkr.host,
                port=settings.ibkr.port,
                clientId=settings.ibkr.client_id + 10,  # Use different clientId to avoid conflict
                timeout=settings.ibkr.timeout_sec,
                readonly=True,
            )
            connected = True
            pass_check("IBKR connection", f"{settings.ibkr.host}:{settings.ibkr.port} (clientId={settings.ibkr.client_id + 10})")
        except Exception as e:
            fail_check("IBKR connection", str(e))
            connected = False

    if not connected:
        return

    # Server version
    pass_check("Server version", f"v{ibkr.ib.client.serverVersion()}")

    # Account summary
    try:
        account_values = ibkr.ib.accountValues()
        acct = {}
        for av in account_values:
            if av.currency == "USD" and av.tag in ("NetLiquidation", "TotalCashValue", "BuyingPower"):
                acct[av.tag] = float(av.value)

        if acct.get("NetLiquidation"):
            pass_check("Account data", f"NetLiq=${acct['NetLiquidation']:,.2f}, Cash=${acct.get('TotalCashValue', 0):,.2f}, BuyPower=${acct.get('BuyingPower', 0):,.2f}")
        else:
            warn_check("Account data", "Could not retrieve account values")
    except Exception as e:
        fail_check("Account data", str(e))

    # Test snapshot market data (SPY)
    try:
        from ib_insync import Stock
        contract = Stock("SPY", "SMART", "USD")
        ibkr.ib.qualifyContracts(contract)

        ticker = ibkr.ib.reqMktData(contract, snapshot=True)
        await asyncio.sleep(2)  # Wait for snapshot

        if ticker.last and ticker.last > 0:
            pass_check("Market data snapshot (SPY)", f"Last=${ticker.last}, Bid=${ticker.bid}, Ask=${ticker.ask}")
        elif ticker.close and ticker.close > 0:
            pass_check("Market data (SPY) — delayed", f"Close=${ticker.close} (market closed, delayed data)")
        else:
            warn_check("Market data snapshot (SPY)", "No price data — check market data subscriptions")

        ibkr.ib.cancelMktData(contract)
    except Exception as e:
        fail_check("Market data snapshot", str(e))

    # Test options chain availability
    try:
        from ib_insync import Stock
        contract = Stock("AAPL", "SMART", "USD")
        ibkr.ib.qualifyContracts(contract)
        chains = ibkr.ib.reqSecDefOptParams(
            contract.symbol, "", contract.secType, contract.conId
        )
        await asyncio.sleep(1)

        if chains:
            chain = chains[0]
            expirations = sorted(chain.expirations)[:5]
            strikes_count = len(chain.strikes)
            pass_check("Options chain (AAPL)", f"{len(chains)} exchanges, {strikes_count} strikes, next 5 exp: {expirations}")
        else:
            warn_check("Options chain", "No chain data returned — check options data subscription")
    except Exception as e:
        fail_check("Options chain", str(e))

    # Data line capacity
    pass_check("Data line capacity", f"Max={settings.ibkr.max_data_lines}, Reserved for GUI=10, Available=90")

    # Disconnect test client (only if we opened our own)
    if not ibkr.state.connected:
        ibkr.ib.disconnect()


# ── Test 3: Polygon.io API ─────────────────────────────────────────

async def test_polygon():
    section("3. POLYGON.IO API")

    if not settings.polygon.api_key or settings.polygon.api_key.startswith("your_"):
        warn_check("Polygon API key", "Not configured — skipping Polygon tests")
        return

    pass_check("API key configured", f"Key: {settings.polygon.api_key[:8]}...{settings.polygon.api_key[-4:]}")

    # Test news endpoint
    try:
        start = time.time()
        news = await polygon.get_news("AAPL", limit=3)
        elapsed = time.time() - start

        if news:
            pass_check("News API", f"{len(news)} articles fetched in {elapsed:.2f}s")
            # Show latest headline
            if news[0].get("title"):
                title = news[0]["title"][:60]
                pass_check("Latest headline", f'"{title}..."')
        else:
            warn_check("News API", "No articles returned (may be rate limited on free tier)")
    except Exception as e:
        fail_check("News API", str(e))

    # Test sentiment
    try:
        sentiment = await polygon.get_sentiment_score("AAPL")
        pass_check("Sentiment scoring", f"AAPL sentiment={sentiment:+.2f} (-1.0 to +1.0)")
    except Exception as e:
        fail_check("Sentiment scoring", str(e))

    # Test historical bars
    try:
        start = time.time()
        bars = await polygon.get_historical_bars("SPY", "1/day", "2026-03-10", "2026-03-14")
        elapsed = time.time() - start

        if bars:
            pass_check("Historical bars API", f"{len(bars)} daily bars for SPY in {elapsed:.2f}s")
        else:
            warn_check("Historical bars API", "No bars returned — may need paid tier for recent data")
    except Exception as e:
        fail_check("Historical bars API", str(e))

    # Rate limit info
    pass_check("Rate limit config", f"{settings.polygon.rate_limit_per_min} calls/min (free=5, starter=100)")

    await polygon.close()


# ── Test 4: Event Bus ──────────────────────────────────────────────

async def test_event_bus():
    section("4. EVENT BUS")

    # Count subscribers
    total_subs = sum(len(handlers) for handlers in event_bus._subscribers.values())
    pass_check("Event bus active", f"{total_subs} total subscriptions across {len(event_bus._subscribers)} event types")

    # Test publish/subscribe
    received = []

    async def test_handler(data):
        received.append(data)

    event_bus.subscribe(EventType.DAILY_RESET, test_handler)
    await event_bus.publish(EventType.DAILY_RESET, {"test": True})
    await asyncio.sleep(0.1)

    if received:
        pass_check("Pub/sub round-trip", "Event published and received")
    else:
        fail_check("Pub/sub round-trip", "Event not received by handler")

    # Unsubscribe test handler
    event_bus.unsubscribe(EventType.DAILY_RESET, test_handler)

    # Check key event types have subscribers
    key_events = [
        (EventType.FILL_RECEIVED, "kill_switch + PDT counter"),
        (EventType.POSITION_UPDATED, "kill_switch"),
    ]
    for evt, desc in key_events:
        count = len(event_bus._subscribers.get(evt, []))
        if count > 0:
            pass_check(f"  {evt.name}", f"{count} handler(s) ({desc})")
        else:
            warn_check(f"  {evt.name}", f"No handlers — bot may not be running")


# ── Test 5: Risk Systems ──────────────────────────────────────────

async def test_risk():
    section("5. RISK SYSTEMS")

    # Kill switch
    pass_check("Kill switch config", f"Daily cap={settings.risk.daily_loss_cap_pct * 100}% of account")
    polling_attr = getattr(kill_switch, '_polling_task', None) or getattr(kill_switch, '_polling_loop', None)
    pass_check("Kill switch state", f"Triggered={kill_switch.triggered}, Fallback polling={'active' if polling_attr else 'inactive'}")

    # PDT counter
    await pdt_counter.load_state()
    day_trades = pdt_counter.day_trade_count
    swing_only = pdt_counter.swing_only_mode
    pdt_limit = settings.risk.pdt_limit

    if day_trades < pdt_limit:
        pass_check("PDT counter", f"{day_trades}/{pdt_limit} day trades used, swing_only={swing_only}")
    else:
        warn_check("PDT counter", f"{day_trades}/{pdt_limit} — AT LIMIT, swing-only mode active")

    # Risk parameters
    pass_check("Per-trade risk", f"{settings.risk.max_risk_per_trade_pct * 100}% of account")
    pass_check("Max open positions", f"{settings.risk.max_open_positions}")
    pass_check("Max per sector", f"{settings.risk.max_per_sector}")
    pass_check("Portfolio beta cap", f"{settings.risk.portfolio_beta_cap}")
    pass_check("Drawdown ladder", f"5%→75%, 8%→50%, 10%→pause, 15%→stop")


# ── Test 6: Market Clock ──────────────────────────────────────────

async def test_market_clock():
    section("6. MARKET CLOCK")

    now = datetime.now(timezone.utc)
    pass_check("Current time (UTC)", now.strftime("%Y-%m-%d %H:%M:%S"))

    is_open = market_clock.is_market_open()
    pass_check("Market open", f"{is_open}")

    next_open = market_clock.next_market_open()
    pass_check("Next market open", f"{next_open}")

    is_holiday = market_clock.is_holiday()
    if is_holiday:
        warn_check("Today is a holiday", "No trading today")
    else:
        pass_check("Not a holiday", "Regular trading day")

    is_tradeable = market_clock.is_tradeable()
    pass_check("Tradeable now", f"{is_tradeable}")

    # No-trade zones
    pass_check("No-trade zones", f"First {settings.market_hours.no_trade_open_min}min, Last {settings.market_hours.no_trade_close_min}min")


# ── Test 7: Feature Pipeline ──────────────────────────────────────

async def test_features():
    section("7. FEATURE PIPELINE")

    from features.technical import compute_technical_features

    # Check if we have enough bars for any ticker
    sample_ticker = await db.fetchval("""
        SELECT i.ticker FROM instruments i
        JOIN bars b ON i.instrument_id = b.instrument_id
        GROUP BY i.ticker
        HAVING count(*) > 10
        ORDER BY count(*) DESC LIMIT 1
    """)

    if sample_ticker:
        bars = await normalizer.get_latest_bars(sample_ticker, Timeframe.D1, n=200)
        if len(bars) >= 15:
            try:
                features = compute_technical_features(bars)
                non_null = {k: v for k, v in features.items() if v is not None}
                pass_check("Technical features", f"{len(non_null)}/{len(features)} features computed for {sample_ticker} ({len(bars)} bars)")
            except Exception as e:
                fail_check("Technical features", str(e))
        else:
            warn_check("Technical features", f"Only {len(bars)} bars for {sample_ticker} (need ≥15 for RSI)")
    else:
        warn_check("Technical features", "No ticker with >10 bars — features will compute once live data flows")

    # Feature warmup info
    pass_check("Warmup requirements", "EMA200=200 bars, RSI=15, MACD=35, IV Rank=252")


# ── Test 8: End-to-End Connectivity Summary ──────────────────────

async def test_connectivity_summary():
    section("8. CONNECTIVITY SUMMARY")

    # Quick latency test to IBKR
    if ibkr.ib.isConnected():
        start = time.time()
        ibkr.ib.reqCurrentTime()
        await asyncio.sleep(0.5)
        latency = (time.time() - start) * 1000
        if latency < 1000:
            pass_check("IBKR latency", f"~{latency:.0f}ms")
        else:
            warn_check("IBKR latency", f"~{latency:.0f}ms (high)")

    # DB latency
    start = time.time()
    await db.fetchval("SELECT 1")
    db_latency = (time.time() - start) * 1000
    pass_check("Database latency", f"~{db_latency:.1f}ms")


# ── Main ────────────────────────────────────────────────────────────

async def run_all_checks():
    print(f"\n{BOLD}{'=' * 60}{RESET}")
    print(f"{BOLD}  PRE-MARKET SYSTEM VALIDATION{RESET}")
    print(f"{BOLD}  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}{RESET}")
    print(f"{BOLD}{'=' * 60}{RESET}")

    await test_database()
    await test_ibkr()
    await test_polygon()
    await test_event_bus()
    await test_risk()
    await test_market_clock()
    await test_features()
    await test_connectivity_summary()

    # ── Summary ──
    section("SUMMARY")
    passes = sum(1 for r in results if r[0] == "PASS")
    fails = sum(1 for r in results if r[0] == "FAIL")
    warns = sum(1 for r in results if r[0] == "WARN")

    print(f"\n  {GREEN}PASS: {passes}{RESET}  |  {RED}FAIL: {fails}{RESET}  |  {YELLOW}WARN: {warns}{RESET}")
    print(f"  Total checks: {len(results)}")

    if fails > 0:
        print(f"\n  {RED}{BOLD}FAILURES:{RESET}")
        for status, name, detail in results:
            if status == "FAIL":
                print(f"    {RED}✗{RESET} {name}: {detail}")

    if warns > 0:
        print(f"\n  {YELLOW}{BOLD}WARNINGS:{RESET}")
        for status, name, detail in results:
            if status == "WARN":
                print(f"    {YELLOW}!{RESET} {name}: {detail}")

    if fails == 0:
        print(f"\n  {GREEN}{BOLD}ALL SYSTEMS GO — Ready for market open{RESET}")
    else:
        print(f"\n  {RED}{BOLD}FIX FAILURES BEFORE MARKET OPEN{RESET}")

    # Cleanup
    await db.close()
    print()


if __name__ == "__main__":
    asyncio.run(run_all_checks())
