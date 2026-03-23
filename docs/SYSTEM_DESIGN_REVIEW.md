# System Design Review — Trading Bot 2026

**Date:** 2026-03-20
**Branch:** reset/simplified-options-engine
**Mode:** Paper trading, Alpaca, options aggressive

---

## Executive Summary

This is an AI/ML options trading bot for US equities running on a ~$100K Alpaca paper account. It is written in Python 3.11 with PostgreSQL for persistence and asyncio for concurrency. The execution broker is Alpaca (stocks and options). IBKR is an optional scanner source that fails gracefully if unavailable.

The active configuration is `broker: alpaca`, `trade_mode: options`, `mode: paper`, `options_mode: aggressive`. In aggressive paper mode, AI approval (Claude Sonnet) is bypassed entirely — a mechanical approval step replaces it. AI is only active in stable mode.

The scan cycle runs every N minutes during market hours, progressing through 10 steps from candidate discovery to order execution. A background monitor loop handles exits independently.

**Current state:** The test suite has 458 passing tests and 19 pre-existing failures. The bot can execute trades end-to-end. However, four critical defects make the current trade logic economically unsound for options. The top two — no IV rank check and no entry trigger — mean the system can buy expensive options on stale setups and consistently lose to theta decay even when directionally correct.

The next two weeks of work should be: fix the four broken mechanics, add IVR gating, add entry trigger freshness check, and get the bot to 3-5 trades/week with clean stop execution.

---

## 1. Architecture Overview

### Brokers

| Broker | Role | Required |
|--------|------|----------|
| Alpaca | All execution, market data, option chain quotes | Yes |
| IBKR | Scanner discovery only | No (graceful fallback) |

### Runtime

- Python 3.11, asyncio
- PostgreSQL (positions, bars, watchlist, trade log)
- Anthropic Claude Sonnet (bypassed in aggressive paper mode)
- Polygon.io (integrated, not yet used for IVR)

### Key Modules

| Module | Purpose |
|--------|---------|
| `engine/scan_cycle.py` | 10-step scan orchestration (~1430 lines) |
| `strategy/options_policy.py` | Policy tables for aggressive/stable modes |
| `strategy/signal_gate.py` | 9-check pre-trade gate |
| `strategy/portfolio_constructor.py` | Scoring, ranking, constraint enforcement |
| `risk/portfolio_risk.py` | Sector/beta/correlation checks |
| `execution/order_manager.py` | Alpaca + IBKR order routing |
| `execution/stop_manager.py` | Dual ATR + premium decay stops |
| `scripts/run_paper.py` | Main trading loop + position monitor |
| `data/options_chain.py` | Option chain fetching, contract selection |
| `data/market_data.py` | Alpaca snapshots, IBKR scanner |

---

## 2. Scan Cycle — 10 Steps

### Step 1: Scanner Discovery
- IBKR scanner (optional, falls back to empty if unavailable)
- DB watchlist (~50 tickers)
- Merged and deduplicated

### Step 2: Price Scan + Bar Readiness
- Alpaca snapshots for all candidates
- Check DB for 252 daily bars (1 year)
- Same-cycle backfill: if bars missing, fetch from Alpaca historical (20s budget)
- Tickers without 252 bars are skipped ("warming")

### Step 3: Minervini Filter
- Stage 2 (bullish): MA stack, 52-week high proximity, 200MA slope → CALL signal
- Stage 4 (bearish): below all MAs, breakdown → PUT signal
- Both checked per ticker; either pass qualifies

### Step 4: Signal Gate (9 checks, all must pass)
1. Minervini re-check (redundant with step 3 — known defect)
2. ML confidence (dead — hardcoded 0.65 always passes 0.60 threshold)
3. Confirming indicators (min 1 in aggressive: RSI directional, MACD directional, ADX, volume_surge)
4. R/R ratio (expected_return / execution_cost >= 3:1)
5. Edge threshold (expected_return >= 2× execution_cost)
6. Portfolio risk (sector cap, beta cap, correlation — bypassed in aggressive paper mode except duplicate ticker check)
7. Kill switch
8. Drawdown tracker
9. PDT counter

### Step 5: Approval
**Aggressive paper mode (active):**
- Mechanical approval, no AI
- Underlying quality check: price >= $15, ADV20 >= $50M
- Live option contract preflight via Alpaca
- Synthetic conviction score 55–90 based on liquidity signals

**Stable / stocks mode:**
- Claude Sonnet verdict, minimum conviction 35 (standard) or 65 (stable)

### Step 6: Macro Filter
- FOMC days, VIX spike gates, regime gates

### Step 7: Portfolio Construction
- Score and rank candidates
- Bull/bear interleaving
- Sector cap + beta cap (bypassed in aggressive paper mode)
- Max open positions cap enforced

### Step 8: Execution Sizing
- ATR-based stop, max 2% risk per trade
- Per-trade premium cap check
- Cycle-level premium cap: live book + cycle fills + proposed <= 8% of account

### Step 9: Order Execution Policy (Alpaca)
| Spread | Order type | Wait |
|--------|-----------|------|
| <= 5% | Limit at ask | 30s |
| 5–10% | Limit at mid | 30s |
| > 10% | Skip (too illiquid) | — |

On timeout: cancel, return no fill.

### Step 10: Exits (Background Monitor Loop)
- Monitor interval is DTE-scaled: 30s (DTE >= 21), 15s (DTE 8–20), 10s (DTE <= 7)
- **Dual stop system:**
  - ATR stop: entry_underlying ± 2×ATR (trailing, only tightens)
  - Premium decay stop: 40% loss from entry premium (flat, DTE-blind — known defect)
- **Profit ladder (underlying ATR multiples):** 2×→exit 25%, 3×→exit 25%, 5×→exit 50%
- **Options profit trim (aggressive strategy C):** +15% premium gain → exit 100%
- Exit orders: market orders, 60s wait (wasteful — known defect)
- On timeout: cancel, position stays open, retries on next monitor cycle

---

## 3. Options Policy — Aggressive Mode (Active)

| Parameter | Value |
|-----------|-------|
| Max risk per trade | 2% |
| DTE range | 5–45 days (preferred 10–30) |
| Delta range | 0.25–0.70 (target 0.45) |
| Max spread | 10% or 8× mid |
| Min open interest | 250 |
| Min daily volume | 50 |
| Min confirming indicators | 1 |
| Min AI conviction | 35 (irrelevant in mechanical mode) |
| Exit strategy | C: first profit at +15% premium, exit 100% |

---

## 4. Recent Fix — Portfolio Beta Counting

**Before:** `sum(beta × contracts)` — multi-lot positions caused the beta total to explode, making the beta cap fire incorrectly on normal positions.

**After:** `sum(beta)` per underlying — one beta contribution per ticker name, regardless of contract count.

---

## 5. What Is Working

- End-to-end scan-to-execution pipeline functional
- Alpaca option chain fetching and contract selection
- Dual stop system (ATR + premium decay) active in monitor loop
- DTE-scaled monitoring interval
- Bull/bear interleaving in portfolio construction
- Same-cycle bar backfill (avoids missing-bar warmup stalls)
- Graceful IBKR fallback (bot runs without IBKR)
- Cycle-level premium cap (portfolio-level cost control)
- Order routing policy (spread-based limit/skip logic)
- 458 tests passing, no new regressions on this branch

---

## 6. What Is Broken

### Critical — directly causes losing trades

**1. No IV rank check**
The bot buys options without knowing whether implied volatility is cheap or expensive. When IVR is high (e.g., 70%+), buying premium is expensive — even if the stock moves in your direction, IV collapse erases the gain. This is the single most important missing check.

**2. No entry trigger / catalyst detection**
Minervini Stage 2 is a condition, not an event. A stock can be in Stage 2 for months. Options are time-limited instruments — theta costs money every day. Buying a Stage 2 stock with no fresh momentum signal is buying an expensive bet on something that may continue drifting sideways.

**3. Put discovery is structurally broken**
IBKR scanner surfaces momentum/bullish names. The only bearish candidates come from DB watchlist tickers that happen to be in Stage 4 breakdown. There is no dedicated bearish scan path. This makes the put side of the book nearly impossible to populate intentionally.

**4. Dead ML confidence check**
Signal gate check #2 hardcodes ML confidence at 0.65, which always passes the 0.60 threshold. The check does nothing. It wastes gate evaluation time and creates a false impression that ML is filtering trades.

### Moderate — causes inefficiency or incorrect behavior

**5. Redundant Minervini check in signal gate**
Step 3 already filters for Stage 2/4. Signal gate check #1 repeats the same computation. Double work every cycle.

**6. 25 technical indicators computed, only 4 used**
The feature pipeline computes RSI, MACD, ADX, Bollinger Bands, Stochastics, and ~20 others. Only rsi_14, macd_histogram, adx_14, and volume_surge are used as confirming indicators. Approximately 200 lines of dead computation run every cycle.

**7. 40% premium decay stop is DTE-blind**
A flat 40% loss threshold regardless of DTE is too tight for long-DTE options (theta alone can eat 40% over weeks) and potentially too loose for short-DTE options that can decay rapidly. The stop fires on time decay rather than adverse price movement for short-DTE positions.

**8. Exit timeout 60s on market orders**
Market orders on Alpaca paper fill in approximately 1–2 seconds. The 60s wait before declaring a timeout means the exit retry loop is 60× slower than it needs to be.

**9. Scan universe too small when IBKR unavailable**
If IBKR is down (the common case), discovery falls back to the DB watchlist of ~50 tickers. The intended scan universe is much larger. The bot cannot find good setups that aren't already on the watchlist.

---

## 7. What Is Planned

### Priority 1 — Fix broken mechanics (do this first)

| # | Change | Rationale |
|---|--------|-----------|
| 1 | Remove dead ML confidence check from signal gate | Eliminates false gate, reduces confusion |
| 2 | Remove redundant Minervini re-check from signal gate | Already done in step 3, saves compute |
| 3 | Tighten premium decay stop by DTE: 25–30% for DTE<=14, 40% for DTE 15–30, 50% for DTE>30 | Prevents theta decay from triggering stop on long-DTE positions |
| 4 | Reduce exit timeout from 60s to 15s on market orders | Market fills are near-instant on paper; 60s is wasteful |

### Priority 2 — Add missing options logic

| # | Change | Rationale |
|---|--------|-----------|
| 5 | IVR check via Polygon.io: skip if IVR > 60% in aggressive mode | Highest-value addition. Prevents buying expensive premium that collapses even on correct directional moves |
| 6 | Entry trigger / freshness check: price acceleration (5d return > 20d return), volume surge (pace > 1.5× 20d avg), relative weakness vs SPY for puts | Ensures options are bought when momentum is building, not after it stalled |
| 7 | Dedicated bearish scanner: DB-level screen for Stage 4 candidates across full watchlist | Fixes the structural gap in put discovery |

### Priority 3 — Improve scan universe and efficiency

| # | Change | Rationale |
|---|--------|-----------|
| 8 | Expand static universe to 200–300 liquid optionable names (S&P 500 components, sector ETFs) | Decouples discovery from IBKR availability; larger opportunity set |
| 9 | Pre-market qualification pass at 9:00am: run Minervini + IVR + catalyst check once, build "qualified for today" list; intraday scans only check that short list | Reduces redundant computation during market hours; faster cycle |
| 10 | Bearish-specific confirming indicator: relative strength vs SPY for put candidates | RSI and MACD alone don't confirm bearish setups well; relative weakness adds signal |

### Priority 4 — Architecture cleanup

| # | Change | Rationale |
|---|--------|-----------|
| 11 | Remove dead IBKR execution paths from order_manager.py | Old `execute_entry()` is dead code; `execute_option_entry()` handles both brokers |
| 12 | Collapse technical feature computation to only RSI, MACD, ADX, ATR, volume | Removes ~200 lines; speeds up cycle |
| 13 | Move underlying quality thresholds (min_underlying_price, min_adv20) fully into policy | Currently partially done; completing this makes aggressive/stable modes independently configurable |

---

## 8. Goals

### Short-term (next 2 weeks)
- Bot executing 3–5 trades/week
- Balanced call/put ratio (currently call-heavy due to scanner bias)
- No trades on expensive premium (IVR gate in place)
- Stop losses executing cleanly on first attempt

### Medium-term (next 4–6 weeks)
- 50+ trades logged for statistical analysis
- Win rate, average gain/loss, theta decay contribution tracked
- IVR impact on outcomes measurable
- Put trades representing >= 30% of book

### Long-term
- ML model trained on actual trade outcomes (not a stub)
- Options-specific setup scoring: IV environment, catalyst quality, options flow
- Independent options engine, decoupled from stock scan orchestration
- Possible defined-risk spread execution

---

## 9. Design Principles

1. **Mechanical gates over AI veto** — AI is advisory. Market structure decides. AI is bypassed in aggressive paper mode entirely.
2. **Options-native thinking** — theta always works against the buyer. Every day held costs money. Entries need timing precision, not just trend identification.
3. **Defined risk** — premium cap enforced at trade level (2% risk/trade) and portfolio level (8% cycle cap). Maximum loss is known before entry.
4. **Simple before smart** — fix the broken basics (IVR check, entry trigger) before adding ML complexity.
5. **Paper-first validation** — every change runs in paper mode first. Live only after a 50+ trade sample.

---

## 10. Open Questions / Decisions Needed

**1. IVR threshold for aggressive mode**
The plan is to skip if IVR > 60%. This is a judgment call. 60% means skipping the top 40% of IV environments. Is this the right threshold for an aggressive strategy, or should it be higher (e.g., 70%) to allow more trades?

**2. Pre-market qualification pass — what happens if the list is stale?**
If a stock qualifies at 9:00am but gaps down at open, the intraday scan will still have it on the qualified list. Need a freshness invalidation rule (e.g., if price moves more than 1× ATR from the 9:00am snapshot, re-evaluate before approving).

**3. Static universe composition**
S&P 500 components are liquid and optionable, but 500 tickers is a large scan universe. A curated list of 150–200 names (sector leaders, high-options-volume names) may be more tractable than the full index. Decision needed on curation criteria.

**4. Profit exit for puts — strategy C (+15% premium exit) is very tight**
+15% is a conservative exit for a directional options trade. On an aggressive strategy, this may exit winning trades too early. The exit logic for puts may need a different threshold than calls, or the profit ladder (2×/3×/5× ATR multiples) should be the primary exit mechanism.

**5. Dead ML stub — remove or replace?**
Signal gate check #2 does nothing. The plan is to remove it. The longer-term plan is a real ML model trained on trade outcomes. The question is whether the stub should be kept as a structural placeholder (disabled but present) or fully removed. Keeping dead code is a maintenance liability; removing it means adding it back later when the ML model is ready.

**6. IBKR dependency going forward**
IBKR is currently optional and only used for scanner discovery. Given the plan to expand the static universe to 200–300 names, IBKR's scanner adds marginal value. Should IBKR be fully removed from the scan path to simplify the architecture, or retained for future use cases (e.g., spread execution, additional data)?
