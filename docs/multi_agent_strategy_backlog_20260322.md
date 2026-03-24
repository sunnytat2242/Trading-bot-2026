# Multi-Agent Strategy Backlog

Date: 2026-03-22

Source review:
- [multi_agent_strategy_review_20260322.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/multi_agent_strategy_review_20260322.md)

Primary objective:
- move from opinion-driven strategy changes to feedback-gated implementation

Operating rule:
- no later phase starts until the acceptance gate for the current phase passes

## Execution Rules

1. Separate research-harness fixes from strategy-logic changes.
2. Separate ETF and stock workstreams as early as possible.
3. Do not mix multiple unvalidated strategy ideas into one change set.
4. Every phase must produce:
   - code or docs changes
   - a reproducible command or report
   - an explicit pass/fail gate
5. If a gate fails, stop and review instead of tuning forward.

## Phase 0: Freeze The Baseline

Status:
- required before any code changes

Goal:
- define exactly what current baseline is being replaced

Work:
- pin the baseline reports:
  - `logs/local_options_daily_backtest_20260322_071029_472661.json`
  - `logs/local_options_daily_backtest_20260322_071804_114681.json`
  - `logs/etf_sweep_20260322_073312_682427.json`
- write one short baseline note capturing:
  - stock-only metrics
  - combined metrics
  - ETF sweep ranking
  - top symbol concentration
  - stop overshoot behavior
- list active research assumptions that differ from live design

Target files:
- `docs/multi_agent_strategy_backlog_20260322.md`
- optional small baseline note in `docs/`

Acceptance gate:
- one reviewer can read the baseline note and know exactly:
  - what was tested
  - what failed
  - what config was active

Do not do in this phase:
- code edits to strategy logic
- parameter tuning

## Phase 1: Research Harness Causality

Status:
- first implementation phase

Goal:
- remove the biggest validity gap: same-bar signal and entry coupling

Work:
- define one decision timestamp model for the local backtest
- choose one of:
  - prior-close signal -> next-session entry
  - end-of-day signal -> modeled MOC / next-available option entry
- update the harness so signal features only use data available at decision time
- document how volume, open interest, IV percentile, and option quotes are timestamped
- add explicit research-mode metadata to the output JSON

Target files:
- `scripts/run_local_options_daily_backtest.py`
- `docs/SYSTEM_DESIGN_REVIEW.md`
- new or updated tests under `tests/unit/`

Acceptance gate:
- a reproducible run shows no same-day feature/entry lookahead in the chosen decision model
- the report logs the decision timestamp model explicitly

Do not do in this phase:
- new entry signals
- new exits
- ETF/stock strategy rewrites

## Phase 2: Research Harness State Realism

Goal:
- make the local backtest reflect live book constraints closely enough to trust relative results

Work:
- add an open-book ledger to the backtest:
  - open positions
  - open premium
  - aggregate open risk
  - lane caps
  - concentration tracking
- align sizing and premium-cap logic so they use the same capital model
- track stop overshoot explicitly
- track trade overlap and concurrent book state
- add thesis-level and sleeve-level cooldown support, even if initially disabled

Target files:
- `scripts/run_local_options_daily_backtest.py`
- `tests/unit/` for state-accounting coverage

Acceptance gate:
- output JSON includes book-state metrics
- no run can silently exceed configured gross premium or open-risk limits

Do not do in this phase:
- strategy tuning
- ETF or stock entry redesign

## Phase 3: Split Research Tracks

Goal:
- stop mixing ETF and stock conclusions in one research pass

Work:
- create separate named research profiles for:
  - stock directional calls/puts
  - ETF bearish lane
- ensure each lane can run independently with its own report
- add common summary metrics:
  - expectancy
  - symbol concentration
  - MAE / MFE
  - follow-through by day 1 / 3 / 5
  - losses on less than 1% adverse underlying move

Target files:
- `scripts/run_local_options_daily_backtest.py`
- `scripts/run_strategy_family_backtests.py`
- docs for profile definitions

Acceptance gate:
- one command can produce stock-only and ETF-only reports with the same metric schema

Do not do in this phase:
- lane redesign

## Phase 4: Remove Dead Or Misleading Logic

Goal:
- make the code and logs say what the strategy actually does

Work:
- remove or wire up any logged config fields that are not used
- align docs with active harness behavior:
  - IV percentile handling
  - DTE range
  - delta target
  - stop / take-profit semantics
  - risk sizing assumptions
- add explicit reason codes for entry rejection and lane blocks

Target files:
- `scripts/run_local_options_daily_backtest.py`
- `docs/SYSTEM_DESIGN_REVIEW.md`
- related tests

Acceptance gate:
- every logged config field maps to active logic
- every major skip path produces a stable reason code

Do not do in this phase:
- broad strategy redesign

## Phase 5: ETF Lane Redesign

Dependency:
- do not start until Phases 1-4 pass

Goal:
- replace shallow-pullback bearish ETF entries with a true bearish setup model

Work:
- require a stronger ETF bearish regime gate:
  - higher-timeframe downtrend
  - negative medium-term returns
  - bearish slope confirmation
- redesign ETF entries around:
  - fresh breakdown
  - failed bounce
  - breakdown age / freshness
- replace the shared ranking score with ETF-specific ranking
- evaluate whether ETF bearish exposure should remain single-leg or move to defined-risk structures in research

Target files:
- `scripts/run_local_options_daily_backtest.py`
- ETF-related docs in `docs/`
- tests for ETF regime and entry rules

Acceptance gate:
- ETF lane improves out of sample versus baseline
- ETF lane is no longer structurally negative across the evaluation window used for the next report
- losses on less than 1% adverse underlying move decline materially

Do not do in this phase:
- stock entry redesign
- global exit overhaul

## Phase 6: Stock Lane Entry Redesign

Dependency:
- can run after Phase 3, but should be merged only after ETF lane results are isolated

Goal:
- separate stock trend condition from stock entry event

Work:
- keep structural trend filters
- add explicit stock entry confirmation:
  - fresh breakout or pullback resolution
  - short-term acceleration
  - freshness window
  - extension penalty
- replace the shared score with stock-specific ranking
- add guardrails against stale or overextended entries

Target files:
- `scripts/run_local_options_daily_backtest.py`
- stock strategy docs
- tests for freshness and confirmation logic

Acceptance gate:
- stock lane remains positive without being dominated by a single symbol
- ex-top-symbol contribution is acceptable
- top-ranked setups outperform lower-ranked setups

Do not do in this phase:
- exit-engine rewrite beyond minimal compatibility work

## Phase 7: Exit And Risk Model Redesign

Dependency:
- do not start until entry logic is cleaner and the harness is causal

Goal:
- move from premium-primary trade management to thesis-aware management

Work:
- add underlying invalidation as the primary exit trigger
- keep premium stop as fail-safe protection
- add time-stop for no follow-through
- add staged monetization or trail logic only if supported by the harness resolution
- log realized stop overshoot versus intended stop
- if using only daily data, keep claims limited to daily-manageable exits

Target files:
- `scripts/run_local_options_daily_backtest.py`
- tests for exit behavior
- docs describing what the harness can and cannot validate

Acceptance gate:
- median realized stop loss is materially closer to intended stop
- stop overshoot distribution improves
- option losses on tiny underlying adverse moves fall

Do not do in this phase:
- intraday-exit claims that the harness cannot support

## Phase 8: Validation And Promotion Gate

Goal:
- prove that changes are better, not just different

Work:
- run holdout validation
- run ablations in this order:
  - baseline
  - `+causal harness`
  - `+ETF redesign`
  - `+stock redesign`
  - `+exit redesign`
- report:
  - by-lane expectancy
  - by-symbol contribution
  - top-symbol concentration
  - MAE / MFE
  - follow-through stats
  - stop overshoot
  - outcome by DTE / delta / IV bucket
- require leave-one-symbol-out checks for concentration

Target files:
- reports under `logs/`
- validation note in `docs/`

Acceptance gate:
- improvement persists on holdout periods
- no single symbol is carrying the result
- ETF and stock sleeves each pass separately

## Immediate Backlog

Strict next tasks:
1. Freeze the baseline note from existing reports.
2. Refactor the local backtest to a single causal decision-timestamp model.
3. Add open-book risk and premium accounting.
4. Split stock and ETF reports into independent research tracks.
5. Remove dead or misleading logged parameters.

Only after those pass:
6. Redesign ETF bearish regime and entry logic.
7. Redesign stock freshness and ranking logic.
8. Redesign exits.

## Stop Conditions

Stop and review immediately if:
- a phase cannot produce a measurable acceptance artifact
- results improve only in-sample and fail holdout
- a redesign still depends on one symbol
- the harness cannot support the claim being made

## Recommendation

The next coding work should begin at Phase 1, not at strategy tuning.

That is the highest-signal use of effort because it reduces the chance of optimizing around artifacts instead of real edge.
