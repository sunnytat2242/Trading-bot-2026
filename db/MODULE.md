# db/ — Database Layer

**Status:** Implemented
**Phase:** 1 (Foundation)

## Purpose

All database access flows through this module. No other module opens its own connection. PostgreSQL from day 1 (no SQLite) to avoid dual-backend bugs.

## Files

### `connection.py` — Async Connection Pool

**Import:** `from db.connection import db`

Wraps `asyncpg` with a connection pool. Singleton pattern — one pool shared by all modules.

**Database methods:**

| Method | Signature | Purpose |
|---|---|---|
| `init()` | `async` | Create pool (call once at startup) |
| `close()` | `async` | Close pool (call at shutdown) |
| `acquire()` | context mgr | Get connection: `async with db.acquire() as conn:` |
| `execute(query, *args)` | `async → str` | Run INSERT/UPDATE/DELETE |
| `fetch(query, *args)` | `async → list[Record]` | Fetch multiple rows |
| `fetchrow(query, *args)` | `async → Record` | Fetch single row |
| `fetchval(query, *args)` | `async → Any` | Fetch single value |
| `executemany(query, args)` | `async` | Bulk insert with multiple param sets |
| `health_check()` | `async → bool` | `SELECT 1` connectivity test |
| `pool_size` / `pool_free` | property | Pool metrics |

Pool config from `settings.database`: min=2, max=10, timeout=30s.

### `schema.sql` — Full PostgreSQL Schema

Auto-runs on `docker-compose up` (mounted to `/docker-entrypoint-initdb.d/`). All tables created in Phase 1 even if populated later.

**Tables (8 groups):**

| Table | Purpose | Partitioned? |
|---|---|---|
| `instruments` | Reference data (ticker, GICS sector, beta) | No |
| `corporate_actions` | Splits, dividends, spinoffs with adjustment factors | No |
| `bars` | OHLCV bars (5m/1h/1d) with adj_factor | Yes (monthly, 2024-2027) |
| `option_snapshots` | Options chain snapshots with full Greeks | Yes (monthly) |
| `iv_surface` | IV surface data by strike/expiry | No |
| `features` | Normalized features (one row per feature) — for IC monitoring | No |
| `feature_vectors` | JSONB feature blobs — for bulk ML training reads | No |
| `trades` | Full trade records with context and attribution | No |
| `trade_legs` | Individual fill legs per trade (pyramiding, exits) | No |
| `daily_state` | Persisted risk state for crash recovery | No |
| `pdt_trades` | PDT day trade tracking (5-day rolling window) | No |
| `attribution_model` | Weekly P&L by model | No |
| `attribution_regime` | Weekly P&L by regime | No |
| `attribution_slippage` | Expected vs actual fill prices | No |
| `attribution_construction` | Signal vs portfolio construction decisions | No |
| `system_log` | Structured event log with JSONB payload | No |

**Partition generation:** Dynamic `DO $$` block creates monthly partitions for `bars` and `option_snapshots` from 2024-01 through 2027-12.

**Key indexes:**
- `idx_bars_lookup` — (instrument_id, timeframe, bar_time DESC)
- `idx_opt_snap_lookup` — (instrument_id, expiry, strike, option_type, snapshot_time DESC)
- `idx_features_lookup` — (instrument_id, feature_name, feature_time DESC)
- `idx_features_ic_monitor` — (feature_name, feature_time DESC)

### `migrations/` — Migration Directory

Reserved for numbered migration files (e.g., `001_init.sql`). Currently empty — schema.sql handles initial setup.

## Dependencies

- `asyncpg` — Async PostgreSQL driver
- `config.settings` — Connection parameters

## Consumed By

Every module that reads/writes data: `data/`, `features/`, `risk/`, `scripts/`, `monitoring/`.
