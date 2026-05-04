# Strategy Gate Reference

**Last reviewed:** 2026-04-02
**Scope:** Current live strategy flow for the main stock/options scan and the index reaction engine
**Audience:** Trading, replay, debugging, and future refactor work

## Why this document exists

This is the gate-by-gate explanation of how the bot decides whether to trade.

The most important idea is:

1. Unusual flow can create attention.
2. Structure creates a thesis.
3. Freshness decides whether the thesis is still tradeable.
4. Signal quality, macro, portfolio risk, contract quality, and execution all get separate veto power.

The system does not have one single "buy" rule. It has a pipeline of gates. A trade must survive all of them.

---

## Active runtime picture

The effective runtime comes from:

1. [config/settings.base.yaml](../config/settings.base.yaml)
2. [config/settings.yaml](../config/settings.yaml)
3. active profile files, especially [config/settings.alpaca-options.yaml](../config/settings.alpaca-options.yaml)

Important active overrides right now:

- `trade_mode = options`
- `ai_verdict.paper_aggressive_mechanical_approval_enabled = true`
- `regime.enable_recovery_regime = true`
- `uw.enable_flow_primary_mode = true`
- `uw.enable_recovery_probe_override = true`
- `freshness_gate.live_volume_source = unusual_whales`
- `index_reaction.enabled = true`
- `index_reaction.runtime_enabled = true`
- `index_reaction.gamma_provider = file`
- `index_reaction.volume_confirm_multiple = 1.2`
- `unusual_whales.enabled = true`
- `whale_engine.enabled = true`

That means the bot is currently running:

- the main options scan
- the mechanical paper-approval path for options
- UW primary-flow thesis support
- the stacked recovery override path
- the optional whale-flow paths
- the separate index reaction engine

---

## Strategy overview

There are really two trading systems running in this repo:

### 1. Main stock/options scan

This is the larger engine in [engine/scan_cycle.py](../engine/scan_cycle.py).

It is the system that trades names like `INTC`, `NKE`, `USO`, `TSLA`, `PLTR`, `NVDA`, and so on.

It starts broad, then narrows down:

1. discover candidates
2. load price/history context
3. decide the thesis direction
4. reject stale or low-quality setups
5. approve only the best setups
6. select capital and contracts
7. execute only if risk and contract quality still hold

### 2. Index reaction engine

This is the separate engine in:

- [engines/index_reaction/runtime.py](../engines/index_reaction/runtime.py)
- [engines/index_reaction/snapshot_builder.py](../engines/index_reaction/snapshot_builder.py)
- [engines/index_reaction/trigger_engine.py](../engines/index_reaction/trigger_engine.py)

It only trades index ETFs:

- `SPY`
- `QQQ`

It uses:

1. index flow from UW
2. gamma / GEX regime
3. flow-derived zones
4. live 1-minute tape confirmation

The rest of this doc explains each engine gate by gate.

---

## Part A: Main Scan Strategy

## Gate 0: Runtime Preconditions

Before any scan even matters, the runtime must be healthy.

Owned by:

- [scripts/run_paper.py](../scripts/run_paper.py)
- [engine/scan_cycle.py](../engine/scan_cycle.py)

What must be true:

- DB is connected
- broker is connected
- account state can be loaded
- kill switch is not hard-stopped
- scheduler is in a trading window

If this fails, the cycle does not really start.

---

## Gate 1: Candidate Discovery

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- `stage0_scanner_discovery_details`

What happens:

- the bot pulls scanner names
- it pulls the DB watchlist
- it merges and deduplicates them

Why this gate exists:

- the scanner finds fresh activity
- the DB watchlist guarantees the system keeps watching core names even if the scanner misses them

This is discovery only. No trade decision is made here.

### Gate 1a: Symbol Hygiene

The merged list is cleaned before live snapshots.

What gets removed:

- malformed tickers
- obvious non-optionable symbols
- rights, units, warrants, and similar suffix cases

Why:

- prevents wasting live quote budget
- avoids bad option-chain fetches

### Gate 1b: Snapshot Price Floor

After live snapshots, the bot removes symbols below the minimum underlying price allowed by the active options policy.

Why:

- cheap underlyings often produce poor option spreads
- avoids filling the pipeline with names that are bad option vehicles even if the stock move is interesting

---

## Gate 2: Readiness and Historical Context

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)

What happens for each priced candidate:

1. make sure an instrument row exists
2. load daily bars
3. classify readiness

Possible outcomes:

- `warming`
- `unavailable`
- `ready`

### What "ready" means

The bot needs enough daily history to compute real structure and volatility context.

Why this gate exists:

- without enough bars, Minervini, HV20, ATR, SMA context, and freshness logic become unreliable

This gate is the first place many new or poorly backfilled names die.

---

## Gate 3: Thesis Creation

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [strategy/minervini_filter.py](../strategy/minervini_filter.py)
- [strategy/whale_filter.py](../strategy/whale_filter.py)

This is where the bot decides whether a symbol has a directional idea worth carrying forward.

There are three thesis sources in current code:

1. `minervini`
2. `macro_momentum`
3. `uw_flow`

### 3.1 Minervini thesis

The default path is still Minervini structure:

- `Stage 2` for bullish setups
- `Stage 4` for bearish setups

What this means in practice:

- the stock has trend-template structure
- the direction is structurally coherent

If Minervini is clear:

- `Stage 2` maps to `CALL`
- `Stage 4` maps to `PUT`

### 3.2 Macro momentum thesis

This is a controlled bypass for a small allowlist when Minervini is ambiguous but the tape is moving hard enough to justify a separate directional thesis.

This path is available in the current paper-options stack through the `paper` profile, but it remains constrained to a small allowlist and a low candidate cap.

### 3.3 UW flow primary thesis

This lets unusual flow create a thesis even if Minervini is ambiguous.

Important detail:

- flow is aggregated in short windows so chunked prints can be treated as one real position build
- the grouping is tighter now: symbol, option type, side, expiry, and time cluster

This matters because large traders often build positions in pieces, not one print.

### What makes a UW primary thesis qualify

In plain English:

- premium must matter
- side must make sense
- option type must make directional sense
- DTE must not be too far out
- quality must not look obviously mixed or low-trust

This gate does not mean "trade it now."

It only means:

> "The flow is strong enough that we should let it influence the direction/thesis."

---

## Gate 4: Feature Computation

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [features/technical.py](../features/technical.py)
- [strategy/regime_classifier.py](../strategy/regime_classifier.py)

Once a thesis exists, the bot computes the feature context used by later gates.

Examples:

- ATR
- RSI
- MACD
- moving averages
- HV20
- volume context
- VIX-aware regime information

This stage does not block by itself, but it feeds almost every later gate.

---

## Gate 5: Freshness

Owned by:

- [_passes_freshness_gate in engine/scan_cycle.py](../engine/scan_cycle.py)

This is one of the most important gates in the whole strategy.

### What freshness is trying to solve

A stock can satisfy a trend template for weeks.

That does not mean an option entry is still good.

Options need a recent price event, not just a good-looking daily chart.

So freshness asks:

- did the breakout or breakdown happen recently?
- is price still meaningfully through the level?
- is live follow-through still real?

If the answer is no, the setup is treated as stale.

### Core idea

For `CALL`s:

- the bot looks at the prior 20-day high
- it asks how many bars ago the last qualifying close happened
- if price is late, it demands live continuation proof

For `PUT`s:

- same logic, but with the prior 20-day low

### Standard freshness windows

Base defaults:

- stocks: 4 bars
- index ETFs: 2 bars

There is also a high-vol/chop widening path that can allow slightly more time.

### What gets stored even if blocked

Freshness always writes telemetry like:

- prior breakout/breakdown level
- bars since event
- live break distance
- intraday change
- time-adjusted relative volume

That is why replay and near-miss analysis are possible later.

### Freshness exceptions for `PUT`s

The bot can still pass a stale bearish setup if all of these are true:

- price is still materially through the breakdown level
- relative volume is still elevated
- intraday follow-through is still negative enough

There is also a grinding-continuation exception for downside slide patterns in high-vol chop.

### Freshness exceptions for `CALL`s

The bot can still pass a stale bullish setup if:

- live break distance is strong enough
- relative volume is high enough
- intraday follow-through is positive enough

There are also same-bar breakout exceptions:

- general same-bar breakouts
- mega-cap same-bar breakouts
- strong-break low-RV relief for unusually large breakouts

### What freshness is really doing

Freshness is where the strategy stops being "chart looks good" and starts becoming:

> "Is this still an option trade right now, or are we late?"

---

## Gate 6: UW Freshness Override and Stacked Recovery Override

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [_evaluate_intraday_recovery_breakout in engine/scan_cycle.py](../engine/scan_cycle.py)

This is the current "smart rescue" layer after a freshness failure.

There are two versions:

1. plain UW freshness override
2. stacked recovery override

### 6.1 Plain UW freshness override

This allows flow to rescue a stale setup only when:

- UW flow qualifies
- premium is strong enough
- price has intraday confirmation

This is still strict. The bot does not let flow bypass price.

This path exists in code, but the current live runtime is mainly using the stacked recovery path below because `enable_recovery_probe_override` is on while plain `enable_flow_override` is not the main active path.

### 6.2 Stacked recovery override

This is the newer path added for TSLA-style recovery names.

It is not a new lane. It is a tighter rescue path inside the existing pipeline.

It only works for bullish `CALL` setups.

What it requires:

- stale breakout by the normal 20-day rule
- bullish flow
- strong premium
- enough confidence
- recovery regime active
- intraday confirmation

And, critically, the new recovery breakout check:

- live price above prior-day high
- live price above VWAP
- latest 5-minute close above prior-day high
- latest 5-minute close above VWAP
- latest 5-minute bar volume stronger than recent bars
- breakout bar closes strongly and green

This is how the bot can now say:

> "This is not a full 20-day breakout yet, but it is a real intraday recovery breakout."

### Why this matters

The bot now separates:

- true full breakout continuation
- short-term recovery breakout

Recovery trades get reduced size.

So the override is not just an entry permission. It also changes risk expression.

---

## Gate 7: Session Regime and Recovery Diagnostics

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [engines/options/scanning.py](../engines/options/scanning.py)
- [strategy/regime_classifier.py](../strategy/regime_classifier.py)

Once the candidate set survives freshness, the bot classifies the intraday environment.

Examples:

- trend up
- trend down
- chop
- recovery-like tape

This affects:

- diagnostics
- later size multipliers
- whether certain recovery logic is even allowed

This is not a direct trade veto for every candidate, but it shapes the next gates.

---

## Gate 8: Signal Build

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [core/models.py](../core/models.py)

At this stage, a `Signal` object is built.

It contains:

- ticker
- option type
- direction
- thesis direction
- estimated strike placeholder
- regime
- confirming indicators
- expected return proxy
- execution cost placeholder
- fingerprint metadata

The fingerprint is extremely important because it carries forward all the context from earlier gates:

- thesis source
- freshness data
- flow data
- HV20
- HTF bias
- recovery-breakout fields
- session regime fields

The signal object is the handoff format for the rest of the pipeline.

---

## Gate 9: Signal Gate

Owned by:

- [strategy/signal_gate.py](../strategy/signal_gate.py)

This is the first big "must pass all checks" gate.

The signal gate is where the strategy becomes mechanically opinionated.

### Checks performed

1. Minervini validity, unless bypassed or reversal
2. ML confidence threshold
3. confirming indicator count
4. risk/reward ratio
5. edge threshold
6. portfolio-risk precheck
7. kill switch state
8. drawdown state
9. PDT state
10. reversal-specific concurrency and timing rules, if reversal

### Important design detail

For options, Step 4 uses a normalized 1-contract option exposure.

That means:

- this gate is intentionally cheap and early
- the exact-size Greek risk check happens later at execution time

This avoids blocking too much too early while still catching obvious concentration problems.

### What this gate answers

> "Even if the idea is real, is it a good enough trade candidate to deserve deeper review?"

---

## Gate 10: Approval Mode

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [strategy/ai_verdict.py](../strategy/ai_verdict.py)

After the signal gate, the bot uses one of two approval paths:

1. mechanical approval
2. AI approval

### 10.1 Mechanical approval path

Used in aggressive paper options mode.

This is the active approval path in the current runtime.

What it checks:

- underlying quality
- live option contract availability
- IV/HV sanity
- spread, OI, and option volume in the preflight quote

If it passes, a mechanical conviction score is built and the signal becomes approved without calling AI.

### 10.2 AI approval path

Used in the standard AI path.

This path still exists and matters for future live/stable modes, but it is not the main live approval mode right now.

What happens:

1. candidate enrichment
2. AI evaluation
3. conviction and recommendation check

The AI sees:

- technicals
- fundamentals
- news
- earnings context
- setup type
- flow context
- recovery state
- VIX context

This gate is not supposed to replace the mechanical gates.

It is supposed to answer:

> "Given everything we already know, is this actually the kind of trade we want to express?"

---

## Gate 11: Macro Filter

Owned by:

- [strategy/macro_filter.py](../strategy/macro_filter.py)

This is the market-level veto layer.

### Hard blocks

The macro filter can fully block a trade for reasons like:

- crisis regime
- FOMC day
- stale FOMC calendar
- earnings blackout
- circuit-breaker conditions

### Size reduction

When the trade is allowed but the environment is bad, macro can reduce size instead of blocking.

Today this commonly happens in high-vol conditions.

### Why this gate exists

This prevents the bot from treating a good ticker setup as tradable when the broad market context is hostile.

This is where VIX starts directly affecting live trades.

---

## Gate 12: Whale Filter

Owned by:

- [engine/whale_engine.py](../engine/whale_engine.py)
- [strategy/whale_filter.py](../strategy/whale_filter.py)

This runs after macro and before allocation.

It is not the same thing as UW thesis creation earlier in the pipeline.

Earlier UW usage asks:

> "Can flow help create or rescue a thesis?"

This whale filter asks:

> "Now that we have a surviving trade, does broader whale context contradict it badly enough to block it, or support it enough to improve ranking?"

Possible effects:

- block contradictory/event-risk flow
- leave the trade alone
- add a small ranking boost

This is intentionally later in the process because it is a trade-expression filter, not a primary direction engine.

---

## Gate 13: Portfolio Construction

Owned by:

- [strategy/portfolio_constructor.py](../strategy/portfolio_constructor.py)

By now, the bot may still have more good trades than it can actually carry.

Portfolio construction decides which approved trades deserve capital.

### Ranking logic

Candidates are ranked by a composite score based on:

- conviction
- expected return
- risk score
- execution cost
- optional whale ranking adjustment

### Portfolio-level constraints

It then applies:

- max open positions
- sector limits
- beta limits
- held-ticker exclusion
- available capital
- effective size multiplier from risk state
- macro size multiplier from the fingerprint

### Important design detail

This stage decides capital allocation, not contract count.

It sets a dollar risk budget.

Execution later turns that budget into actual contracts.

---

## Gate 14: Contract Fetch and Pre-Execution Hook

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- broker quote selection path

At execution time, the bot gets the live option quote again if needed.

Then it can run an optional pre-execution hook.

This allows last-second veto logic before any order is placed.

If no tradable live contract exists, the trade dies here.

---

## Gate 15: Contract Quality and IV/HV Gate

Owned by:

- [_iv_is_too_expensive in engine/scan_cycle.py](../engine/scan_cycle.py)

This is a direct option-quality veto.

The core rule:

- if option IV is too expensive relative to HV20, reject it

Why:

- even a good stock move can be a bad option buy if implied volatility is too rich

This gate exists in both:

- mechanical preflight
- execution path

That duplication is intentional. It protects against quote changes between approval and order time.

---

## Gate 16: Position Sizing Cascade

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [risk/position_sizer.py](../risk/position_sizer.py)

This is where the bot turns risk budget into actual contract count.

### Inputs to sizing

- account value
- allocated risk budget
- option ask price
- option stop price
- regime multiplier
- mode multiplier
- HTF bias penalty
- whale size boost
- recovery-probe size reduction
- VIX penalty
- confirmation timing penalty
- intraday session regime multiplier

### Why this is important

The bot does not just say "one good trade = full size."

It asks:

- how risky is today?
- how late is this entry?
- is this a recovery probe?
- is VIX elevated?
- is the session choppy?

All of those shape contracts.

### Examples of size penalties

- same-bar entry gets penalized
- VIX above threshold gets penalized
- HTF bias misalignment gets penalized
- recovery override trades get penalized

So sizing is a real gate, not just bookkeeping.

---

## Gate 17: Premium Caps

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [risk/position_sizer.py](../risk/position_sizer.py)

Even if the size calculation says "buy this many contracts," the bot still checks:

- single-trade premium cap
- total premium-at-risk cap
- same-cycle remaining premium headroom

Possible outcomes:

- full size allowed
- trimmed size
- blocked completely

This protects the portfolio from accidentally becoming too option-premium heavy.

---

## Gate 18: Option Economics EV Veto

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- option economics helpers imported there

This is a soft-contract-quality layer that becomes a hard veto when the economics are bad enough.

It evaluates things like:

- spread burden
- theta burden
- IV richness
- premium versus expected move
- DTE suitability
- term structure effects

This is where the bot asks:

> "Even if the setup is good and the contract is tradable, is this still a bad premium buy?"

If the answer is yes, the trade is skipped.

---

## Gate 19: Exact-Size Portfolio Risk Check

Owned by:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [risk/portfolio_risk.py](../risk/portfolio_risk.py)

This is the binding risk check.

Step 4 used 1-contract normalized exposure.

This step uses:

- the actual selected live quote
- the actual selected contract count
- same-cycle filled positions

So this is where the bot can still say:

> "The signal was fine in theory, but at this exact size the option-book risk is too concentrated."

This check can still block the trade right before execution.

---

## Gate 20: Order Execution

Owned by:

- [execution/service.py](../execution/service.py)
- [execution/order_manager.py](../execution/order_manager.py)

If a trade survives all prior gates, the order is finally placed.

After fill:

- trade record is written
- stop is registered
- pyramid tracking starts
- monitoring loop takes over

This is the first point where the strategy becomes a live position.

---

## Gate 21: Post-Entry Monitoring

Owned by:

- position monitor loop
- stop manager
- pyramid manager

After entry, the bot continues making decisions:

- earnings proximity exits
- max-hold exits
- ATR stops
- premium decay stops
- trailing stops
- profit ladder actions
- pyramid adds

This is not part of entry gating, but it is part of the full strategy.

The strategy is not complete if you only understand the entry logic.

---

---

## Part B: Stock Mode (`trade_mode = stocks`)

Stock mode uses the same pipeline skeleton but strips out everything that is options-specific. The result is a shorter, simpler decision chain.

### What stock mode is

Stock mode buys or sells shares (not options contracts). The thesis comes from Minervini structure only. There is no freshness gate, no flow bypass, no IV check, no premium cap. If a stock passes structure, signal quality, AI, macro, and portfolio risk, the bot buys shares.

The stock path is not currently the active trading mode. `trade_mode = options` is the live default. This section exists to document what the stock path actually does so the behavior is auditable.

---

### Stock Gate 1: Candidate Discovery

Same as options Gate 1.

- scanner + DB watchlist → merged list

**Key difference**: symbol hygiene filtering (the options-specific screen) is **skipped** in stock mode. The list is not filtered for option-chain quality.

---

### Stock Gate 2: Historical Context

Same as options Gate 2.

- load bars
- classify ready / warming / unavailable
- need ≥252 bars to run Minervini

---

### Stock Gate 3: Thesis Creation — Minervini Only

This is the biggest structural difference from options mode.

In stock mode, the **only** thesis source is Minervini. There is no UW flow bypass, no dealer tape bypass, no macro momentum bypass.

**Stage 2 (bullish / LONG):**

- price above SMA-50, SMA-150, SMA-200
- MA stack: 50 > 150 > 200
- SMA-200 trending up (≥0.5%/month)
- price ≥30% above 52-week low
- price within 25% of 52-week high
- → direction: LONG, option_type: CALL

**Stage 4 (bearish / SHORT):**

- mirror of Stage 2 in reverse
- → direction: SHORT, option_type: PUT

**Both stages fail → skip this ticker.**

No reversals. No flow-thesis bypass paths. Simpler and stricter than options.

---

### Stock Gate 4: Feature Computation

Same as options Gate 4.

- RSI, MACD, ADX, volume surge computed for confirming indicators
- Not a block — feeds Gate 5

---

### Stock Gate 5: Signal Gate

Same 10 checks, different asset class routing.

1. Minervini re-check (Stage 2 or Stage 4)
2. ML/AI confidence ≥ threshold
3. ≥2 confirming indicators (RSI, MACD, ADX, volume surge)
4. R/R ratio ≥ 3:1
5. Edge threshold (expected return ≥ 2× execution cost)
6. Portfolio risk — sector, correlation, beta (no Greek checks for stocks)
7. Kill switch not triggered
8. Drawdown not exceeded
9. PDT not exceeded
10. Reversal constraints — always skipped (no reversals in stock mode)

Asset class is passed as `"stock"`, so the gate skips all option-specific Greek concentration checks.

---

### Stock Gate 6: AI Verdict

Same as options Gate 10 (AI approval path).

- candidate enrichment
- AI evaluation using technicals, news, earnings context, setup type
- must pass conviction threshold

---

### Stock Gate 7: Macro Filter

Same as options Gate 11.

- crisis regime → full block
- FOMC day → full block
- earnings blackout → full block
- high-vol regime → size reduction

---

### Stock Gate 8: Portfolio Construction

Same as options Gate 13.

- ranks approved signals
- allocates dollar risk budget
- applies: max positions, sector cap, beta cap, account headroom

---

### Stock Gate 9: Execution

This is where stocks diverge most from options execution.

**Spread check:** bid-ask spread must be ≤ `max_stock_entry_spread_pct` (default 0.5%). If wider, the trade is skipped.

**Sizing:**
```
stop_distance = current_price × 5%
shares = risk_budget / stop_distance
capped at: account_value × 10% / current_price
```

For example: $1,000 risk budget, $100 stock → stop = $5 → 200 shares. Then capped at 10% of account.

**Leg parameter:** `"stock_entry"` → full 1.0 budget multiplier. No pyramid fractions.

**Order:** `ExecutionIntent(asset_class="stock", quantity=shares, leg="stock_entry")` → broker market/limit order.

**What does NOT happen in stock execution:**
- No option chain fetch
- No IV/HV check
- No contract OI or volume check
- No DTE check
- No premium cap
- No EV veto
- No exact-size Greek risk check
- No same-cycle premium headroom check

---

### Stock mode summary

```
Candidate pool
    └── Minervini S2/S4 (only thesis source)
        └── Signal gate (structure, confidence, R/R, portfolio risk)
            └── AI verdict
                └── Macro filter (VIX, FOMC, earnings)
                    └── Portfolio construction (ranking + risk budget)
                        └── Execution (spread check → share sizing → order)
```

The whole chain has 9 decision points. Options has 21.

The simplicity comes at a cost: there is no freshness gate forcing a recent price event, and there is no flow signal to strengthen the thesis. A stock can pass Stage 2 on a multi-week-old breakout and still enter. Whether that matters depends on the hold period — with a 20-day `max_hold_days_stocks` the time horizon is longer than 0-DTE options, so stale entries are less punishing than they would be on an option.

---

## Part C: Index Reaction Strategy

The index engine is a different system with a different idea:

> Use index options flow and gamma context to build tradeable intraday levels, then only trade when the tape confirms the level break.

This is much more event-driven than the main scan.

## Index Gate 1: Symbol Scope

Owned by:

- [engines/index_reaction/runtime.py](../engines/index_reaction/runtime.py)

This engine only works on:

- `SPY`
- `QQQ`

For `SPY`, it also uses proxy context from:

- `SPX`
- `SPXW`

That is why `SPY` usually has richer context than `QQQ`.

---

## Index Gate 2: Gamma / GEX Regime

Owned by:

- [engines/index_reaction/gamma_regime.py](../engines/index_reaction/gamma_regime.py)
- [engines/index_reaction/trigger_engine.py](../engines/index_reaction/trigger_engine.py)

The index engine first checks gamma regime.

Current behavior:

- if gamma is missing and trading without gamma is not allowed, block
- if gamma regime is not `trend`, block

So gamma is not a tie-breaker here. It is a hard environment gate.

In plain English:

> The engine only wants to trade when the gamma backdrop says directional follow-through is plausible.

---

## Index Gate 3: UW Index Flow Snapshot Build

Owned by:

- [engines/index_reaction/snapshot_builder.py](../engines/index_reaction/snapshot_builder.py)

This step turns recent index flow into a session-positioning snapshot.

It tries to answer:

- where is bullish pressure?
- where is bearish pressure?
- which strikes matter enough to act as zones?

Outputs include:

- `support_zones`
- `resistance_zones`
- `state`
- `confidence`

### Important recent cleanup

Low-trust rows are still counted, but they no longer create tradable zones.

That includes rows marked effectively as:

- `context_only`
- `likely_closing_flow`

This change matters because the index engine was previously too willing to let noisy off-hours flow manufacture fake structure.

Now the rule is:

- low-trust flow can inform context
- only actionable flow can create tradeable zones

---

## Index Gate 4: Snapshot State

The snapshot builder classifies the flow state into things like:

- `bullish_pressure`
- `bearish_pressure`
- `compression`
- `neutral`

That state controls whether a bullish or bearish break is even eligible later.

For example:

- bullish breakouts need a bullish-eligible state
- bearish breakdowns need a bearish-eligible state

This is why the index engine often says "neutral" and refuses to trade even when some flow exists.

---

## Index Gate 5: Live Volume Confirmation

Owned by:

- [_volume_ratio in engines/index_reaction/trigger_engine.py](../engines/index_reaction/trigger_engine.py)

This is the current live-tape volume gate.

The engine compares:

- recent 1-minute average volume
- prior 1-minute average volume

Current active threshold is `1.2x` because of the override in [config/settings.yaml](../config/settings.yaml).

If recent volume is below that, the engine blocks before entering.

This is why a lot of index setups have been dying even when gamma is fine.

---

## Index Gate 6: Level Break and Momentum Confirmation

Owned by:

- [_momentum_confirm in engines/index_reaction/trigger_engine.py](../engines/index_reaction/trigger_engine.py)
- [explain_index_entry_trigger in engines/index_reaction/trigger_engine.py](../engines/index_reaction/trigger_engine.py)

Once gamma and volume pass, the engine checks:

- is price through a valid zone?
- is the move too late?
- do recent closes confirm momentum through the level?

For bullish entries:

- use resistance zones
- require upward break and confirming closes

For bearish entries:

- use support zones
- require downward break and confirming closes

This is where the engine decides:

- `enter call`
- `enter put`
- or `no trade`

---

## Index Gate 7: Option Selection, Sizing, and Execution

Owned by:

- [engines/index_reaction/runtime.py](../engines/index_reaction/runtime.py)

If the entry trigger passes, the index engine then:

1. picks an option candidate
2. sizes it
3. checks premium cap
4. sends the order

So the index engine still has risk and execution gates after the flow/zone trigger.

It is not "zone broke, so fire blindly."

---

## What unusual flow does and does not do

This has been a recurring question, so it is worth stating clearly.

### What UW flow does

- it can create a thesis
- it can rescue freshness in narrow cases
- it can shape index zones
- it can influence ranking
- it can send alerts

### What UW flow does not do

- it does not skip price confirmation
- it does not skip macro checks
- it does not skip option-quality checks
- it does not skip portfolio risk

The strategy is deliberately built so that:

> "Somebody bought options" is not enough to become "we should buy options."

---

## Review notes

This document was reviewed against current source, not just older design docs.

Main files checked:

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [strategy/signal_gate.py](../strategy/signal_gate.py)
- [strategy/macro_filter.py](../strategy/macro_filter.py)
- [strategy/portfolio_constructor.py](../strategy/portfolio_constructor.py)
- [strategy/whale_filter.py](../strategy/whale_filter.py)
- [engines/index_reaction/runtime.py](../engines/index_reaction/runtime.py)
- [engines/index_reaction/snapshot_builder.py](../engines/index_reaction/snapshot_builder.py)
- [engines/index_reaction/trigger_engine.py](../engines/index_reaction/trigger_engine.py)
- [config/settings.base.yaml](../config/settings.base.yaml)
- [config/settings.yaml](../config/settings.yaml)

### Review conclusions

1. The current strategy is much more conservative than "follow unusual flow."
2. Freshness is one of the central differentiators of the main scan.
3. The newer recovery breakout override is now the key controlled exception for bullish recovery names.
4. The index engine is currently stricter and more brittle than the main scan because it depends heavily on:
   - trusted flow-derived zones
   - gamma trend regime
   - short-window volume confirmation
5. Recent index cleanup made the engine safer by refusing to let low-trust context-only flow create tradeable zones.

### Known areas where the strategy is intentionally strict

- stale breakouts without live continuation
- rich IV contracts
- low-conviction UW flow
- bullish recovery names that have not reclaimed prior-day high and VWAP
- index setups without both gamma and tape confirmation

### Known areas that may deserve future strategy work

- better fallback structure for `QQQ` when UW zone quality is weak
- less brittle volume confirmation for index entries
- continued replay study of recovery-breakout pass/fail quality

---

## One-sentence summary

The strategy is a layered decision system that only trades when structural thesis, freshness, live confirmation, macro context, contract quality, and portfolio risk all agree at the same time.
