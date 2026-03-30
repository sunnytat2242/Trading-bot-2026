# Module Doc: `risk/position_sizer.py`

> **Last updated**: 2026-03-30 (updated after code changes)
> **Lines**: 242
> **Entry points**: `calculate_position_size(...)`, `max_premium_check(...)`, `cap_contracts_to_premium(...)`

---

## 1. Purpose

`position_sizer.py` is the formula-driven contract count calculator. It converts a
risk budget, stop width, and a stack of multipliers into a single integer: the number
of contracts to trade.

It owns **only the arithmetic**. It does not evaluate signal quality, option type,
IV expensiveness, trade direction, or portfolio state. Every contextual judgment
(how risky is this session? how stale is the entry? how strong was the whale flow?)
is resolved upstream in `scan_cycle.py` and arrives here already collapsed into
a float multiplier.

Two auxiliary functions — `max_premium_check` and `cap_contracts_to_premium` — apply
a separate premium-dollar cap that is enforced after sizing, not inside it.

---

## 2. Inputs

### `calculate_position_size`

| Parameter | Type | Source in scan_cycle | Notes |
|-----------|------|---------------------|-------|
| `account_value` | `float` | `execution_broker.get_account().equity` | Equity, not buying power |
| `entry_price` | `float` | `option_quote.ask` | Always ask-side for options |
| `stop_price` | `float` | `option_quote.ask × (1 − premium_decay_stop_pct)` | From settings.options |
| `spread_cost` | `float` | `option_quote.ask − option_quote.bid` | Never ignored (Rule 6) |
| `regime_multiplier` | `float` | `regime_classifier.get_position_size_multiplier()` | 0.0 in crisis regime |
| `max_risk_pct` | `float \| None` | `active_options_policy.max_risk_per_trade_pct` | Falls back to `settings.risk.max_risk_per_trade_pct` |
| `risk_budget_override` | `float \| None` | `alloc.allocated_risk_budget` from `portfolio_constructor` | When provided, **bypasses** the `account_value × max_risk_pct × pyramid_alloc` budget calculation; uses the override USD amount directly. `streak_multiplier` and `drawdown_multiplier` are passed as 1.0 when this is set (scan_cycle Step 10). |
| `streak_multiplier` | `float` | `risk_state.size_multiplier_streak` (or `1.0` when `risk_budget_override` is used) | >1 on win streaks, <1 on loss streaks |
| `drawdown_multiplier` | `float` | `risk_state.size_multiplier_drawdown` (or `1.0` when `risk_budget_override` is used) | 0 when trading halted; <1 during drawdown |
| `mode_multiplier` | `float` | Assembled in scan_cycle (see §4) | Composite of 3 distinct factors |
| `leg` | `str` | Hard-coded `"options_entry"` for all options | Controls pyramid allocation |
| `vix_multiplier` | `float` | `_cascade.vix_multiplier_high` or 1.0 | 0.7 when VIX ≥ vix_high_threshold |
| `confirmation_multiplier` | `float` | `_cascade.confirmation_mult_bar0/1` | 0.5/0.75 based on bars_since_event |
| `session_regime_multiplier` | `float` | `resolve_intraday_session_regime_size_multiplier` | Intraday session overlay |

### `max_premium_check` / `cap_contracts_to_premium`

| Parameter | Source |
|-----------|--------|
| `contracts` | Output of `calculate_position_size` |
| `entry_price` | `option_quote.ask` |
| `account_value` | `execution_broker.get_account().equity` |

---

## 3. Outputs

### `PositionSizeResult`

```python
@dataclass
class PositionSizeResult:
    contracts: int               # final contract count (0 when blocked)
    risk_per_contract: float     # effective_stop × 100
    total_risk: float            # contracts × risk_per_contract
    risk_budget: float           # account_value × max_risk_pct × pyramid_allocation
    streak_multiplier: float
    drawdown_multiplier: float
    regime_multiplier: float
    mode_multiplier: float
    combined_multiplier: float   # product of all multipliers
    vix_multiplier: float
    confirmation_multiplier: float
    session_regime_multiplier: float
    reason: str | None           # set only when contracts == 0
```

`reason` is set in two cases:
- `"risk_budget too small for 1 contract at this stop width"` — math produced 0 but
  combined_multiplier > 0 (budget is just too small)
- `"trading restricted (combined_multiplier=X)"` — combined_multiplier ≤ 0

### `max_premium_check` → `(bool, str)`
Returns `(False, reason)` when `contracts × entry_price × 100 > account_value × max_premium_at_risk_pct`.

### `cap_contracts_to_premium` → `(int, str)`
Returns the largest contract count that fits the premium cap, or 0 if even 1 contract
exceeds the cap.

---

## 4. Decisions It Owns

### Core formula

```
# When risk_budget_override is None (default path):
full_risk_budget  = account_value × max_risk_pct
risk_budget       = full_risk_budget × PYRAMID_ALLOCATION[leg]

# When risk_budget_override is provided (scan_cycle Step 10 path):
risk_budget       = max(risk_budget_override, 0.0)   # pyramid allocation bypassed

effective_stop    = abs(entry_price − stop_price) + spread_cost
risk_per_contract = effective_stop × 100          (options multiplier)
raw_contracts     = risk_budget / risk_per_contract
contracts         = floor(raw_contracts × combined_multiplier)
```

Spread cost is always included in `effective_stop`. If `effective_stop <= 0`, returns
`contracts=0` immediately — this guards against misconfigured stops or zero-spread data.

### Pyramid allocation

The `leg` parameter selects a budget fraction from a fixed dict:

| `leg` | Allocation |
|-------|-----------|
| `"options_entry"` | 1.0 — full budget, no pyramiding |
| `"stock_entry"` | 1.0 — full budget, non-pyramid stock path |
| `"entry_1"` | 0.50 — stock pyramid leg 1 |
| `"pyramid_2"` | 0.30 — stock pyramid leg 2 |
| `"pyramid_3"` | 0.20 — stock pyramid leg 3 |
| *(unknown)* | 1.0 — default fallback |

**Critical**: for all options trades, `scan_cycle.py` hard-codes `leg="options_entry"`.
Passing `"entry_1"` silently halves the budget — the sizer does not validate that the
correct leg was chosen for the asset class.

### Combined multiplier assembly

```
if drawdown_multiplier <= 0:
    combined = 0.0                          # trading halted
elif drawdown_multiplier < 1.0:
    combined = drawdown × regime            # drawdown active: streak ignored
else:
    combined = streak × regime              # normal: streak applies
combined *= mode_multiplier
combined *= vix_multiplier
combined *= confirmation_multiplier
combined *= session_regime_multiplier
```

Two important precedence rules:
1. **Drawdown overrides streak** — when drawdown is active (<1.0), the streak multiplier
   is ignored entirely, not multiplied. This prevents a win streak from partially
   offsetting a drawdown penalty.
2. **VIX, confirmation, session, and mode stack multiplicatively on top** — they represent
   independent risk dimensions and compound with each other and with the streak/regime base.

### What `mode_multiplier` actually contains

`mode_multiplier` is a single float passed in from `scan_cycle.py`, but it is assembled
from three distinct components before the call:

```python
# Inside scan_cycle.py, Step 10:
_mode_mult = active_options_policy.reversal_position_size_multiplier  # if reversal
          OR _resolve_active_options_position_size_multiplier(options_policy)  # otherwise
if not _htf_aligned:
    _mode_mult *= settings.sizing_cascade.htf_bias_penalty     # HTF SMA-50 misalignment
if _whale_size_boost > 1.0:
    _mode_mult *= _whale_size_boost                             # whale flow confirmation
```

From the position sizer's perspective, `mode_multiplier` is opaque — it receives and
applies a single float without knowing its composition. The three factors it encodes
(options mode, HTF alignment, whale boost) are not visible inside this module.

### Premium cap functions

`max_premium_check` and `cap_contracts_to_premium` are separate from `calculate_position_size`.
They enforce an absolute dollar cap on premium at risk that is independent of the stop-loss
formula. They are called by `scan_cycle.py` **after** `calculate_position_size` returns —
they can reduce the contract count further or block entirely.

`max_premium_check` — binary pass/fail.
`cap_contracts_to_premium` — reduces to fit; only returns 0 if even 1 contract exceeds the cap.

These two functions are not called from inside `calculate_position_size`. They are
standalone checks with separate call sites in scan_cycle.

---

## 5. What It Does NOT Own

- **Stop price selection** — `stop_price` is computed in scan_cycle from
  `option_quote.ask × (1 − settings.options.premium_decay_stop_pct)`. The sizer only
  receives the pre-computed price.
- **HTF bias assessment** — the SMA-50 direction check and its penalty factor are resolved
  in scan_cycle and folded into `mode_multiplier` before calling the sizer.
- **Whale score boost** — `resolve_paper_size_boost_multiplier` is called in scan_cycle
  and folded into `mode_multiplier`.
- **IV/HV rejection** — the `_iv_is_too_expensive` check runs in scan_cycle before the
  sizer is ever called. An IV-rejected signal never reaches here.
- **Portfolio risk** — contract counts are determined independently of Greek exposure caps.
  `portfolio_risk.check_new_entry` runs separately after sizing.
- **Session regime classification** — the intraday regime label and its multiplier are
  resolved by `resolve_intraday_session_regime_size_multiplier` in scan_cycle and passed
  in as `session_regime_multiplier`.
- **Premium headroom tracking** — the cycle-level `cycle_option_premium_reserved` cap
  is tracked by scan_cycle separately and can further reduce contracts below what
  `calculate_position_size` returns.

---

## 6. Upstream Callers

**Production**: `engine/scan_cycle.py` — Step 10 execution loop (one call per allocated
option trade):
```python
size_result = calculate_position_size(
    account_value=account_value,
    entry_price=option_quote.ask,
    stop_price=option_quote.ask * (1 - settings.options.premium_decay_stop_pct),
    spread_cost=option_quote.ask - option_quote.bid,
    regime_multiplier=regime_mult,
    max_risk_pct=active_options_policy.max_risk_per_trade_pct,
    risk_budget_override=alloc.allocated_risk_budget,   # bypass account×pct calc
    streak_multiplier=1.0,      # already baked into alloc.allocated_risk_budget
    drawdown_multiplier=1.0,    # already baked into alloc.allocated_risk_budget
    mode_multiplier=_mode_mult,
    leg="options_entry",
    vix_multiplier=_vix_mult,
    confirmation_multiplier=_confirm_mult,
    session_regime_multiplier=_session_regime_mult,
)
```

`risk_budget_override=alloc.allocated_risk_budget` is the allocated dollar budget from
`portfolio_constructor`, which already incorporates `effective_size_multiplier` (the
drawdown/streak composite). Passing `streak_multiplier=1.0` and `drawdown_multiplier=1.0`
prevents these factors from being applied a second time inside the sizer.

`max_premium_check` is called immediately after in the same code block.

**Tests**: `tests/unit/test_position_sizer.py`

---

## 7. Downstream Effects

- `size_result.contracts` drives the `quantity` field in `ExecutionIntent`
- `size_result.contracts <= 0` → scan_cycle logs `"SKIP: position sizer returned 0 contracts"`
  and calls `_record_hard_block(stage="portfolio_risk", reason="position sizer returned 0 contracts")`
- `size_result.risk_budget` is passed into `ExecutionIntent.risk_budget`
- All multiplier fields are available for postmortem via `scan_summary` (logged but not
  individually written to `scan_summary` keys — they appear in execution logs)

---

## 8. Risk Notes

### `mode_multiplier` encodes three unrelated concerns
The sizer receives one float that is the product of: options mode policy, HTF bias
alignment, and whale flow boost. These have conceptually distinct meanings (policy
conservatism, trend alignment, flow confirmation) but arrive collapsed into a single
parameter. If one component is misconfigured, there is no way to identify which factor
caused an unexpectedly small or large contract count from the `PositionSizeResult` alone.
The `scan_cycle.py` log entry is the only place the components are printed separately.

### Drawdown overrides streak silently
When `drawdown_multiplier < 1.0`, the streak multiplier is ignored. A trader who has
built up a positive streak through good entries will not see any streak benefit during
a drawdown period. This is intentional (Rule 7) but is not surfaced in `PositionSizeResult`
— the `streak_multiplier` field still shows the streak value even though it was not used.
Only `combined_multiplier` reveals the effective result.

### `leg` default is `"entry_1"` (50%) — wrong for options
The function signature default is `leg: str = "entry_1"`. All production call sites for
options explicitly pass `leg="options_entry"`. However, any future call site that omits
the `leg` argument will silently receive 50% of the intended budget. The CLAUDE.md
documents this as a known trap (killed a META PUT on 2026-03-26).

### Premium cap is not part of the sizing formula
`max_premium_check` is a separate call after `calculate_position_size`. The sizer can
return N contracts that then fail the premium cap, dropping to 0. There is no feedback
loop — the sizer does not know about the premium cap, and the cap function does not know
about the stop-loss risk calculation. Two independent checks can produce confusing
post-mortems when a trade is blocked after sizing completes.

### Spread cost inclusion is unconditional but spread data quality varies
`effective_stop = abs(entry_price − stop_price) + spread_cost`. If the broker feed
returns a stale or inverted spread, `spread_cost` could be negative or anomalously large.
The sizer adds whatever it receives. A very wide spread (e.g., during illiquid hours)
can reduce contracts to 0 for a position that would size normally at market open.

---

## 9. Candidate Cleanup Notes

- `mode_multiplier` decomposition: scan_cycle could pass the three components separately
  (or as a named tuple) and let the sizer log each independently in `PositionSizeResult`.
  This would make postmortem debugging tractable without changing the math.
- `cap_contracts_to_premium` is defined but is not called anywhere in the current
  scan_cycle flow — `scan_cycle.py` uses its own inline headroom trim logic instead.
  `cap_contracts_to_premium` is effectively dead code unless tests or external callers
  use it. This should be verified before any future refactor removes it.
- The `OPTIONS_MULTIPLIER = 100` constant is defined here and used in all three functions.
  It is also used implicitly in scan_cycle (`× 100.0`) without importing the constant —
  a minor consistency gap.
- `PYRAMID_ALLOCATION` maps `leg` to fraction. The "unknown leg → 1.0" fallback via
  `dict.get(leg, 1.0)` is silent. An invalid leg string will produce a full-budget trade
  rather than an error.
