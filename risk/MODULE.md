# risk/ — Risk Management Module

**Status:** Partially implemented (kill switch + PDT counter done)
**Phase:** 1 (kill switch, PDT) / 3 (position sizing, drawdown, portfolio risk)

## Purpose

Enforces all risk rules from the trading rulebook. This module can prevent trades, reduce size, trigger stops, and halt the bot entirely. Risk controls are non-negotiable — they override everything else.

## Files

### `kill_switch.py` — Daily Loss Cap (Implemented)

**Import:** `from risk.kill_switch import kill_switch`

Event-driven daily loss cap enforcement (Rule 1). Fires on EVERY fill and position update, not on a timer. Reacts in under 1 second.

**P&L formula:** `realized + min(unrealized, 0)`
- Unrealized gains are ignored
- Only unrealized losses count toward the daily cap
- Prevents temporary dips from locking the bot

**KillSwitch:**
- `kill_switch_pnl` — Property: current loss metric
- `is_breached(account_value)` — True if loss >= account_value * 1.5%
- `on_fill(fill_data)` — Event handler (subscribe to `FILL_RECEIVED`)
- `on_position_update(position_data)` — Event handler (subscribe to `POSITION_UPDATED`)
- `start_fallback_polling()` — 30-second backup heartbeat
- `daily_reset()` — Reset at midnight ET
- `update_pnl(realized, unrealized)` — Called by position tracker

When triggered, publishes `KILL_SWITCH_TRIGGERED` with P&L and cap details.

---

### `pdt_counter.py` — Pattern Day Trader Tracker (Implemented)

**Import:** `from risk.pdt_counter import pdt_counter`

FINRA Rule 4210: max 3 day trades in rolling 5 business days for margin accounts under $25k. Paper accounts don't enforce PDT — this counter prevents the bot from breaching the limit on its first live week.

**PDTCounter design:**
- `_open_legs` — `dict[conId → date]` tracking when positions opened
- `_day_trade_dates` — List of day trade dates in rolling window
- Subscribes to `FILL_RECEIVED` events

**Key methods:**

| Method | Purpose |
|---|---|
| `day_trade_count` | Current count in rolling 5-business-day window |
| `day_trades_remaining` | How many day trades still allowed |
| `can_day_trade(account_value)` | True if allowed (exempt if account >= $25k) |
| `on_fill(fill_data)` | Event handler: detects same-day open→close round-trips |
| `is_exit_allowed(con_id, dte, stop_triggered)` | Swing-only: blocks same-day exit unless stop fires |
| `is_entry_allowed(dte, is_intraday)` | Swing-only: blocks intraday signals and DTE < 7 |
| `load_state()` | Rebuild from `pdt_trades` table on startup |
| `daily_reset()` | Roll the 5-day window forward |

**Swing-only mode:** Activated when PDT limit reached. Deactivated when trades roll out of window. Stops always allowed even in swing-only mode.

**Persistence:** All state written to `pdt_trades` and `daily_state` tables for crash recovery.

---

### `position_sizer.py` — Formula-Driven Sizing (Stub)

**Import:** `from risk.position_sizer import calculate_position_size`

**TODO: Implement in Phase 3** — Rule 6, Fix #1:

```
contracts = floor(risk_budget / effective_stop_per_contract)
risk_budget = account_value * 0.01 (hard cap: 1% per trade)
effective_stop = (entry_ask - exit_bid_at_stop_level)
```

Spread cost is NEVER ignored. Multiplied by:
- Streak scaling (Rule 1)
- Drawdown ladder (Rule 7, overrides streak)
- Regime size cap (Rule 9)
- Pyramiding risk constraint (Fix #2)

---

### `drawdown_tracker.py` — Drawdown Ladder (Stub)

**Import:** `from risk.drawdown_tracker import drawdown_tracker`

**TODO: Implement in Phase 3** — Rule 7:

| Drawdown | Action |
|---|---|
| 5% | Reduce position size 25% |
| 8% | Reduce position size 50% |
| 10% | Pause 3 trading days |
| 15% | Full stop — manual review required |

Tracks account peak (high water mark). Persists to `daily_state` table.

---

### `portfolio_risk.py` — Portfolio-Level Controls (Stub)

**Import:** `from risk.portfolio_risk import portfolio_risk`

**TODO: Implement in Phase 3** — Rule 7:
- Max 2 positions per GICS sector
- Max 3 correlated positions (EWMA correlation > 0.75)
- Portfolio beta to SPY <= 2.0 net equivalent
- 10-day EWMA correlation matrix

## Dependencies

- `config/settings` (all risk thresholds)
- `core/events` (event bus subscription)
- `core/clock` (market calendar for PDT rolling window)
- `db/connection` (state persistence)
- `data/ibkr_connector` (account value for kill switch)

## Consumed By

`scripts/run_paper.py` (startup wiring), `execution/` (pre-trade checks), `strategy/` (risk state for sizing).
