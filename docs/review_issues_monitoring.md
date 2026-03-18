# Code Review Issues To Monitor
**Created:** March 17, 2026  
**Purpose:** Track important engineering issues found during code review without changing behavior yet.  
**Status:** Updated after follow-up verification on March 17, 2026, including workflow retest

---

## Summary

The codebase is thoughtfully structured and shows strong design intent, especially around configuration, risk boundaries, and modularity. The main concern is not code quality in the abstract, but execution trustworthiness: a few core paths still have mismatched abstractions, inconsistent type contracts, and behavior that does not fully match the architecture being described in the docs and config.

This document began as a hold list for review findings. It now reflects follow-up verification against the current codebase, with each issue marked as resolved, partially resolved, or still open. The workflow test file has since been updated and now passes, so issue status below is based on current runtime verification rather than the earlier stale test failures.

---

## Current Status

| Issue | Status | Notes |
|---|---|---|
| Issue 1 — IBKR option double-order risk | Resolved | IBKR path now delegates directly without placing a first broker-agnostic order |
| Issue 2 — Stop registration price mismatch | Resolved | Underlying price and option premium are now passed separately |
| Issue 3 — Stock execution not broker-agnostic | Resolved | Stock execution now routes through `active_broker.place_order()` |
| Issue 4 — Option expiry type inconsistency | Partially resolved | `OptionQuote.expiry` path is cleaned up, but `Signal.expiry=None` still exists in the scan path |
| Issue 5 — Feature pipeline completeness gap | Open | Options/regime TODOs and missing normalized historical writes still remain |
| Issue 6 — Position monitor can trigger false premium-decay exits | Resolved | When chain lookup returns nothing, `entry_premium` is passed instead of `0.0`; a warning is logged and no decay check fires |
| Issue 7 — Pyramid add execution path builds an invalid `Signal` | Resolved | `expected_return=None` and `fingerprint={}` added to Signal constructor in `_execute_pyramid_add()` |
| Issue 8 — Pyramid trigger threshold is brittle at the 2.5% boundary | Resolved | `move_pct` rounded to 8 decimal places before threshold comparison; exact 2.5% and 5.0% boundaries now trigger correctly |

---

## Issue 1: IBKR option entries may place two orders

- **Severity:** High
- **Area:** Order execution
- **Status:** Resolved
- **Files:**
- [`execution/order_manager.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/order_manager.py#L591)
- [`execution/order_manager.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/order_manager.py#L657)
- [`execution/order_manager.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/order_manager.py#L682)

### What was observed

`execute_option_entry()` places an option order through `active_broker.place_option_order(...)`. For non-Alpaca brokers, it then falls through and delegates to `execute_entry()`, which places another IBKR order.

### Follow-up verification

Resolved. The IBKR path now returns immediately to [`execute_entry()`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/order_manager.py#L612) before placing a broker-agnostic option order, removing the duplicate-order path.

### Why it matters

If this path is used with IBKR options execution, the bot may submit duplicate entry orders for the same signal. That is a real-money risk, not just a style issue.

### What to monitor later

- Any IBKR option execution migration or activation
- Any change that enables `trade_mode: options`
- Logs showing two order placement events for one signal

---

## Issue 2: Stop registration mixes option premium with underlying price

- **Severity:** High
- **Area:** Risk / stop logic
- **Status:** Resolved
- **Files:**
- [`execution/stop_manager.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/stop_manager.py#L77)
- [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L742)
- [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L749)
- [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L751)

### What was observed

`StopManager.register_stop()` expects:

- `entry_underlying`: the underlying stock price
- `entry_premium`: the option premium

In the current flow, `run_paper.py` passes `order_result.fill_price` for both values after an options fill.

### Follow-up verification

Resolved. The stop registration call now passes the underlying price and option premium separately in [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L1074).

### Why it matters

That makes the ATR stop use option premium in place of the underlying price, which breaks the meaning of the ATR-based stop logic. The premium decay stop still has a sensible input, but the ATR stop does not.

### What to monitor later

- Any work involving options stop logic
- Any live or paper validation of ATR stop triggers
- Any discrepancy between expected stop levels and logged stop levels

---

## Issue 3: Stock execution is not actually broker-agnostic

- **Severity:** High
- **Area:** Broker abstraction / execution
- **Status:** Resolved
- **Files:**
- [`config/settings.yaml`](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.yaml#L9)
- [`data/brokers/factory.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/data/brokers/factory.py#L28)
- [`execution/order_manager.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/order_manager.py#L720)

### What was observed

The repo presents a broker abstraction centered on `active_broker`, but `execute_stock_entry()` imports and uses the Alpaca connector directly instead of routing through the active broker interface.

### Follow-up verification

Resolved for the original concern. Stock entries now route through [`active_broker.place_order()`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/order_manager.py#L912) instead of calling the Alpaca connector directly.

### Why it matters

The architecture implies broker switching is supported, but stock execution still assumes Alpaca. If the repo is configured for IBKR while keeping `trade_mode: stocks`, behavior will not match the abstraction being advertised.

### What to monitor later

- Any broker switch from Alpaca to IBKR
- Any attempt to run stock mode outside Alpaca
- Future cleanup of direct connector imports inside execution code

---

## Issue 4: Option expiry types are inconsistent across modules

- **Severity:** Medium
- **Area:** Data model contracts
- **Status:** Partially resolved
- **Files:**
- [`core/models.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/core/models.py#L103)
- [`core/models.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/core/models.py#L188)
- [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L500)
- [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L506)
- [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L703)
- [`execution/order_manager.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/order_manager.py#L634)

### What was observed

- `OptionQuote.expiry` is typed as a `date`
- `_fetch_live_option_quote()` builds it using a `YYYYMMDD` string
- `execute_option_entry()` depends on string slicing to parse expiry
- `Signal.expiry` is typed as a `date`, but the scan path currently builds signals with `expiry=None`

### Follow-up verification

Partially resolved.

- `OptionQuote.expiry` is now passed around as a real date object in the live option quote and execution path.
- `execute_option_entry()` no longer relies on string slicing for `option_quote.expiry`.
- The issue is not fully closed because the scan path still builds `Signal` objects with `expiry=None` in [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L828), while [`Signal.expiry`](/Users/sirichaparala/Desktop/Trading-bot-2026/core/models.py#L188) is still typed as `date`.

### Why it matters

This is the kind of inconsistency that causes fragile runtime behavior in order handling, serialization, logging, and future refactors. It may not fail immediately in every path, but it weakens confidence in the trading contract model.

### What to monitor later

- Any refactor touching `Signal` or `OptionQuote`
- Any failures around option order placement or expiry parsing
- Any type-checking or validation effort introduced later

---

## Issue 5: Feature pipeline is less complete than the architecture implies

- **Severity:** Medium
- **Area:** Features / ML data quality
- **Status:** Open
- **Files:**
- [`features/pipeline.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/features/pipeline.py#L23)
- [`features/pipeline.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/features/pipeline.py#L55)
- [`features/pipeline.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/features/pipeline.py#L60)
- [`features/pipeline.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/features/pipeline.py#L79)
- [`features/pipeline.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/features/pipeline.py#L126)

### What was observed

- The pipeline imports options and regime feature modules but does not use them
- The code still contains TODOs for options and regime features
- Historical generation stores JSONB vectors but does not store normalized feature rows

### Follow-up verification

Still open. The TODOs remain in [`features/pipeline.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/features/pipeline.py#L60), and historical generation still writes JSONB vectors without writing normalized feature rows in [`features/pipeline.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/features/pipeline.py#L79).

### Why it matters

The system reads as if it has a fuller multi-group feature architecture than it currently executes. That gap can create false confidence in model inputs, monitoring coverage, and downstream analytics.

### What to monitor later

- Any training or backtesting work that assumes options/regime features are present
- Any IC monitoring work that expects normalized historical feature rows
- Any discrepancy between docs and actual stored feature coverage

---

## Issue 6: Position monitor can trigger false premium-decay exits

- **Severity:** High
- **Area:** Position monitoring / exits
- **Status:** Resolved
- **Files:**
- [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L289)
- [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L314)
- [`execution/stop_manager.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/stop_manager.py#L138)

### What was observed

In the open-position monitor, `current_premium` starts at `0.0`. If the bot cannot find a matching live option quote in the chain, that default value is still passed into `stop_manager.check_stops(...)`.

With an open options trade whose `entry_premium > 0`, this causes the premium-decay stop logic to interpret the missing quote as a 100% premium loss and trigger a full exit.

### Follow-up verification

Resolved. A `premium_fetched` boolean tracks whether the chain lookup found a real quote. When the lookup fails, `entry_premium` is passed to `check_stops()` instead of `0.0` (which looks like a 100% loss). A warning is logged so the data miss is visible in logs. The premium decay check now only fires on an actual quote showing >= 40% loss from entry.

### Why it matters

This is a money-safety issue. A temporary market-data miss should not be converted into a forced stop-out. It can close healthy positions based on missing premium data rather than an actual option price.

### What to monitor later

- Any monitor-loop refactor touching option premium lookup
- Logs that show `premium_decay` exits without a corresponding premium quote
- Cases where option chain snapshots are delayed, sparse, or temporarily unavailable

---

## Issue 7: Pyramid add execution path builds an invalid `Signal`

- **Severity:** High
- **Area:** Pyramiding / execution
- **Status:** Resolved
- **Files:**
- [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L176)
- [`scripts/run_paper.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/run_paper.py#L212)
- [`core/models.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/core/models.py#L188)

### What was observed

`_execute_pyramid_add()` reconstructs a `Signal` before placing the add-on order. The current constructor call omits the required `expected_return` and `fingerprint` fields from the `Signal` dataclass.

### Follow-up verification

Resolved. `expected_return=None` and `fingerprint={}` added to the Signal constructor call in `_execute_pyramid_add()`. `expected_return=None` is the correct Phase 2 placeholder (the `passes_edge_threshold` property already handles `None` by returning `True`). `fingerprint={}` is appropriate for a mechanical add-on — there is no new setup fingerprint to record.

### Why it matters

The workflow spec treats pyramiding as part of active position management. If the add path crashes at runtime, the bot cannot execute one of the documented core position-management behaviors.

### What to monitor later

- Any production logs mentioning pyramid add trigger without a corresponding fill
- Any refactor of `Signal` construction outside the main scan path
- Any change to dataclass-required fields in [`core/models.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/core/models.py#L188)

---

## Issue 8: Pyramid trigger threshold is brittle at the 2.5% boundary

- **Severity:** Medium
- **Area:** Pyramiding / trigger math
- **Status:** Resolved
- **Files:**
- [`execution/pyramid_manager.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/pyramid_manager.py#L163)
- [`execution/pyramid_manager.py`](/Users/sirichaparala/Desktop/Trading-bot-2026/execution/pyramid_manager.py#L185)

### What was observed

The pyramid manager compares `move_pct` directly against the configured trigger percentage (`0.025`). In floating-point arithmetic, a mathematically exact `+2.5%` move can evaluate slightly below the threshold.

For example, with `entry_price = 210.0`, the expression `210.0 * 1.025` becomes `215.24999999999997`, and the computed move percentage becomes `0.024999999999999866`.

### Follow-up verification

Resolved. `move_pct` is now rounded to 8 decimal places before the threshold comparison in `check_add_triggers()`. `round((210.0 * 1.025 - 210.0) / 210.0, 8) = 0.025` — exactly at threshold, triggering correctly. The exact 2.5% and 5.0% boundaries both fire as expected in verification.

### Why it matters

The workflow spec defines leg 2 at a `+2.5%` move. Missing the exact boundary can make pyramiding behavior inconsistent and hard to trust, especially in tests and replayed paper-trading scenarios.

### What to monitor later

- Any trigger math that uses direct float equality or threshold comparisons
- Test cases that assert exact percentage boundaries
- Live logs where a trade moves to the documented threshold but no pyramid add is attempted

---

## Testing Note

Full suite run after all fixes applied:

```bash
venv/bin/python -m pytest -q
```

Observed:

- `289 passed`
- `14 errors`
- `1 warning` (unrelated coroutine warning in a risk-scenario test)

The `14` errors are still DB-backed integration setup failures trying to connect to PostgreSQL at `127.0.0.1:5432`, with `PermissionError: [Errno 1] Operation not permitted` in this sandboxed environment.

All workflow integration tests pass, the direct targeted repros for Issues 6–8 no longer reproduce, and those issues are closed. Full green end-to-end verification is still blocked here by the PostgreSQL access error rather than by failing assertions in the app code.

---

## Overall Opinion For Future Reference

This repo has stronger architecture and discipline than most personal trading projects. The code is organized, the intent is clear, and there is real thought behind the risk framework.

The honest caution is that it still behaves more like a sophisticated prototype than a production-trustworthy execution engine. The next time this gets hardened, the most important work is not adding more strategy complexity. It is tightening execution semantics, reconciling model contracts, and making the runtime behavior match the architecture the repo already claims to have.
