# Module Doc: `strategy/signal_gate.py`

> **Last updated**: 2026-03-30
> **Lines**: 507
> **Entry point**: `signal_gate.evaluate(signal, bars, risk_state, open_positions, ...)` — singleton `signal_gate = SignalGate()`

---

## 1. Purpose

`signal_gate.py` is the mechanical pre-trade checklist. It enforces ALL conditions
required before a signal can proceed to AI/mechanical approval. Every structural check
that could block a trade on mechanical grounds lives here — making it the central audit
point for trade rejection.

It runs **before** AI verdict, macro filter, whale filter, and portfolio construction.
It is not a quality scorer; it is a pass/fail gate. A signal either clears all checks or
is blocked entirely.

For options, it also performs the **normalized candidate precheck** for portfolio Greek
exposure — using `contracts=1` as an early screen before exact sizing is known.

---

## 2. Inputs

### `evaluate` parameters

| Parameter | Type | Source |
|-----------|------|--------|
| `signal` | `Signal` | Built in scan_cycle Step 3 |
| `bars` | `list[Bar]` | Historical daily bars for the ticker |
| `risk_state` | `RiskState` | Built at cycle start; carries drawdown state, PDT count, swing mode |
| `open_positions` | `list[OpenPosition]` | Gate-time open-position view from scan_cycle (used for reversal count check) |
| `daily_returns` | `list[float] \| None` | Recent daily returns for correlation check |
| `options_policy` | `OptionsModePolicy \| None` | Active options mode; drives confirming indicator min and reversal flags |
| `asset_class` | `str` | `"stock"` or `"option"` — routes portfolio risk check |
| `candidate_option_exposure` | `OptionExposure \| None` | Pre-built 1-contract normalized exposure for options |
| `account_value` | `float \| None` | Required for premium/Greek concentration caps |
| `fail_closed_on_missing_option_greeks` | `bool` | Whether missing Greeks hard-block the trade |

### Signal fields consumed
- `signal.option_type` — routes to Stage 2 (CALL) or Stage 4 (PUT) Minervini check
- `signal.ml_confidence` — conviction threshold check
- `signal.confirming_indicators` — count check
- `signal.expected_return`, `signal.execution_cost` — R/R and edge checks
- `signal.passes_edge_threshold` — computed property on Signal
- `signal.fingerprint["is_reversal_trade"]` — routes to reversal check path
- `signal.fingerprint["reversal_strength"]` — logged in reversal pass message
- `signal.fingerprint["gics_sector"]`, `["beta"]` — passed to portfolio_risk

---

## 3. Outputs

```python
@dataclass
class GateResult:
    passed: bool
    reason: str              # "all checks passed" or "blocked: <first failure>"
    checks_passed: list[str] # e.g. ["minervini_stage2", "ml_confidence (75%)"]
    checks_failed: list[str] # e.g. ["rr_ratio 1.5:1 < 3.0:1 required"]
```

On block: publishes `EventType.SIGNAL_BLOCKED` to event bus with ticker, direction,
reason, and all failures. Emits one structured JSON log line per failed check for
downstream analysis.

`checks_passed` and `checks_failed` are passed back to the scan cycle and stored in
`scan_summary["gate_passed"]`/`["gate_blocked"]` items.

---

## 4. Decisions It Owns

### Complete check sequence

All 10 checks run in fixed order. **All must pass**. A signal blocked by check 2 still
runs checks 3–10 (all failures are collected), except:
- Reversal constraints (check 10) only run when `is_reversal_trade` is True.
- Minervini (check 1) is skipped (not failed) for reversal trades.

```
 1. Minervini trend template
    ├── is_reversal_trade? → PASS "minervini_skipped (reversal trade)"
    ├── CALL → check_stage2(bars) → PASS "minervini_stage2" or FAIL
    └── PUT  → check_stage4(bars) → PASS "minervini_stage4" or FAIL

 2. ML confidence
    ├── ml_confidence >= high_confidence_override → PASS "ml_confidence_high_override"  [early exit, no more checks on this path]
    ├── ml_confidence >= ml_confidence_threshold  → PASS "ml_confidence (X%)"
    └── otherwise → FAIL "ml_confidence X% < threshold%"

 3. Confirming indicators
    ├── options_policy.min_confirming_indicators (if policy present)
    │   else settings.signals.min_confirming_indicators
    ├── count >= min → PASS "confirming_indicators (N)"
    └── count < min → FAIL "confirming_indicators N < M (have: [...])"

 4. Risk/reward ratio
    ├── expected_return is None or execution_cost <= 0 → PASS "rr_ratio (skipped, not yet computable)"
    ├── risk_state.swing_only_mode → use min_rr_ratio_swing threshold
    ├── rr = expected_return / execution_cost >= min_rr → PASS "rr_ratio (N:1)"
    └── rr < min_rr → FAIL "rr_ratio N:1 < M:1 required"

 5. Edge threshold
    ├── signal.passes_edge_threshold (expected_return >= 2 × execution_cost) → PASS "edge_threshold"
    └── fails → FAIL "edge_threshold: ..."

 6. Portfolio risk
    ├── Calls portfolio_risk.check_new_entry(...)
    │   For options: with candidate_option_exposure at contracts=1 (normalized precheck)
    │   Writes audit snapshot to signal.fingerprint["portfolio_greek_precheck"]
    ├── result.allowed → PASS "portfolio_risk"
    └── not allowed → FAIL "portfolio_risk: <reason>"
       If options: also writes signal.fingerprint["portfolio_greek_block_reason"]

 7. Kill switch
    ├── kill_switch.triggered == False → PASS "kill_switch_clear"
    └── triggered → FAIL "kill_switch_triggered"

 8. Drawdown
    ├── drawdown_tracker.can_trade() → PASS "drawdown_ok"
    └── cannot trade → FAIL "drawdown: <reason>"

 9. PDT counter
    ├── day_trade_count >= pdt_limit AND swing_only_mode → PASS "pdt_swing_only_mode"
    ├── day_trade_count >= pdt_limit → FAIL "pdt_limit: N/M day trades used"
    ├── pdt_counter.caution_mode (1 slot remaining):
    │   ├── ml_confidence >= high_confidence_override → PASS "pdt_caution_override"
    │   └── confidence too low → FAIL "pdt_caution: ..."
    └── normal → PASS "pdt_ok (N/M)"

10. Reversal constraints  [only runs when is_reversal_trade == True]
    ├── options_policy.reversal_enabled == False → FAIL "reversal_disabled"  [return immediately]
    ├── current time NOT in 09:30–10:30 ET → FAIL "reversal_time_window: ..."  [return immediately]
    ├── regime == MEAN_REVERSION (ADX < 20) → FAIL "reversal_regime: ..."  [return immediately]
    ├── open_reversal_count >= max_reversal → FAIL "reversal_max_concurrent: N open (max=M)"  [return immediately]
    └── all pass → PASS "reversal_ok (strength=X)"
```

### Hard blocks vs soft scoring
Every check is a hard block — there is no partial credit or degraded path. A single
failed check produces `GateResult(passed=False)` regardless of how many checks passed.
The gate does not score signals; it classifies them as structurally valid or not.

### Reversal check placement and scope
The reversal constraints (check 10) run ONLY for reversal trades, ONLY after all
nine common checks have been evaluated. They enforce four additional guardrails specific
to counter-trend entries. Notably:

- **Time window** (09:30–10:30 ET): research finding that first-hour reversals have
  better volume confirmation. Uses `market_clock.now_et()` — requires correct import
  (known gotcha in CLAUDE.md).
- **MEAN_REVERSION regime block**: ADX < 20 → choppy market → reversals whipsaw.
- **Max concurrent**: defaults to `options_policy.reversal_max_concurrent` (typically 1).
  Counted by scanning `open_positions` for the typed `OpenPosition.is_reversal_trade`
  field. In production, scan_cycle hydrates broker-held reversal identity from the open
  trades table and appends earlier same-cycle gate-approved reversal signals to this view
  before evaluating later candidates.

### Options portfolio precheck
Check 6 writes a `portfolio_greek_precheck` audit dict to `signal.fingerprint` for every
options candidate — regardless of pass/fail. This preserves the pre-AI normalized-contract
book state for postmortem comparison with the Step 10 exact-size check.

---

## 5. What It Does NOT Own

- **Signal direction** — determined upstream by DirectionEngine; signal_gate only routes
  to the correct Minervini check
- **Reversal detection** — owned by `engines/options/direction.py`; signal_gate enforces
  guardrails around it but does not determine whether a reversal is happening
- **Exact-size portfolio risk** — check 6 uses `contracts=1` (normalized precheck). The
  binding Greek exposure check with actual contract count is Step 10 in `scan_cycle.py`
- **AI conviction** — signal_gate does not score conviction; `ml_confidence` is set
  upstream in the mechanical approval path
- **Macro environment** — CRISIS, FOMC, earnings, circuit breaker are owned by
  `macro_filter.py`; signal_gate does not check them
- **Freshness** — freshness gate is enforced in `scan_cycle._passes_freshness_gate`, not here
- **IV/HV rejection** — `_iv_is_too_expensive` in scan_cycle, not here

---

## 6. Upstream Callers

**Production**: `engine/scan_cycle.py` — Step 4, once per signal:
```python
result = await signal_gate.evaluate(
    sig, bars, risk_state, open_positions,
    options_policy=options_policy,
    asset_class="option",
    candidate_option_exposure=candidate_option_exposure,
    account_value=account_value_for_gate,
    fail_closed_on_missing_option_greeks=True,
)
```

**Tests**: `tests/unit/test_signal_gate.py` and related unit tests.

---

## 7. Downstream Effects

- `result.passed=False` → scan_cycle drops signal; records to `scan_summary["gate_blocked"]`
- `result.passed=True` → signal proceeds to AI/mechanical approval (Step 5)
- `result.checks_passed` → passed to AI verdict as `signal_gate_checks` context — the AI
  sees what mechanical checks the signal cleared
- For options: `signal.fingerprint["portfolio_greek_precheck"]` written whether or not
  the check passes, enabling diff comparison with Step 10 exact check

---

## 8. Risk Notes

### Check 6 portfolio risk is the normalized precheck only
Signal gate calls `portfolio_risk.check_new_entry` with `contracts=1`. This is a cheap
early screen — it can block obvious overloads but cannot block a trade that only exceeds
a Greek cap at the actual execution size (e.g., 5+ contracts). The binding check is Step
10. If check 6 passes at `contracts=1` but Step 10 blocks at `contracts=5`, the signal
spent AI API budget and proceeded through macro/whale filters before being stopped.

### Reversal time window uses `market_clock.now_et()`
If `market_clock` is not correctly imported, this raises a `NameError` only at the exact
time of the reversal check — not at import time. The CLAUDE.md documents this as a known
gotcha. The import is inside `_check_reversal_constraints`, which only runs for reversal
trades.

### `high_confidence_override` exits the ml_confidence check early
When `ml_confidence >= high_confidence_override`, the check returns immediately after
logging the override pass. This means no further `_check_ml_confidence` logic runs — but
importantly, check 9 (PDT caution) also uses `high_confidence_override` as its threshold.
The two references are independent and correct, but they use the same threshold value from
settings for different purposes.

### Reversal concurrent count depends on the scan-cycle gate view
`_check_reversal_constraints` only counts `OpenPosition.is_reversal_trade` on the
`open_positions` list it receives. That makes the scan-cycle boundary important:
- broker-held positions must be hydrated with trustworthy reversal identity before calling the gate
- earlier same-cycle reversal passes must be appended to the gate view before later signals are evaluated

The gate itself does not look into broker payloads or the database; it trusts the typed
`open_positions` view passed in by scan_cycle.

---

## 9. Candidate Cleanup Notes

- Check 6 writes audit data to `signal.fingerprint` inside the gate — this is side-effectful
  behavior inside what is otherwise a pure evaluation function. Moving fingerprint writing
  to the call site in scan_cycle would make the gate a pure function
- `_check_reversal_constraints` has four `return` statements (early exits per failing guard).
  Each returns after appending to `failed`. Later guards in the same function are only
  reached if earlier ones pass — this is correct but easy to miss when adding a new guard
- The reversal concurrent count logic is only as good as the typed `open_positions` view
  passed in by scan_cycle. If the gate call site stops hydrating broker-held reversal
  identity or stops appending same-cycle reversal passes, the cap becomes inaccurate again
- Check 2 (`high_confidence_override`) short-circuits the entire ml_confidence function
  and marks the result as passing, but this does NOT mean checks 3–10 are skipped — they
  all still run. The comment in the code says "skip check" but means "skip the threshold
  comparison, not the other checks"
