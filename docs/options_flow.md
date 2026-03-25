# Options Trading Flow — Step by Step

This document traces a complete options cycle: from the scan trigger to a live fill and through to
exit. References point to the actual source files for each step.

---

## Part 1 — Startup (run_paper.py)

Run with `python scripts/run_paper.py`.

| # | What happens | Where |
|---|---|---|
| 1 | Safety block: refuses to start in live mode | `run_paper.py:668` |
| 2 | Acquire instance lock — only one copy allowed | `run_paper.py:679` |
| 3 | DB connect + schema verification | `run_paper.py:691` |
| 4 | Assert `trade_mode == "options"` — options-only runtime | `run_paper.py:732` |
| 5 | Bootstrap VIX history into regime classifier | `run_paper.py:737` |
| 6 | Load persisted PDT counter state from DB | `run_paper.py:740` |
| 7 | Connect to broker (Alpaca or IBKR) | `run_paper.py:750` |
| 8 | Startup reconciliation: match broker positions vs DB open trades | `run_paper.py:762` |
| 9 | Wire event bus: `FILL_RECEIVED` → pdt_counter, kill_switch | `run_paper.py:774` |
| 10 | Start scan loop, position monitor loop, daily reset loop | `run_paper.py:~800` |

---

## Part 2 — Scan Cycle Entry (engine/scan_cycle.py)

Triggered every N minutes during market hours. Each numbered step corresponds to the `logger.info("Step N:")` lines in the code.

### Step 1 — Candidate Discovery

```
IBKR scanner (stage0_scanner_discovery_details)
        +
DB watchlist (instruments WHERE in_watchlist = true)   ← always ~57 tickers
        ↓
Merged deduplicated ticker list
```

- Scanner finds tickers with unusual volume, price momentum, etc.
- DB watchlist is always included as a baseline, even if the scanner is down.

Source: `scan_cycle.py:644`

---

### Regime Classification (between Steps 1 and 2)

SPY daily bars are loaded from DB. Technical features are computed, including ADX (Wilder-smoothed)
and Hurst exponent. The current VIX reading is fetched from the regime classifier's cached history.
Together these classify the market regime (`TRENDING_UP`, `TRENDING_DOWN`, `RANGING`, `VOLATILE`, etc.)
which later influences position size multiplier.

Source: `scan_cycle.py:675`

---

### Step 2 — Price Scan + Bar Readiness

For each ticker in the merged list:

1. **Snapshot price** — live bid/ask/last from broker (`stage1_snapshot_scan`). Tickers without a valid price are dropped.
2. **Instrument row** — looked up in `instruments` table. New scanner-found tickers get a row created inline.
3. **Daily bars** — loaded via `_load_local_daily_bars`:
   - Tries Alpaca first: `get_bars(ticker, "1Day", 380 days, limit=280)`.
   - Falls back to local `bars` DB table if Alpaca returns fewer than 30 bars.
4. **Readiness check** — `_classify_local_readiness`:
   - `warming` — fewer than 30 bars → skip
   - `unavailable` — last bar older than 10 days → skip
   - `ready` → proceed

Source: `scan_cycle.py:711`

---

### Step 2 (continued) — Candidate Qualification

For each `ready` ticker:

#### Minervini filter

```
check_stage2(bars)  → s2_pass, s2_fails
check_stage4(bars)  → s4_pass, s4_fails
```

| Mode | Behaviour |
|---|---|
| `stocks` | Hard gate: both fail → `continue` (drop ticker) |
| `options` | Advisory only: both failing is logged at DEBUG and the ticker proceeds. The real quality filter runs later in Step 5 (price/ADV20). |

Source: `scan_cycle.py:796`

#### Technical features

`compute_technical_features(bar_list)` computes: RSI-14, MACD, EMA 9/21/50/200, EMA alignment, ATR-14, ADX-14, price_vs_ma20, Bollinger, stochastic, volume surge, Hurst exponent.

#### Direction assignment (options mode)

| Condition | `option_type` |
|---|---|
| `s2_pass` | `CALL` |
| `s4_pass` only | `PUT` |
| Both fail (new post-fix) | `CALL` if `close > 20-day MA` else `PUT` |

`direction` is always `LONG` in options mode (we buy options, never sell short).

#### Confirming indicators (options mode)

For CALL: RSI ≥ 50 → `rsi_bullish`; MACD histogram > 0 → `macd_bullish`
For PUT: RSI ≤ 50 → `rsi_bearish`; MACD histogram < 0 → `macd_bearish`
Both: ADX ≥ 20 → `adx_trending`; volume surge → `volume_surge`

Source: `scan_cycle.py:803`, `scan_cycle.py:188`

---

### Step 3 — Build Signals

A `Signal` object is assembled for each qualified ticker with:
- `direction`, `thesis_direction`, `option_type`
- `strike` (rounded current price — will be refined at contract selection)
- `dte = 21` (default; overridden by live option chain selection)
- `ml_confidence = 0.65` (placeholder; overwritten by AI verdict)
- `confirming_indicators` list
- `fingerprint` dict: `stage2`, `stage4`, `gics_sector`, `beta_to_spy`, `snapshot_volume`, `snapshot_price`, `avg_dollar_volume_20`

Source: `scan_cycle.py:861`

---

### Step 4 — Signal Gate (9 checks)

All checks must pass. Any failure blocks the signal.

| # | Check | Pass condition |
|---|---|---|
| 1 | Minervini trend template | Stage 2 for CALLs, Stage 4 for PUTs |
| 2 | ML confidence | `ml_confidence >= signals.ml_confidence_threshold` (or high-override) |
| 3 | Confirming indicators | Count ≥ `options_policy.min_confirming_indicators` (1 for aggressive, 3 for stable) |
| 4 | Risk/reward ratio | `expected_return / execution_cost >= signals.min_rr_ratio` |
| 5 | Edge threshold | `expected_return >= 2 × execution_cost` |
| 6 | Portfolio risk | Sector concentration, correlation, beta cap |
| 7 | Kill switch | Not triggered |
| 8 | Drawdown | `drawdown_tracker.can_trade()` |
| 9 | PDT | Day trade count < limit (or caution mode: require high conviction) |

Source: `strategy/signal_gate.py:52`

---

### Step 5 — Approval (two paths)

Gate-passing signals are sorted by snapshot volume (highest first).

#### Path A — Aggressive paper options (mechanical approval)

Active when `is_paper=true AND options_mode="aggressive"`.
AI is bypassed entirely.

For each signal:

1. **Underlying quality check** (`_passes_mechanical_underlying_quality`):
   - Ticker format valid (1–5 uppercase letters)
   - `snapshot_price >= options_policy.min_underlying_price` ($15 aggressive / $20 stable)
   - `avg_dollar_volume_20 >= options_policy.min_underlying_adv20` ($50M aggressive / $100M stable)
2. **Live option contract preflight** (`deps.fetch_live_option_quote`):
   - Fetches the best-fit contract from the live chain matching DTE range and delta target.
   - If no tradable quote exists → mechanical reject.
3. **Mechanical verdict** (`_build_mechanical_approval_verdict`):
   - Base conviction = 65; increments for confirming indicators, snapshot volume, option volume/OI.
   - Capped at 55–90.
   - `key_risk`: `theta_decay` / `spread_widening` / `short_dte_decay`

Source: `scan_cycle.py:994`

#### Path B — AI verdict (stable mode)

For each signal:

1. **Enrich candidate** — pulls live price, analyst consensus, news headlines, sentiment score, earnings calendar from research service.
2. **AI verdict** (`ai_verdict.evaluate`) — sends enrichment + technicals + trade context to Claude API. Returns `conviction` (0–100), `recommendation`, `key_risk`, `reasoning`.
3. **Conviction threshold** — `options_policy.min_ai_conviction` (35 aggressive / 65 stable). Signals below threshold are rejected.

Source: `scan_cycle.py:1096`

---

### Step 8 — Macro Filter

For each AI/mechanically-approved signal, `macro_filter.check(regime, vix, ticker)` runs. It can
block a trade or reduce `size_multiplier` based on regime and VIX level.

Source: `scan_cycle.py:1251`

---

### Step 9 — Portfolio Construction

`portfolio_constructor.construct(signals, risk_state, account_value, max_risk_pct)` selects the
final set of trades within overall risk budget. `max_risk_pct` comes from `options_policy.max_risk_per_trade_pct`
(2% aggressive, cfg.risk default for stable).

Source: `scan_cycle.py:1281`

---

### Step 10 — Execution (options path)

For each allocated signal:

1. **Fetch live option quote** (or use preflight quote from mechanical approval path).
2. **Position sizing** (`calculate_position_size`):
   ```
   risk_budget = account_value × max_risk_per_trade_pct
   stop_price  = ask × (1 − premium_decay_stop_pct)
   contracts   = risk_budget / ((ask − stop_price) × 100)
   ```
   Multiplied by:
   - `regime_multiplier` — from regime classifier (VIX-based, 0.5–1.0)
   - `streak_multiplier` — from drawdown/streak tracker
   - `drawdown_multiplier` — from drawdown tracker
   - `mode_multiplier` — `options_policy.position_size_multiplier` (1.0 aggressive, 0.85 stable)
   - `fill_tracker.size_multiplier` — 1.0 / 0.75 / 0.0 based on slippage quality
3. **Max premium check** — single-trade premium must not exceed portfolio single-trade cap.
4. **Portfolio premium cap** — `current_live_premium + cycle_reserved + new_premium ≤ account × max_premium_at_risk_pct`.
5. **Execute** via `execution_service.execute(ExecutionIntent(asset_class="option", ...))` →
   `order_manager.execute_entry(signal, contracts, option_quote)`.

Source: `scan_cycle.py:1371`

---

## Part 3 — Order Execution (execution/order_manager.py)

### Spread-Based Execution Policy

| Bid-ask spread | Action | Limit price |
|---|---|---|
| ≤ 5% | Marketable limit | Cross to ask (BUY) or bid (SELL), 10s timeout |
| 5–10% | Passive limit | Mid, 30s timeout; escalate to market if aggressive paper |
| > 10% | Cancel | Too illiquid — do not trade |

Aggressive paper options mode (`force_market_entry=True`) overrides all of the above and routes
directly as a market order.

Source: `order_manager.py:82`

### Fill Handling (on success)

1. Record trade in `trades` table via `_record_trade_entry` — returns `trade_id`.
2. `fill_tracker.record_fill(trade_id, expected=mid, actual=fill_price, spread_at_signal=ask−bid)` — updates rolling 20-fill slippage window and publishes `SLIPPAGE_ALERT` or `SLIPPAGE_HALT` if thresholds exceeded.
3. Back in `scan_cycle.py`: `stop_manager.register_stop(trade_id, direction, entry_underlying, atr, entry_premium)`.
4. `pyramid_manager.start_pyramid(trade_id, ticker, direction, entry_price, total_contracts)`.

Source: `order_manager.py:496`, `scan_cycle.py:1454`

---

## Part 4 — Position Monitoring (run_paper.py)

`_position_monitor_loop` runs every 60 seconds during market hours.

For each open option trade in the DB:

### Priority exit checks (in order)

| Check | Condition | Action |
|---|---|---|
| Earnings proximity | Days to nearest earnings ≤ `settings.earnings.force_exit_options_days_before` | Force exit: `earnings_proximity` |
| DTE floor | Remaining DTE < `options_policy.min_remaining_dte_exit` (5 aggressive / 7 stable) | Force exit: `remaining_dte_floor` |
| Stale quote | No live option quote for 3 consecutive monitor cycles AND DTE ≤ threshold | Force exit: `stale_option_quote` |

### Normal exit logic

1. **Fetch underlying snapshot** — current stock price.
2. **Fetch live option chain** — match contract by right/expiry/strike.
3. **Trend reversal check** (`_detect_underlying_trend_reversal`):
   - Fetches last 14h of 15-minute bars.
   - Uses only fully-closed bars (no current partial bar).
   - CALL: triggers if last 2 bars have `close < EMA20` AND `EMA8 < EMA20`.
   - PUT: triggers if last 2 bars have `close > EMA20` AND `EMA8 > EMA20`.
4. **Build `MonitoredPosition` snapshot** — computes `unrealized_pnl_pct = (current_premium / entry_price) - 1`, `dte`, `spread_pct`.
5. **`ExitStrategy.decide(position)`** — applies `ExitRules`:

| Exit reason | Trigger |
|---|---|
| `trend_reversal` | Trend reversal flag set |
| `take_profit` | `unrealized_pnl_pct >= take_profit_pct` (default 35%) |
| `stop_loss` | `unrealized_pnl_pct <= −stop_loss_pct` (default −15%) |
| `low_dte` | `dte <= min_dte_exit` (default 3 days) |
| `spread_widening` | `spread_pct >= max_spread_pct` (default 18%) → action=`review`, not hard exit |
| (hold) | None of the above |

> Note: The `options_policy` profit-trim ladder (first/second/final trim targets, time stop,
> DTE-tiered decay stop) is defined in `strategy/options_policy.py` but routed through the
> `ExitStrategy` in `engines/options/exits.py`. The full policy ladder integration is a planned
> enhancement — currently the `ExitRules` defaults govern exit decisions.

Source: `run_paper.py:417`, `engines/options/exits.py`

---

## Part 5 — Exit Execution

`_exit_trade(trade_id, contracts, reason)` → `order_manager.execute_option_exit` → same spread
policy as entry but in the SELL direction. Fill is recorded to DB via `_record_trade_exit`.

---

## Key Configuration Parameters

All policy values live in `strategy/options_policy.py:resolve_options_policy()`.

| Parameter | Aggressive paper | Stable |
|---|---|---|
| `max_risk_per_trade_pct` | 2% | `cfg.risk` default |
| `min_underlying_price` | $15 | $20 |
| `min_underlying_adv20` | $50M | $100M |
| `min_dte` / `max_dte` | 14–45 | 14–30 |
| `preferred_dte` | 14–30 | 18–28 |
| `delta_min/max/target` | 0.25–0.70 / 0.45 | 0.30–0.45 / 0.35 |
| `max_spread_pct` | 10% | 8% |
| `min_open_interest` | 250 | 1,000 |
| `min_daily_volume` | 50 | 250 |
| `min_confirming_indicators` | 1 | 3 |
| `min_ai_conviction` | 35 (bypassed) | 65 |
| `position_size_multiplier` | 1.00 | 0.85 |
| `force_market_entry` | yes | no |
| `first_profit_trim` | +30% → trim 25% | +25% → trim 25% |
| `second_profit_trim` | +60% → trim 25% | +50% → trim 50% |
| `final_profit_exit` | +100% | +100% |
| `time_stop_days` | 10 days | 14 days |
| `decay_stop_short_dte` | 20% loss | 25% loss |
| `min_remaining_dte_exit` | 5 | 7 |

---

## Slippage Guardrails (execution/fill_tracker.py)

Rolling 20-fill window. Baseline = `settings.risk.max_daily_slippage_pct × 10,000` bps.

| Avg slippage | Effect |
|---|---|
| Normal | `size_multiplier = 1.0` |
| ≥ 1.5× baseline | `SLIPPAGE_ALERT` event, `size_multiplier = 0.75` |
| ≥ 2.0× baseline | `SLIPPAGE_HALT` event, `size_multiplier = 0.0` (blocks new trades) |

Resets every trading day via `fill_tracker.daily_reset()`.

---

## Data Flow Diagram (simplified)

```
run_paper.py
└── scan_loop (every N min, market hours)
    └── scan_cycle.run_scan_cycle()
        │
        ├── Step 1: scanner + DB watchlist  →  ticker pool
        ├── Regime: SPY bars + VIX          →  current_regime
        ├── Step 2: snapshot prices, bars, readiness filter
        │           Minervini (advisory in options mode)
        │           technical features
        │           direction: S2→CALL / S4→PUT / MA20 fallback
        │
        ├── Step 3: build Signal objects
        ├── Step 4: SignalGate (9 checks)
        ├── Step 5: approval
        │           ├── aggressive paper → mechanical preflight
        │           └── stable          → AI verdict (Claude API)
        ├── Step 8: macro filter
        ├── Step 9: portfolio construction
        └── Step 10: execution
                    ├── live option quote
                    ├── position sizing
                    ├── premium cap check
                    └── order_manager.execute_entry()
                                └── broker order (limit/market)
                                    fill → DB + fill_tracker + stop + pyramid

run_paper.py
└── monitor_loop (every 60s, market hours)
    └── _monitor_open_option_positions()
        ├── earnings proximity check      → force exit
        ├── DTE floor check               → force exit
        ├── stale quote check             → force exit (after 3 misses)
        ├── 15min trend reversal (EMA8/EMA20)
        ├── MonitoredPosition snapshot (pnl%, dte, spread%)
        └── ExitStrategy.decide()
            ├── trend_reversal            → exit
            ├── take_profit (≥+35%)       → exit
            ├── stop_loss (≤−15%)         → exit
            ├── low_dte (≤3)              → exit
            └── spread_widening (≥18%)    → review
```
