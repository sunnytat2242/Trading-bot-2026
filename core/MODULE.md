# core/ — Core Data Models & Infrastructure

**Status:** Implemented
**Phase:** 1 (Foundation)

## Purpose

Defines the shared data language of the entire bot. Every module communicates through these data classes — no raw dicts cross module boundaries. Also provides the event bus for cross-module communication and market-aware clock utilities.

## Files

### `models.py` — Shared Data Classes

**Import:** `from core.models import Bar, Signal, RiskState, ...`

All timestamps are UTC internally. Conversion to Eastern happens only at display/logging boundaries.

**Enums:**

| Enum | Values | Used By |
|---|---|---|
| `Timeframe` | `M5`, `H1`, `D1` | Data pipeline, features, bars |
| `Regime` | `TRENDING`, `MEAN_REVERSION`, `HIGH_VOL`, `LOW_VOL`, `CRISIS`, `UNKNOWN` | Regime classifier, strategy |
| `Direction` | `LONG`, `SHORT` | Signals, trades |
| `OptionType` | `CALL`, `PUT` | Options chain, trades |
| `OrderAction` | `MARKETABLE_LIMIT`, `PASSIVE_LIMIT`, `CANCEL`, `DO_NOT_COMPLETE` | Execution policy |
| `StopType` | `ATR`, `PREMIUM_DECAY`, `TRAILING`, `MANUAL` | Dual stop system |
| `TradeStatus` | `OPEN`, `CLOSED`, `CANCELLED` | Trade lifecycle |
| `LegType` | `ENTRY_1`, `PYRAMID_2`, `PYRAMID_3`, `PARTIAL_EXIT`, `FULL_EXIT` | Pyramiding |
| `MarketDataStage` | `SNAPSHOT`, `GREEKS_STREAM`, `PERSISTENT` | 3-stage data pipeline |

**Data Classes:**

| Class | Purpose | Key Properties |
|---|---|---|
| `Bar` | Single OHLCV bar (canonical price unit) | instrument_id, ticker, timeframe, OHLCV, adj_factor |
| `OptionQuote` | Options snapshot with Greeks | bid/ask/mid, all Greeks, iv_rank. Methods: `spread`, `spread_pct`, `dte`, `passes_liquidity_filter()` |
| `Instrument` | Reference data for a tradeable | ticker, GICS sector/industry, beta_to_spy |
| `FeatureVector` | Complete feature set at one point | features dict (`{"rsi_14": 55.2, ...}`), adj_version |
| `Signal` | Qualified trade candidate (signal gate output) | direction, ml_confidence, confirming_indicators, alpha_score. Property: `passes_edge_threshold` |
| `TradeRecord` | Complete trade record for logging/attribution | Full entry/exit details, context (regime, confidence), slippage |
| `RiskState` | Bot's vital signs snapshot | account_value, drawdown, streak, PDT count. Properties: `size_multiplier_streak`, `size_multiplier_drawdown`, `effective_size_multiplier` |
| `ConnectionState` | IBKR connection health | connected, heartbeat, reconnect count, data_lines_in_use |
| `CorporateAction` | Corporate action event | action_type (split/reverse/dividend/spinoff), factor |

**RiskState multiplier logic:**
- Streak: -4+ losses → 0.25x, -3 → 0.50x, -2 → 0.75x, +5 → 1.25x
- Drawdown: 5% → 0.75x, 8% → 0.50x, 10% → 0 (pause), 15% → -1 (full stop)
- `effective_size_multiplier`: drawdown ladder always overrides streak scaling

---

### `events.py` — Internal Event Bus

**Import:** `from core.events import event_bus, EventType`

Async publish-subscribe event bus. All handlers run concurrently via `asyncio.gather`. A failing handler logs the error but never blocks other handlers (critical for kill switch reliability).

**EventType enum (27 events):**
- **Connection:** `CONNECTION_LOST`, `CONNECTION_RESTORED`
- **Fills:** `FILL_RECEIVED`, `POSITION_UPDATED`, `OFFLINE_FILL_RECONCILED`
- **Risk:** `KILL_SWITCH_TRIGGERED`, `PDT_LIMIT_REACHED/CLEARED`, `PROTECT_MODE_ENTERED/EXITED`, `DRAWDOWN_THRESHOLD_HIT`
- **Regime:** `REGIME_CHANGED`
- **Data:** `CORPORATE_ACTION_DETECTED/APPLIED`, `BAR_COMPLETED`, `FEATURE_GENERATED`
- **Lifecycle:** `DAILY_RESET`, `PRE_MARKET_SCAN_START`, `MARKET_OPEN/CLOSE`
- **Signals:** `SIGNAL_GENERATED`, `SIGNAL_BLOCKED`
- **Orders:** `ORDER_PLACED`, `ORDER_CANCELLED`, `ORDER_TIMEOUT`
- **Monitoring:** `ALERT_SENT`

**EventBus methods:**
- `subscribe(event_type, handler)` — Register async handler
- `unsubscribe(event_type, handler)` — Remove handler
- `publish(event_type, data)` — Fire event to all subscribers concurrently
- `get_recent_events(n=50)` — Debug: last N events (capped at 1000 in log)
- `clear_all()` — Testing only

Singleton: `event_bus = EventBus()`

---

### `clock.py` — Market Clock

**Import:** `from core.clock import market_clock`

Market-aware clock for trading decisions. All methods accept optional `now` parameter for testing.

**Data:**
- `_HOLIDAYS` — US market holidays 2025-2027
- `_EARLY_CLOSE` — Early close days (1:00 PM ET)
- Constants: `MARKET_OPEN` (9:30), `MARKET_CLOSE` (16:00), `EARLY_CLOSE` (13:00)

**MarketClock methods:**

| Method | Returns | Purpose |
|---|---|---|
| `now_utc()` / `now_et()` | datetime | Current time in UTC/ET |
| `is_market_open(now)` | bool | True if in regular session |
| `is_pre_market(now)` | bool | True 8:00-9:30 ET |
| `is_first_n_minutes(now)` | bool | True during first 30 min (no-trade zone) |
| `is_last_n_minutes(now)` | bool | True during last 15 min (no-trade zone) |
| `is_no_trade_zone(now)` | bool | First 30 or last 15 min |
| `is_tradeable(now)` | bool | Open AND not in no-trade zone |
| `is_trading_day(d)` | bool | Not weekend, not holiday |
| `next_trading_day(d)` | date | Next market-open day |
| `prev_trading_day(d)` | date | Previous market-open day |
| `rolling_trading_days(n)` | date | Date N trading days ago |
| `minutes_since_open(now)` | int | Minutes since 9:30 (or -1) |
| `minutes_until_close(now)` | int | Minutes to close (or -1) |
| `next_market_open(now)` | datetime | Next open time (ET) |

Singleton: `market_clock = MarketClock()`

## Dependencies

- `zoneinfo` (timezone handling)
- No external packages

## Consumed By

Every module imports from `core/`. This is the foundation layer.
