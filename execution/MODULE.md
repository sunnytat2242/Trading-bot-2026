# execution/ — Order Execution Module

**Status:** Stubs only (Phase 3-5)
**Phase:** 3 (order manager, stops, pyramiding) / 5 (fill tracker)

## Purpose

Handles all order placement, stop management, pyramiding, and fill reconciliation. Translates qualified signals into IBKR orders with smart execution policies.

## Files

### `order_manager.py` — Order Placement (Stub)

**Import:** `from execution.order_manager import order_manager`

**TODO: Implement in Phase 3** — Rule 6 execution policy:

| Spread | Order Type | Behavior |
|---|---|---|
| <= 5% | Marketable limit | Immediate fill expected |
| 5-10% | Passive limit | Cancel if unfilled after 30s |
| Widens | Cancel | Abort trade |
| Partial + edge decays | Do not complete | Keep partial, cancel remainder |

High-Vol regime forces passive limit regardless of spread.

---

### `stop_manager.py` — Dual Stop System (Stub)

**Import:** `from execution.stop_manager import stop_manager`

**TODO: Implement in Phase 3** — Rule 6, Fix #15:

**Stop 1 — ATR-based (underlying price):**
- Initial: 1.5x ATR below entry
- Breakeven: move stop to entry at 2x ATR profit
- Trailing: start trailing at 4x ATR profit, trail at 1x ATR below high
- Gamma-adjusted: tighten to 1.0x ATR when gamma > 0.05

**Stop 2 — Premium decay (option price):**
- 40% premium decay from entry triggers close
- Checked every 30 minutes

Both run in parallel. First to trigger closes the position.

---

### `pyramid_manager.py` — Pyramiding (Stub)

**Import:** `from execution.pyramid_manager import pyramid_manager`

**TODO: Implement in Phase 3** — Rule 6, Minervini 50/30/20:

| Leg | Size | Trigger |
|---|---|---|
| Entry (ENTRY_1) | 50% of planned | Signal qualifies |
| Add 1 (PYRAMID_2) | 30% | Price moves 2-3% in favor |
| Add 2 (PYRAMID_3) | 20% | Momentum continues, volume holds |

Total risk stays constant — stop tightens as tranches are added.

---

### `fill_tracker.py` — Fill Reconciliation (Stub)

**Import:** `from execution.fill_tracker import fill_tracker`

**TODO: Implement in Phase 5**
- Track expected vs actual fill prices
- Log slippage per trade
- Alert at 1.5x backtest slippage → reduce size 25%
- Halt at 2x backtest slippage

## Dependencies

- `data/ibkr_connector` (order placement via IBKR API)
- `core/events` (fill events, kill switch integration)
- `core/models` (Signal, TradeRecord, OrderAction, StopType)
- `risk/` (pre-trade risk checks)
- `config/settings` (execution parameters)

## Consumed By

`scripts/run_paper.py` (main trading loop), `monitoring/` (slippage attribution).
