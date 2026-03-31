# Refactor Implementation Backlog

> **Last updated**: 2026-03-30
> **Sources**: `docs/duplicate-rules.md`, `docs/low-value-steps.md`,
> `docs/safe-combination-opportunities.md`
>
> This document converts the architecture analysis into a sequenced engineering backlog.
> Items are grouped by type and ordered within each group by priority.
> Items marked ✅ DONE have been implemented.

---

## Section 1 — Correctness / Operational Fixes

These items can silently break behavior or degrade protection over time if left unaddressed.

---

### 1.1 FOMC Date Hardcode Will Silently Expire in 2027 ✅ DONE

**Source**: `docs/low-value-steps.md` §9
**Completed**: 2026-03-30

**What was done**
- Renamed `_FOMC_DATES_2026` → `_FOMC_DATES` in `strategy/macro_filter.py`
- Added `_fomc_covered_years()` and `_fomc_year_is_covered(year)` module-level helpers
- Added **Hard block 2a** (staleness guard): when `today.year` is not in covered years,
  returns `allowed=False` with reason `fomc_dates_stale: no FOMC dates configured for
  <year> (covered years: [...]) — update _FOMC_DATES in macro_filter.py`
- Block fires at `logger.error` level before earnings and circuit-breaker checks
- Added `fomc_year_covered` and `fomc_covered_years` to `get_status()`
- Updated module docstring with staleness guard behavior and maintenance instructions
- Updated `docs/modules/macro-filter.md` to document the new 2a/2b block structure
- Added `tests/unit/test_macro_filter.py` — 33 tests, all passing

---

### 1.2 `resolve_active_portfolio_limits` Divergence — Silent Limit Mismatch ✅ DONE

**Source**: `docs/duplicate-rules.md` §1, `docs/safe-combination-opportunities.md` §1
**Completed**: 2026-03-30

**What was done**
- Created `risk/limits.py` as the single source of truth containing `resolve_active_portfolio_limits()`
- Removed local def from `risk/portfolio_risk.py`; replaced with `from risk.limits import resolve_active_portfolio_limits`
- Removed local def from `strategy/portfolio_constructor.py`; replaced with `from risk.limits import resolve_active_portfolio_limits`
- Removed now-unused `resolve_options_policy` import from `portfolio_constructor.py`
- Updated test imports in `test_portfolio_risk.py` and `test_portfolio_constructor.py` to import from `risk.limits`
- Added two cross-caller identity tests: `test_portfolio_risk_and_constructor_receive_same_limits_options_mode` and `test_portfolio_risk_and_constructor_receive_same_limits_stock_mode` — assert both modules expose the same function object and return identical values
- 38 tests pass (36 pre-existing + 2 new)

---

### 1.3 `OpenPosition` Position Schema Has No Type Contract ✅ DONE

**Source**: `docs/duplicate-rules.md` §5, `docs/safe-combination-opportunities.md` §2
**Completed**: 2026-03-30

**What was done**
- Added `is_reversal_trade: bool = False` field to `OpenPosition` dataclass in `risk/portfolio_risk.py`
- `scan_cycle._build_live_portfolio_state` return type changed from `tuple[set, list[dict], ...]`
  to `tuple[set, list[OpenPosition], ...]`; removed the redundant `open_positions = [{"ticker":...}]`
  dict construction; both return slots now reference the same `portfolio_positions` list
- `scan_cycle._build_new_option_position` sets `is_reversal_trade=bool(fingerprint.get("is_reversal_trade", False))`
  so same-cycle reversal positions are correctly flagged on the typed object
- `strategy/signal_gate.py`: added `from risk.portfolio_risk import OpenPosition`; changed
  `evaluate()` and `_check_reversal_constraints()` parameter from `list[dict]` to `list[OpenPosition]`;
  replaced brittle `pos.get("fingerprint", {}).get("is_reversal_trade") or pos.get("is_reversal_trade")`
  with `pos.is_reversal_trade` (typed attribute access)
- `scripts/telegram_bot.py`: updated `open_positions` construction from list of dicts to list
  of `OpenPosition` objects
- Added `TestReversalTypedContract` class (5 tests) to `tests/unit/test_signal_gate.py`:
  - `test_open_reversal_position_blocks_new_reversal`: `is_reversal_trade=True` position increments
    the count and blocks a second reversal (concurrency cap enforced)
  - `test_non_reversal_positions_do_not_count_toward_cap`: `is_reversal_trade=False` positions
    are not counted, ensuring non-reversal trades don't inflate the cap
  - `test_empty_open_positions_allows_first_reversal`: empty list → count=0 → not blocked
  - `test_is_reversal_trade_field_exists_on_open_position`: attribute exists with correct default
    and accepts `True` — schema drift fails loudly instead of silently
  - `test_dict_does_not_have_is_reversal_trade_attribute`: documents that typed access is required
- 23 tests pass (18 pre-existing + 5 new)

**Follow-up fix (2026-03-30)**: the Step 4 gate view now hydrates broker-held reversal identity
from open trades in the DB and appends earlier same-cycle gate-approved reversal signals as typed
`OpenPosition` placeholders. The cap therefore remains correct after restart/reconnect and within
the same scan cycle, not just for newly created typed positions.

---

## Section 2 — Behavior-Preserving Duplicate Cleanups

These are true duplicates that can be unified without any intended behavior change.
All items in this section have expected behavior impact: **none**.

---

### 2.1 Wilder's RSI-14 — Two Independent Implementations ✅ DONE

**Source**: `docs/duplicate-rules.md` §2
**Completed**: 2026-03-30

**What was done**
- Added `wilder_rsi14(closes: list[float] | np.ndarray) -> float` to `features/technical.py` as the public single source of truth; includes 29-bar guard (returns 50.0) and delegates to the existing `_rsi(arr, 14)` implementation
- Replaced `DirectionEngine._rsi14` body (20 lines of duplicate logic) in `engines/options/direction.py` with a 1-line delegation: `return wilder_rsi14(closes)`
- Added `from features.technical import wilder_rsi14` import to `direction.py`
- All existing call sites (`direction.py` internal calls, `run_reversal_backtest.py`, `test_reversal_strategy.py`) continue to work without modification — `_rsi14` is preserved as a thin shim
- Added `TestWilderRsi14` (13 tests) to `tests/unit/test_technical_accuracy.py`: bar-guard boundary, bounds, list/ndarray input, identity with `_rsi`, identity with `DirectionEngine._rsi14`, and comparison against ta reference library
- 38 tests pass (25 pre-existing + 13 new)

---

### 2.2 `OPTIONS_MULTIPLIER = 100` — Named Constant vs Inline Magic Number ✅ DONE

**Source**: `docs/duplicate-rules.md` §6
**Completed**: 2026-03-30 (pre-existing — confirmed by audit)

**What was done**
- `engine/scan_cycle.py` already imports `OPTIONS_MULTIPLIER` from `risk.position_sizer`
  (`from risk.position_sizer import OPTIONS_MULTIPLIER, calculate_position_size, max_premium_check`)
- All 5 options-sizing call sites in `scan_cycle.py` use the named constant (lines 2009, 3952, 3955, 3980, 4088)
- No inline `× 100` or `× 100.0` magic numbers remain in the options sizing path
- No code changes required; backlog entry updated to reflect current state

---

### 2.3 Remove `cap_contracts_to_premium` Dead Code ✅ DONE

**Source**: `docs/low-value-steps.md` §1
**Completed**: 2026-03-30

**What was done**
- Verified via grep: zero production callers. Only `tests/unit/test_position_sizer.py` called it.
- Deleted `cap_contracts_to_premium` (35 lines) from `risk/position_sizer.py`
- Removed `TestPremiumCapContractResize` test class (3 tests) and the import from `test_position_sizer.py`
- Added production-ownership docstring to `max_premium_check` clarifying: this function = per-trade gate; `cycle_option_premium_reserved` in scan_cycle = cycle-level headroom; the two are separate
- 23/23 position_sizer tests pass

---

## Section 3 — Critical-Path Test Coverage Gaps

These are untested high-consequence code paths identified during PR review. None of the modules below
have dedicated unit tests. A bug here fails silently in CI and surfaces only in live paper trading.
Priority is higher than remaining P3 cleanup items.

---

### 3.0a `execution/` Layer — No Unit Tests (position_truth, reconciliation, service) ✅ DONE

**Source**: PR review 2026-03-30
**Completed**: 2026-03-30

**What was done**
- `tests/unit/test_execution_reconciliation.py` — 34 tests covering `parse_occ_option_symbol`,
  `broker_identity`, `PositionIdentity.as_key/label`, `db_trade_identity`, `signed_db_quantity`,
  `build_reconciliation_report` (all outcomes: matched/broker_only/db_only/qty_mismatch/unsupported),
  `normalize_broker_position_snapshot`. Key test: broker OCC key == DB identity key for same position.
- `tests/unit/test_execution_position_truth.py` — 43 tests covering `_as_utc`,
  `_normalize_reconciliation_metadata`, `_empty_snapshot_view_for_timestamp`,
  `filter_latest_snapshot_batch`, `_broker_snapshot_identity`, `_resolved_row_from_broker`,
  `_resolved_row_from_db`, `resolve_live_positions_view` (matched/broker_only/db_only/
  qty_mismatch/broker_truth_unavailable/mixed/empty/short).
- `tests/unit/test_execution_service.py` — 30 tests covering `_json_default` (Decimal/date/datetime/
  passthrough), `_serialize_dataclass` (date+datetime→ISO, non-dataclass passthrough),
  `ExecutionService._build_attempt_payload` (all keys, enum serialization, fingerprint sectioning,
  quote/greek snapshot inclusion/exclusion, settings trade_mode branching).
- All 107 new tests pass. DB-bound async paths left to integration tests.

---

### 3.0b `engine/scan_cycle.py` Core Orchestration — No Unit Tests ✅ DONE

**Source**: PR review 2026-03-30
**Completed**: 2026-03-31

**What was done**
- `tests/unit/test_scan_cycle_core.py` — 38 tests covering:
  - `_build_live_portfolio_state` (12 tests): empty state, single position, reversal flag
    propagation from `open_reversal_tickers`, multi-contract aggregation, sector counts,
    per-underlying beta sum, unknown ticker defaults, OCC option symbol underlying extraction,
    `open_positions is portfolio_positions` identity guarantee.
  - `_iv_is_too_expensive` (7 tests): blocks when `implied_vol > hv_20 × 1.5`, passes at
    boundary (strict `>`), hv_20=0 bypass (returns False regardless of IV), realistic
    VIX-spike IV scenario, below-threshold normal IV.
  - `_passes_freshness_gate` — PUT path (5 tests): passes with recent breakdown in 4-bar
    stock window, blocked with no recent breakdown, blocked when up >0.5% intraday, passes
    when slightly down, boundary intraday exactly at threshold (documents IEEE 754 behavior:
    0.5% nominal uses 99.51 to avoid float precision issue).
  - `_passes_freshness_gate` — PUT index ETF (2 tests): SPY/QQQ 2-bar window blocks
    breakdown at bar[-3]; bar[-2] breakdown passes.
  - `_passes_freshness_gate` — CALL path (5 tests): symmetric coverage with breakout bars.
  - `_passes_freshness_gate` — CALL index ETF (2 tests): symmetric 2-bar window coverage.
  - `_passes_freshness_gate` — edge cases (5 tests): <22 bars fail-open, exactly 22 bars
    enforces gate, meta dict key coverage for PUT and CALL, stock vs ETF different outcome
    for same bar set (breakdown at bar[-3]: stock passes, ETF fails).
- All 38 new tests pass. No regressions (986 total unit tests pass).

---

### 3.0c `scripts/run_paper.py` — No Smoke or Integration Coverage

**Source**: PR review 2026-03-30

**Why it matters**
`run_paper.py` is the live entry point (~800 lines) that initializes the broker, resolves the
options policy, builds the exit strategy, and starts the monitoring loop. The full rewrite in
PR #1 (+784/-1016 lines) has no tests. A misconfiguration in broker selection, account value
resolution, or policy wiring fails silently on the first trading day.

Key untested paths:
- Broker selection logic (`settings.broker or alpaca fallback`)
- `ExitStrategy` construction from active policy (aggressive vs stable)
- Graceful shutdown on kill signal
- PDT gate firing before first trade

**Recommended priority**: P2 — before next scheduled live run.

**Expected behavior impact**: None — tests only.

**Recommended PR scope**: Smoke-level integration test in `tests/integration/` using mocked
broker and DB. Validate broker selection, policy resolution, and that the monitoring loop
initializes without error in paper mode.

**Must-have tests**:
- Broker defaults to alpaca when `settings.broker` is unset and `alpaca.enabled=True`
- Active policy resolves to aggressive when `options_mode="aggressive"` and `mode="paper"`
- `ExitStrategy` carries correct `time_stop_days` from resolved policy

---

## Section 4 — Structural Typing / Maintainability Improvements

These improve the contract boundaries and schema safety of the codebase without changing behavior.

---

### 3.1 Move Builder Functions Out of `portfolio_risk.py`

**Source**: `docs/safe-combination-opportunities.md` §3

**Why it matters**
`build_option_exposure` and `build_portfolio_greek_snapshot` are pure factory functions
defined in `risk/portfolio_risk.py` but called directly from `engine/scan_cycle.py`.
They have no dependency on portfolio_risk's internal state. Their presence in portfolio_risk
creates an import dependency for data construction, not policy enforcement. Any future
attempt to mock or replace portfolio_risk in tests requires carrying these unrelated
builders along.

**Recommended priority**: P3 — structural cleanliness; no production risk.

**Expected behavior impact**: None — pure relocation. Import paths change; logic does not.

**Recommended PR scope**: New `risk/builders.py`. Move the two functions. Update imports
in `portfolio_risk.py` and `scan_cycle.py`. Can be done atomically; no logic changes.

**Must-have tests**:
- Existing tests that exercise option exposure building pass unchanged
- Import of builders from new location works in both callers

---

### 3.2 Document Duplicate Ticker Check Ownership Explicitly

**Source**: `docs/duplicate-rules.md` §3

**Why it matters**
Both `portfolio_constructor` (via `_held_tickers`) and `portfolio_risk.check_new_entry`
(check 0) enforce a "no duplicate ticker" rule. The constructor doc notes both should
agree but gives no written contract for which is authoritative. A future developer removing
the constructor's check because it appears redundant with portfolio_risk would remove a
useful early filter that prevents AI budget from being spent on signals that will fail.
This is a documentation gap, not a code gap.

**Recommended priority**: P3 — low; current behavior is correct.

**Expected behavior impact**: None — documentation only.

**Recommended PR scope**: Add a single comment block to `portfolio_constructor.py`'s
allocation walk (near the `_held_tickers` skip) explaining: "advisory pre-filter only;
`portfolio_risk.check_new_entry` is the binding enforcement at Step 10."

**Must-have tests**: None required for a comment change.

---

## Section 4 — Observability / Telemetry Improvements

These make postmortem analysis and production monitoring more accurate without changing behavior.

---

### 4.1 `PositionSizeResult.streak_multiplier` — Ghost Value During Drawdown ✅ DONE

**Source**: `docs/low-value-steps.md` §4
**Completed**: 2026-03-30

**What was done**
- Added `streak_was_applied: bool = False` field to `PositionSizeResult` in `risk/position_sizer.py`
- In the combined-multiplier branch logic, `streak_applied` is computed before building the result:
  - `drawdown_multiplier <= 0` (paused): `streak_applied = False`
  - `drawdown_multiplier < 1.0` (drawdown active, Rule 7 — streak ignored): `streak_applied = False`
  - `drawdown_multiplier >= 1.0` (no drawdown, streak used): `streak_applied = True`
- `streak_multiplier` field still stores the raw input (preserved for the audit trail)
- `streak_was_applied=False` makes clear the input contributed nothing — both facts are now visible
- Early-exit paths (invalid stop, zero account) return the default `False` (no multiplier applied)
- Added `TestStreakWasApplied` class (7 tests) to `tests/unit/test_position_sizer.py`:
  - `test_streak_only_no_drawdown`: drawdown=1.0 → `streak_was_applied=True`
  - `test_drawdown_active_streak_not_applied`: drawdown=0.7, streak=1.3 → `streak_was_applied=False`
  - `test_trading_paused_streak_not_applied`: drawdown=0.0 → `streak_was_applied=False`
  - `test_neither_streak_nor_drawdown_applied`: neutral inputs → still `True` (streak path taken)
  - `test_boundary_drawdown_exactly_one_uses_streak`: drawdown=1.0 boundary → `True`
  - `test_boundary_drawdown_below_one_skips_streak`: drawdown=0.999 → `False`
  - `test_no_ghost_value_streak_multiplier_preserved_but_flagged`: raw value preserved + flag=False
- 30 tests pass (23 pre-existing + 7 new)

---

### 4.2 `AllocationResult.size_multiplier` Rename

**Source**: `docs/low-value-steps.md` §3

**Why it matters**
`AllocationResult.size_multiplier` stores `effective_size_multiplier × macro_size_multiplier`
— two of the seven factors in the full sizing cascade. It does not include VIX, HTF penalty,
whale boost, or session regime. The name implies it is the complete sizing factor, but a
reviewer reading allocation logs would miss that the actual contract count is further
modified inside `calculate_position_size`. Now that the double-application bug is fixed
and `allocated_risk_budget` is correctly passed as `risk_budget_override`, the field
accurately represents the allocation budget factor — but the name still overstates its scope.

**Recommended priority**: P3 — the field is now more accurate than before the recent fix;
rename is cosmetic but reduces log misreads.

**Expected behavior impact**: None — data value unchanged, field name only.

**Recommended PR scope**: Rename `size_multiplier` → `allocation_size_multiplier` in
`AllocationResult` dataclass and all references (scan_cycle logging, Telegram alert
formatting). Two files.

**Must-have tests**:
- Existing tests that reference `alloc.size_multiplier` updated to new name
- No logic changes to test

---

### 4.3 `ModeMultiplierContext` — Decompose Opaque `mode_multiplier` Float

**Source**: `docs/safe-combination-opportunities.md` §4, `docs/modules/position-sizer.md` §8

**Why it matters**
`calculate_position_size(mode_multiplier=_mode_mult)` receives a single opaque float that
is the product of three independent factors: options policy multiplier, HTF bias penalty,
and whale size boost. If the combined value produces an unexpected contract count, there is
no way to identify the contributing factor from `PositionSizeResult` alone. The scan_cycle
log is the only place these are printed separately. Postmortem debugging requires tracing
back from the log line to the combined value — a multi-step manual process.

**Recommended priority**: P3 — no production risk; pure observability improvement.

**Expected behavior impact**: None — the combined float value and the arithmetic are
unchanged. Only the result struct gains additional fields.

**Recommended PR scope**:
1. Define `ModeMultiplierContext` dataclass in `risk/position_sizer.py` with fields
   `options_policy_mult`, `htf_bias_penalty`, `whale_size_boost` and a `.combined` property
2. `calculate_position_size` accepts `mode_multiplier: float | ModeMultiplierContext`
   (backward-compatible)
3. `PositionSizeResult` gains three new optional fields storing the decomposed values
4. scan_cycle Step 10 passes a `ModeMultiplierContext` instead of a pre-multiplied float

Three files; no logic changes.

**Must-have tests**:
- Test that `ModeMultiplierContext(1.0, 0.8, 1.2).combined == 0.96`
- Test that passing `ModeMultiplierContext` vs passing the equivalent float produces
  identical `contracts` output
- Test that the three components appear in `PositionSizeResult` fields

---

### 4.4 Add ML Confidence Stub Warning to Signal Gate Logs

**Source**: `docs/low-value-steps.md` §5

**Why it matters**
In Phase 1, `signal.ml_confidence` is set by the mechanical approval path — a formula-
derived value, not a trained model output. The ml_confidence gate (signal_gate check 2)
enforces a threshold against a value that has no statistical meaning yet. If the stub
value is always at or near the default, the gate either always passes or always blocks
for the wrong reasons. Without a log signal, operators cannot distinguish a genuine
model-driven block from a stub-value artifact.

**Recommended priority**: P3 — Phase 2 will replace the stub; the warning makes the
Phase 1 behavior visible until then.

**Expected behavior impact**: None — log-only change.

**Recommended PR scope**: One-line `logger.debug` or `logger.warning` in `signal_gate._check_ml_confidence`
when `ml_confidence` equals the hardcoded Phase 1 default value (e.g., if confidence == 0
or confidence == a known sentinel). Single file.

**Must-have tests**: None required for a log-only addition.

---

## Section 5 — Deferred Architecture Simplifications

These should NOT be done yet. They require broader design decisions, larger coordinated
changes, or have meaningful behavior risk that makes them premature.

---

### 5.1 Unify Premium Cap Logic

**Source**: `docs/safe-combination-opportunities.md` §5

**Why deferred**
Two premium cap mechanisms exist: `max_premium_check` in position_sizer and the
inline `cycle_option_premium_reserved` headroom counter in scan_cycle. Unifying them
into a `PremiumCapResult` type would improve postmortem clarity but requires coordinated
changes across scan_cycle, position_sizer, and tests. The inline headroom logic is
tightly coupled to the scan_cycle loop state. First complete item 2.3 (remove
`cap_contracts_to_premium`), then revisit from a clean slate.

**When to revisit**: After `cap_contracts_to_premium` is confirmed removed and the
premium cap behavior is well-understood under the `risk_budget_override` flow.

---

### 5.2 `_interleave_by_thesis_direction` Unit Test Coverage

**Source**: `docs/low-value-steps.md` §7

**Why deferred**
`_interleave_by_thesis_direction` is paper-mode-only and has no direct unit tests.
It disables sector and beta constraints during the allocation walk. Adding tests is
low-risk but requires understanding the exact interleaving contract, including the
edge cases (one direction empty, identical rank scores, max_open = 1). Deferred
until aggressive paper mode is actively used and the test suite can be written from
spec rather than reverse-engineered from production behavior.

**When to revisit**: When aggressive paper mode is scheduled for a trading run and
the mode's constraint-bypass behavior needs explicit sign-off.

---

### 5.3 AI Semantic Retry — Measure Before Changing

**Source**: `docs/low-value-steps.md` §8

**Why deferred**
The semantic retry fires on keyword heuristics and could be improved or removed —
but only after measuring how often it actually fires in production. If the retry rate
is < 1% of calls, the base system prompt is working and the retry is safety margin.
If the retry rate is high (> 5%), the retry is masking a systemic prompt deficiency
that should be fixed at the prompt level, not the retry level.

**When to revisit**: After 3+ weeks of production data with retry-fire rate logged.
Add a `scan_summary["ai_semantic_retry_count"]` counter first, before any prompt changes.

---

### 5.4 ML Confidence Gate — Full Replacement in Phase 2

**Source**: `docs/low-value-steps.md` §5

**Why deferred**
Signal gate check 2 (`ml_confidence`) is currently a gate on a stub value. In Phase 2,
a trained model will populate this field. The gate architecture is correct; the input
is not yet meaningful. No changes should be made to the gate logic until the Phase 2
ML model is integrated and the confidence values have a statistical basis. Changing
the gate now would require re-changing it in Phase 2.

**When to revisit**: Phase 2 ML integration.

---

### 5.5 `MacroFilter.get_status()` — Wire to Dashboard or Remove

**Source**: `docs/low-value-steps.md` §2

**Why deferred**
`get_status()` returns useful diagnostic data (fomc_today, earnings_cache_size, etc.)
but has no consumer. Either wire it to a monitoring endpoint or remove it. Decision
depends on the monitoring dashboard roadmap. Adding a consumer is a monitoring
infrastructure task, not a risk module task — deferred to the monitoring phase.

**When to revisit**: When monitoring/dashboard work is scheduled (Phase 5 roadmap).

---

## Implementation Sequence

Recommended order respecting dependencies:

```
P0  (before end of 2026 calendar):
    1.1  FOMC date hardcode fix

P1  (next sprint):
    1.2  resolve_active_portfolio_limits extraction → risk/limits.py
    1.3  OpenPosition type contract + signal_gate typed access

P2  (following sprint):
    2.1  Wilder RSI-14 consolidation → features/technical.py  ✅ DONE
    2.3  cap_contracts_to_premium removal (verify + delete)    ✅ DONE
    4.1  PositionSizeResult.streak_was_applied field           ✅ DONE

P3  (tech debt sprint):
    2.2  OPTIONS_MULTIPLIER constant import in scan_cycle
    3.1  Move builder functions → risk/builders.py
    3.2  Duplicate ticker check ownership comment
    4.2  AllocationResult.size_multiplier rename
    4.3  ModeMultiplierContext decomposition
    4.4  ML confidence stub warning log

Deferred (do not schedule yet):
    5.1  Premium cap unification
    5.2  _interleave_by_thesis_direction test coverage
    5.3  AI semantic retry measurement
    5.4  ML confidence gate Phase 2 replacement
    5.5  MacroFilter.get_status() dashboard wiring
```

---

## Behavior Impact Summary

| Item | Type | Behavior Impact |
|------|------|-----------------|
| 1.1 FOMC date fix | Operational fix | **Medium** — restores blocking after 2026 |
| 1.2 resolve_active_portfolio_limits | Duplicate cleanup | None |
| 1.3 OpenPosition type contract | Structural typing | None |
| 2.1 Wilder RSI-14 consolidation | Duplicate cleanup | None |
| 2.2 OPTIONS_MULTIPLIER constant | Duplicate cleanup | None |
| 2.3 cap_contracts_to_premium removal | Dead code removal | None |
| 3.1 Builder function relocation | Structural | None |
| 3.2 Duplicate ticker comment | Documentation | None |
| 4.1 streak_was_applied field | Observability | None |
| 4.2 size_multiplier rename | Observability | None |
| 4.3 ModeMultiplierContext | Observability | None |
| 4.4 ML stub warning log | Observability | None |
