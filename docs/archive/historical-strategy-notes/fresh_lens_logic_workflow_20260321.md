# Fresh-Lens Logic Review And Workflow

Date: 2026-03-21
Profile reviewed: `paper + alpaca-options`
Primary runtime reviewed: `scripts/run_paper.py`

## Scope

This review was done from the code that actually runs, not from the older architecture notes.

Files traced directly:

- `scripts/scheduler.py`
- `scripts/run_paper.py`
- `engines/options/*`
- `execution/*`
- `risk/*`
- `data/brokers/*`
- `data/alpaca_connector.py`
- `data/ibkr_connector.py`
- `monitoring/*`
- `db/schema.sql`
- selected tests in `tests/unit/*`

**NOTE — updated 2026-03-25: the conclusion below was accurate as of 2026-03-21 but is now
stale. The live entry path was migrated back to `engine/scan_cycle.py`. See the corrected
section below.**

The original 2026-03-21 conclusion (crossed out — no longer accurate):

> 1. ~~The active runtime is no longer the older `engine/scan_cycle.py` pipeline.~~
> 2. ~~The active runtime is the newer clean-slate options lane under `engines/options/*`.~~
> 3. ~~The repo still contains the older pipeline, older tests, and older assumptions, which now create logic drift.~~

## What Is Actually Live Today

**Updated 2026-03-25.**

The live entry path is `engine/scan_cycle.py` via `run_canonical_scan_cycle`:

1. `scripts/scheduler.py` starts the day, runs pre-market prep, then launches `scripts/run_paper.py`.
2. `scripts/run_paper.py` only allows `trade_mode == "options"`.
3. `run_paper._run_options_scan_cycle()` calls `await run_canonical_scan_cycle(deps)` (line ~1421),
   which maps to `engine.scan_cycle.run_full_scan_cycle`.
4. The orchestrator (`engines/options/orchestrator.py`) handles **exits and monitoring only**:
   `options_orchestrator.monitoring.build_snapshot()` and `options_orchestrator.exits.decide()`.
   It is NOT called for entries.

Evidence:

- `scripts/run_paper.py` imports `run_full_scan_cycle as run_canonical_scan_cycle` from `engine.scan_cycle`.
- `run_paper._run_options_scan_cycle()` → `await run_canonical_scan_cycle(deps)`.
- No call to `options_orchestrator.build_scan()` or `options_orchestrator.trading.execute_entry()` in `run_paper.py`.

## Detailed Current Workflow

### 1. Daily lifecycle

The top-level day flow is owned by `scripts/scheduler.py`.

1. It exits immediately on non-trading days.
2. It waits for `scheduler.pre_market_start`.
3. It runs `scripts/pre_market_prep.py`.
4. It waits until the launch buffer before the market opens.
5. It launches `scripts/run_paper.py`.
6. It launches `scripts/monitor_agent.py`.
7. It watches both subprocesses until the close plus post-close buffer.
8. It restarts `run_paper` if it crashes, up to the configured restart count.
9. It terminates both processes after the trading day is over.

Code reference:

- `scripts/scheduler.py:340-500`

### 2. Runtime startup

`run_paper.startup()` performs the runtime bootstrap.

Current order:

1. Enforce paper-only mode.
2. Acquire the single-instance lock.
3. Initialize the database and ensure extra schemas.
4. Recover stale runtime state if the previous process is dead.
5. Enforce `trade_mode == "options"`.
6. Seed the options regime cache from cached VIX history.
7. Load PDT state.
8. Connect to the active broker.
9. Run startup reconciliation between broker positions and DB trades.
10. Subscribe PDT and kill-switch handlers to the event bus.
11. Start the corporate-action pipeline.
12. Start kill-switch fallback polling.
13. Start the daily reset task.
14. Start the position monitor loop.
15. Start Telegram monitoring.
16. Write runtime heartbeat and startup events.

Code reference:

- `scripts/run_paper.py:661-820`

### 3. Main loop

Once started, `run_paper.main_loop()` runs forever until shutdown.

Behavior by market state:

1. If market is open and tradeable, it runs `_run_full_scan_cycle()`.
2. If market is open but inside the opening or closing no-trade window, it does not enter.
3. If pre-market, it only runs a snapshot scan on the watchlist every 5 minutes.
4. If the market is closed, it sleeps and waits.

Code reference:

- `scripts/run_paper.py:989-1049`

### 4. Current entry workflow

**Updated 2026-03-25: this section described the now-retired orchestrator entry path.
The active entry workflow is `run_canonical_scan_cycle` in `engine/scan_cycle.py`.**

`_run_options_scan_cycle()` calls `await run_canonical_scan_cycle(deps)`, which runs the full
scan-cycle pipeline: Minervini stage checks → freshness gate → signal gate → AI verdict →
portfolio construction → execution. See `engine/scan_cycle.py` for the current implementation.

~~Original description (stale — describes the retired orchestrator path):~~

~~1. Query watchlist tickers from `instruments`.~~
~~2. Call `options_orchestrator.build_scan(tickers)`.~~
~~3. If no candidates survive, write a monitoring event and stop.~~
~~4. Build an entry plan from the single top-ranked candidate only.~~
~~5. Build a risk snapshot.~~
~~9. Execute the order immediately through `options_orchestrator.trading.execute_entry(plan)`.~~

Code reference:

- `scripts/run_paper.py:871-987`

### 5. What the clean-slate options scanner actually does

The active scanner in `engines/options/scanning.py` is materially simpler than the older pipeline.

Per ticker it does this:

1. Get an underlying snapshot.
2. Reject if price is too low.
3. Reject if underlying volume is too low.
4. Pull 90 daily bars.
5. Score the underlying setup with a small trend model:
   - 20-day trend
   - 50-day trend
   - 5-day return
   - proximity to 20-day high or low
6. Pull the full option chain.
7. Filter contracts by:
   - right
   - DTE
   - delta band
   - valid bid/ask
   - max spread
   - open interest
   - volume
   - max ask
8. Score contracts and keep the best ones.

Code reference:

- `engines/options/scanning.py:21-220`

### 6. How the current entry plan is built

The clean-slate orchestrator does not run portfolio construction. It just picks the first candidate.

Flow:

1. `OptionsOrchestrator.build_scan()` gets market direction and scan results.
2. `OptionsOrchestrator.build_entry_plan()` picks `scan.candidates[0]`.
3. It converts the candidate into:
   - a `Signal`
   - an `OptionQuote`
   - a quantity
4. That plan is sent directly into the execution service.

Code reference:

- `engines/options/orchestrator.py:22-37`

### 7. Current execution workflow

The active options execution path is:

1. `engines/options/trading.py` creates an `ExecutionIntent`.
2. `execution/service.py` inserts an `order_attempts` row.
3. `execution/order_manager.py` routes to `execute_option_entry()`.
4. On Alpaca:
   - it builds the OCC option symbol
   - submits the option order
   - waits for fill by polling
   - if filled, it records a trade entry in `trades`
   - if not, it cancels or retries once in a narrow case

Important detail:

- the new entry path does not register ATR stops or pyramid state after a successful fill.
- that stop registration exists only in the older `engine/scan_cycle.py` path.

Code reference:

- `engines/options/trading.py:11-21`
- `execution/service.py:139-175`
- `execution/order_manager.py:786-1000`
- `engine/scan_cycle.py:1371-1418`

### 8. Current monitoring and exits

The monitor loop runs every 60 seconds while the market is open.

For each open option trade it does:

1. Reconcile runtime broker positions against DB state.
2. Ignore DB-only ghosts.
3. Check earnings proximity.
4. Check minimum remaining DTE.
5. Pull the underlying snapshot.
6. Pull the current option chain and find the exact contract.
7. If live option quotes are missing repeatedly, optionally force exit.
8. Pull recent 15-minute bars.
9. Detect a two-bar underlying trend reversal.
10. Build a monitored position snapshot.
11. Apply the simple `ExitStrategy`.

The active `ExitStrategy` only knows:

1. trend reversal
2. +35% take profit
3. -15% stop loss
4. low DTE exit
5. spread-widening review

Code reference:

- `scripts/run_paper.py:416-627`
- `engines/options/exits.py:8-31`

### 9. Current reconciliation workflow

Reconciliation is one of the stronger parts of the current runtime.

Startup reconciliation:

1. Get live broker positions.
2. Compare them against open DB trades.
3. Adopt broker-only positions into the DB on startup.
4. Persist reconciliation rows and broker position snapshots.

Runtime reconciliation:

1. Runs again in the monitor loop.
2. Does not auto-adopt broker-only positions.
3. Marks DB-only open trades as unmanaged so the monitor does not act on ghosts.

Code reference:

- `scripts/run_paper.py:332-410`
- `execution/reconciliation.py:170-686`

## Core Logic Findings

### Finding 1: The active clean-slate entry path builds signals with `instrument_id=0`

Severity: critical

The new signal builder sets `instrument_id=0`, and the new quote builder also sets `instrument_id=0`.

Then the order manager inserts that `signal.instrument_id` into `trades.instrument_id`, which is a foreign key to `instruments.instrument_id`.

That means a filled option order can fail DB recording after the broker has already filled the order, which creates the exact orphaned live-position problem the code warns about.

Evidence:

- `engines/options/models.py:120-163`
- `execution/order_manager.py:292-354`
- `db/schema.sql:189-192`

Practical consequence:

1. Order fills at broker.
2. Trade insert fails.
3. Runtime returns a failed execution result.
4. Broker position exists but the trade may be missing from `trades`.
5. Monitoring and exit logic can lose control of the live position.

### Finding 2: Alpaca fills and position updates do not publish the event-bus events that the risk layer depends on

Severity: critical

`run_paper` wires PDT and kill-switch logic to `FILL_RECEIVED` and `POSITION_UPDATED`.

The repo-wide publishers for those events are in the IBKR connector callbacks.

The Alpaca connector uses polling in `wait_for_fill()` and does not publish those events.

Evidence:

- `scripts/run_paper.py:772-775`
- `data/ibkr_connector.py:360-398`
- `data/alpaca_connector.py:210-302`

Practical consequence on the active `alpaca-options` profile:

1. PDT counting is not event-driven.
2. Kill-switch updates are not event-driven.
3. Telegram fill alerts are not event-driven.
4. The system relies mostly on fallback polling instead of the intended real-time event flow.

### Finding 3: The active runtime bypasses the older risk and approval pipeline entirely

Severity: high

The older pipeline in `engine/scan_cycle.py` still contains:

1. readiness and backfill prep
2. signal gate
3. AI or mechanical approval
4. macro filter
5. portfolio construction
6. richer scan-cycle telemetry
7. stop registration

The active `run_paper` path does none of that. It loads the watchlist, scans it, picks the top candidate, sizes it, and fires the order.

Evidence:

- active path: `scripts/run_paper.py:871-987`
- retired path with gate/AI/macro/portfolio: `engine/scan_cycle.py:890-1245`
- retired path with stop registration: `engine/scan_cycle.py:1371-1418`
- explicit skipped legacy test marker: `tests/unit/test_scan_cycle_options_thresholds.py:7`

Practical consequence:

The repo still looks like it has a multi-stage approval and portfolio-risk engine, but the live runtime does not enforce that model anymore.

### Finding 4: The active runtime does not enforce policy-level portfolio constraints

Severity: high

The options policy defines:

1. `max_open_positions`
2. `max_per_sector`
3. `portfolio_beta_cap`
4. `position_size_multiplier`
5. profit ladder exits
6. time stop fields
7. DTE-tiered decay stops

But the live runtime uses only a small subset of policy behavior:

1. aggressive market-entry routing in the order manager
2. minimum remaining DTE exit helper

The entry loop does not check for:

1. duplicate underlying exposure
2. max open positions
3. max per sector
4. portfolio beta cap

Evidence:

- policy definition: `strategy/options_policy.py:19-169`
- active entry path: `scripts/run_paper.py:871-987`
- active orchestrator picks top candidate only: `engines/options/orchestrator.py:26-37`

Practical consequence:

Repeated scan cycles can keep adding exposure without the broader portfolio-level gates that still exist in the older code path.

### Finding 5: The active exit logic ignores the richer exit policy and stop system

Severity: high

The current monitor uses only the simple clean-slate `ExitStrategy`.

The richer exit model in the repo includes:

1. first trim
2. second trim
3. final target
4. giveback exit
5. time stop
6. premium decay stop
7. ATR stop

That logic is no longer active in `run_paper`.

Evidence:

- active monitor path: `scripts/run_paper.py:416-627`
- simple active exit rules: `engines/options/exits.py:8-31`
- richer policy fields still defined: `strategy/options_policy.py:50-169`
- stale tests still expecting removed exit helpers: `tests/unit/test_run_paper_options_exit_policy.py:9-16`

Practical consequence:

The codebase still advertises a sophisticated options exit model, but the active runtime currently exits on a much simpler rule set.

### Finding 6: Drawdown control exists as a module, but the active runtime does not actually maintain it

Severity: high

`_build_risk_state()` reads drawdown values from `drawdown_tracker`.

But `run_paper.startup()` does not load drawdown state from DB, and the active loop does not update or persist the drawdown tracker from live account equity.

Evidence:

- `scripts/run_paper.py:845-862`
- drawdown tracker capabilities: `risk/drawdown_tracker.py:40-190`

Practical consequence:

The drawdown-based size ladder in the active runtime is stale or zeroed unless another tool updates it separately.

### Finding 7: Scan-cycle telemetry in monitoring is still built around the retired pipeline

Severity: medium

The older `engine/scan_cycle.py` explicitly starts and finishes `scan_cycles`.

The active `run_paper` scan path does not.

The monitor agent still asks for `latest_scan_cycle`.

Evidence:

- retired telemetry path: `engine/scan_cycle.py:560-585`
- monitor agent still reads latest scan cycle: `scripts/monitor_agent.py:176-210`
- active scan path does not call `start_scan_cycle()` or `finish_scan_cycle()`: `scripts/run_paper.py:871-987`

Practical consequence:

Operator summaries can show empty or stale cycle data even while the bot is actively scanning and trading.

### Finding 8: The test suite is materially out of sync with the current runtime

Severity: medium

Focused test run results:

1. `tests/unit/test_run_paper_options_exit_policy.py` fails during collection because it imports helpers that no longer exist.
2. `tests/unit/test_run_paper_option_policy.py` fails because it expects `_fetch_live_option_quote`, which no longer exists.
3. A smaller subset of the clean-slate engine tests still passes.

Practical consequence:

The test suite is no longer a reliable description of the live runtime logic. It mixes retired assumptions with the current path.

## Fresh-Lens Workflow I Would Use Going Forward

If the goal is to fix the logic cleanly, I would not keep both pipelines alive. I would pick one authoritative path and make every other module support it.

### A. Pick one canonical runtime

Recommended choice:

1. Keep `scripts/run_paper.py` as the only production runtime.
2. Decide whether the canonical engine is:
   - the clean-slate `engines/options/*` path
   - or the older `engine/scan_cycle.py` path
3. Delete or archive the non-canonical path after migration.

Do not keep two scan engines that both claim to be the real workflow.

### B. Make the workflow explicit and single-lane

Recommended entry workflow:

1. Load watchlist and optional scanner discoveries.
2. Build authoritative live portfolio state first.
3. Refresh drawdown, PDT, and kill-switch state from the active broker.
4. Run one scan engine only.
5. Produce a candidate set.
6. Apply one gate layer:
   - underlying quality
   - contract liquidity
   - DTE and delta policy
   - earnings exclusions
   - duplicate-underlying block
   - max open positions
   - max per sector
   - portfolio beta cap
   - premium-at-risk cap
7. Rank the surviving candidates.
8. Allocate capital across them.
9. Execute.
10. Register live position state, stops, and telemetry immediately after fill.

### C. Broker responsibilities must be consistent

For both Alpaca and IBKR, the broker execution path should publish the same runtime events:

1. `FILL_RECEIVED`
2. `POSITION_UPDATED`
3. order-placement events
4. order-cancel and timeout events

Without that, risk behavior changes depending on which broker profile is active.

### D. Trade persistence must happen before the runtime trusts the entry

The clean rule should be:

1. resolve a valid `instrument_id`
2. validate the contract mapping
3. place the order
4. record the fill
5. if DB persistence fails, raise a broker-position-recovery alert immediately and mark the position as unmanaged in reconciliation

Right now the clean-slate path fails this because it never resolves the real instrument id.

### E. The exit engine should be singular too

Recommended exit workflow:

1. runtime reconciliation first
2. earnings and expiry hard exits
3. contract quote freshness check
4. ATR stop
5. premium decay stop
6. policy-based profit ladder and giveback logic
7. time stop
8. thesis invalidation logic
9. spread-widening review only after the hard exits above

One exit engine should own all of that. The current split between policy definitions and simple clean-slate exits is the wrong shape.

### F. Monitoring should observe the same truth the runtime uses

Recommended monitoring workflow:

1. every scan cycle writes `scan_cycles`
2. every reconciliation writes broker snapshots
3. monitor agent reads those tables, not stale log assumptions
4. position dashboards resolve broker truth against DB truth
5. every skipped trade writes a structured reason

### G. Tests should be reorganized around the canonical path

Recommended test structure:

1. startup and scheduler tests
2. scan-engine tests for the canonical path only
3. broker adapter tests for IBKR and Alpaca parity
4. entry persistence tests, especially orphaned-fill recovery
5. monitoring and exit tests
6. reconciliation tests
7. telemetry tests

Retired-function tests should be removed as part of the refactor, not kept as dead expectations.

## Bottom Line

The main problem is not one broken function. The main problem is that the repo currently contains:

1. one active runtime
2. one retired but richer pipeline
3. one policy layer that is only partially honored
4. one test suite that still expects removed helpers

That is why the logic feels flawed end to end.

The clean fix is:

1. choose one engine
2. make broker event behavior consistent
3. wire persistence correctly
4. make risk and exits flow through one path only
5. delete or archive the stale path and stale tests

## Validation Notes

Focused test runs performed during this review:

1. `tests/unit/test_run_paper_options_exit_policy.py`
   - collection error: imports removed helpers from `scripts.run_paper`
2. `tests/unit/test_options_clean_slate_engine.py`
   - passes
3. `tests/unit/test_run_paper_options_monitoring.py`
   - passes
4. `tests/unit/test_run_paper_option_policy.py`
   - fails because `_fetch_live_option_quote` no longer exists
