# Trading Bot — Core Workflow Specification

**Purpose:** Authoritative reference for automation agents writing or running integration tests.
**Last updated:** 2026-03-17 (review-feedback fixes: earnings monitor, AI timeout, DTE interval, PDT caution, max hold, structured rejection logging)
**Covers:** Options flow, Stocks flow, Position monitoring loop, Exit paths.

---

## 1. Shared Pre-conditions (both flows)

Before any trade can execute, the following must be true:

| Check | Module | Method |
|---|---|---|
| DB connected + healthy | `db.connection.DatabasePool` | `db.health_check()` |
| Broker connected | `data.brokers.active_broker` | `active_broker.connect()` |
| Kill switch not triggered | `risk.kill_switch.KillSwitch` | `kill_switch.triggered == False` |
| Daily loss cap not breached | `risk.kill_switch` | `kill_switch.daily_realized_pnl > -cap` |
| Max open positions not reached | `risk.portfolio_risk` | `portfolio_risk.position_count < settings.risk.max_open_positions` |
| PDT limit not breached (< $25k accounts) | `risk.pdt_counter` | `pdt_counter.can_trade(is_day_trade)` |
| PDT caution mode (1 slot left) | `risk.pdt_counter` | `pdt_counter.caution_mode` — only allows signals with `ml_confidence >= high_confidence_override` (0.80) |

---

## 2. Scan-to-Entry Pipeline (Steps 1–10, both flows)

Both flows share the same discovery and signal qualification pipeline. They diverge only at Step 10 (order execution).

### Step 1 — Scanner Discovery
- **Module:** `data.market_data.MarketDataPipeline`
- **Method:** `stage0_scanner_discovery() → list[str]`
- **Output:** list of ticker symbols
- **Merges with:** DB instruments table (DB tickers take priority)

### Step 1b — Regime Classification
- **Module:** `strategy.regime_classifier.RegimeClassifier`
- **Method:** `classify(adx, hurst, vix) → Regime`
- **Input:** SPY daily bars (≥ 60 required)
- **Output:** `Regime` enum value, stored as `regime_classifier.current_regime`
- **Fallback:** stays `Regime.UNKNOWN` if insufficient bars

### Step 2 — Snapshot + Technicals + Minervini
- **Module:** `data.market_data`, `features.technical`, `strategy.minervini_filter`
- **Methods:**
  - `stage1_snapshot_scan(tickers) → list[dict]` — real-time prices
  - `compute_technical_features(bars) → dict` — ATR, RSI, MACD, ADX, Hurst, etc.
  - `check_stage2(bars) → (bool, list[str])` — bullish template
  - `check_stage4(bars) → (bool, list[str])` — bearish template
- **Requires:** ≥ 252 daily bars per ticker
- **Output:** `qualified` list with direction + features

### Step 3 — Greeks (options only, informational)
- Top 8 candidates by volume ranked for streaming

### Step 4 — External Enrichment
- **Modules:** `data.polygon_client`, `data.finnhub_client`
- **Fetches:** news headlines, sentiment score, analyst consensus, earnings calendar
- **Rate limit:** sequential (Polygon free tier: 5 req/min)

### Step 5 — Signal Construction
- **Model:** `core.models.Signal`
- **Key fields set here:** `instrument_id`, `ticker`, `direction`, `option_type`, `strike` (ATM approx), `regime`, `ml_confidence` (passthrough 0.65)

### Step 6 — Signal Gate (9 mechanical checks)
- **Module:** `strategy.signal_gate.SignalGate`
- **Method:** `evaluate(signal, bars, risk_state, open_positions) → GateResult`
- **Checks include:** ML confidence, R:R ratio, sector cap, beta cap, PDT, kill switch, correlation, duplicate ticker, max positions
- **PDT caution sub-check:** when `pdt_counter.caution_mode == True` (exactly 1 slot remains), signal must have `ml_confidence >= settings.signals.high_confidence_override` (0.80); low-conviction signals are blocked to preserve the slot
- **Output:** `result.passed: bool`, `result.checks_failed: list[str]`
- **Rejection logging:** each failed check emits a structured JSON log line: `{"event":"trade_rejected","ticker":...,"gate":...,"failing_value":...,"timestamp":...}` for grep-able post-session analysis

### Step 7 — AI Verdict
- **Module:** `strategy.ai_verdict.AIVerdictEngine`
- **Method:** `evaluate(...) → AIVerdict`
- **Threshold:** `verdict.conviction >= settings.ai_verdict.min_conviction` (default 70)
- **Sets:** `signal.ml_confidence = verdict.conviction / 100.0`
- **Timeout:** `asyncio.wait_for()` with `settings.ai_verdict.max_latency_ms` (default 3000ms); on timeout returns `conviction=0, key_risk="ai_timeout"`
- **Unavailable policy (`settings.ai_verdict.ai_unavailable_policy`):**
  - `"reject"` (default): `conviction=0` blocks the trade; logged with `key_risk` of `"ai_timeout"` or `"api_error"`
  - `"skip"`: bypasses AI gate entirely; trade passes on mechanical gates alone; logs `key_risk="ai_skipped"`

### Step 8 — Macro Filter
- **Module:** `strategy.macro_filter.MacroFilter`
- **Method:** `check(regime, vix, ticker) → MacroResult`
- **Blocks on:** FOMC days, earnings today, VIX crisis (> 90th percentile)
- **Output:** `result.allowed: bool`, `result.size_multiplier: float`

### Step 9 — Portfolio Construction + Position Sizing
- **Module:** `strategy.portfolio_constructor.PortfolioConstructor`
- **Method:** `construct(signals, risk_state, account_value) → list[Allocation]`
- **Position size for options:** `calculate_position_size(account_value, entry_price=option_quote.ask, stop_price=ask*(1-decay_stop_pct), ...)`
- **Position size for stocks:** `risk_budget / (price × 5% stop_distance)`

---

## 3. Options Flow — Step 10 (Execution + Registration)

### 3a. Fetch Live Option Quote
- **Function:** `_fetch_live_option_quote(signal, current_price) → OptionQuote | None`
- **Source:** `active_broker.get_option_chain(ticker)`
- **Selection:** ATM contract, 7–45 DTE, preferred 14–30 DTE, spread ≤ 10%
- **`OptionQuote.expiry` type:** `datetime.date` (not string)

### 3b. Execute Option Entry
- **Method:** `order_manager.execute_option_entry(signal, contracts, option_quote, leg="entry_1")`
- **Broker routing:**
  - Alpaca → `active_broker.place_option_order()` + `alpaca_conn.wait_for_fill()`
  - IBKR → delegates directly to `execute_entry()` (no double-order)
- **Spread policy:** ≤5% marketable limit, 5–10% passive 30s, >10% cancel
- **DB write:** `trades` table INSERT via `_record_trade_entry()`
- **Returns:** `OrderResult(success, trade_id, fill_price, contracts, slippage, ...)`

### 3c. Stop Registration (immediately after fill)
- **Method:** `stop_manager.register_stop(trade_id, direction, entry_underlying, atr, entry_premium)`
- **Critical:** `entry_underlying` = current underlying stock price (NOT option fill price)
- **Critical:** `entry_premium` = option fill price (the premium paid)
- **ATR fallback:** `features["atr_14"]` or `current_price × 2%`
- **Registered fields:** `atr_stop_price`, `entry_underlying`, `entry_premium`, `decay_threshold`

### 3d. Pyramid Tracking Start (immediately after fill)
- **Method:** `pyramid_manager.start_pyramid(trade_id, ticker, direction, entry_price, total_contracts)`
- **Critical:** `entry_price` = underlying stock price (not option premium)
- **Leg split:** 50% / 30% / 20% (floor division, remainder to leg 1)
- **Triggers:** leg 2 at +2.5% move, leg 3 at +5.0% move

---

## 4. Stocks Flow — Step 10 (Execution + Registration)

### 4a. Execute Stock Entry
- **Method:** `order_manager.execute_stock_entry(signal, shares, current_price)`
- **Broker routing:** `active_broker.place_order()` (broker-agnostic)
  - Alpaca → `alpaca_conn.wait_for_fill()`
  - Other → immediate fill assumed at `current_price`
- **DB write:** `trades` table INSERT via `_record_stock_trade()` (option_contract = "STOCK:ticker:order_id[:8]")

### 4b. Stop Registration
- Same as options: `entry_underlying=current_price`, `entry_premium=0.0`

### 4c. Pyramid Tracking Start
- Same as options: `entry_price=current_price`

---

## 5. Position Monitor Loop

**Function:** `_position_monitor_loop()` (background asyncio task, started in `startup()`)
**Interval:** DTE-scaled — `_get_monitor_interval(open_trades) → int`

| Condition | Sleep interval |
|---|---|
| Stocks mode (no DTE) or all DTE ≥ 21 | 60s |
| Min DTE 8–20 | 30s |
| Min DTE 8–20 (< 21) | 15s |
| Min DTE ≤ 7 | 10s |

In stocks mode all DTE fields are `None`, so the interval is always 60s with zero behavior change.

**Active only when:** `market_clock.is_market_open() == True`

### Per-trade logic (in order):

```
for each open trade in DB:
    0a. Earnings proximity check       →  _get_nearest_earnings_date(ticker)  [4-hour TTL cache per ticker]
        → If days_to_earnings <= settings.earnings.force_exit_[stocks|options]_days_before:
            log structured warning (ticker, days_to_earnings, trade_id)
            _exit_trade(trade_id, remaining_contracts, reason="earnings_proximity", is_partial=False)
            send Telegram alert
            continue
    0b. Max hold check
        → days_held = (today - entry_date).days
        → hold_limit: stocks → settings.risk.max_hold_days_stocks (default 20)
                       options → dte // 2  (if max_hold_days_options == 0, else configured value)
        → If days_held >= hold_limit:
            log warning, _exit_trade(..., reason="max_hold"), send Telegram, continue
    1. Fetch current underlying price  →  market_data_pipeline.stage1_snapshot_scan([ticker])
    2. Fetch current option premium    →  active_broker.get_option_chain(ticker)  [options only]
    3. Check stops                     →  stop_manager.check_stops(trade_id, underlying, premium)
       → If triggered:
           a. _exit_trade(trade_id, remaining_contracts, reason, is_partial=False)
           b. Cleanup: remove from stop_manager, pyramid_manager, _profit_targets_hit
           c. Send Telegram alert
           d. continue (skip remaining checks for this trade)
    4. Update trailing stop            →  stop_manager.update_trailing(trade_id, underlying)
    5. Check profit targets            →  _check_profit_targets(trade_id, stop, underlying, remaining)
    6. Check pyramid adds              →  pyramid_manager.check_add_triggers(trade_id, underlying)
       → If triggered:
           _execute_pyramid_add(trade_id, ticker, leg, underlying)
```

### Earnings cache
- `_earnings_cache: dict[str, tuple[date | None, datetime]]` — ticker → (nearest_earnings_date, fetched_at)
- TTL: 4 hours per ticker. Multiple open legs on the same ticker hit Finnhub once per TTL window.
- Past dates are excluded; `None` means no upcoming earnings found.

---

## 6. Stop Logic

### ATR Stop
- **Trigger (LONG):** `current_underlying <= stop.atr_stop_price`
- **Trigger (SHORT):** `current_underlying >= stop.atr_stop_price`
- **Trailing (LONG):** when new high made → `new_stop = new_high - (multiplier × atr)`; only raises
- **Trailing (SHORT):** when new low made → `new_stop = new_low + (multiplier × atr)`; only lowers

### Premium Decay Stop
- **Formula:** `decay_pct = 1.0 - (current_premium / entry_premium)`
- **Trigger:** `decay_pct >= decay_threshold` (default 40%)
- **Only fires when:** `entry_premium > 0` (options only)

---

## 7. Profit Target Ladder (Rule 8)

ATR multiples calculated from `entry_underlying`, NOT from option premium.

| Level | Condition | Action | In-memory key | Config flag |
|---|---|---|---|---|
| 1x ATR | `move / atr >= 1.0` | Move ATR stop to breakeven (no exit) | `"1x"` | `profit_taking.breakeven_at_1x` |
| 2x ATR | `move / atr >= 2.0` | Exit 25% of remaining contracts | `"2x"` | `profit_taking.take_25pct_at_2x` |
| 3x ATR | `move / atr >= 3.0` | Exit 25% of remaining contracts | `"3x"` | `profit_taking.take_25pct_at_3x` |
| 5x ATR | `move / atr >= 5.0` | Exit all remaining contracts | `"5x"` | `profit_taking.take_50pct_at_5x` |

- Each level fires **at most once** per trade (tracked in `_profit_targets_hit[trade_id]` set)
- `move` = `current_underlying - entry_underlying` (LONG) or `entry_underlying - current_underlying` (SHORT)
- On failed exit: level key is discarded from the set → retried next 60s cycle
- On 5x full exit: `_profit_targets_hit[trade_id]` removed, stops + pyramid cleaned up

---

## 8. Partial Exit Recording

**Method:** `order_manager._record_partial_exit(trade_id, exit_price, contracts, reason)`

1. INSERT into `trade_legs` (`leg_type="partial_exit"`, `order_type=reason`)
2. UPDATE `trades SET contracts = contracts - N` RETURNING remaining
3. If `remaining <= 0`: UPDATE `trades SET status='closed', exit_time=now, exit_price=N, stop_type_hit=reason`

---

## 9. Full Exit Recording

**Method:** `order_manager._record_trade_exit(trade_id, exit_price, contracts, reason)`

- UPDATE `trades SET exit_time, exit_price, status='closed', stop_type_hit=reason WHERE trade_id=N`

---

## 10. Exit Routing

**Function:** `_exit_trade(trade_id, contracts, reason, is_partial) → bool`

| `settings.trade_mode` | Method called |
|---|---|
| `"options"` | `order_manager.execute_option_exit(trade_id, contracts, reason, is_partial)` |
| `"stocks"` | `order_manager.execute_stock_exit(trade_id)` |

---

## 11. Key Invariants (assert in tests)

1. `stop.entry_underlying` must equal the underlying stock price at entry, never the option premium
2. `pyramid_manager.get_state(trade_id).entry_price` must equal the underlying price
3. `OptionQuote.expiry` is always a `datetime.date` object, never a string
4. `execute_option_entry()` for IBKR must NOT call `active_broker.place_option_order()` before delegating
5. Profit target levels are idempotent — a level key already in `hits` must never trigger again
6. After a stop triggers and exit succeeds: `stop_manager.get_stop(trade_id) == None`
7. Partial exits must keep `trades.status = 'open'` until `contracts == 0`
8. `_profit_targets_hit` entry is cleaned up on full exit (stop or 5x target)
9. `pdt_counter.caution_mode` must be `False` when `swing_only_mode` is `True` (harder gate supersedes)
10. AI verdict timeout must return `conviction=0` and `key_risk="ai_timeout"` — never block the event loop
11. Earnings proximity exit must `continue` after `_exit_trade()` — must not proceed to price fetch
12. Max hold exit must `continue` after `_exit_trade()` — must not proceed to price fetch
13. Monitor loop interval is always 60s when all open trades have `dte IS NULL` (stocks mode)

---

## 12. Mocking Strategy for Tests

| Dependency | How to mock | Key return values |
|---|---|---|
| `active_broker` | `AsyncMock` with `place_option_order`, `place_order`, `get_option_chain`, `get_positions`, `get_account`, `cancel_order` | `BrokerOrder(order_id="test-order-123")`, snapshots list |
| `alpaca_conn.wait_for_fill` | `AsyncMock(return_value=(True, fill_price))` | `(True, 5.20)` |
| `db` | `AsyncMock` with `fetchrow`, `fetch`, `execute`, `fetchval` | trade row dicts, `trade_id=42` |
| `market_data_pipeline.stage1_snapshot_scan` | `AsyncMock(return_value=[{"ticker": "AAPL", "last": 210.0}])` | price dicts |
| `telegram_alerter.send_message` | `AsyncMock()` | no-op |
| `stop_manager` | Use REAL instance, call `remove_stops()` in teardown | actual stop objects |
| `pyramid_manager` | Use REAL instance, call `remove()` in teardown | actual state objects |
| `_profit_targets_hit` | Clear the real dict before each test | `{}` |
| `finnhub_client.get_earnings_calendar` | `AsyncMock` returning list of earnings entries | `[{"date": "2026-03-20", ...}]` |
| `_earnings_cache` | Clear module-level dict before each test | `{}` |
| AI verdict timeout | `unittest.mock.patch("asyncio.wait_for", side_effect=asyncio.TimeoutError)` | `AIVerdictResult(conviction=0, key_risk="ai_timeout")` |
