# data/ — Data Pipeline Module

**Status:** Partially implemented (Phase 1 in progress)
**Phase:** 1 (Foundation) — core files implemented; some TODOs remain
**Last updated:** 2026-03-17

## Purpose

Handles all data acquisition, normalization, and storage. Data flows from Alpaca/IBKR/Polygon/yfinance through this module, gets normalized to canonical `Bar`/`OptionQuote` format, and persists to PostgreSQL. No downstream module ever touches raw data.

**Active broker:** Alpaca (paper trading). IBKR connector is present for options/Greeks when needed. Switch via `settings.yaml → broker: alpaca|ibkr`.

## Files

### `brokers/` — Broker Adapter Package (Implemented)

**Import:** `from data.brokers import active_broker`

Unified broker abstraction layer. All order, position, account, and market data calls go through the `active_broker` singleton — never directly to a connector.

```
data/brokers/
    __init__.py   ← re-exports active_broker + all public types
    base.py       ← BrokerBase ABC, 16 method interface, all dataclasses
    factory.py    ← singleton creation (reads settings.yaml broker: key)
    alpaca.py     ← AlpacaBroker adapter (Alpaca REST APIs)
    ibkr.py       ← IBKRBroker adapter (ib_insync)
```

**Unified types:** `BrokerOrder`, `BrokerPosition`, `BrokerAccount`, `BrokerExecution`, `BrokerBar`, `BrokerQuote`, `BrokerSnapshot`, `ScannerResult`, `OptionContract`, `OptionSnapshot`, `PnLResult`

**Capability gaps** are explicit: methods not supported by a broker raise `BrokerCapabilityError` so callers can fall back gracefully (e.g. `HIGH_VS_13W_HL` scanner on Alpaca).

**Alpaca scanner coverage:**
- `TOP_PERC_GAIN` → `GET /v1beta1/screener/stocks/movers` (gainers)
- `HOT_BY_VOLUME` → `GET /v1beta1/screener/stocks/most-actives`
- `HIGH_VS_13W_HL` → `BrokerCapabilityError` (no Alpaca equivalent)

---

### `alpaca_connector.py` — Alpaca REST Client (Implemented)

**Import:** `from data.alpaca_connector import alpaca`

Low-level async httpx client for Alpaca paper trading REST API. Used internally by `AlpacaBroker` — callers should go through `data.brokers.active_broker`.

**Key methods:** `connect()`, `get_account()`, `get_snapshots(symbols)`, `get_positions()`, `place_order()`, `cancel_order()`, `wait_for_fill()`

---

### `ibkr_connector.py` — IBKR Connection Manager (Implemented)

**Import:** `from data.ibkr_connector import ibkr`

Foundation for everything. Manages connection lifecycle, async watchdog, reconnect with state recovery, and data line tracking (100-line IBKR limit).

**IBKRConnector key design:**
- `order_map` keyed by `permId` (NOT `orderId`) — survives reconnects
- `position_map` keyed by `conId` — quick lookup by contract
- Watchdog uses `await asyncio.sleep()`, NOT `time.sleep()` (deadlocks ib_insync)
- 4-step reconnect: `reqOpenOrders → reqAllOpenOrders → reqPositions → reqExecutions`

**Methods:**

| Method | Purpose |
|---|---|
| `connect()` | Connect to TWS, register callbacks, rebuild state, start watchdog |
| `disconnect()` | Cancel watchdog, disconnect cleanly |
| `get_account_value()` | Net liquidation value (USD) |
| `get_account_summary()` | Key metrics (NLV, cash, buying power, margin) |
| `register_data_line(req_id, desc)` | Track data line usage (returns False at limit) |
| `release_data_line(req_id)` | Release when stream cancelled |
| `data_lines_used` / `data_lines_available` | Properties (reserves 10 for TWS GUI) |

**Event callbacks:** `_on_fill` publishes `FILL_RECEIVED`, `_on_position` publishes `POSITION_UPDATED`, `_on_disconnected` triggers reconnect via watchdog.

**Offline fill reconciliation:** Compares positions before/after reconnect, publishes `OFFLINE_FILL_RECONCILED` for any deltas.

---

### `market_data.py` — 3-Stage Market Data Pipeline (Implemented)

**Import:** `from data.market_data import market_data_pipeline`

Routes through `active_broker` — no direct connector calls. Broker-agnostic 3-stage architecture:

| Stage | Method | Alpaca impl | IBKR impl |
|---|---|---|---|
| 0 — Scanner | `stage0_scanner_discovery()` | Screener REST API (movers + most-actives) | `reqScannerSubscription` |
| 1 — Snapshot | `stage1_snapshot_scan(tickers)` | Batch `GET /v2/stocks/snapshots` | `reqMktData(snapshot=True)` per ticker |
| 2 — Greeks | `stage2_greeks_stream(candidates)` | Beta options API | Brief streaming subscription |
| 3 — Persistent | `stage3_persistent_stream(quotes)` | Polling | Held-open stream |

**Stage 0 scanner:** Runs 3 scan configs in sequence. `BrokerCapabilityError` on unsupported types (e.g. `HIGH_VS_13W_HL` on Alpaca) is caught and skipped — remaining scans continue.

**Stage 1 routing:** `isinstance(active_broker, AlpacaBroker)` → `_stage1_alpaca()` (batch REST) vs `_stage1_ibkr()` (per-ticker snapshot stream).

**Full scan cycle:** `run_scan_cycle(watchlist)` runs Stage 0 → Stage 1 → rank → Stage 2 → store snapshots to DB.

**TODOs:**
- `_select_promising_strikes()` — Strike selection logic (Task 5b.3)
- `_rank_candidates()` — Basic volume sort; enhanced with ML features in Phase 2
- `_BarAggregator` — Tick-to-bar aggregation (stub)

---

### `options_chain.py` — Options Chain Retrieval (Stub)

**Import:** `from data.options_chain import get_chain, select_strikes`

TODO: Implement in Task 5b.3. Will use `reqSecDefOptParams()` for chain discovery, filter by DTE/delta, return qualified Contract objects.

---

### `corporate_actions.py` — Corporate Action Pipeline (Implemented)

**Import:** `from data.corporate_actions import corp_action_pipeline`

Detects and retroactively adjusts stored bars for splits/dividends. Without this, one 2:1 split silently poisons every EMA, RSI, and Minervini filter.

**Adjustment types:**
- **Split:** prices / factor, volume * factor
- **Reverse split:** prices * factor, volume / factor
- **Dividend:** Logged only (no auto-adjustment)
- **Spinoff:** Logged for manual review

**Key methods:**
- `start()` — Register for events, check for missed actions on startup
- `on_corporate_action(event_data)` — Store action → adjust bars → bump feature versions → mark applied
- `_bump_feature_versions(instrument_id)` — Increments `adj_version` to trigger feature regeneration
- `_check_missed_actions()` — On startup, finds and applies unapplied actions

---

### `polygon_client.py` — Polygon.io API Client (Implemented)

**Import:** `from data.polygon_client import polygon`

Rate-limited async HTTP client for Polygon.io (free tier: 5 calls/min).

**Methods:**
- `get_news(ticker, limit)` — Recent news articles
- `get_sentiment_score(ticker)` — Sentiment from -1.0 to 1.0 (uses Polygon insights or keyword fallback)
- `get_historical_bars(ticker, timeframe, start, end)` — Historical OHLCV bars
- `close()` — Close HTTP session

---

### `historical.py` — Historical Data Backfill (Partially Implemented)

**Import:** `from data.historical import backfill`

Seeds the database with past data. Idempotent — can be re-run.

**Implemented:**
- `backfill_daily(tickers)` — 2 years daily OHLCV via yfinance

**TODO:**
- `backfill_intraday(tickers)` — 6mo 1h + 30d 5m bars
- `backfill_iv_surface(tickers)` — 1 year weekly IV surface
- `run_data_quality_checks(tickers)` — Gap/negative/zero-volume checks

---

### `normalizer.py` — Data Normalizer (Implemented)

**Import:** `from data.normalizer import normalizer`

Single source of truth for bar data. Every bar from any source gets normalized to canonical `Bar` format with corporate action adjustments applied. Source priority: IBKR > Polygon > yfinance.

**Methods:**
- `get_bars(ticker, timeframe, start, end)` — Fetch adjusted bars
- `get_latest_bars(ticker, timeframe, n)` — Latest N bars (for feature calculation)
- `store_bars(bars)` — Upsert with deduplication

## Dependencies

- `httpx` — Async HTTP (Alpaca REST)
- `ib_insync` — IBKR API (options/Greeks path)
- `aiohttp` — Async HTTP (Polygon, Finnhub)
- `yfinance` — Historical data backfill
- `core/models`, `core/events`, `config/settings`, `db/connection`

## Consumed By

`features/` (bar data for feature computation), `strategy/` (scan results), `risk/` (account values), `scripts/` (backfill/paper trading).
