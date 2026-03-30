# Duplicate Rules Analysis

> **Last updated**: 2026-03-30
> **Scope**: Based on module docs for signal_gate, macro_filter, ai_verdict,
> direction, whale_engine, whale_filter, portfolio_risk, position_sizer,
> portfolio_constructor, scan_cycle.

This document lists only **true duplicates** — places where the same business
question is answered by two independent implementations, creating divergence risk.
Design weaknesses that are not true duplicates are noted but not listed as duplicates.

---

## 1. `resolve_active_portfolio_limits` — identical function in two files

**Locations**
- `risk/portfolio_risk.py` — line 33
- `strategy/portfolio_constructor.py` — line 247

**Why it is a true duplicate**
Both functions are documented as "identical" — they read from the same Pydantic settings
keys and return the same limit values (max_open_positions, max_per_sector, beta_cap, etc.).
They answer the same business question: "what are the current portfolio constraint limits?"
for options mode. Any change to limit resolution must currently be applied twice or the
allocation pass (constructor) and the execution gate (portfolio_risk) will silently disagree.

**Recommended single owner**
Extract to `risk/limits.py` (or `config/limits.py`) as a single shared function.
Both `portfolio_risk.py` and `portfolio_constructor.py` import from there.

**Refactor priority**: High — active divergence risk on every settings change.

---

## 2. Wilder's RSI-14 — two independent implementations

**Locations**
- `engines/options/direction.py` — `DirectionEngine._rsi14` (static method, lines 405–429)
- `features/technical.py` — RSI implementation used by the feature pipeline

**Why it is a true duplicate**
Both implement Wilder's 14-period RSI with the same seed (SMA of first 14 deltas) and
same smoothing (EMA with α = 1/14). Both require ≥ 29 closes and return 50.0 as a
neutral fallback. The CLAUDE.md documents the exact Wilder method as a project-wide
standard. There is no documented reason for two implementations to exist. If one drifts
(e.g., the 29-bar guard changes in one place), reversal detection in direction.py and
signal scoring in technical.py will produce different RSI values for the same price series.

**Recommended single owner**
`features/technical.py` — it is the designated feature computation module. `direction.py`
should import and call the shared function.

**Refactor priority**: Medium — the implementations are currently aligned, but the
drift risk is real given how precisely calibrated Wilder's method must be.

---

## 3. Duplicate ticker enforcement — two stages, same check

**Locations**
- `strategy/portfolio_constructor.py` — `self._held_tickers` skip during allocation walk (Step 9)
- `risk/portfolio_risk.check_new_entry` — check 0 (duplicate ticker hard block) at Step 10

**Why it is a true duplicate**
Both answer: "is this ticker already in the portfolio?" Both use the same data source
(live broker positions fetched at Step 4). Both enforce the same rule (no new entry
if ticker is already open). The constructor module doc explicitly notes: "both should
agree" and "the constructor's check is earlier but uses the same data source."

**Important distinction**: Not a clean duplicate — the constructor's check uses a set
snapshot (`_held_tickers`) that is populated once at Step 4, while `portfolio_risk`
re-checks against live positions at Step 10. If a position opens between these steps,
only portfolio_risk catches it. The portfolio_risk check is **binding**; the constructor
check is a cheap early filter.

**Recommended single owner**
`portfolio_risk` owns the binding enforcement. The constructor's check is an
optimization (avoids spending AI budget on a signal that will fail at Step 10).
Document explicitly that the constructor check is an advisory pre-filter, not the
authoritative gate.

**Refactor priority**: Low — the two-stage structure is intentional and described
in the module docs. The true fix is clarifying documentation, not removal.

---

## 4. Sector and beta constraint evaluation — two passes against different state

**Locations**
- `strategy/portfolio_constructor.py` — sector/beta checks during allocation walk, uses
  `risk_state` (DB snapshot from cycle start)
- `risk/portfolio_risk.check_new_entry` — checks 2 (sector) and 4 (beta cap), uses live
  broker positions via `update_positions`

**Why it is a true duplicate**
Same constraints (sector limit, portfolio beta cap) evaluated twice per signal path,
but against data sources that can diverge. The constructor doc and portfolio_risk doc
both flag this: "if the DB state is stale relative to live positions, the two passes
can produce different results for the same candidate." The binding enforcement is
always `portfolio_risk.check_new_entry` at Step 10.

**Important distinction**: Like #3 above, this is a two-stage filter pattern, not a
pure duplicate. The constructor acts as an early screen; portfolio_risk is the gate.
The duplication risk is that `resolve_active_portfolio_limits` (duplicate #1 above)
feeds both, and they read limits independently.

**Recommended single owner**
`portfolio_risk` is the binding owner. Fixing duplicate #1 (`resolve_active_portfolio_limits`)
resolves the limit divergence risk. The two-stage evaluation can remain as-is once limits
are sourced from a single function.

**Refactor priority**: Low on its own — resolved by fixing duplicate #1.

---

## 5. Position dict structure knowledge — two independent readers

**Locations**
- `strategy/signal_gate._check_reversal_constraints` — counts reversal positions by checking
  `pos.get("fingerprint", {}).get("is_reversal_trade") or pos.get("is_reversal_trade")`
- `engine/scan_cycle._build_live_portfolio_state` — constructs the position dicts that
  signal_gate reads

**Why it is a true duplicate**
`_build_live_portfolio_state` in scan_cycle defines the position dict schema.
`signal_gate._check_reversal_constraints` must mirror that schema exactly to find
reversal positions. The signal_gate module doc explicitly flags this as brittle:
"If the structure changes, the count silently returns 0 and the max-concurrent
guard is ineffective."

Both modules independently encode knowledge of the same dict shape. One is the writer,
the other is the reader — they share an implicit contract with no type enforcement.

**Recommended single owner**
A typed `OpenPosition` dataclass (already defined in `portfolio_risk.py` for a similar
purpose) should carry the `is_reversal_trade` field. Signal_gate should use typed access
rather than raw dict probing. The `OpenPosition` type itself should move to `core/models.py`
since it is consumed by both signal_gate and portfolio_risk.

**Refactor priority**: Medium — current behavior is correct but silently fails on schema
changes. Brittle to any refactor of `_build_live_portfolio_state`.

---

## 6. `OPTIONS_MULTIPLIER = 100` — defined in one place, used inline in another

**Locations**
- `risk/position_sizer.py` — `OPTIONS_MULTIPLIER = 100` (named constant)
- `engine/scan_cycle.py` — `× 100.0` inline, without importing the constant

**Why it is a true duplicate**
The position multiplier (options contracts × 100 shares) is a domain constant that
should have one definition. The position sizer defines it correctly as a named constant.
Scan_cycle duplicates the value as a magic number. If the constant ever needed to change
(e.g., mini-options at 10x), scan_cycle's inline usage would be missed.

**Recommended single owner**
`risk/position_sizer.py` — already the owner. Scan_cycle should import and use the
constant rather than inlining 100.0.

**Refactor priority**: Low — the value is fixed by exchange convention and is
extremely unlikely to change. Risk is cosmetic but is a consistency gap.

---

## Summary Table

| # | Duplicate | Files | Priority |
|---|-----------|-------|----------|
| 1 | `resolve_active_portfolio_limits` | portfolio_risk.py, portfolio_constructor.py | **High** |
| 2 | Wilder's RSI-14 | direction.py, features/technical.py | **Medium** |
| 3 | Duplicate ticker check | portfolio_constructor.py, portfolio_risk.py | Low |
| 4 | Sector/beta constraint evaluation | portfolio_constructor.py, portfolio_risk.py | Low (fixed by #1) |
| 5 | Position dict structure knowledge | signal_gate.py, scan_cycle.py | **Medium** |
| 6 | `OPTIONS_MULTIPLIER = 100` | position_sizer.py, scan_cycle.py | Low |
