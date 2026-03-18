# Trader Workflow Diagram

**Purpose:** Trader-facing view of how the bot moves from watchlist discovery to entry, trade management, and exit.  
**Audience:** Traders who want to understand the workflow, indicators, and technical decision points without reading source code.  
**Based on:** [`docs/workflow_spec.md`](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/workflow_spec.md) and current configuration in [`config/settings.yaml`](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.yaml)

---

## Big Picture

This bot does not simply scan for a ticker and buy it.

It follows a layered process:

1. Confirm the system and account are safe to trade
2. Find candidate tickers
3. Measure trend, momentum, volatility, and market regime
4. Reject weak trades through mechanical risk rules
5. Apply an AI conviction check
6. Size the position based on account risk
7. Execute with spread-aware order logic
8. Manage the trade with stops, trailing rules, partial exits, and pyramid adds

---

## End-to-End Flow Diagram

```mermaid
flowchart TD
    A[Start of Scan Cycle] --> B{System Ready?}
    B -->|No| B1[Block trading<br/>DB / broker / kill switch / daily loss / PDT]
    B -->|Yes| C[Scanner Discovery<br/>Build ticker list]

    C --> D[Regime Check on SPY<br/>ADX + Hurst + VIX]
    D --> E[Snapshot + Technical Feature Pass<br/>Price, volume, ATR, RSI, MACD, ADX]
    E --> F{Minervini Template Pass?}
    F -->|No| F1[Reject ticker]
    F -->|Yes| G[Optional Options Context<br/>Top volume names for Greeks stream]

    G --> H[External Enrichment<br/>News, sentiment, analyst data, earnings]
    H --> I[Build Signal<br/>Direction, regime, strike, confidence seed]
    I --> J{Mechanical Signal Gate Pass?}
    J -->|No| J1[Reject trade<br/>R:R, correlation, sector cap, PDT, duplicate ticker<br/>JSON log: event=trade_rejected]
    J -->|Yes| K[AI Verdict<br/>Conviction score<br/>timeout: 3s / policy: reject or skip]

    K --> L{AI Conviction High Enough?}
    L -->|No| L1[Reject trade<br/>conviction=0 if timeout/error and policy=reject]
    L -->|Yes| M[Macro Filter<br/>FOMC / earnings today / VIX crisis]

    M --> N{Macro Allowed?}
    N -->|No| N1[Reject trade or reduce size]
    N -->|Yes| O[Portfolio Construction + Position Sizing]

    O --> P{Trade Mode}
    P -->|Stocks| Q[Execute Stock Entry]
    P -->|Options| R[Fetch Live Option Quote<br/>ATM approx, 7-45 DTE, spread filter]
    R --> S{Spread Acceptable?}
    S -->|No| S1[Cancel trade]
    S -->|Yes| T[Execute Option Entry]

    Q --> U[Register Stop + Start Pyramid Tracking]
    T --> U

    U --> V[Position Monitor Loop<br/>DTE-scaled interval: 60s stocks / 30s DTE≥21 / 15s DTE 8-20 / 10s DTE≤7]
    V --> V1{Earnings in ≤1 day?}
    V1 -->|Yes| V2[Force exit<br/>earnings proximity]
    V1 -->|No| V3{Max hold breached?}
    V3 -->|Yes| V4[Force exit<br/>max hold days]
    V3 -->|No| W[Refresh underlying price<br/>and option premium if needed]
    W --> X{Stop Hit?}
    X -->|Yes| X1[Exit trade<br/>ATR stop or premium decay stop]
    X -->|No| Y[Update trailing stop]
    Y --> Z{Profit Target Hit?}
    Z -->|Yes| Z1[Breakeven move or partial/full exit]
    Z -->|No| AA{Pyramid Trigger Hit?}
    Z1 --> AA
    AA -->|Yes| AA1[Add leg 2 or leg 3]
    AA -->|No| AB[Keep monitoring]
    AA1 --> AB
    AB --> V
```

---

## Trader View of Each Stage

### 1. Safety Checks Before Anything Can Trade

The bot first asks: "Should I even be allowed to trade right now?"

It blocks trading if any of these are true:

- Database or broker connection is unhealthy
- Kill switch has been triggered
- Daily realized loss is beyond the allowed cap
- Maximum open positions has been reached
- PDT rules would be violated for smaller accounts

Trader meaning: this is an account-protection gate, not a market signal gate.

### 2. Discovery and Market Context

The bot gathers a list of tradable tickers, then classifies the broader market environment.

The regime check uses:

- `ADX`: trend strength
- `Hurst exponent`: trend persistence vs mean reversion
- `VIX`: market volatility regime

Trader meaning:

- Strong ADX + trending Hurst suggests momentum or trend-following conditions
- Weak trend plus mean-reverting behavior suggests fewer breakout-style trades
- High VIX can reduce sizing or block trades entirely

### 3. Technical Qualification

Each ticker is run through a feature pass and a Minervini-style structure check.

The workflow references:

- `ATR`
- `RSI`
- `MACD`
- `ADX`
- `Hurst`
- real-time snapshot data
- 252 daily bars minimum for full qualification

Trader meaning: the bot is looking for technically organized names, not random movers.

### 4. External Enrichment

Before building the final signal, the bot also checks:

- news headlines
- sentiment score
- analyst consensus
- earnings calendar

Trader meaning: this helps avoid walking into event risk blindly and adds context beyond chart structure.

### 5. Signal Gate

This is where many weak setups die.

The mechanical gate checks items such as:

- minimum confidence
- risk/reward ratio
- sector exposure cap
- portfolio beta cap
- PDT availability (hard limit + caution mode)
- kill switch state
- correlation with existing positions
- duplicate ticker exposure
- max open positions

PDT caution mode: when only 1 day-trade slot remains, the gate blocks any signal with AI/ML confidence below 80%. The slot is preserved for high-conviction setups. This is a softer gate than the hard PDT block.

Each rejection emits a structured JSON log line (`event=trade_rejected`) with the gate name and failing value, making post-session analysis grep-able.

Trader meaning: even if a chart looks good, the bot can still reject it if it damages portfolio quality.

### 6. AI Verdict

The AI layer is not the first gate. It is the later gate.

That is important because the bot first asks:

- is the chart valid?
- is the trade allowed?
- does portfolio risk support it?

Only then does it ask whether AI conviction is high enough.

The call has a hard timeout (3 seconds by default). If the API hangs or fails:

- `ai_unavailable_policy: reject` (default) — trade is blocked, logged as `key_risk=ai_timeout`
- `ai_unavailable_policy: skip` — trade passes on mechanical gates alone, logged as `key_risk=ai_skipped`

Trader meaning: AI is used as an additional filter, not as a replacement for trading rules. A hung API call never stalls the scan cycle.

### 7. Macro Filter

The bot can block trades on:

- FOMC days
- earnings day for the ticker
- extreme VIX crisis conditions

Trader meaning: this is meant to avoid "good setup, wrong day" situations.

### 8. Position Sizing

The workflow sizes the trade from account risk, not from emotion.

Examples from the spec:

- Stocks: risk budget divided by price and stop distance
- Options: size based on premium, stop distance, and account-level risk constraints

Trader meaning: this keeps one trade from becoming a portfolio event.

### 9. Execution Logic

For options, the bot is selective about contract quality:

- near-the-money contract
- 7 to 45 days to expiry
- preference for 14 to 30 DTE
- spread controls

Spread policy:

- spread `<= 5%`: marketable limit
- spread `5% to 10%`: passive limit for 30 seconds
- spread `> 10%`: cancel

Trader meaning: this is designed to avoid paying up for bad options liquidity.

### 10. Trade Management After Entry

Once filled, the bot immediately:

- registers the stop
- starts pyramid tracking
- enters the monitor loop

The monitor loop runs at a DTE-scaled interval (60s for stocks, faster for short-DTE options). Each cycle checks every open trade in this order:

1. **Earnings proximity** — if an earnings date is within the configured window (default: 1 calendar day), the trade is force-closed. Finnhub is queried once per ticker per 4-hour window to avoid rate limits.
2. **Max hold period** — stocks close after 20 calendar days; options close after half the original DTE. Prevents capital being tied up in sideways positions indefinitely.
3. Current underlying price (and option premium for options trades)
4. Stop status (ATR stop + premium decay stop for options)
5. Trailing stop updates
6. Profit targets
7. Pyramid add triggers

Trader meaning: this is an active management system, not a set-and-forget entry bot.

---

## Indicator Cheat Sheet

### ADX

Average Directional Index. Measures trend strength, not direction.

- Higher ADX: stronger trend
- Lower ADX: weaker trend / chop

Why traders care: helps separate real trend conditions from noisy sideways movement.

### Hurst Exponent

Measures whether price behavior is more trend-persistent or mean-reverting.

- Above trend threshold: persistence
- Below mean-reversion threshold: more reversion/chop

Why traders care: helps decide whether breakout logic or fade logic fits the tape.

### VIX

Market volatility index.

- Rising/high VIX: wider ranges, more stress, more gap risk
- Extreme VIX: can trigger risk reduction or trade blocks

Why traders care: even good setups behave differently when volatility regime changes.

### ATR

Average True Range. Measures how much a stock typically moves.

Used by the bot for:

- initial stop placement
- trailing stop logic
- profit target ladder
- stock position sizing

Why traders care: ATR-based rules adapt to the stock's own movement rather than using arbitrary cents or percentages.

### RSI

Relative Strength Index. Momentum oscillator.

- Higher RSI: stronger momentum / potentially extended
- Lower RSI: weaker momentum / potentially washed out

Why traders care: useful for momentum confirmation and overbought/oversold context.

### MACD

Trend-momentum indicator built from moving averages.

- Positive momentum shifts support bullish continuation
- Negative shifts support bearish continuation

Why traders care: helps confirm whether momentum is accelerating or fading.

### Minervini Template

A structured trend filter based on price relative to moving averages and trend quality.

Why traders care: it tries to keep the bot focused on organized leaders instead of low-quality charts.

---

## Position Management Diagram

```mermaid
flowchart TD
    A[Open Trade] --> A1{Earnings in ≤1 day?}
    A1 -->|Yes| A2[Force exit: earnings proximity]
    A1 -->|No| A3{Max hold days breached?}
    A3 -->|Yes| A4[Force exit: max hold]
    A3 -->|No| B[Fetch underlying price]
    B --> C{Options trade?}
    C -->|Yes| D[Fetch current option premium]
    C -->|No| E[Skip premium check]
    D --> F[Check ATR stop and premium decay stop]
    E --> F

    F --> G{Stop triggered?}
    G -->|Yes| H[Exit remaining position]
    G -->|No| I[Update trailing stop]

    I --> J{1x ATR reached?}
    J -->|Yes| J1[Move stop to breakeven]
    J -->|No| K{2x ATR reached?}
    J1 --> K

    K -->|Yes| K1[Take 25% partial]
    K -->|No| L{3x ATR reached?}
    K1 --> L

    L -->|Yes| L1[Take 25% partial]
    L -->|No| M{5x ATR reached?}
    L1 --> M

    M -->|Yes| M1[Exit all remaining]
    M -->|No| N{Pyramid trigger reached?}
    M1 --> O[Trade closed]
    N -->|Yes| N1[Add next leg]
    N -->|No| P[Continue monitoring]
    N1 --> P
```

---

## What Makes This Workflow Strong for Traders

- It separates market signal quality from portfolio risk quality
- It uses regime awareness instead of pretending every day is the same
- It sizes from risk budget, not conviction alone
- It has execution rules for spreads and liquidity
- It manages the position after entry with predefined logic
- It uses account-level protection like kill switch and daily loss cap

---

## Plain-English Summary

If you explain this bot to another trader in one sentence:

> It is a rule-driven swing trading workflow that looks for technically qualified setups, filters them through regime and portfolio risk, then executes and manages them with strict stop, sizing, and profit-taking logic.

If you explain it in one paragraph:

> The bot first checks whether trading is allowed from a system and account-risk standpoint, then scans for technically strong names, evaluates market regime using ADX, Hurst, and VIX, filters trades through mechanical risk rules and an AI conviction layer, sizes the trade based on account risk, and finally manages the position with ATR-based stops, trailing logic, partial exits, and pyramid adds. The core idea is not to trade more, but to trade cleaner and manage risk more consistently than a discretionary retail trader usually can.
