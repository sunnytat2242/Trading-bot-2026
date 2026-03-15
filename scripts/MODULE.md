# scripts/ — Entry Points & Utilities

**Status:** Implemented
**Phase:** 1 (Foundation)

## Purpose

Command-line entry points for database initialization, historical data backfill, and the main paper trading loop. Each script adds the project root to `sys.path` and runs the appropriate async workflow.

## Files

### `init_db.py` — Database Initialization

**Usage:** `python scripts/init_db.py`

**Actions:**
1. Connect to PostgreSQL via `db.connection`
2. Check if schema exists (looks for `instruments` table)
3. If not: execute `db/schema.sql` to create all tables + partitions
4. Seed `instruments` table with 49 tickers (top S&P 500 by options liquidity + 3 ETFs: SPY, QQQ, IWM)
5. All tickers seeded with `in_watchlist = true`
6. Verify: count instruments, tables, and partitions

**Seed data includes:** AAPL, MSFT, AMZN, NVDA, GOOGL, META, TSLA, AMD, NFLX, SPY, QQQ, IWM, JPM, BAC, GS, and 34 more across all GICS sectors.

**Idempotent:** Uses `IF NOT EXISTS` in schema and `ON CONFLICT DO NOTHING` in seeds.

---

### `seed_historical.py` — Historical Data Backfill

**Usage:** `python scripts/seed_historical.py`

Thin wrapper that calls `data.historical.main()`:
1. Connect to DB
2. Load watchlist tickers (or all instruments)
3. Backfill 2 years daily OHLCV via yfinance
4. Backfill intraday bars (not yet implemented)
5. Backfill IV surface (not yet implemented)

**Idempotent:** Can be re-run without duplicating data (upsert with deduplication).

---

### `run_paper.py` — Main Paper Trading Entry Point

**Usage:** `python scripts/run_paper.py`

Full bot lifecycle:

**Startup sequence (7 steps):**
1. Init database + health check
2. Load persisted PDT state from DB
3. Connect to IBKR (paper account)
4. Get account summary
5. Wire event bus (FILL_RECEIVED → PDT counter + kill switch, POSITION_UPDATED → kill switch)
6. Start corporate action pipeline
7. Start kill switch fallback polling

**Main loop (Phase 1 — data collection only):**
- Market open + tradeable: run scan cycle (snapshot → Greeks → store)
- First 30 min / last 15 min: log no-trade zone (Rule 7)
- Pre-market: snapshot scan every 5 min
- Market closed: sleep, log next open time
- Scan interval: `regime.update_interval_min` (30 min default)

**Shutdown:** Cancel persistent streams → stop corporate actions → disconnect IBKR → close DB.

**Signal handling:** SIGINT/SIGTERM trigger graceful shutdown.

**Logging:** Console + `trading_bot.log` file.

## Dependencies

All project modules are imported and wired together in `run_paper.py`.

## Consumed By

End user (command-line execution).
