# Module Doc: `strategy/portfolio_constructor.py`

> **Last updated**: 2026-03-30 (updated after code changes)
> **Lines**: 278
> **Entry point**: `portfolio_constructor.construct(approved_signals, risk_state, account_value, max_risk_pct)` — singleton `portfolio_constructor = PortfolioConstructor()`

---

## 1. Purpose

`portfolio_constructor.py` is the **capital allocation layer**. It takes signals that
have already passed every quality gate (signal gate, AI/mechanical approval, macro filter,
whale filter) and decides which of those approved signals actually receive a risk budget
for execution.

Its job is selection and ordering, not evaluation. By the time signals reach this module,
they have been approved for trading — the constructor decides *how many* and *in what
order* to execute against available capital and portfolio constraints.

It does NOT size positions (that is `position_sizer.py`). It does NOT enforce Greek
exposure limits (that is `portfolio_risk.py`). It allocates a dollar risk budget and
produces an ordered list of `AllocationResult` objects.

---

## 2. Inputs

### `construct` method

| Parameter | Type | Source |
|-----------|------|--------|
| `approved_signals` | `list[tuple[Signal, AIVerdictResult]]` | Post-whale-filter signals from scan_cycle Step 9 |
| `risk_state` | `RiskState` | Built at cycle start via `deps.build_risk_state()` |
| `account_value` | `float` | `execution_broker.get_account().equity` |
| `max_risk_pct` | `float \| None` | `active_options_policy.max_risk_per_trade_pct` (None → settings default) |

### `RiskState` fields consumed
- `effective_size_multiplier` — if ≤ 0, all trading is immediately paused
- `open_positions` — count of currently open positions (from DB / risk tracker)
- `portfolio_beta` — current portfolio beta (from risk tracker)
- `sector_exposure: dict[str, int]` — sector → position count (from risk tracker)
- `drawdown_pct` — used only in the log message when paused

### Per-signal fields consumed
- `signal.resolved_thesis_direction` — for aggressive paper interleave
- `signal.fingerprint["gics_sector"]` — for sector constraint tracking
- `signal.fingerprint["beta"]` — for beta tracking during allocation walk
- `signal.fingerprint["whale_score_adjust"]` — optional bonus in rank score
- `signal.fingerprint["macro_size_multiplier"]` — HIGH_VOL size reduction from macro_filter (1.0 or 0.5); if ≤ 0 the signal is skipped entirely
- `signal.expected_return`, `signal.risk_score`, `signal.execution_cost` — rank inputs
- `verdict.conviction` — primary rank driver (0–100)

### Internal state
`self._held_tickers: set[str]` — maintained across cycles via `update_held_tickers`.
Updated by scan_cycle at the start of Step 4 from live broker positions.

---

## 3. Outputs

```python
@dataclass
class AllocationResult:
    ticker: str
    signal: Signal
    ai_conviction: int           # 0–100 conviction from approval step
    allocated_risk_budget: float # USD risk budget for this trade
    rank_score: float            # composite ranking score
    size_multiplier: float       # effective_size_multiplier × macro_size_multiplier (combined)
    reason: str                  # human-readable allocation summary
```

Returns an empty list when:
- `approved_signals` is empty
- `risk_state.effective_size_multiplier <= 0` (trading paused)

Returns a partial list (fewer than input count) when portfolio constraints trim the
candidates. List is ordered by `rank_score` descending (or interleaved for aggressive
paper mode).

---

## 4. Decisions It Owns

### Ranking formula

```
rank_score = (conviction/100 × expected_return) / (risk_score × execution_cost)
           + whale_score_adjust
```

- `expected_return` — defaults to `1.0` if None on the signal
- `risk_score` — floored at `0.01` to avoid division by zero
- `execution_cost` — floored at `0.001` to avoid division by zero
- `whale_score_adjust` — float read from `signal.fingerprint["whale_score_adjust"]`;
  defaults to 0.0; the +5 from `WhaleFilterResult.score_adjust` is its primary source

`whale_score_adjust` affects ranking order only. It does not alter sizing, risk checks,
or the allocated budget amount.

### Allocation walk

After scoring and sorting, the constructor walks the ranked list sequentially:

```
for each (rank_score, signal, conviction) in sorted candidates:
    │
    ├── read signal_size_mult = signal.fingerprint["macro_size_multiplier"] (default 1.0)
    │
    ├── signal_size_mult <= 0? → SKIP "signal size multiplier reduced allocation to zero"
    │
    ├── ticker in _held_tickers? → SKIP (already holding)
    │
    ├── current_open >= max_open? → STOP (break — no lower-ranked candidate can help)
    │
    ├── sector at limit (and not aggressive paper)?  → SKIP (continue to next)
    │
    ├── beta cap exceeded (and not aggressive paper)? → SKIP (continue to next)
    │
    ├── total_allocated + risk_budget > account_value? → SKIP
    │
    └── ALLOCATE → append AllocationResult, update running counters
```

The **max open positions** check uses `break` (not `continue`) — once the position
count ceiling is reached, no further candidates are examined. All other constraints use
`continue`, meaning a lower-ranked candidate can still be allocated if a higher-ranked
one was skipped for sector or beta reasons.

### Risk budget per allocation

```
risk_budget = account_value × resolved_max_risk_pct × effective_size_multiplier × signal_size_mult
```

- `effective_size_multiplier` — drawdown/streak composite from `risk_state`
- `signal_size_mult` — per-signal `macro_size_multiplier` from fingerprint (1.0 normally; 0.5 in HIGH_VOL regime)

`AllocationResult.size_multiplier` stores `round(effective_size_multiplier × signal_size_mult, 4)`.

The `allocated_risk_budget` is passed directly to `calculate_position_size` via the
`risk_budget_override` parameter in scan_cycle Step 10. The sizer then uses this amount
without re-applying drawdown/streak (those multipliers are passed as 1.0 when the override
is set), eliminating the former double-application issue.

### Aggressive paper mode: directional interleave

When `is_aggressive_paper_options_mode()` is True:
- After scoring and sorting by rank, `_interleave_by_thesis_direction` replaces the
  pure rank-ordered list with an alternating bullish/bearish sequence.
- Bullish (`Direction.LONG`) and bearish (`Direction.SHORT`) candidates are interleaved
  round-robin, preserving rank order within each direction bucket.
- If one side has no candidates, the original sorted order is returned unchanged.
- The interleave also disables sector and beta constraints during the allocation walk
  (`relaxed_aggressive_paper` flag).

Purpose: prevents all allocated trades from being one-directional when many strong
signals from the same regime appear in the same cycle.

### Global trading pause

`effective_size_multiplier <= 0` causes immediate early return of `[]`. No signals are
evaluated, ranked, or allocated. This is the kill-switch path — drawdown tracking in
`risk_state` expresses the halt as a zero multiplier.

---

## 5. What It Does NOT Own

### Approval / quality gating
By Step 9, signals have already passed signal gate, AI/mechanical approval, macro filter,
and whale filter. The constructor does not re-evaluate signal quality. It treats all
input signals as approved.

### Position sizing (contract count)
`AllocationResult.allocated_risk_budget` is a dollar amount. Converting that into
contracts happens in `position_sizer.calculate_position_size` during Step 10. The
constructor and sizer are independent — the constructor does not know entry price,
stop distance, or spread.

### Greek exposure limits
The constructor does not check delta, vega, gamma, or premium concentration. Those
checks are enforced by `portfolio_risk.check_new_entry` in Step 10, after portfolio
construction.

### Duplicate ticker enforcement (live broker)
`self._held_tickers` is populated from live broker positions fetched at the start of
Step 4. The constructor skips any ticker already held. However, portfolio_risk also
enforces a duplicate-ticker block at Step 10 using the live broker state again. The
constructor's check is earlier but uses the same data source — both should agree.

### Signal fingerprint population
The constructor reads from `signal.fingerprint` but does not write to it. Fingerprint
updates (whale boost, session regime multiplier, etc.) happen in scan_cycle.

---

## 6. Upstream Callers

**Production**: `engine/scan_cycle.py` — Step 9, called once per cycle after whale filter:
```python
allocations = await portfolio_constructor.construct(
    approved_for_constructor,      # list of (sig, verdict)
    risk_state,
    account_value,
    max_risk_pct=active_options_policy.max_risk_per_trade_pct if trade_mode=="options" else None,
)
```

`update_held_tickers` is called at Step 4 start from live broker positions:
```python
portfolio_constructor.update_held_tickers(held_tickers)
```

**Tests**: unit tests that mock `approved_signals` tuples and a fake `RiskState`.

---

## 7. Downstream Effects

- Each `AllocationResult` drives one iteration of the Step 10 execution loop
- `alloc.signal` is passed to `execution_service.execute` inside an `ExecutionIntent`
- `alloc.ai_conviction` is logged and included in Telegram alerts
- `alloc.allocated_risk_budget` becomes `ExecutionIntent.risk_budget`
- `scan_summary["trades_allocated"] = len(allocations)` is set after `construct` returns
- An empty return exits the cycle before Step 10

---

## 8. Risk Notes

### `resolve_active_portfolio_limits` is duplicated here and in `portfolio_risk.py`
The function at line 247 of this file is identical to the one at line 33 of
`risk/portfolio_risk.py`. Both read from the same settings. Any change to how limits
are resolved must be applied to both files, or the allocation pass and the execution
gate will disagree on what the caps are.

### Constructor constraints use `risk_state`; `portfolio_risk` uses live broker positions
`risk_state` is built at cycle start from the DB/risk tracker. Live broker positions are
fetched separately via `execution_broker.get_positions`. If positions were filled or
exited between the DB snapshot and the cycle's allocation step, the two sources can
disagree. The constructor's sector/beta tracking is therefore an approximation. The
binding enforcement is always `portfolio_risk.check_new_entry` at Step 10.

### The allocation walk updates running counters — but only for allocated signals
`current_open`, `current_beta`, and `sector_counts` are incremented as allocations are
added. Signals that are skipped (sector, beta, capital) do not update the counters.
This means if signal A is skipped for sector reasons, signal B in the same sector is
evaluated against the same sector count — not inflated. This is correct behavior but
means the constructor's sector tracking is a "budget committed" counter, not a "slots
considered" counter.

### `risk_budget_override` eliminates former double-application of drawdown/streak (fixed)
Previously, the constructor baked `effective_size_multiplier` into `allocated_risk_budget`,
and scan_cycle also passed `streak_multiplier` and `drawdown_multiplier` independently
to `calculate_position_size`, causing the drawdown/streak effect to be applied twice.
This is fixed: scan_cycle now passes `risk_budget_override=alloc.allocated_risk_budget`
and `streak_multiplier=1.0, drawdown_multiplier=1.0` to the sizer. The pre-allocated budget
flows through without double-compounding. `AllocationResult.allocated_risk_budget` now
accurately reflects what the sizer will use as its budget input.

### Aggressive paper interleave breaks pure rank ordering
`_interleave_by_thesis_direction` replaces the rank-sorted order with alternating
bullish/bearish. A lower-ranked bearish signal can displace a higher-ranked bearish
signal for an earlier execution slot. In a max-open=2 scenario with 3 bullish and
1 bearish signal, the interleave produces [bull#1, bear#1, bull#2, bull#3] — only
bull#1, bear#1, and bull#2 get allocated (first 3 if max_open=3). Bull#1 and Bear#1
are the winners regardless of whether Bull#2 was ranked higher than Bear#1.

---

## 9. Candidate Cleanup Notes

- `resolve_active_portfolio_limits` should be extracted to one shared location and
  imported by both this module and `portfolio_risk.py` (same issue as noted in
  `portfolio-risk.md`)
- The `_interleave_by_thesis_direction` function is a module-level private function
  but has no unit tests of its own — it is only exercised through `construct`
- `whale_score_adjust` is read from `signal.fingerprint` inside `_compute_rank_score`.
  This is the only fingerprint field the constructor reads for a non-constraint purpose.
  If `whale_score_adjust` semantics change (e.g., it becomes a normalised 0–1 float
  rather than a raw +5), the rank formula would be affected silently
- The `size_multiplier` field in `AllocationResult` stores `risk_state.effective_size_multiplier`
  but this is not the multiplier that actually determines contract count in the execution
  loop — it is a subset of the full seven-factor cascade. Naming it `size_multiplier`
  implies it is the full sizing factor, which it is not
- `construct` is `async` but contains no `await` calls. It is declared async to conform
  to the call site convention in scan_cycle. If it ever needs to fetch data (e.g., live
  spreads for ranking), the async shell is already in place; until then, it is effectively sync
- `macro_size_multiplier` is read from `signal.fingerprint` with a `float()` conversion and
  a `try/except (TypeError, ValueError)` guard defaulting to 1.0. It is written by
  scan_cycle after `macro_filter.check()` passes — if the fingerprint write is ever removed
  from scan_cycle, the guard silently allows all signals at full size
