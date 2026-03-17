# AI Trading Bot — Project Design Document
**Session date:** March 15, 2026  
**Last updated:** March 17, 2026 (Operations layer: scheduler, pre-market intelligence, manage.sh)
**Status:** Phase 1 complete, Phase 2 foundation, operations layer live

---

## Project Summary

A personal AI/ML-powered trading bot targeting **US stocks and options markets**, built for personal use only. The bot uses machine learning to generate buy/sell/hold signals and executes live trades automatically via broker API.

---

## Broker & Data Stack Decision

### Primary Broker: Interactive Brokers (IBKR)
- **API:** TWS API via `ib_insync` Python library
- **Why IBKR:** Institutional-grade real-time options chain data, full Greeks support, multi-leg options orders, paper trading environment for testing
- **Account needed:** IBKR Pro account (paper trading available immediately)

### Supplemental Data
- **Polygon.io** — news feed, sentiment, historical tick data
- **yfinance** — quick historical OHLCV for model training
- **py_vollib** — local Greeks + IV rank calculations

---

## Tech Stack

| Layer | Technology |
|---|---|
| Language | Python 3.11+ |
| Broker API | `ib_insync` (IBKR TWS) |
| ML Framework | `scikit-learn`, `XGBoost` → `PyTorch` (LSTM) |
| Options Math | `py_vollib` |
| Backtesting | `vectorbt` or `backtrader` |
| Database | PostgreSQL (trade history), SQLite (local dev) |
| Dashboard | Streamlit |
| Alerts | Telegram Bot API |
| Task scheduling | APScheduler or cron |

---

## System Architecture

```
┌─────────────────────────────────────────────────┐
│                  DATA LAYER                      │
│  IBKR TWS API  │  Polygon.io  │  Historical DB   │
└────────────────────┬────────────────────────────┘
                     ▼
┌─────────────────────────────────────────────────┐
│            REGIME CLASSIFIER LAYER               │
│  ADX │ Hurst exponent │ VIX percentile │ Breadth │
│  Trending / Mean-Reversion / High-Vol / Crisis   │
└────────────────────┬────────────────────────────┘
                     ▼
┌─────────────────────────────────────────────────┐
│          ENSEMBLE BRAIN LAYER                    │
│  Model A          Model B        Model C         │
│  Trend/Momentum   Options Flow   Vol Regime      │
│  Model D          Meta-Allocator                 │
│  Mean Reversion   Weighted ensemble signal       │
│  IC monitoring  │  Platt calibration             │
└────────────────────┬────────────────────────────┘
                     ▼
┌─────────────────────────────────────────────────┐
│       PORTFOLIO CONSTRUCTION LAYER               │  ← NEW
│  Score: (exp_return × confidence)                │
│         / (risk_score × execution_cost)          │
│  Rank survivors, enforce 6 portfolio constraints │
│  Separates signal generation from allocation     │
└────────────────────┬────────────────────────────┘
                     ▼
┌─────────────────────────────────────────────────┐
│         SIGNAL + RISK + EXECUTION LAYER          │
│  Execution policy  │  Risk Engine  │  Backtester │
│  Order type rules  │  Dual stops   │  Options-   │
│  Spread/urgency    │  Kill switch  │  aware sim  │
│  Cancel/reprice    │  Sizing form. │  IV surface │
└────────────────────┬────────────────────────────┘
                     ▼
┌─────────────────────────────────────────────────┐
│               EXECUTION LAYER                    │
│  Order Executor            │  Position Tracker   │
│  Marketable/passive limit  │  Open P&L, Greeks   │
│  Slippage monitor          │  EWMA correlation   │
└────────────────────┬────────────────────────────┘
                     ▼
┌─────────────────────────────────────────────────┐
│          ATTRIBUTION + MONITORING LAYER          │
│  P&L by model  │  P&L by regime  │  PostgreSQL   │
│  Slippage vs   │  Signal vs      │  Telegram     │
│  expected      │  allocated      │  alerts       │
│  IC decay      │  Model weights  │  Streamlit    │
└─────────────────────────────────────────────────┘
```

---

## ML Strategy

### Architecture: Ensemble Multi-Model (Phase 2b upgrade from single model)

*Start with a single XGBoost model in Phase 2 to establish baseline. Evolve to full ensemble in Phase 2b after 150 paper trades of data. This is how institutional quant systems actually build — simple first, complexity only when the simpler model is proven.*

**Phase 2 — Single model (baseline):**
One XGBoost classifier trained on all features. Establishes baseline win rate, calibration curve, and feature importance before splitting.

**Phase 2b — Ensemble (target architecture):**
Four specialist models, each trained on a feature subset, combined by a meta-allocator.

### Model A — Trend / Momentum model
Features: RSI(14), MACD(12/26/9), EMA 9/21/50/200 alignment, volume surge ratio, price vs all MAs, ATR direction
Captures: breakout setups, trend continuation, momentum
Active in: Trending regime (primary), High-Vol regime (secondary)

### Model B — Options microstructure model
Features: IV rank, put/call ratio, OI change 1-day, unusual flow vs 20-day avg, delta/gamma at strike, options volume vs OI
Captures: derivatives-driven moves, smart money positioning, gamma squeeze setups
Active in: all regimes

### Model C — Volatility regime model
Features: VIX percentile (52-week), realized vol vs 30-day avg, ATR expansion/contraction, vol clustering (GARCH-derived), VIX term structure slope
Role: controls position sizing multiplier and feeds regime classifier
Active in: all regimes (risk-control function)

### Model D — Mean reversion model
Features: Bollinger Band z-score, RSI extremes (<30, >70), VWAP deviation %, price vs 20-day mean, stochastic oscillator
Captures: oversold/overbought bounces, range-bound setups
Active in: Mean-Reversion regime (primary)

### Meta-Allocator (ensemble combiner)
- Inputs: confidence scores + expected returns from Models A/B/C/D
- Algorithm: XGBoost or logistic regression trained on regime-labeled historical data
- Output: weighted ensemble confidence score (0–1) + direction
- Dynamic weights shift as models perform: underperforming model weight → reduced, outperforming → increased
- Minimum ensemble confidence to trade: **≥ 0.60** (same threshold as single-model gate)
- Trade only if ≥ 2 of 4 models agree on direction

```
Ensemble signal = Σ(weight_i × model_i_confidence × model_i_direction)
Trade if: ensemble_confidence ≥ 0.60 AND |net_direction| ≥ 0.3
```

### Features to Engineer (grouped by model)

| Model A — Trend | Model B — Options | Model C — Vol | Model D — Mean Rev |
|---|---|---|---|
| RSI(14) | IV Rank | VIX percentile | Bollinger z-score |
| MACD | Put/call ratio | Realized vol ratio | RSI extremes |
| EMA stack | OI change | ATR expansion | VWAP deviation |
| Volume surge | Unusual flow | Vol clustering | Price vs 20MA |
| Price vs MAs | Delta/Gamma | VIX term structure | Stochastic |
| ATR direction | Options vol/OI | | |

### Target Variable
- Binary: stock moves > 1% in direction within N bars (N = fixed per DTE, defined in Phase 2)
- Trained separately per model — each model has its own label horizon aligned to its signal type

---

## Trading Rulebook — The Bot's Constitution

> The hierarchy is non-negotiable: **capital preservation first → daily target second → monthly target third.**
> Every rule below is enforced mechanically by the bot. No manual overrides.
>
> *Informed by: Paul Tudor Jones (Tudor Investment Corp), Mark Minervini (2× US Investing Champion, SEPA methodology), Jesse Livermore (Reminiscences of a Stock Operator), and the Market Wizards series (Jack Schwager — 59 top traders).*

---

### Master principles (universal across all great traders)

These are the non-negotiables that every legendary trader agrees on. They override everything else:

1. **Capital first, profits second.** Protecting the account IS the strategy. A trader who survives can always recover. One who blows up cannot.
2. **Cut losers ruthlessly. Let winners run.** The single most consistent rule across all 59 Market Wizards. Small losses are tuition — large losses are catastrophic.
3. **Never average down.** Adding to a losing position doubles a mistake. Jones: *"Losers average losers."* Minervini, Livermore — unanimous.
4. **Scale up with winners, scale down with losers.** Increase position size during winning streaks. Reduce to minimum during losing streaks.
5. **High conviction only.** 2–5 exceptional trades beat 20 mediocre ones. Quality over frequency, always.
6. **Never trade before key reports.** FOMC, CPI, earnings, NFP — no new entries. Jones: *"That is gambling, not trading."*
7. **Play defense, not offense.** Jones: *"Every day I assume every position I have is wrong."* Know the exit before the entry.

---

### Capital & Account Settings

| Parameter | Value | Notes |
|---|---|---|
| Starting capital | $10k–$25k | Scale rules proportionally |
| Options style | Directional (calls/puts) | No spreads in v1 |
| Max open positions | 5 simultaneously | Hard limit |
| Risk per trade | 1–2% of account | e.g. $200–$400 on $20k account |

---

### Rule 1 — Daily Loss Cap + Dynamic Size Scaling

*Informed by: Paul Tudor Jones — "I will keep cutting my position size down as I have losing trades."*

- Daily loss limit: **1.5% of account** (e.g. $300/day on $20k)
- Once daily P&L hits the limit, the bot **immediately stops all new entries** for the rest of the day
- No manual override — locked until next market open. Telegram alert fires instantly.

**Dynamic scaling (PTJ principle — enforced automatically):**

| Streak | Position size |
|---|---|
| 2 consecutive losses | Reduce to 75% of normal size |
| 3 consecutive losses | Reduce to 50% of normal size |
| 4+ consecutive losses | Reduce to 25% — minimum mode |
| 3 consecutive wins | Return to 100% normal size |
| 5 consecutive wins | Allow up to 125% (controlled scaling) |

The bot never fights a losing streak with bigger bets. It survives it with smaller ones.

**Tiebreaker — drawdown ladder always wins over streak scaling:** *(Fix for contradiction: Rule 1 vs Rule 7)*
If any drawdown threshold in Rule 7 is currently active (5%, 8%, 10%, 15%), the streak-based scaling is frozen. The bot uses the drawdown-reduced size, not the streak-scaled size. Streak scaling only resumes once the account has recovered above the drawdown threshold that triggered it. The two systems cannot both be active at the same time — Rule 7 takes priority.

**Kill switch architecture — event-driven, not polling:** *(Fix #10 — 30-second polling is too slow for fast options moves; CPI/Fed surprises can move options 50% in under 5 seconds)*
The kill switch fires **on every position update and every fill event**, not on a timer. The P&L check is triggered by: any fill confirmation, any bid/ask update on an open position, and any IBKR account update event. 30-second polling is retained only as a fallback heartbeat in case event callbacks are delayed. This ensures the kill switch reacts in under 1 second to fast market moves.

**Kill switch P&L calculation — realized + floored unrealized:** *(Fix #4)*
Tracks `realized P&L + min(unrealized P&L, 0)`. Unrealized gains are ignored — only unrealized losses count toward the daily cap. Prevents temporary dips from locking the bot out for the rest of the day.

**Implementation note:** Event-driven kill switch via IBKR `positionEvent` and `execDetailsEvent` callbacks. Streak counter resets at midnight ET.

---

### Rule 2 — No Repeat Trades Without a Fresh Setup

*Informed by: Jesse Livermore — "Wait for the market to confirm your opinion before entering." Minervini — "No setups = no trades."*

- The bot tracks a **setup fingerprint** per ticker: `{signal_type, IV_environment, trend_direction, timeframe}`
- A stock is eligible for a new trade if **at least 2 of 4 fingerprint components have changed** since the last trade on that ticker — no hard time block *(Fix: 2-hour hard cooldown was blocking legitimate intraday re-entries on genuinely different setups)*
- Minimum cooldown only if fingerprint is identical or 1-component change: **45 minutes** (enough to avoid re-entering the same failed trade, not so long it blocks real opportunities)
- If the last trade on that ticker was a loss: fingerprint must be fully different (3 of 4 components changed) before re-entry is allowed — extra protection against revenge trading
- Purpose: prevent revenge trading and chasing while allowing genuine second opportunities

**Fingerprint components:**
- Signal type (momentum breakout / mean reversion / trend continuation / news catalyst)
- IV environment (low / normal / elevated / extreme — based on IV rank quartile)
- Trend direction (bullish / bearish / neutral — based on 1h + daily alignment)
- Timeframe context (intraday / swing)

---

### Rule 3 — Daily & Monthly Profit Targets + Protect Mode

*Informed by: Market Wizards consensus — "If you have the opportunity to take substantial profit, do it. Don't chase higher dollar signs." Minervini — trailing stops protect gains at every stage.*

| Target | Amount | Behavior |
|---|---|---|
| Daily protect trigger | ~$500/day | Bot stops opening new positions — existing winners keep running on trailing stops |
| Momentum override | One additional trade | Permitted past protect trigger if ML ≥75% AND VIX in normal range (below 70th percentile) |
| Monthly benchmark | $5,000–$8,000 | Performance review metric only — the bot never "knows" this number |
| Daily floor | $250 | Below this, bot trades normally |

- **Protect mode means: no new entries** — except one momentum override trade per day if conditions are exceptional (ML ≥75%, VIX normal, confirmed Stage 2/4 setup). This prevents the bot from systematically missing the best afternoon setups on strong trending days. *(Fix #7 — profit distribution is right-skewed; capping too early truncates expectancy)*
- Protect mode does NOT mean force-closing open positions. Any position already running continues on its trailing stop (Rule 8).
- The monthly target is a benchmark for the weekly human review — never a mechanical trigger inside the bot.

---

### Rule 4 — Strong Signal Gate: The Pre-Trade Checklist

*Informed by: Minervini — "Three out of five safety checks must be true before any trade." PTJ — "5:1 risk/reward minimum. I can be wrong 80% of the time and still not lose."*

Every trade must pass **ALL** of the following before an order is placed:

**Minervini trend template — two-sided (calls AND puts):** *(Fix: Stage 2 only locked out bearish trades)*

*For calls (bullish setups) — Stage 2 uptrend:*
- Price above 50-day, 150-day, and 200-day moving averages
- 50-day MA above 150-day MA above 200-day MA (proper stack)
- 200-day MA trending upward for at least 1 month
- Price at least 30% above 52-week low
- Relative strength vs SPY: stock outperforming the market

*For puts (bearish setups) — Stage 4 downtrend mirror:*
- Price below 50-day, 150-day, and 200-day moving averages
- 50-day MA below 150-day MA below 200-day MA (inverted stack)
- 200-day MA trending downward for at least 1 month
- Price at least 20% below 52-week high
- Relative weakness vs SPY: stock underperforming the market

Both sides require the same signal gate, R/R gate, and ML confidence threshold below.

**Minimum edge threshold — trade only if the expected return justifies the execution cost:** *(Risk #3 — execution edge illusion)*
- Expected return per trade must be **≥ 2× total execution cost** (spread + slippage + commission)
- Execution cost estimate = bid-ask spread + 1 tick slippage each side + IBKR commission (~$0.65/contract)
- If the signal's expected move cannot clear this hurdle, the bot is trading noise — skip the trade
- Example: $0.30 spread + $0.10 slippage + $0.01 commission = $0.41 execution cost per contract → expected return must be ≥ $0.82/contract minimum

**Signal gate (minimum entry requirements):**
- **Phase 2 (single model):** ML model confidence score ≥ 60% after Platt calibration
- **Phase 2b+ (ensemble):** Ensemble confidence score ≥ 0.60 AND at least 2 of 4 specialist models agree on direction — a single high-confidence outlier model does not override the ensemble gate
- Minimum 2 independent confirming technical signals from: RSI, MACD, Bollinger Band breakout, volume surge (>1.5× 20-day avg), unusual options flow
- No conflicting signal on a higher timeframe (1h signal must align with daily trend)
- Historical pattern base rate: **≥ 55% win rate with ≥ 30 occurrences** in training data

**PTJ risk/reward gate:**
- Minimum risk/reward ratio: **3:1** (target at least 3× the stop distance) — hard requirement, no exceptions
- **5:1 ideal applies to swing trades and options with 21+ DTE only.** On short-dated options (7–14 DTE), theta decay works against you daily — a 5:1 R/R requires the stock to move far and fast before expiry. Chasing 5:1 on short-dated options often means holding too long and watching theta kill the position. For options with < 21 DTE, 3:1 is the ceiling target, not the floor. *(Fix: PTJ's 5:1 framework was built on futures/macro, not short-dated options)*
- If a setup cannot reach 3:1 before the next resistance/support level, skip the trade regardless of how good the setup looks

**Result:** The bot takes 2–4 high-conviction trades per day. One trade that doesn't meet the checklist is skipped, no matter how strong the gut feel.

---

### Rule 5 — Market Sentiment & Macro Context Filter

*Informed by: Paul Tudor Jones — macro-first philosophy. "Never trade in situations you don't have control." Livermore — "Trade in the direction of the general market. If it's rising, be long. If it's falling, be short."*

The bot checks macro and market context **before every trading window** (pre-market scan + intraday checks every 15 min):

**Hard sit-out conditions (zero new trades):**
- VIX in **90th percentile of its trailing 52-week range** (replaces static VIX > 40 — a static threshold causes strategy paralysis during extended high-vol regimes like March 2020 where VIX stayed above 40 for weeks) *(Fix #11)*
- FOMC announcement day or within 1 hour of any major economic release (CPI, NFP, GDP)
- Earnings announcement for the target ticker within 2 days (unless catalyst strategy is live)
- Pre-market news sentiment score < -0.6 on target ticker (strong negative news)
- Market circuit breaker triggered or sector halt active
- 200-day MA on SPY trending down for 5+ consecutive days (bear market regime — reduce to 50% size or sit out)

**Reduced size conditions (50% of normal position):**
- VIX in **70th–89th percentile** of trailing 52-week range (elevated but not extreme)
- Target stock's sector ETF down >1.5% pre-market
- Fed speaking within 2 hours (not decision day, but speech)
- Put/call ratio on SPX > 1.3 (unusual hedging activity)

**Sentiment inputs (checked every 15 minutes):**
- VIX level and 5-day direction (from IBKR)
- SPY and QQQ pre-market direction and volume
- Sector ETF momentum (relevant to target stock)
- News sentiment NLP score per ticker (Polygon.io)
- Put/call ratio on SPX
- Overnight futures positioning (ES, NQ)

**Don't fight the Fed:** if the Fed is actively easing (rate cut cycle), bias is bullish. If tightening (rate hike cycle), reduce long exposure and increase selectivity. This macro regime is checked weekly and encoded into the bot's directional bias.

---

### Rule 6 — Signal Quality, Position Sizing & Trade Management

*Informed by: Minervini — pyramid into winners (50/30/20 scaling). PTJ — trail stops, raise to breakeven once profitable. Livermore — "Buy right, sit tight. Big movements take time."*

**Technical indicators (multi-timeframe: 5m, 1h, daily):**
- RSI (14) — momentum and divergence detection
- MACD (12/26/9) — trend direction and crossovers
- Bollinger Bands (20/2) — volatility squeeze and breakouts
- EMA 9 / 21 / 50 / 200 — trend structure, support/resistance
- Volume profile — confirms breakouts (must be >1.5× avg on entry candle)
- ATR (14) — stop placement and position sizing
- IV Rank (0–100) — options entry timing (prefer buying calls/puts when IV rank < 50)
- Delta / Gamma / Theta — Greeks check for options selection

**Minervini pyramiding into winners (no averaging down — ever):**
- Initial entry: **50% of planned position size**
- Add 30% more if price confirms and moves 2–3% in our favor
- Add final 20% if momentum continues and volume holds
- Never add if the position is not profitable first

**Position sizing formula — the only valid method:** *(Fix #1, updated with Fix #2 — spread cost must be included in stop distance)*

```
contracts = floor(risk_budget / effective_stop_per_contract)
risk_budget = account_value × 0.01   (hard cap: 1% per trade)

effective_stop = (entry_ask - exit_bid_at_stop_level)
              = (entry_ask × 1.00) - (entry_ask × 0.60 × bid_ratio)

Simplified conservative version:
effective_stop = (entry_ask - mid_stop_price) + (bid_ask_spread / 2)
```

The 40% stop is calculated from the ask price (actual entry cost), and exit is at the bid (actual exit proceeds). The spread cost is explicitly added — not assumed away. On a $2.20 ask with a $0.40 spread, the effective stop is not $0.88 (40% of mid $2.00) — it's $1.00+ once exit slippage is included.

Updated example on $20k account:
- Risk budget = $200 (1% of $20k)
- Entry ask = $2.20/contract, mid = $2.00, bid = $1.80
- Stop level = mid × 60% = $1.20 mid → bid at stop ≈ $1.10
- Effective stop per contract = ($2.20 - $1.10) × 100 = $110
- Contracts = floor($200 / $110) = 1 contract
- Max loss = $110 ✓ within $200 budget with realistic spread included

**This formula is mandatory. Spread cost is never ignored.**

**Single trade risk cap: 1% of account.** *(Fix #3 — 1–2% range allowed one trade to exceed the 1.5% daily cap)*
The previous "1–2% per trade" range was mathematically inconsistent with the 1.5% daily loss cap — a single 2% trade could breach the daily limit before the kill switch mattered. Max risk per trade is now a hard **1%**. The daily cap of 1.5% now cleanly accommodates at least one full losing trade without triggering.

**Pyramiding risk constraint — total risk stays constant:** *(Fix #2 — adding tranches was spiking total risk above 1%)*
When adding the 30% and 20% tranches, the stop on the entire position must be adjusted so total dollar risk across all tranches never exceeds the original 1% risk budget. In practice: once the 30% tranche is added, tighten the stop on the initial 50% tranche proportionally. Risk does not increase with pyramid adds — it redistributes.

```
After add: new_stop = entry + (risk_budget / total_contracts)
Total risk = constant at original risk_budget throughout
```

**Dual stop system — whichever triggers first closes the position:** *(Fix #15 — ATR stop on underlying never fires while theta silently kills the option)*

Stop 1 — underlying price movement (ATR-based):
- Initial stop: underlying price ± (1.5 × ATR(14))
- Once 2× ATR in profit → raise stop to breakeven on underlying
- Once 4× ATR in profit → trail at 1× ATR below running high on underlying

Stop 2 — premium decay (theta/time stop):
- If option loses **40% of premium paid** regardless of what the underlying does → close immediately
- Catches theta bleed, IV crush, and time decay that the underlying stop misses entirely
- Checked every 30 minutes during market hours

Both stops run in parallel at all times. First to trigger closes the position. No exceptions.

**Liquidity pre-trade filter — hard gate, checked before any order:** *(Fix #9, updated with Fix #4 — fixed % spread blocks bot during high-vol regimes when options are most valuable)*
- Open interest: **≥ 500 contracts** (minimum), prefer ≥ 1,000
- Bid-ask spread: **≤ 10% of premium AND ≤ $0.15 absolute** — dual gate required *(the percentage gate prevents trading penny options with wide spreads; the absolute dollar gate prevents blocking liquid options during volatility spikes where a $0.10 spread on a $2.00 option is fine but triggers a naive % filter)*
- Daily volume: **≥ 100 contracts traded today**
- If any filter fails → skip the trade entirely, regardless of signal quality

**Execution policy engine — order type and aggressiveness rules:** *(Two Sigma / AQR style — execution is optimized, not just performed)*
The bot does not always use the same order type. Four rules govern how aggressively to enter based on spread width and signal conditions:

| Condition | Order type | Behaviour |
|---|---|---|
| Spread ≤ 5% of premium AND signal is high-urgency (breakout) | Marketable limit | Buy at ask, fills immediately |
| Spread 5–10% of premium | Passive limit | Place at mid, 30-second timeout, cancel if unfilled |
| Spread widens after signal fires | Cancel | Do not chase — signal was priced at tighter spread |
| Partial fill AND underlying move decays the edge | Do not complete | Cancel remainder, keep partial or exit cleanly |

- Never chase a fill by crossing the spread a second time on the same signal
- If a passive limit expires unfilled → log the miss, do not retry until the next signal cycle
- Execution aggressiveness can be overridden by regime: in High-Vol regime, always use passive limits regardless of spread

**Historical validation gate:**
- Pattern must have ≥ 55% historical win rate with ≥ 30 occurrences in training data
- Patterns with < 30 occurrences require ≥ 80% ML confidence to qualify
- Recency weighting: last 6 months of data weighted 2× vs older data

---

### Rule 7 — Capital Preservation: The Master Rule

*Informed by: PTJ — "At the end of the day, the most important thing is how good are you at risk control. 90% of any great trader is going to be the risk control." Livermore — "The money lost by speculation alone is small compared to the gigantic sums lost by so-called investors who let their investments ride." Market Wizards — every single trader reduced size in drawdowns, never increased.*

This rule governs all others. When in doubt, the bot does nothing. Sitting in cash is a valid position.

**Portfolio-level risk controls — sector concentration, correlation + beta limits:** *(Fix #17, updated with Fix #5, now extended with portfolio beta cap — Two Sigma / AQR style)*
- Maximum **2 open positions in the same GICS sector** simultaneously
- Maximum **3 open positions with pairwise EWMA correlation > 0.75** — uses **10-day EWMA** to detect rapid correlation spikes
- New position entry blocked if it would push any pair above 0.75 EWMA correlation; block lifts below 0.65
- **Portfolio beta cap:** sum of (option delta × underlying beta to SPY) across all open positions ≤ **2.0 net market equivalent** *(prevents buying 5 high-beta calls and calling it diversification — it's one concentrated long-market-beta bet)*

```
portfolio_beta = Σ (option_delta_i × stock_beta_to_SPY_i × contracts_i × 100)
Hard cap: portfolio_beta ≤ 2.0 (long) or ≥ -2.0 (short)
```

- If adding a new position would breach any limit (sector, correlation, beta) → skip the trade even if the signal qualifies

**Hard mechanical rules (zero exceptions):**
- No trade without a pre-defined stop-loss. Order is rejected at placement if no stop is set.
- Never average down on any losing position — options or stock.
- No trading the first 30 minutes of market open (9:30–10:00 AM ET)
- No trading the last 15 minutes before market close (3:45–4:00 PM ET)
- No 0DTE options (zero days to expiration) — too volatile, premium decays too fast to manage risk
- Minimum DTE for options: **7 days** (preferred: 14–30 days)

**PDT (Pattern Day Trader) rule compliance — hard constraint for accounts under $25k:** *(Grok review — complete blind spot, kills account in under 7 days)*
FINRA Rule 4210 applies to equity options in margin accounts under $25k: maximum 3 day trades in any rolling 5 business days. A day trade = opening + closing the same equity option position on the same calendar day. IBKR blocks the 4th round-trip with error 201/202. Paper accounts do not enforce PDT — this only appears in live trading. As of March 2026 the FINRA overhaul (approved September 2025) is still pending SEC implementation — the $25k rule remains active.

**Bot-level PDT counter (implemented in Phase 1 — mandatory before go-live):**
```python
today_open_legs: dict[int, date] = {}   # conId → entry_date
rolling_day_trade_count: int = 0        # rolling 5-business-day window
PDT_LIMIT = 3

# Register via eventkit += pattern (NOT decorator — ib_insync uses eventkit)
def on_fill(trade, fill):
    con_id = fill.contract.conId
    fill_date = fill.time.date()
    if con_id not in today_open_legs:
        today_open_legs[con_id] = fill_date          # opening leg
    elif today_open_legs[con_id] == fill_date:
        rolling_day_trade_count += 1                 # round-trip = day trade
        del today_open_legs[con_id]

ib.execDetailsEvent += on_fill    # correct ib_insync syntax
```

**Swing-only fallback mode (activates when day trade count reaches 3 and account < $25k):**
- Immediately disable all 5m/1h intraday signals and fingerprint re-entries
- New entries only permitted if DTE ≥ 7 and flagged `overnight_hold = True`
- Open positions: block same-day exits unless dual stop (ATR or 40% premium decay) triggers
- Telegram alert fires: "PDT limit reached — swing-only mode until rolling window resets"
- Counter resets at midnight ET as oldest day trade rolls out of the 5-business-day window
- Permanent solution: fund account to ≥ $25k to remove PDT restriction entirely

**Drawdown escalation ladder:**
| Account drawdown from peak | Bot behavior |
|---|---|
| 5% drawdown | Reduce all position sizes by 25% |
| 8% drawdown | Reduce all position sizes by 50%, alert sent |
| 10% drawdown | Bot pauses for 3 trading days — mandatory reset |
| 15% drawdown | Full stop — manual review required before resuming |

**Weekly performance review (every Friday close):**
- If win rate drops below 45% over the trailing 2 weeks → halve position size until recovery
- If consecutive losing days reach 4 → pause bot for 1 full trading day
- Bot generates a weekly P&L report: win rate, avg win, avg loss, expectancy, Sharpe ratio

**Livermore patience rule:**
- If no setup qualifies on a given day → the bot does not trade. Cash is a position.
- Do not force trades to meet a daily target. The target is a result, not a trigger.
- Great conditions appear only a handful of times each month. Preserve capital for those moments.

**Paper trade mandate:**
- Minimum 6 weeks on IBKR paper account before any live capital is deployed
- Paper account must show positive expectancy over **≥ 150 trades OR 3 months** — whichever comes first *(Fix #6 — raised from 100; Sharpe estimation error at 100 trades is ±0.4 at 95% confidence — a random system can appear to have Sharpe 0.8 with true Sharpe 0.2)*
- **Trailing gate:** the most recent 30 trades must also show positive expectancy independently — not just the full 150-trade sample. Catches late-stage model degradation before going live.
- Required metrics before going live: win rate ≥ 50%, expectancy > 0, max drawdown < 12%, Sharpe > 0.8 over full sample AND > 0 over trailing 30 trades

### Rule 8 — Winner Management: Let Them Run

*Informed by: Livermore — "Buy right, sit tight. Big movements take time to develop." Minervini — pyramid 50/30/20. PTJ — "If positions are going for me, I keep them."*

This is the mirror of Rule 7. Just as losses must be cut fast, winners must be given room to run. Most traders destroy their edge by taking profits too early.

**Profit-taking ladder (applied mechanically by the bot):**
- At 1× risk distance in profit → move stop to breakeven (free trade)
- At 2× risk distance → take 25% of position off, trail stop on remainder
- At 3× risk distance → take another 25% off
- At 5× risk distance (PTJ target) → take final 50% off or trail tightly

**Never exit purely on time.** Exit on stop trigger or target hit — not because the trade has been open X days.

**Protect-mode for daily target — clarified:** *(Fix for contradiction: Rule 3 vs Rule 8)*
- Once daily profit trigger is hit → no new entries. That is the only action.
- Open winning positions continue running. The trailing stop manages the exit — not the clock, not the daily target.
- The bot does not force-close any position in profit. Closing a winner early because a daily number was hit is the exact behaviour Rule 8 is designed to prevent.
- If a trailing stop tightens and exits the position after the daily trigger, that is the correct outcome. The trade ran its course.

---

### Rule 9 — Regime Detection Gate

*Informed by: Year-1 ML bot failure analysis — regime death is the #1 cause of ML trading system failure. A model trained in a trending bull market has no edge in a mean-reversion crisis environment — but keeps trading anyway.*

**This is the most important architectural addition.** All previous rules manage risk within a trade. This rule determines whether the strategy has any edge at all before a single trade is considered.

**Regime classifier — runs pre-market and updates every 30 minutes:**

| Regime | Detection criteria | Strategy state |
|---|---|---|
| Trending | ADX > 25, Hurst exponent > 0.55, SPY 5-day slope positive, VIX < 60th percentile | Fully active — breakout and momentum setups |
| Mean-reversion | ADX < 20, Hurst exponent < 0.45, SPY choppy (3+ direction changes in 5 days) | Active — RSI/Bollinger setups only, no breakout entries |
| High-vol | VIX 70th–89th percentile, realized vol > 1.5× 30-day average | Active at 50% position size — high-conviction only, ML ≥ 70% |
| Low-vol | VIX < 20th percentile, ATR shrinking | Active — watch for breakout setups, size normally |
| Crisis | VIX ≥ 90th percentile OR SPY down >3% intraday | **Full stop — zero new trades** |

**Strategy activation matrix:**

```
REGIME          CALLS   PUTS    MAX SIZE    VALID SETUPS
---------------------------------------------------------
Trending        YES     YES     100%        Breakout, momentum, trend continuation
Mean-reversion  YES     YES     75%         RSI extremes, BB mean-reversion only
High-vol        YES     YES     50%         High-conviction only (ML >= 70%)
Low-vol         YES     YES     100%        Breakout setups
Crisis          NO      NO      0%          Sit out entirely
```

**Regime classifier features (trained as a separate model):**
- ADX(14) — trend strength
- Hurst exponent (rolling 60-day) — trending vs mean-reverting character
- VIX percentile (52-week rolling)
- Realized volatility ratio vs 30-day average
- SPY 5-day directional consistency
- Market breadth: % of S&P 500 stocks above 50-day MA

Regime state is logged with every trade. Post-hoc analysis of regime vs expectancy is how the activation matrix gets calibrated over time.

---

### Rule 10 — Portfolio Construction Layer

*Informed by: Two Sigma / AQR institutional architecture — "outperformance does not come only from forecasts; it also comes from portfolio construction, risk management, and cost control." The biggest difference between a signal engine and an institutional system is a capital-allocation layer that decides which valid signals deserve scarce risk budget.*

**This rule separates signal generation from capital allocation.** Every previous rule determines whether a trade is valid. This rule determines which valid trades actually get capital when multiple opportunities compete simultaneously.

**Why this matters:** Without a portfolio construction layer, the bot trades every qualifying signal as it appears — first in, first served. On a day with 5 qualifying signals, the first 2 get full size and the last 3 are blocked by the position limit. The best signal of the day might arrive last. The portfolio construction layer ranks all candidates first, then allocates capital to the highest-quality opportunities.

**Input: alpha score per candidate opportunity**

Each qualified signal produces a candidate row before any order is placed:

| Field | Source |
|---|---|
| Ticker | Signal scanner |
| Direction | Model ensemble |
| Expected return | Model output (Phase 2b+) / R/R estimate (Phase 2) |
| Confidence | Calibrated model probability |
| Regime | Rule 9 classifier |
| Risk score | ATR × beta × IV rank |
| Liquidity score | OI + spread + volume composite |

**Ranking formula:**

```
alpha_score = (expected_return × confidence) / (risk_score × execution_cost)

Rank all qualified candidates by alpha_score descending.
Allocate capital to top-ranked survivors after all portfolio constraints are applied.
```

**Portfolio constraints applied at allocation time (not per-trade):**

```
1. Max 5 open positions total
2. Max 2 positions per GICS sector
3. Portfolio beta to SPY <= 2.0 net equivalent (Rule 7)
4. Max 3 correlated positions (EWMA > 0.75) (Rule 7)
5. Max total open premium at risk <= 8% of account
6. Max daily expected slippage budget <= 0.5% of account
```

Constraint 5 (max total premium at risk) is new — it prevents the bot from being fully deployed in options premium on a single day, preserving dry powder for better setups.

**Allocation process (runs after each new qualifying signal and at 9:45 AM pre-market):**
1. Collect all currently qualifying signals
2. Score each by alpha formula
3. Apply all 6 portfolio constraints
4. Allocate capital to top survivors in rank order
5. Any signal not in the surviving set is logged as "passed signal — portfolio construction blocked" for attribution analysis

**Phase 2 simplified version (before expected return output is available):**
Use confidence score as a proxy for expected return in the ranking formula. The ranking still adds value even without full expected return estimates — it ensures the highest-confidence, lowest-risk signals get priority when the position limit is reached.

---

### Trade Decision Flow (Summary)

```
Pre-market (8:30–9:30 AM ET)
    │
    ▼
Regime check (Rule 9) ──► Crisis? ──Yes──► Full stop
    │ No
    ▼
Macro context check (Rule 5) ──► VIX / news / Fed ok? ──No──► Sit out / reduce size
    │ Yes
    ▼
Apply regime position size cap (Rule 9 activation matrix)
    │
    ▼
Scan watchlist — Minervini trend template (Rule 4)
Stage 2 (calls) or Stage 4 (puts)? ──No──► Skip ticker
    │ Yes
    ▼
Liquidity gate (Rule 6) ──► OI / spread / volume ok? ──No──► Skip
    │ Yes
    ▼
Edge threshold (Rule 4) ──► Expected return >= 2x execution cost? ──No──► Skip
    │ Yes
    ▼
Signal gate ──► ML >= 60% + 2 indicators + 3:1 R/R? ──No──► Skip
    │ Yes
    ▼
Rule 2 ──► Same ticker + same fingerprint recently? ──Yes──► Skip
    │ No
    ▼
Rule 3 ──► Daily protect trigger hit? ──Yes──► Protect mode (+ 1 override if ML >=75%)
    │ No
    ▼
Portfolio construction (Rule 10) ──► Score and rank candidate
Apply all 6 portfolio constraints: positions / sector / beta / correlation / premium / slippage
Does candidate survive? ──No──► Log as "blocked by portfolio construction"
    │ Yes
    ▼
Final size: Rule 1 streak × Rule 7 drawdown ladder × Rule 9 regime cap
    │
    ▼
Execution policy (Rule 6) ──► Spread <= 5%? Marketable limit. 5-10%? Passive 30s. Widens? Cancel.
Size = risk_budget / effective_stop (incl. spread)
Dual stops armed: ATR on underlying + 40% premium decay
    │
    ▼
Pyramid 30% if confirmed, total risk constant | Event-driven kill switch
    │
    ▼
Exit via trailing stop / dual stop / protect mode
    │
    ▼
Log trade + regime + model weights + execution slippage → attribution tables
```
Size = risk_budget / effective_stop (incl. spread) — place 50% initial position
Dual stops armed: ATR on underlying + 40% premium decay (Rule 6)
    │
    ▼
Pyramid 30% if confirmed, total risk constant | Event-driven kill switch (Rule 1)
    │
    ▼
Exit via trailing stop / dual stop / protect mode
    │
    ▼
Log trade + regime state → streak counter → weekly review Friday
```

---

### Reference sources

| Trader / Source | Key contribution to these rules |
|---|---|
| Paul Tudor Jones | 5:1 R/R ratio, 1% risk per trade, dynamic size scaling, never average losers, defense over offense |
| Mark Minervini | SEPA checklist, Stage 2 only, VCP entry, 50/30/20 pyramiding, trailing stops |
| Jesse Livermore | Patience rule, pivot point entries, trade with the trend, money made by sitting |
| Market Wizards (Schwager) | Reduce size in drawdowns, cut losers fast, know your uncle point, asymmetric setups |
| Option Alpha | Position sizing math, defined-risk options, never risk > 2% per trade |
| Prop trader frameworks 2025 | Dynamic risk adjustment, regime-aware sizing, weekly review cadence |

---

## Build Phases

### Phase 1 — Data Pipeline (Weeks 1–2)

**Hard constraints that must be resolved before any other Phase 1 work begins:** *(Grok review — these are sequencing blockers, not optional)*
- [ ] **[Grok #1 — HARD CONSTRAINT]** Decide watchlist size: IBKR default is 100 concurrent streaming market data lines shared between TWS GUI and all API clients. One `reqMktData` per contract (underlying or single option strike) consumes one line until cancelled. Scanning 8 tickers × 30-strike chains = 240+ lines. **Maximum viable streaming watchlist: 8–10 underlying tickers.** Snapshot-only pre-scan can cover 40–50 tickers. This is not an open question — the data line limit forces the decision.
- [ ] **[Grok #2 — HARD CONSTRAINT]** Implement PDT counter before connecting to live account (see Rule 7 PDT section). Paper accounts ignore PDT entirely — the bot will breach the limit on its first live week if the counter is not built first.
- [ ] **[Grok #3 — HARD CONSTRAINT]** Build watchdog + reconnect infrastructure before wiring any live risk rules. All stops, kill switch, and position tracking are blind during a TWS disconnect. This is the #1 production killer.
- [ ] **[Grok #4 — HARD CONSTRAINT]** Build corporate action adjustment pipeline before storing any live bars to PostgreSQL.

**Three-stage market data architecture:** *(Grok review confirmed, Greeks constraint added from cross-check)*
Stage 1 — Snapshot pre-scan (consumes 0 persistent lines, covers 40–50 underlyings):
```python
for underlying in watchlist:          # up to 50
    ticker = ib.reqMktData(contract, snapshot=True)
    ib.sleep(0.2)                     # pacing
# extract price, volume, spread — then cancel immediately
ib.cancelMktData(ticker)
```
Stage 2 — Brief streaming for Greeks on top 5–8 candidates (snapshot mode cannot return Greeks — generic tick type 100 requires streaming):
```python
# reqSecDefOptParams() to get chain — no data lines consumed
# stream top 8–10 promising strikes briefly for delta/gamma/IV rank
for strike in promising_strikes:
    snap = ib.reqMktData(strike, snapshot=False, genericTickList='100')
    ib.sleep(1.0)                     # allow Greeks to populate
    # qualify: delta, gamma, IV rank, OI change
    ib.cancelMktData(snap)            # release line immediately
```
Stage 3 — Persistent streaming only for final 3 trade candidates (lines held open):
```python
for contract in top_3_selected:
    live_ticker = ib.reqMktData(contract, snapshot=False)
    # stream Greeks + ticks live for duration of trade
```
Total persistent lines used at any time: ≤ 3 + TWS GUI overhead. Well within 100-line limit.

**Watchdog + reconnect infrastructure (asyncio-native — critical for kill switch reliability):** *(Grok review — verified. Grok's original code used time.sleep() + threads which deadlocks with ib_insync's asyncio event loop. Corrected below)*
```python
# Persistent maps — keyed by permId (server-assigned, unique forever)
# NOT orderId (client-local, can be reused across sessions)
order_map: dict[int, Trade] = {}       # permId → Trade
position_map: dict[str, Position] = {} # conId → Position

# Watchdog must be asyncio coroutine, not a thread
async def watchdog():
    while True:
        await asyncio.sleep(5)         # MUST be await, not time.sleep()
        if not ib.isConnected():
            await reconnect_and_sync()

asyncio.ensure_future(watchdog())      # schedule as asyncio task, not thread

async def reconnect_and_sync():
    ib.disconnect()
    await asyncio.sleep(1.5)
    ib.connect(host, port, clientId=client_id)  # same clientId
    ib.reqOpenOrders()                 # step 1
    ib.reqAllOpenOrders()              # step 2
    ib.reqPositions()                  # step 3
    ib.reqExecutions()                 # step 4 — catches offline fills
    # Rebuild maps
    for trade in ib.openTrades():
        order_map[trade.order.permId] = trade
    for pos in ib.positions():
        position_map[pos.contract.conId] = pos
    # Re-arm all stops and kill-switch logic on every Trade in map
    rearm_all_stops()
```
Reconcile offline fills: after reqExecutions(), compare ib.positions() vs internal position_map. Any delta = fill that happened during disconnect. Update P&L, streak counter, and dual stops as if fill callback had fired. Log as `reconciled_offline_fill permId=XXX`.
Enable TWS setting: API → "Maintain and resubmit orders when connection is restored" (mandatory — without it OCO stops can vanish on reconnect).

**Corporate action adjustment pipeline:** *(Grok review — IBKR API does not auto-adjust stored bars for splits/dividends)*
- [ ] Subscribe to IBKR corporate action events (`wshEvent` callback covers earnings, dividends, splits, spinoffs)
- [ ] Build adjustment multiplier table in PostgreSQL: `corporate_actions(ticker, date, type, factor)`
- [ ] Apply adjustment factors to all stored OHLCV bars before feature generation runs
- [ ] Version the feature store — tag every feature row with the adjustment state at generation time
- [ ] One 2-for-1 split on an un-adjusted bar poisons every EMA, Bollinger, RSI, and Minervini Stage 2/4 filter silently

**Standard Phase 1 tasks:**
- [ ] Connect IBKR paper trading account via `ib_insync`
- [ ] Build snapshot → Greeks-streaming → persistent-streaming pipeline (3-stage architecture above)
- [ ] Store canonical OHLCV + options data to PostgreSQL with adjustment pipeline live from day 1
- [ ] Build data normalisation layer — single canonical bar format, one source of truth per data type
- [ ] **[Quant R2 #9]** Acquire historical IV surface data — CBOE DataShop or Polygon.io historical options data
- [ ] Build feature engineering pipeline on top of adjusted, normalised bars

### Phase 2 — Single ML Model — baseline (Weeks 3–5)
- [ ] Prepare labeled training dataset per model (define N horizon per DTE)
- [ ] **[Quant R1 #6]** Fix prediction horizon N before labelling — N must align with target options DTE.
- [ ] Engineer all features grouped by model (A: trend, B: options, C: vol, D: mean-rev)
- [ ] Train single XGBoost baseline classifier on all features first — establish baseline before splitting
- [ ] **[Quant R1 #5]** Apply Platt scaling probability calibration. Validate with reliability curve.
- [ ] Evaluate: precision, recall, Sharpe, feature importance on holdout data
- [ ] **[Quant R1 #12 / R2 #8]** PSI drift monitoring with action protocol: PSI >10% → size -25%; PSI >25% → halt + retrain; PSI >40% → full stop.
- [ ] **[Year-1 Risk #2]** IC monitoring per feature — rolling 60-day IC. Auto-retire feature if IC < 0.01 for 60 days.
- [ ] **[Year-1 Risk #1]** Train regime classifier: ADX, Hurst exponent, VIX percentile, realized vol ratio, SPY directional consistency, market breadth. Validate against 2020/2022/2023–24 historical periods.
- [ ] **[Quant R2 #1]** Backtest stop distribution across IV regimes.

### Phase 2b — Ensemble Architecture (after 150 paper trades)
*Only begin after Phase 4 produces ≥ 150 paper trades with the single model. The ensemble meta-allocator needs real performance data to learn weights — building it on synthetic or backtested data alone produces an overfit meta-model.*
- [ ] Split features into 4 specialist groups (A/B/C/D as defined in ML Strategy section)
- [ ] Train 4 separate XGBoost classifiers, each calibrated independently
- [ ] Train meta-allocator (logistic regression or XGBoost) on single-model paper trading results to learn regime-conditional weights
- [ ] Backtest ensemble on held-out data, compare Sharpe and max drawdown vs single model
- [ ] Validate: ensemble must outperform single model on at least 2 of 3 metrics (Sharpe, max DD, win rate) before replacing it
- [ ] Add ensemble model weights to live dashboard monitoring
- [ ] Add Telegram alert for any model weight dropping below 10% (signal that a specialist model is failing)
- [ ] **[Two Sigma / AQR — Phase 2b]** Upgrade model output schema to include expected return and holding horizon alongside confidence. Each model outputs `{direction, expected_return, confidence, horizon_bars}`. Required for the portfolio construction ranking formula to use expected return rather than confidence as a proxy. This is a Phase 2b task — the Phase 2 single model uses confidence as the proxy.

### Phase 3 — Signal + Risk Layer (Week 6)
- [ ] Wire model output through regime gate → signal generator
- [ ] Implement all hard risk rules: dual stops, spread-adjusted sizing, liquidity filters, edge threshold, EWMA correlation
- [ ] **[Quant R1 #7]** Build options-aware backtester using `py_vollib` + historical IV surface data. No vectorbt.
- [ ] **[Quant R1 #8]** Slippage model: fill at ask on entry, fill at bid on exit — never at mid.
- [ ] **[Quant R2 #3]** Gamma-adjusted ATR stop: tighten multiplier to 1.0× when gamma > 0.05 at entry.
- [ ] Run full historical backtest across multiple market regimes (trending, mean-reversion, high-vol, crisis), log results per regime

### Phase 4 — Paper Trading (Weeks 7–8)
- [ ] Deploy to IBKR paper account
- [ ] Log every trade decision, regime state, and outcome
- [ ] Compare live performance vs backtest, broken down by regime
- [ ] Tune risk parameters and regime activation matrix thresholds

### Phase 5 — Go Live + Monitor
- [ ] Switch to live IBKR account
- [ ] Launch Streamlit dashboard — live regime state, model weights, IC decay chart, slippage tracker, portfolio beta gauge
- [ ] Set up Telegram alerts for: fills, risk breaches, daily P&L, regime transitions, model weight drops below 10%
- [ ] **[Year-1 Risk #3]** Live slippage monitoring: log expected vs actual fill price per trade. Alert at 1.5× backtest assumption → reduce size 25%. Halt at 2×.
- [ ] **[Two Sigma / AQR attribution]** Add 4 post-trade attribution tables to weekly dashboard:
  - **P&L by model** — how much of the week's P&L came from Model A / B / C / D vs the meta-allocator weighting
  - **P&L by regime** — how the system performed in each regime (Trending / Mean-Rev / High-Vol / Low-Vol)
  - **Slippage vs expected** — actual fill price vs expected mid price per trade, cumulative slippage cost
  - **Raw signal vs portfolio construction decision** — signals that qualified but were blocked by portfolio construction, with reason logged. This tells you whether the optimizer is adding value or just blocking good trades.
- [ ] Weekly review cadence: P&L by regime, feature IC table, slippage report, PSI status, model weight trends, portfolio construction block rate

---

## Operations Layer (Implemented 2026-03-17)

### Daily Scheduler (`scripts/scheduler.py`)

Automated daily lifecycle orchestrator launched by macOS launchd at 7:45 AM weekdays:

```
7:45 AM  launchd → scheduler.py
         ├── is_trading_day()? No → exit
         ├── Telegram: "Scheduler starting"
7:50 AM  ├── pre_market_prep.py (8 phases, ~8 min)
~8:15 AM ├── Send morning briefing to Telegram
9:20 AM  ├── Verify TWS on port 7497 (retry 10 min)
9:25 AM  ├── Launch run_paper.py (clientId=1)
         ├── Monitor health every 60s (restart up to 3x)
4:20 PM  ├── SIGTERM → run_paper.py
         └── Exit
```

**Key design decisions:**
- Subprocess isolation: run_paper.py runs as child process, scheduler can restart on crash
- IBKR clientId separation: pre-market=2 (disconnects before trading), trading=1
- TWS dependency: cannot auto-start TWS (requires GUI auth); Telegram alert if unreachable
- Early close handling: via `clock.is_early_close()` (close at 1:00 PM instead of 4:00 PM)

### Pre-Market Intelligence (`scripts/pre_market_prep.py`)

8-phase intelligence gathering system:

| Phase | Source | What it gathers |
|-------|--------|----------------|
| 1. System health | DB, IBKR, Polygon, Finnhub | Connectivity status |
| 2. Macro context | Clock, VIX CSV | FOMC day, early close, VIX level |
| 3. Earnings today | Finnhub earnings calendar | Tickers reporting (to avoid) |
| 4. Overnight news | Polygon news + sentiment | Headlines, sentiment scores (top 20) |
| 5. Analyst consensus | Finnhub analyst data | Buy/hold/sell counts, price targets |
| 6. Pre-market gaps | IBKR snapshots (clientId=2) | Gaps > 2% vs previous close |
| 7. Watchlist readiness | DB bar counts, freshness | Stale data, insufficient bars |
| 8. Top 10 trending | Composite scoring + Claude AI | Ranked watchlist with AI analysis |

**Phase 8 scoring (0-100 pts):** gap magnitude (0-20) + news sentiment (0-20) + analyst buy ratio (0-15) + RSI momentum (0-15) + EMA alignment (0-10) + Minervini stage (0-10) + volume surge (0-10). Single Claude Haiku call (~$0.001) for one-line AI take per stock.

Each phase is independent — partial failures don't block other phases.

### Management CLI (`manage.sh`)

18-command master CLI covering environment, database, trading, scheduler, monitoring, and testing. Key commands:
- `trade-start` / `trade-stop` / `trade-status` — manual bot management with PID tracking
- `scheduler-install` / `scheduler-run` — launchd agent management

### Telegram Message Logging

All outgoing Telegram messages logged to `bot_message_log` table with direction, command, ticker, AI model/tokens/cost, and enrichment data (Polygon news, Finnhub analyst, technical summary) as JSONB for analysis.

### AI Budget Tracking (`core/ai_budget.py`)

Shared cost tracking across all Claude API usage (pre-market briefing, /analyze, /deep, ai_verdict). Daily spend limit enforced via `settings.anthropic.daily_cost_limit_usd`. Usage logged to `token_usage_log` table.

---

## Next Steps (Start Here Next Session)

**Immediate next action:** Phase 1 — start with the 4 hard constraints, then standard pipeline

Suggested first conversation prompt:
> "Let's build Phase 1 of the trading bot data pipeline. Stack: Python + ib_insync + PostgreSQL. We need to start with three things before anything else: (1) the asyncio watchdog + reconnect infrastructure, (2) the PDT day trade counter, and (3) the corporate action adjustment pipeline. Then build the 3-stage market data architecture: snapshot scan → Greeks streaming for top candidates → persistent streaming for final 3. Let's start with the watchdog."

**Open questions — now resolved:**
- Watchlist size: **≤ 10 streaming tickers max** (forced by 100-line IBKR data limit). Snapshot pre-scan can cover 40–50.
- PDT: bot must implement day trade counter + swing-only fallback before live trading on any account < $25k
- Intraday vs swing: intraday signals available but PDT fallback forces swing-capable exits. Bot must support both modes.

**Still to decide before Phase 3:**
- Exact watchlist tickers (e.g. top 10 from S&P 500 by options liquidity)
- Options DTE preference — 7–14 day vs 14–30 day as primary target
- ML model N horizon — must align with chosen DTE

---

## Decisions Made (Session 9 — Grok Production Review)

4 production-grade issues identified — all absent from prior reviews, all verified against IBKR official docs and ib_insync source. 2 bugs found in Grok's code samples, 1 missed constraint added.

**Issues applied:**
- **[Grok #1 — Market data 100-line limit]:** Hard constraint. Max 10 streaming tickers. 3-stage market data architecture added to Phase 1: snapshot scan (40–50 tickers, no persistent lines) → brief streaming for Greeks on top 5–8 candidates (snapshot mode cannot return Greeks — verified from IBKR API docs) → persistent streaming for final 3 only. This constraint also closes the "watchlist size" open question.
- **[Grok #2 — PDT rule]:** PDT counter + swing-only fallback mode added to Rule 7 hard mechanical rules. Applies to equity options in margin accounts under $25k. FINRA overhaul approved September 2025 but SEC approval still pending as of March 2026 — current rule remains active. Paper accounts ignore PDT entirely — would have killed the live account in week 1.
- **[Grok #3 — TWS disconnect]:** Asyncio watchdog + reconnect architecture added to Phase 1 as a hard constraint. permId-keyed order map, 4-step reconnect sequence, offline fill reconciliation, OCO stop re-arm. Identified as the #1 live production killer.
- **[Grok #4 — Corporate action desync]:** Corporate action adjustment pipeline added to Phase 1. IBKR API does not auto-adjust stored bars. One split poisons all EMA/Bollinger/RSI/Minervini filters silently.

**Bugs found in Grok's code samples (corrected in doc):**
- Watchdog used `time.sleep()` in a regular Python thread — deadlocks with ib_insync asyncio event loop. Corrected to `async def watchdog()` with `await asyncio.sleep()` scheduled as asyncio task.
- PDT counter used `@self.ib.execDetailsEvent` decorator syntax — does not work in ib_insync. Corrected to `ib.execDetailsEvent += on_fill` using eventkit `+=` operator.

**Missed constraint added:**
- Snapshot mode (`reqMktData(snapshot=True)`) cannot return generic tick types including Greeks (tick 100). Greeks require streaming mode. Phase 1 pipeline updated with explicit Greeks-streaming step between snapshot scan and persistent streaming.

## Decisions Made (Session 8 — Two Sigma / AQR Institutional Architecture)

Four changes applied closing the gap between a smart signal engine and an institutional-grade system:

- **Rule 10 added — Portfolio Construction Layer:** New rule separating signal generation from capital allocation. Candidates ranked by `(expected_return × confidence) / (risk_score × execution_cost)`. Six portfolio constraints enforced at allocation time. "Blocked by portfolio construction" logged for attribution. On a day with 5 qualifying signals, the highest-quality ones get capital — not the first ones to arrive.
- **Portfolio beta cap added to Rule 7:** Sum of (option delta × underlying beta to SPY) ≤ 2.0 net market equivalent. Prevents 5 high-beta calls from appearing as diversified positions when they're actually one concentrated SPY long bet.
- **Execution policy engine added to Rule 6:** Four rules govern order type by spread width and urgency — marketable limit (spread ≤ 5%), passive limit 30s timeout (5–10%), cancel (spread widens after signal), do-not-complete (partial fill + edge decays). High-Vol regime always forces passive limits.
- **Four attribution tables added to Phase 5:** P&L by model, P&L by regime, slippage vs expected, raw signal vs portfolio construction decision. The fourth table specifically tracks whether the portfolio construction layer is adding value or blocking good trades.
- **Phase 2b build note:** Model output schema upgrade to `{direction, expected_return, confidence, horizon_bars}` noted for ensemble phase. Phase 2 single model uses confidence as proxy in the ranking formula.
- **Architecture diagram updated:** Portfolio Construction Layer now sits between Ensemble Brain and Signal/Risk/Execution. Monitoring layer renamed Attribution + Monitoring.

The core insight from Two Sigma / AQR: "outperformance does not come only from forecasts — it also comes from portfolio construction, risk management, and cost control." The system now has all four.

## Decisions Made (Session 7 — Ensemble Architecture)

Single biggest survivability upgrade: replaced single-model brain with 4-specialist-model ensemble architecture.

- **Architecture upgrade:** Brain layer changed from "single XGBoost on all features" to 4 specialist models (Trend/Momentum, Options Microstructure, Volatility Regime, Mean Reversion) + meta-allocator combining their outputs dynamically
- **Build sequencing:** Single model first (Phase 2) → ensemble added in Phase 2b only after 150 paper trades. Meta-allocator trained on real performance data, not synthetic — prevents overfit ensemble
- **Validation gate:** Ensemble must outperform single model on ≥ 2 of 3 metrics (Sharpe, max drawdown, win rate) before replacing it. Not a given — some ensemble configurations perform worse.
- **Signal gate updated:** Phase 2 uses single model ≥ 60% confidence. Phase 2b+ uses ensemble ≥ 0.60 AND ≥ 2 of 4 models agree on direction.
- **Key insight:** Rule 9 regime classifier is already Model C (volatility regime). We are not starting from scratch — extending existing architecture.
- **Monitoring added:** Live model weight display on dashboard. Alert if any specialist model weight drops below 10% (signals a failing model).

Why this matters: a single model fails entirely when its regime ends. An ensemble degrades gracefully — underperforming models lose weight, others compensate. This is portfolio diversification applied to prediction errors.

## Decisions Made (Session 6 — Year-1 ML Bot Killers)

Three structural survivability risks identified and addressed:

- **Risk #1 — Regime Death (missing, now added):** New Rule 9 added — Regime Detection Gate. Regime classifier sits between data layer and ML brain. 5 regimes: Trending, Mean-Reversion, High-Vol, Low-Vol, Crisis. Crisis = full stop. Each regime has a strategy activation matrix defining valid setups and position size cap. Regime state logged with every trade for ongoing calibration. Architecture diagram updated.
- **Risk #2 — Feature Decay (partial, now completed):** IC (Information Coefficient) monitoring added to Phase 2 build checklist. Automatic feature retirement rule: IC < 0.01 for 60 days → disable feature + trigger retraining. PSI monitors distribution drift; IC monitors predictive power decay — both required, they are not duplicates.
- **Risk #3 — Execution Edge Illusion (partial, now completed):** Minimum edge threshold added to Rule 4 — expected return must be ≥ 2× execution cost or trade is skipped. Live slippage monitoring added to Phase 5 — tracks expected vs actual fill price per trade, auto-reduces size at 1.5× threshold, halts at 2×.

Quant scores after Round 2 fixes: Risk control 9/10 · Execution realism 8/10 · Statistical robustness 8/10 · Long-term survivability 7/10 (rises to ~9/10 once regime classifier is trained and validated in paper trading)

## Decisions Made (Session 5 — Second Quant Review Applied)

Applied 5 doc fixes + 4 build notes from second-pass quant review:

- **Fix #2:** Position sizing formula now includes spread cost — `effective_stop = entry_ask - exit_bid_at_stop`, not 40% of mid. Spread is never ignored.
- **Fix #4:** Liquidity filter upgraded from fixed 8% spread to dual gate — spread ≤ 10% of premium AND ≤ $0.15 absolute. Prevents bot from disabling itself during high-vol regimes.
- **Fix #5:** Correlation lookback changed from 30-day rolling to 10-day EWMA. Block threshold 0.75, resumes at 0.65. Detects sudden clustering during sector panics.
- **Fix #6:** Paper trade mandate raised to 150 trades. Added trailing 30-trade positive expectancy gate to catch late-stage degradation.
- **Fix #7:** Daily protect trigger raised to $500. Momentum override added — one additional trade permitted if ML ≥75% and VIX normal.
- **Fix #10:** Kill switch changed from 30-second polling to event-driven — fires on every fill and position update via IBKR callbacks. 30-second polling retained as fallback only.
- **Build note R2 #1:** Backtest stop distribution across IV regimes added to Phase 2.
- **Build note R2 #3:** Gamma-adjusted ATR multiplier (1.0× when gamma >0.05) added to Phase 3.
- **Build note R2 #8:** PSI action protocol fully defined (25%/50%/100% size reduction at 10%/25%/40% PSI) added to Phase 2.
- **Build note R2 #9:** Historical IV surface data acquisition (CBOE DataShop / Polygon.io) added to Phase 1.

Quant scores after Round 1 fixes: Risk framework 8/10 · Blowup protection 9/10 · Statistical robustness 7/10 · Execution realism 7/10

## Decisions Made (Session 4 — Quant Risk Review)

Applied 8 of 17 issues from external quant risk manager review (4 critical + 4 valid):

- **Fix #1 (Critical):** Position sizing now formula-driven only — `contracts = risk_budget ÷ stop_distance`. Premium size no longer drives position size.
- **Fix #2 (Critical):** Pyramiding risk constrained — total dollar risk stays constant across all tranches. Stop tightens proportionally as tranches are added.
- **Fix #3 (Critical):** Single trade risk cap reduced from 1–2% to hard 1%. Daily cap of 1.5% now mathematically consistent with per-trade limit.
- **Fix #4 (Critical):** Kill switch now uses `realized + min(unrealized, 0)` — temporary drawdowns no longer trigger false daily stops.
- **Fix #15 (Critical):** Dual stop system added — ATR stop on underlying AND 40% premium decay stop run in parallel. First to trigger closes position. Catches theta bleed that underlying stop misses.
- **Fix #9 (Valid):** Liquidity pre-trade filter added to Rule 6 — OI ≥ 500, spread ≤ 8%, daily volume ≥ 100 contracts.
- **Fix #11 (Valid):** VIX static threshold replaced with 52-week percentile (90th = sit out, 70th–89th = half size).
- **Fix #14 (Valid):** Paper trading mandate raised from 30 trades to 100+ trades OR 3 months, with go-live metrics defined.
- **Fix #17 (Valid):** Sector concentration limits added — max 2 positions per sector, max 3 correlated positions (>0.7) simultaneously.
- **Build reqs #5, #6, #7, #8, #12, #13** added to Phase 1–3 build checklists.

Ignored (1): Issue #10 (drawdown halt too tight) — keeping 10% pause as a feature for a new unproven system.
Deferred (2): Issue #16 (partial profit truncation) — revisit after 100+ paper trades with data.

## Decisions Made (Session 3 — Rules Audit)

8 issues identified and resolved:
- **Fix 1:** Daily profit target reframed as a "protect trigger" (stop new entries), not a hard close signal
- **Fix 2:** Protect mode explicitly does NOT force-close winning positions — trailing stop manages exit
- **Fix 3:** Drawdown ladder (Rule 7) always overrides streak scaling (Rule 1) — tiebreaker added
- **Fix 4:** Stage 2 filter extended with Stage 4 mirror — bot now trades both calls (bullish) and puts (bearish)
- **Fix 5:** ML confidence threshold lowered from 70% to 60% — 70% was unrealistically strict for calibrated financial models
- **Fix 6:** PTJ 5:1 R/R ideal restricted to 21+ DTE options only — on short-dated options 3:1 is the hard ceiling
- **Fix 7:** 2-hour hard same-ticker cooldown replaced with fingerprint-driven logic (45 min only if fingerprint identical)
- **Fix 8:** Rule 8 protect-mode behavior made explicit — no force-closes, trailing stop always manages exit

## Decisions Made (Session 2)

- Options style: **directional calls/puts** (no spreads in v1)
- Starting capital: **$10k–$25k**
- Daily loss cap: **1.5% of account**
- Daily profit target: **$300–$400/day** (~$5k–$8k/month)
- Trades per day: **2–4 high-conviction only**
- Signal gate: **ML ≥70% confidence + 2 confirming indicators minimum**

## Open Questions / Decisions Pending

- What universe of stocks to trade? (S&P 500? Nasdaq 100? Custom watchlist?)
- Timeframe: intraday signals or daily close-to-close? (or both?)
- ML model retraining frequency? (weekly / monthly / on performance drop?)
- Options DTE preference? (0DTE / weekly / monthly expiry?)
- Watchlist size: how many tickers to scan simultaneously?

---

*Document generated by Claude — claude.ai — March 15, 2026*
