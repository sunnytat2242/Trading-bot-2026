# Low-Value Steps Analysis

> **Last updated**: 2026-03-30
> **Scope**: Based on module docs. "Low value" means the step adds marginal
> protective benefit relative to the complexity it introduces, or provides
> telemetry that is currently unobservable/misleading.

This document lists steps, functions, and telemetry that appear to provide low value
relative to their complexity cost. Each entry includes a disposition recommendation:
**remove**, **demote** (make optional/configurable), **isolate** (extract to separate
module so it can be disabled cleanly), or **keep for research only**.

---

## 1. `cap_contracts_to_premium` in `position_sizer.py` — dead production code

**What it does**
A standalone function that reduces a contract count to the largest number that fits
within a premium dollar cap (`account_value × max_premium_at_risk_pct`). Returns 0
if even 1 contract exceeds the cap.

**Why value appears low**
The position_sizer module doc explicitly states: "scan_cycle.py uses its own inline
headroom trim logic instead. `cap_contracts_to_premium` is effectively dead code unless
tests or external callers use it." The production scan_cycle path uses an in-cycle
`cycle_option_premium_reserved` counter that achieves the same cap independently.
This function is not imported by scan_cycle, making it unreachable from the main
trading path.

**Disposition**: **Remove** (after verifying no test files call it directly). If tests
rely on it as a utility, isolate as a test helper rather than a production export.

---

## 2. `MacroFilter.get_status()` — monitoring dead end

**What it does**
Returns a diagnostic dict with `fomc_today`, `earnings_cache_size`,
`circuit_breaker_threshold`, and `fomc_dates_loaded`. Intended for dashboard/monitoring.

**Why value appears low**
The macro_filter module doc notes: "not called from scan_cycle or any dashboard
connector — it is dead production code until wired up." There is no current
monitoring path that consumes this. The method exists as infrastructure for a
dashboard that was never built.

**Disposition**: **Keep for research only** (low removal urgency, but do not add logic
to it or write tests against it until a monitoring consumer exists).

---

## 3. `AllocationResult.size_multiplier` — partial cascade, but now more accurate

**What it does**
Stores `effective_size_multiplier × macro_size_multiplier` (rounded to 4dp) in the
`AllocationResult` returned by `portfolio_constructor.construct`.

**Update**: The field now includes `macro_size_multiplier` (the HIGH_VOL 0.5× factor from
macro_filter) in addition to the drawdown/streak composite. It is also now directly used
as the basis for `risk_budget_override` passed to the sizer, closing the former double-
application loop. However, it still does not encode VIX, HTF penalty, whale boost, or
session regime multipliers — those are applied inside `calculate_position_size`.

**Disposition**: **Keep / clarify docs** — the field is no longer as misleading as it was
(it accurately represents the allocation budget factor). The naming gap (implying full
cascade) is a lower priority than before. A rename to `allocation_size_multiplier` or an
explicit doc comment remains a good cleanup but is not urgent.

---

## 4. `PositionSizeResult.streak_multiplier` — ghost value when drawdown is active

**What it does**
Stores the `streak_multiplier` input in `PositionSizeResult` regardless of whether
it was actually used in the combined multiplier calculation.

**Why value appears low**
The position_sizer module doc describes this: "When drawdown is active (<1.0), the
streak multiplier is ignored entirely… the `streak_multiplier` field still shows the
streak value even though it was not used. Only `combined_multiplier` reveals the
effective result." A postmortem that sees `streak_multiplier=1.3` alongside
`combined_multiplier=0.4` and assumes the streak contributed is incorrect — the
drawdown path set `combined = drawdown × regime`, ignoring the streak entirely.
The field creates a silent lie in the audit trail during drawdown periods.

**Disposition**: **Demote** — add a `streak_was_used: bool` field or change the
field to `streak_multiplier_effective` (set to 1.0 when not used). Current behavior
is documented in code but easy to misread in logs.

---

## 5. ML confidence check (signal_gate check 2) in Phase 1 — gate on a stub value

**What it does**
Checks `signal.ml_confidence >= settings.signals.ml_confidence_threshold` before
allowing a signal to proceed. A high-confidence override path also exists.

**Why value appears low**
CLAUDE.md and the module status table document ML as Phase 2 stubs. In Phase 1,
`ml_confidence` is set by the "mechanical approval path" upstream — which means it
is effectively a fixed or formula-derived value, not a trained model output. The check
enforces a threshold against a value that has no statistical meaning yet. It can block
trades that are mechanically sound, based on a stub signal. Conversely, a fixed high
`ml_confidence` could make the override path trigger unconditionally, bypassing checks
3–10's threshold logic (though not checks 3–10 themselves, which still run).

**Why not to remove it**
The check architecture is correct for Phase 2. Removing it now would mean re-adding
it later, with risk of getting check ordering wrong. The gate is not harmful, just
hollow.

**Disposition**: **Keep for research only** — flag in signal_gate documentation that
Phase 1 `ml_confidence` is a stub value, not a trained model output. Consider logging
a WARNING when `ml_confidence` equals a hardcoded default, to make the stub status
visible in production logs.

---

## 6. Portfolio risk normalized precheck (signal_gate check 6, 1-contract) — may not catch real overloads

**What it does**
Calls `portfolio_risk.check_new_entry` with `contracts=1` as an early screen during
the signal gate, before AI evaluation. This adds Greek exposure awareness before
spending AI API budget.

**Why value appears low**
The signal_gate module doc states the risk explicitly: "It can block obvious overloads
but cannot block a trade that only exceeds a Greek cap at the actual execution size
(e.g., 5+ contracts). The binding check is Step 10. If check 6 passes at `contracts=1`
but Step 10 blocks at `contracts=5`, the signal spent AI API budget and proceeded
through macro/whale filters before being stopped." For any trade that gets sized to
more than a few contracts, the 1-contract precheck provides no actual protection —
it only catches cases where even a single contract would violate the book.

**Why not to remove it**
It does catch true hard overloads (book already at cap → any new contract blocked).
It also forces the portfolio snapshot to be taken and written to `signal.fingerprint`
early, enabling before/after comparison at Step 10. The cost per call is low (pure
in-memory math). The real concern is the false confidence it may create.

**Disposition**: **Keep** — but document that it is a "can-this-pass-at-any-size" filter,
not a "will-this-pass-at-actual-size" filter. The fingerprint write is the secondary
value; the blocking value is limited to edge cases.

---

## 7. `_interleave_by_thesis_direction` — untested production logic with narrow applicability

**What it does**
In `aggressive paper` mode, replaces the rank-sorted signal list with an alternating
bullish/bearish sequence before the allocation walk. Disables sector and beta constraints
during the walk.

**Why value appears low**
The portfolio_constructor module doc notes: "`_interleave_by_thesis_direction` is a
module-level private function but has no unit tests of its own — it is only exercised
through `construct`." Aggressive paper mode is a paper-trading-only configuration.
The function introduces complex behavior (break vs continue semantics, constraint
relaxation) that is only tested implicitly through integration. The risk of
direction-constraint bypass is real — "sector and beta constraints [are disabled]
during the allocation walk" for all aggressive paper trades.

**Disposition**: **Demote** — add direct unit tests for `_interleave_by_thesis_direction`
before expanding use of aggressive paper mode. The function is not low value per se,
but its current test coverage does not match its behavioral impact.

---

## 8. Semantic retry in `ai_verdict.py` — fires on string heuristics, not semantics

**What it does**
Detects a known AI failure mode (misreading BUY PUT as bullish) and re-submits
the prompt with a corrected semantics section appended. Doubles the API cost when it fires.

**Why value appears low**
The ai_verdict module doc describes the detection mechanism: string matching on
keywords like `"actually bullish" in reasoning`, `"contradiction" in reasoning`. A
model response that misreads direction using different phrasing would not trigger the
retry. Conversely, a valid response that uses trigger phrases in a non-contradictory
context could trigger a false retry. The fix at the root cause — the system prompt
already includes authoritative BUY PUT/CALL semantics — may be sufficient; the retry
layer adds latency, doubles cost, and provides a false sense of semantic correction.

**Why not to remove it**
The failure mode it guards against is real and documented. The system prompt alone
apparently did not eliminate misreads (the retry exists because the problem was observed
in production). Removing the retry without improving the base prompt would revert to
the pre-retry behavior.

**Disposition**: **Keep** — but track retry-fire frequency. If it fires rarely (< 1% of
calls) the base prompt is working; if it fires often the retry is masking a systemic
prompt deficiency that should be fixed at the system prompt level instead.

---

## 9. FOMC dates hardcoded for 2026 only — maintenance trap

**What it does**
`_FOMC_DATES_2026` is a module-level set of 8 dates in `macro_filter.py`. The FOMC
check compares `today` against this set.

**Why value appears low**
After December 16, 2026, the set is empty with respect to future dates. The check
silently stops blocking FOMC days. There is no expiry guard, no year detection, no
warning. This is not low value as a feature — FOMC blocking is important — but the
implementation is a maintenance trap that silently degrades without any visible signal.

**Disposition**: **Isolate** — replace with a configuration-driven date list or an
external calendar API call. At minimum, add a startup check that warns if all dates
in the set are in the past (i.e., the set is likely stale). This is low engineering
cost and prevents a silent regression in 2027.

---

## Summary Table

| # | Item | Disposition | Priority |
|---|------|-------------|----------|
| 1 | `cap_contracts_to_premium` (dead code) | Remove | Medium |
| 2 | `MacroFilter.get_status()` (no consumer) | Keep for research only | Low |
| 3 | `AllocationResult.size_multiplier` (misleading name) | Demote / rename | Medium |
| 4 | `PositionSizeResult.streak_multiplier` (ghost value) | Demote / add flag | Low |
| 5 | ML confidence check in Phase 1 (stub gate) | Keep / add stub warning | Low |
| 6 | Portfolio risk 1-contract precheck (limited blocking power) | Keep / clarify docs | Low |
| 7 | `_interleave_by_thesis_direction` (untested) | Demote / add unit tests | Medium |
| 8 | AI semantic retry (heuristic detection) | Keep / track fire rate | Low |
| 9 | FOMC dates hardcoded 2026 (maintenance trap) | Isolate / add expiry guard | High |
