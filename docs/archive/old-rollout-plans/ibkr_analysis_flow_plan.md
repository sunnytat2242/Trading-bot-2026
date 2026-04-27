# IBKR Analysis Flow Plan

**Purpose:** Use the new IBKR market-data and scanner subscriptions to improve analysis quality without changing current Alpaca stock execution.

**Current reality:** `broker: alpaca` and `trade_mode: stocks` remain the live operating path. IBKR should improve discovery and analysis first, not become a second execution engine by accident.

## Goal

Use IBKR where it has a real edge:

- scanner discovery
- richer live stock snapshots
- future options chain and Greeks support

Keep Alpaca where it is already working well:

- stock paper execution
- account and position handling for current mode
- simple fallback quote path

## Recommended Flow

```mermaid
flowchart TD
    A[Start Scan Cycle] --> B[IBKR Scanner Discovery]
    B --> C[Merge With DB Watchlist]
    C --> D[IBKR Snapshot Validation]
    D --> E[Technical Features + Minervini]
    E --> F[External Enrichment]
    F --> G[Signal Gate]
    G --> H[AI Verdict]
    H --> I[Macro Filter]
    I --> J[Portfolio Construction]
    J --> K[Alpaca Stock Execution]
```

## Where IBKR Should Be Used

### 1. Candidate Discovery

Use IBKR as the preferred scanner source for:

- `TOP_PERC_GAIN`
- `HOT_BY_VOLUME`
- `HIGH_VS_13W_HL`

Why:

- IBKR scanner coverage is stronger than Alpaca
- `HIGH_VS_13W_HL` is especially useful because Alpaca has no direct equivalent
- this improves the quality of names entering the pipeline

Fallback:

- if IBKR scanner fails, return an empty scanner list
- still merge with the seeded DB watchlist
- do not abort the cycle

### 2. Live Snapshot Validation

Use IBKR as the preferred quote source for analysis-time validation:

- last price
- bid
- ask
- spread
- live volume when available

Why:

- this lets the bot validate real market quality before deeper analysis
- better spread visibility is especially useful for future options expansion

Fallback:

- if IBKR snapshot fails for a name, use Alpaca snapshot
- if both fail, fall back to latest DB close for analysis only
- never execute a trade on DB-close-only data during live market hours

### 3. Options Readiness

When options mode goes live later, use IBKR first for:

- option chain lookup
- expiry selection
- strike selection
- Greeks context
- spread and liquidity checks

Why:

- this is where IBKR meaningfully outclasses Alpaca for a more professional options workflow

## Where Alpaca Should Stay Primary

For the current stock paper-trading product:

- stock order execution
- fill polling
- account equity
- open positions
- stock exit handling

Why:

- the current execution path is already built around Alpaca
- switching execution brokers now adds risk without adding much value

## Fallback Rules

Use these rules consistently:

1. `IBKR scanner fails`
- continue with DB watchlist and any Alpaca-supported scanner names

2. `IBKR quotes fail`
- try Alpaca quotes

3. `Both quote sources fail`
- allow analysis only if DB bars exist
- do not auto-trade that ticker in the live session

4. `IBKR options data fails later`
- skip the options trade
- do not silently substitute weak contract data

## Suggested Module Ownership

Keep the architecture clean:

- `data/market_data.py`
  - prefer IBKR scanner when available
  - merge with DB watchlist

- `data/brokers/ibkr.py`
  - primary source for scanner and richer snapshots
  - later: primary source for options data

- `data/brokers/alpaca.py`
  - fallback stock snapshots
  - current stock execution support

- `scripts/run_paper.py`
  - should remain broker-agnostic at the decision level
  - should not need major logic changes just to prefer IBKR analysis inputs

## Practical Priority Order

### Phase 1

- make IBKR the preferred scanner source
- keep DB watchlist merge unchanged

### Phase 2

- prefer IBKR snapshots for analysis
- fall back to Alpaca snapshots cleanly

### Phase 3

- add IBKR-first options analysis path when options mode is enabled

## Rules To Preserve

These should not change:

- signal gate rules
- AI verdict thresholds
- macro filter logic
- portfolio construction logic
- Alpaca stock execution path

IBKR should improve input quality, not bypass discipline.

## Bottom Line

The right hybrid design is:

- **IBKR for discovery and richer analysis**
- **Alpaca for current stock execution**
- **DB watchlist as safety net**

That gives the bot better eyes without changing its hands.
