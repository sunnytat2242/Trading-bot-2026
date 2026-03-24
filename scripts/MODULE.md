# scripts/ — Entry Points, Scheduler & Utilities

**Status:** Implemented
**Phase:** 1 (Foundation) + Operations
**Last updated:** 2026-03-17

## Purpose

Command-line entry points for database initialization, historical data backfill, the main paper trading loop, daily scheduling/automation, pre-market intelligence, and interactive Telegram bot. Each script adds the project root to `sys.path` and runs the appropriate async workflow.

Non-trivial agent changes to these operational scripts should follow [docs/agent_workflow_standard.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/agent_workflow_standard.md), especially for scheduler, startup/shutdown, monitoring, and execution-path changes.

## Files

### `run_paper.py` — Main Paper Trading Entry Point

**Usage:**
```
python scripts/run_paper.py                  # normal (respects market hours)
python scripts/run_paper.py --off-hours-test # one scan cycle, no orders, exits
```
Or `./manage.sh trade-start`

**`--off-hours-test`:** Runs the full startup → one complete scan cycle (Steps 1-8) → clean shutdown. Does NOT execute orders. Useful for pre-market dry runs and validating pipeline changes outside market hours.

Full bot lifecycle with 10-step scan cycle:

**Startup sequence:**
1. Init database + health check
2. Load persisted PDT state from DB
3. Connect to active broker (Alpaca paper account, or IBKR — set via `settings.yaml → broker:`)
4. Get account summary
5. Wire event bus (FILL_RECEIVED → PDT counter + kill switch, POSITION_UPDATED → kill switch)
6. Start corporate action pipeline
7. Start kill switch fallback polling

**10-Step Scan Cycle:**
1. Classify regime (ADX, Hurst, VIX)
2. For each watchlist ticker: compute features
3. Check Minervini Stage 2/4 template
4. Get ML predictions (stub)
5. Build Signal objects
6. Run 9-check signal gate
7. Get AI verdict (Claude API, conviction 0-100)
8. Position sizing
9. Check portfolio risk constraints
10. Execute entry: fetch live option quote → spread-based execution → start pyramid

**Key additions (2026-03-17):**
- `_fetch_live_option_quote()` — qualifies stock, gets chain params, finds ATM contract (14-30 DTE), streams bid/ask briefly
- Step 10 wired to `order_manager.execute_entry()` with live quotes
- On fill: starts `pyramid_manager.start_pyramid()`

**Shutdown:** SIGTERM/SIGINT → cancel streams → disconnect broker → close DB.

---

### `scheduler.py` — Daily Lifecycle Orchestrator (348 lines)

**Usage:** Launched automatically by launchd at 7:45 AM weekdays, or `./manage.sh scheduler-run`

**Lifecycle:**
1. Check `is_trading_day()` → exit immediately on weekends/holidays
2. Send Telegram "Scheduler starting" notification
3. Run `pre_market_prep.run()` → send morning briefing
4. Wait until 9:20 AM ET → verify broker reachable (retry loop, 10 min timeout)
5. Launch `run_paper.py` as subprocess at 9:25 AM
6. Monitor subprocess health every 60s, auto-restart on crash (max 3 attempts)
7. After market close + 20 min buffer: SIGTERM → wait 30s → SIGKILL if needed
8. Handle early close days via `clock.is_early_close()`

**Key functions:** `send_telegram()`, `wait_until_et()`, `check_ibkr_reachable()`, `launch_trading_bot()`, `get_close_time()`

**Broker note:** When using Alpaca (default paper mode), no TWS required — pure REST. When using IBKR, pre-market uses clientId=2, trading uses clientId=1; TWS must be started manually.

---

### `pre_market_prep.py` — Pre-Market Intelligence (1050 lines)

**Usage:** `python scripts/pre_market_prep.py` (standalone) or imported by scheduler.py

**8-phase intelligence gathering:**

| Phase | Source | Rate Limit | Est. Time |
|-------|--------|-----------|-----------|
| 1. System health | DB, IBKR(TCP), Polygon, Finnhub | — | 5s |
| 2. Macro context | FOMC check, VIX, early close | — | 2s |
| 3. Earnings today | Finnhub earnings calendar per ticker | 60/min | 1 min |
| 4. Overnight news | Polygon news + sentiment (top 20 tickers) | 5/min | 4 min |
| 5. Analyst consensus | Finnhub analyst data (top 20 tickers) | 60/min | 30s |
| 6. Pre-market gaps | Broker snapshots vs prev close | 50 tickers | 10s |
| 7. Watchlist readiness | DB bar counts, freshness, stale flags | — | 2s |
| 8. Top 10 trending | Composite scoring + Claude Haiku AI take | 1 API call | 3s |

**Phase 8 scoring (0-100 pts):** Pre-market gap (0-20) + news sentiment (0-20) + analyst buy ratio (0-15) + RSI momentum (0-15) + EMA alignment (0-10) + Minervini stage (0-10) + volume surge (0-10). Earnings tickers excluded.

**Output:** Formatted HTML Telegram message with sections for each phase. AI cost: ~$0.001/briefing (Haiku).

Each phase is independent — partial failures logged, don't block other phases.

---

### `telegram_bot.py` — Interactive Telegram Bot (1073 lines)

**Usage:** `python scripts/telegram_bot.py`

**Commands:**
- `/analyze TICKER` — Full technical + fundamental + AI analysis with conviction score
- `/deep TICKER` — Deep research using Claude (extended analysis)
- `/scan` — Scan watchlist for Minervini setups
- `/regime` — Current market regime classification
- `/status` — System status, open positions
- `/watchlist` — Show watchlist with key metrics

**Features:**
- Auth-gated (chat_id whitelist)
- Message logging to `bot_message_log` table (direction, command, ticker, AI data, enrichment JSONB)
- AI analysis via Claude Sonnet with cost tracking
- Enrichment data: Polygon news/sentiment, Finnhub analyst/earnings

---

### `install_scheduler.sh` — LaunchAgent Manager (131 lines)

**Usage:** `./scripts/install_scheduler.sh {install|uninstall|status|run-now}`

Manages macOS LaunchAgent for automatic daily scheduler execution:
- `install` — Copy plist to `~/Library/LaunchAgents/`, load via launchctl
- `uninstall` — Unload and remove plist
- `status` — Show loaded state, running PID, last log lines
- `run-now` — Manual trigger for testing

---

### `manage.sh` — Master CLI (489 lines)

**Usage:** `./manage.sh <command>`

**Categories:**
- **Environment:** `setup`, `check`
- **Database:** `db-start`, `db-stop`, `db-status`, `db-init`, `db-shell`
- **Backfill:** `backfill-full`, `backfill-status`
- **Trading:** `trade-start`, `trade-stop`, `trade-restart`, `trade-status`, `trade-logs`, `trade-errors`
- **Scheduler:** `scheduler-install`, `scheduler-uninstall`, `scheduler-status`, `scheduler-logs`, `scheduler-run`
- **Monitoring:** `dashboard`, `alerts`, `scan`, `telegram-bot`
- **Testing:** `test`, `test-unit`, `test-integration`

`trade-start` launches run_paper.py via nohup, manages PID file at `logs/trading_bot.pid`. For Alpaca (default), starts immediately. For IBKR, checks TWS reachability first.

---

### `test_pipeline.py` — End-to-End Pipeline Smoke Test

**Usage:** `python scripts/test_pipeline.py`

Runs the full scan cycle (Steps 1-7: scanner → Minervini → enrich → gate → AI verdict) against live Alpaca data, bypassing the market-hours gate. Does NOT execute orders. Use to verify pipeline health before market open.

Equivalent to `run_paper.py --off-hours-test` but standalone (no full startup/shutdown lifecycle).

---

### `full_backfill.py` — Historical Data Backfill (517 lines)

Seeds instruments, downloads 2yr daily + intraday bars via yfinance/Polygon, computes features.

### `scan_opportunities.py` — Opportunity Scanner (~300 lines)

Scans 50-ticker universe for Minervini Stage 2/4 setups, scores by conviction, sends Telegram alerts.

### `init_db.py` — Database Initialization

Creates schema, seeds 49 tickers (top S&P 500 by options liquidity + SPY, QQQ, IWM). Idempotent.

### `seed_historical.py` — Historical Data Backfill (legacy)

Thin wrapper around `data.historical.main()`.

## Dependencies

All project modules are imported and wired together in `run_paper.py`. Scheduler orchestrates the full daily lifecycle.

## Consumed By

- End user (command-line, manage.sh)
- macOS launchd (scheduler.py via plist)
- Telegram bot (interactive commands)
