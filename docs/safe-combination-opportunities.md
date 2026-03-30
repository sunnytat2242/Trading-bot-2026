# Safe Combination Opportunities

> **Last updated**: 2026-03-30
> **Scope**: Based on module docs only. No runtime behavior has been changed.

This document lists combinations that could **reduce complexity without increasing
confusion**. Each entry describes what currently exists as separate pieces, why
combination or co-location is safe, and what a future combined stage might look like.

Combinations that involve distinct hard-risk stages (macro filter, AI verdict, signal
gate, portfolio_risk) that serve fundamentally different purposes are explicitly excluded.
Reversal trade type remains a distinct path — its bypass chain has module doc evidence
that simplification would require careful re-verification.

---

## 1. Extract `resolve_active_portfolio_limits` to `risk/limits.py`

**Current separate concepts**
- `risk/portfolio_risk.py` line 33: `resolve_active_portfolio_limits()`
- `strategy/portfolio_constructor.py` line 247: identical `resolve_active_portfolio_limits()`

**Why they overlap**
These are byte-for-byte identical functions. Both read from the same Pydantic settings
model (options policy vs. stock risk config) and return the same named tuple of limit
values. They were written separately (likely copy-paste) to make each module self-
contained, but the result is a divergence trap: any change to how limits are resolved
must be applied twice.

**What a future combined module might look like**
A new `risk/limits.py` (or `config/limits.py`) exports a single
`resolve_active_portfolio_limits()` function. Both `portfolio_risk.py` and
`portfolio_constructor.py` import from it:

```python
from risk.limits import resolve_active_portfolio_limits
```

No behavioral change. No change to call sites other than the import line.

**What should remain separate**
The two modules themselves stay separate — they serve different purposes (pre-execution
screening vs. execution gate). Only the shared helper is extracted.

**Safety**: Very high. Pure extraction of identical code. Zero behavioral change.

---

## 2. Move `OpenPosition` dataclass to `core/models.py`

**Current separate concepts**
- `risk/portfolio_risk.py` defines `OpenPosition` dataclass
- `strategy/signal_gate.py` reads `open_positions` dicts using raw key access
  (`pos.get("fingerprint", {}).get("is_reversal_trade")`)
- `engine/scan_cycle.py` builds the position dicts in `_build_live_portfolio_state`

**Why they overlap**
`OpenPosition` is a data model, not a risk-policy type. It is already used by
portfolio_risk as input state. Signal_gate also consumes position data but uses
untyped dict access because the `OpenPosition` type is defined in a lower-level module
(risk/) that signal_gate should not import from (strategy/ → risk/ is a valid direction,
but the type lives in the wrong place conceptually). Scan_cycle builds dicts that need to
match the shape signal_gate expects — the implicit contract between builder and reader
is the current bug surface.

**What a future combined module might look like**
`OpenPosition` moves to `core/models.py`. Both `portfolio_risk.py` and `signal_gate.py`
import it from there. `scan_cycle._build_live_portfolio_state` returns `list[OpenPosition]`
rather than `list[dict]`. Signal_gate's reversal count reads `pos.is_reversal_trade`
instead of `pos.get("fingerprint", {}).get("is_reversal_trade")`.

**What should remain separate**
`portfolio_risk`'s business logic stays in `risk/`. Only the data model migrates.

**Safety**: High. The behavioral change is strictly type-safety — the same data, accessed
via typed attributes rather than dict keys. Requires updating the builder in scan_cycle
and the reader in signal_gate at the same time (coordinated change, not incremental).

---

## 3. Co-locate `build_option_exposure` and `build_portfolio_greek_snapshot` in `risk/builders.py`

**Current separate concepts**
- `risk/portfolio_risk.py` contains `build_option_exposure` and `build_portfolio_greek_snapshot`
  as module-level functions
- `engine/scan_cycle.py` imports and calls them directly from `portfolio_risk`

**Why they overlap**
These are pure builder/factory functions — they construct data structures from inputs
with no side effects and no dependency on portfolio_risk's internal state. They happen
to live in `portfolio_risk.py` because they were added there first, but scan_cycle.py
uses them outside of any portfolio risk check. Their presence in `portfolio_risk.py`
creates an import dependency from scan_cycle into risk/ specifically for data construction,
not for policy evaluation.

**What a future combined module might look like**
A new `risk/builders.py` (or they move to `core/models.py` with the `OpenPosition` migration
from opportunity #2) exports these pure builder functions. Both `portfolio_risk.py` and
`scan_cycle.py` import from the same source.

**What should remain separate**
`portfolio_risk.check_new_entry` and all policy logic stays in `portfolio_risk.py`.
Only the pure constructors move.

**Safety**: High. Pure function relocation — no behavioral change. Import paths change;
behavior does not. Can be done in a single commit with find-and-replace on import lines.

---

## 4. Consolidate `mode_multiplier` decomposition into a named tuple at the scan_cycle call site

**Current separate concepts**
`scan_cycle.py` Step 10 assembles `_mode_mult` from three independent factors:
1. `active_options_policy.reversal_position_size_multiplier` (or `_resolve_active_options_position_size_multiplier`)
2. `settings.sizing_cascade.htf_bias_penalty` (if HTF not aligned)
3. `_whale_size_boost` (from `resolve_paper_size_boost_multiplier`)

Then passes the product as a single opaque float to `calculate_position_size(mode_multiplier=...)`.

**Why they overlap**
`position_sizer.py` receives one float that encodes three conceptually distinct
adjustments. The position_sizer module doc explicitly flags this: "If one component is
misconfigured, there is no way to identify which factor caused an unexpectedly small or
large contract count from the `PositionSizeResult` alone. The `scan_cycle.py` log entry
is the only place the components are printed separately."

**What a future combined module might look like**
Define a small `ModeMultiplierContext` named tuple in `risk/position_sizer.py` or
`core/models.py`:

```python
@dataclass
class ModeMultiplierContext:
    options_policy_mult: float
    htf_bias_penalty: float
    whale_size_boost: float

    @property
    def combined(self) -> float:
        return self.options_policy_mult * self.htf_bias_penalty * self.whale_size_boost
```

`calculate_position_size` accepts either the context object or a pre-computed float
(backward-compatible). `PositionSizeResult` stores the three components separately,
enabling per-component postmortem debugging without changing the sizing arithmetic.

**What should remain separate**
The actual sizing formula in `calculate_position_size` is unchanged. The three-factor
assembly logic in scan_cycle is unchanged. Only the interface between scan_cycle and
the sizer gains observability.

**Safety**: Medium. Requires updating the sizer signature and scan_cycle call site.
The math does not change. The `PositionSizeResult` gains new fields, which is additive.
Backward compatibility can be preserved with an overloaded parameter.

---

## 5. Unify premium cap logic — `max_premium_check` and inline cycle headroom

**Current separate concepts**
- `risk/position_sizer.py`: `max_premium_check(contracts, entry_price, account_value)`
  — binary pass/fail after sizing
- `engine/scan_cycle.py`: `cycle_option_premium_reserved` counter — per-cycle headroom
  tracking that can further reduce contracts after `calculate_position_size` returns

**Why they overlap**
Both enforce a premium dollar cap. `max_premium_check` checks an absolute cap
(`max_premium_at_risk_pct × account_value`). The cycle headroom tracks cumulative
premium committed within a single scan cycle against a separate cap. Two independent
premium gates can produce confusing postmortems — the module doc for position_sizer
notes: "There is no feedback loop — the sizer does not know about the premium cap, and
the cap function does not know about the stop-loss risk calculation. Two independent
checks can produce confusing post-mortems when a trade is blocked after sizing completes."

**What a future combined module might look like**
A `PremiumCapResult` return type from a combined premium gate that encodes:
- absolute account cap check (current `max_premium_check`)
- cycle headroom check (current inline scan_cycle logic)
- final capped contract count

This would be called once per signal after sizing, returning the effective contract count
with a clear attribution of which cap (if either) was the binding constraint.

**What should remain separate**
The stop-loss sizing formula in `calculate_position_size` is unchanged. Premium cap is
downstream of sizing and should remain downstream. Only the two premium cap calls would
be consolidated into one, with a richer result.

**Safety**: Medium. Requires coordinated changes to scan_cycle and position_sizer. The
dead code finding (#1 in low-value-steps.md — `cap_contracts_to_premium` is unused) means
this combination starts from a clean slate: only `max_premium_check` and the inline
headroom need to be united.

---

## Combinations explicitly NOT recommended

**Macro filter + Signal gate**
These serve different purposes. Signal gate = setup structure validity (is the technical
pattern sound?). Macro filter = environmental safety (is today a safe day to trade?).
Combining them would intermix per-signal checks with per-environment checks and make
it harder to explain why a trade was blocked. The current separation makes the audit
trail cleaner: a signal_gate block means "bad setup," a macro_filter block means "bad
environment."

**AI verdict + Macro filter**
AI verdict is a per-signal conviction check using Claude API. Macro filter is a
per-environment rule check with no AI. Combining them would create a hybrid module
with both API call overhead and hardcoded rules, making the module harder to test
and the failure modes more entangled.

**Reversal path unification**
The reversal trade type has a distinct bypass chain (freshness gate, Minervini, tape
check, whale per-ticker filter), distinct constraints (time window, max concurrent,
regime guard), and distinct sizing (reversal_position_size_multiplier). Combining
it with the normal trade path would require conditional branches throughout the
pipeline and would make the reversal-specific guardrails harder to audit. The current
explicit routing is safer.

**Portfolio constructor + Portfolio risk**
Constructor = allocation selection (which signals get capital). Portfolio_risk = risk
enforcement (is the portfolio safe to add this signal?). Combining them would conflate
"who gets capital" with "is capital safe to deploy," making it impossible to change
allocation strategy without touching the risk gate and vice versa. These serve distinct
ownership roles and should remain separate.

---

## Summary Table

| # | Opportunity | Safety | Priority |
|---|-------------|--------|----------|
| 1 | Extract `resolve_active_portfolio_limits` to `risk/limits.py` | Very high | High |
| 2 | Move `OpenPosition` to `core/models.py` | High | Medium |
| 3 | Move builder functions to `risk/builders.py` | High | Low |
| 4 | `ModeMultiplierContext` named tuple for sizer observability | Medium | Low |
| 5 | Unify premium cap logic | Medium | Low |
