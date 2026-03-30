# Trading Bot 2026 — Exact Whale / Reversal / Options Decision Flow

## Scope
This document describes the exact end-to-end scan-cycle decision flow, based on:
- `engine/scan_cycle.py`
- `engine/whale_engine.py`
- `strategy/whale_filter.py`

It distinguishes:
- market-level reversal logic
- per-ticker directional logic
- normal whale filter
- reversal whale confirmation
- portfolio / options execution checks

---

## 1. Top-level scan-cycle flow

### 1.1 Candidate discovery
The scan cycle:
- runs scanner discovery
- loads DB watchlist tickers
- merges both lists into a unique candidate universe

**Decision**
- If no candidates exist, the cycle ends.

### 1.2 Informational whale alerts
If enabled, the scan cycle may send:
- unusual trade alerts
- unusual index volume alerts

**Important**
- These alerts do not directly approve or reject trades.
- They are informational only.

### 1.3 Broad market regime classification
The scan cycle:
- loads SPY daily bars
- computes technical features
- classifies regime using `regime_classifier.classify(...)`

**Purpose**
- establish broad environment used later by macro and sizing logic

---

## 2. Market-level reversal decision flow

This happens once per scan cycle, before per-ticker signals are built.

### 2.1 Run direction assessment
In options mode, with reversal enabled, the scan cycle calls:
- `DirectionEngine(...).assess()`

This returns a market-level direction decision object with fields such as:
- `bias`
- `is_reversal`
- `reversal_info`
- `vix_level`

**Decision**
- If `is_reversal == False`, no reversal whale review is needed.
- If `is_reversal == True`, reversal whale review may run next.

### 2.2 Run whale reversal confirmation
If reversal is active and reversal whale confirmation is enabled:
- `whale_engine.assess_reversal(_direction_decision)` is called

The scan cycle records:
- `reversal_whale_verdict`
- `reversal_whale_reason`
- `reversal_whale_confidence`
- optional telemetry context

Possible whale reversal verdicts:
- `veto`
- `confirm`
- `neutral`

---

## 3. Exact whale reversal decision tree

### 3.1 Fetch reversal context
`whale_engine.fetch_reversal_context()` gathers market-wide context concurrently:
- `market_tide`
- `spy_tide`
- `qqq_tide`
- `spx_greek`
- `spy_greek`
- `qqq_greek`
- `spx_strike`
- `spy_strike`
- optional `spy_stock_volume`
- optional `qqq_stock_volume`

It builds metadata:
- `failed_sources`
- `missing_core_sources`
- `available_sources`

### 3.2 Early exits and optional sources

#### Core sources (any absence triggers early exit)
`evaluate_reversal(decision, context)` returns `neutral/incomplete_reversal_whale_data` immediately if:
- decision is missing or not reversal
- no context exists
- failed sources exist
- missing core sources exist

Core sources:
- `market_tide`
- `spy_tide`
- `qqq_tide`
- `spx_greek`
- `spy_greek`
- `spx_strike`
- `spy_strike`

**Output reasons**
- `not_reversal`
- `no_reversal_whale_data`
- `incomplete_reversal_whale_data`

#### Optional sources (absence does NOT trigger early exit)
`qqq_greek` is an optional source. If it is absent or empty:
- `_meta.missing_optional_sources` is populated for telemetry
- A log line is emitted at INFO level (not WARNING or ERROR)
- Vote counting proceeds normally without it
- The overall verdict is unaffected by its absence alone

This prevents an empty `qqq_greek` API response (which is common on quiet QQQ days)
from silencing an otherwise complete reversal signal.

#### Confidence semantics
`_reversal_confidence()` returns:
- `None` when `reversal_confidence_enabled` is False (disabled)
- A float in [0.0, 1.0] when enabled

`WhaleReversalResult.confidence` is typed `float | None`.
Callers must handle `None` — it means "disabled", not "zero confidence".
Telemetry showing `confidence=None` means the feature was turned off, not that the
signal was weak. This avoids misreading disabled confidence as a weak signal.

#### Tide consensus rule change
`_classify_tide_direction()` uses a non-mixed consensus rule:
- Mixed bars in the sampled window are treated as noise and excluded from the consensus check.
- If all non-mixed bars agree on a single direction, that direction is returned.
- If non-mixed bars disagree, or if no non-mixed bars exist, returns `"mixed"`.

This replaces the prior "first-bar anchor" pattern where a leading `mixed` bar
from a balanced early session would return `"mixed"` immediately, silencing a
strong directional signal in the later bars of the window.

### 3.3 Directional classification
If context is complete enough, the whale engine classifies:

#### Tide direction
For:
- `market_tide`
- `spy_tide`
- `qqq_tide`

using `_classify_tide_direction(...)` into:
- bullish
- bearish
- mixed

#### Greek exposure direction
For:
- `spx_greek`
- `spy_greek`
- `qqq_greek`

using `_classify_greek_exposure_direction(...)` into:
- gamma direction
- charm direction

#### Spot wall direction
For:
- `spx_wall`
- `spy_wall`

using `_classify_spot_wall_direction(...)` into:
- gamma direction
- charm direction

#### Optional stock-volume direction
For:
- `spy_stock_volume`
- `qqq_stock_volume`

using `_classify_stock_volume_signal(...)` into:
- bullish
- bearish
- mixed

### 3.4 Vote counting
The whale engine counts:
- supportive tides
- contradictory tides
- supportive gamma
- contradictory gamma
- supportive charm
- contradictory charm
- supportive stock volume
- contradictory stock volume

Then it converts these into category-level hits:
- tides category
- gamma category
- charm category
- optional stock-volume category

Producing:
- `supportive_category_hits`
- `contradictory_category_hits`
- `supportive_total_votes`
- `contradictory_total_votes`

### 3.5 Strictness-mode verdict rules

#### Strict mode
- veto if contradictory category hits >= 3
- confirm if supportive category hits >= 3 and contradiction remains tightly constrained

#### Balanced mode
- veto if contradictory category hits >= 3
- confirm if supportive category hits >= 2 and contradiction remains constrained

#### Loose mode
- veto if contradictory tides meet threshold and contradictory category hits >= 2
- confirm if supportive category hits >= 2 and contradiction remains constrained

**Final outputs**
- `veto / uw_reversal_contradiction`
- `confirm / uw_reversal_confirmation`
- `neutral / uw_reversal_neutral`

---

## 4. Exact effect of reversal verdict inside scan cycle

### 4.1 If verdict = veto
The scan cycle calls:
- `whale_engine.neutralize_reversal_decision(...)`

**Important**
- This does **not** block the trade.
- It only cancels the market-level reversal override.

### 4.2 If verdict = confirm
The market-level reversal remains active.

### 4.3 If verdict = neutral
No explicit neutralization occurs in scan cycle.
If `_direction_decision.is_reversal` still remains true, reversal mode stays active.

---

## 5. Per-ticker directional decision flow

### 5.1 Readiness checks
For each candidate ticker, the scan cycle:
- validates instrument existence
- loads daily bars
- rejects warming or unavailable names

### 5.2 Minervini directional thesis
The scan cycle runs:
- `check_stage2(...)`
- `check_stage4(...)`

In options mode:
- if neither passes, skip ticker
- if Stage 2 passes, bullish thesis
- if Stage 4 passes, bearish thesis

### 5.3 Final option type assignment
In options mode:

#### If reversal mode is still active
- `CALL` if market reversal bias is bullish
- `PUT` if market reversal bias is bearish
- `_is_reversal_trade = True`

#### Else
- Stage 2 -> normal `CALL`
- Stage 4 -> normal `PUT`
- `_is_reversal_trade = False`

**Key implication**
- A reversal verdict of `veto` cancels reversal mode and pushes the ticker back into normal Minervini-derived direction.
- A trade is not blocked simply because reversal was vetoed.

---

## 6. Pre-signal filters before formal gate

### 6.1 HTF bias check
Runs only for:
- options mode
- non-reversal trades

Checks:
- price relative to SMA-50
- records alignment or misalignment
- misalignment does not block, but later penalizes size

**Reversal trades bypass this alignment requirement.**

### 6.2 Freshness gate
The scan cycle always computes freshness telemetry, but:

#### Non-reversal trades
- freshness failure blocks the ticker

#### Reversal trades
- freshness does not block
- telemetry is still recorded

**Important**
- reversal trades deliberately bypass freshness as a blocking gate

---

## 7. Signal construction
The scan cycle constructs a `Signal` containing:
- direction
- thesis direction
- option type
- reversal flags
- reversal type/strength
- reversal whale fields
- freshness metadata
- HTF bias data
- HV20
- session-regime metadata

---

## 8. Signal gate flow

### 8.1 Build live portfolio state
The scan cycle:
- loads broker positions
- normalizes them into underlying-level portfolio state
- in options mode, enriches positions with option Greek exposure where possible

### 8.2 Gate-time option preflight
For each options signal:
- fetch live option quote
- capture quote telemetry
- build normalized 1-contract option exposure
- pass that into signal gate as early portfolio-risk screening input

### 8.3 Signal gate evaluation
The scan cycle calls:
- `signal_gate.evaluate(...)`

The gate checks include:
- Minervini
- ML confidence
- confirmations
- RR ratio
- edge threshold
- portfolio risk
- kill switch
- drawdown
- reversal constraints
- PDT

**Decision**
- pass -> continue
- fail -> stop ticker here

---

## 9. Approval flow

### 9.1 Mechanical approval path
Checks:
- underlying quality
- tradable live option quote exists
- IV not too expensive vs HV20
- contract spread / OI / volume
- mechanical conviction is assigned

### 9.2 AI approval path
Checks:
- enrichment
- AI verdict
- conviction threshold
- recommendation approval label

**Decision**
- approve -> continue
- reject -> stop ticker

---

## 10. Macro filter
Approved trades are passed into:
- `macro_filter.check(...)`

**Decision**
- allowed -> continue
- blocked -> stop ticker

Macro filter happens **before** normal per-ticker whale filtering.

---

## 11. Per-ticker whale filter flow

After macro, the scan cycle calls:
- `_apply_whale_filter_to_macro_passed(...)`
- which calls `whale_engine.evaluate_signal(signal, enrichment)`

### 11.1 Reversal bypass
If `signal.fingerprint["is_reversal_trade"]` is true:
- return allow = true
- reason = `reversal_bypass`

**Meaning**
- reversal trades skip the normal per-ticker whale filter entirely

### 11.2 Non-reversal path
If not reversal:
- extract whale data from enrichment
- if missing / invalid -> allow with `no_whale_data`
- else run `evaluate_whale_filter(...)`

---

## 12. Exact normal whale filter decision tree

From `strategy/whale_filter.py`:

### 12.1 Weak flow
If `npp_zscore < 0.8`:
- block with `weak_flow`

### 12.2 Opening-flow validation
Checks native opening indicators first:
- `all_opening_trades`
- `vol_greater_oi`
- `size_greater_oi`
- `volume_oi_ratio > 1.2`

Fallback:
- `volume > open_interest * 1.2`

If not opening:
- block with `likely_closing_flow`

### 12.3 Multileg uncertainty
- missing multileg key + high z-score -> `multileg_unknown_high_zscore`
- explicit multileg true -> `multileg_uncertain`

### 12.4 Aggressive side
If not ask-side aggressive flow:
- block with `not_aggressive`

### 12.5 Event-risk flow
If:
- `npp_zscore > 2.5`
- and `flow_structure == "two_sided"`
then:
- block with `event_risk_flow`

### 12.6 Strong contradiction
If strong flow exists and flow direction contradicts the trade:
- `CALL` + bearish whale direction -> `flow_contradiction`
- `PUT` + bullish whale direction -> `flow_contradiction`

### 12.7 Positive boost
If z-score >= 1.0 and whale direction aligns:
- `score_adjust = +5`

### 12.8 Trade score
Trade score is built from:
- base score
- z-score
- one-sided flow bonus
- directional alignment
- strong-flow alignment bonus

---

## 13. Portfolio construction
Signals surviving macro + whale filtering are sent into:
- `portfolio_constructor.construct(...)`

This is the capital-allocation stage.

---

## 14. Final execution flow

### 14.1 Live option quote
For each allocated options trade:
- fetch live option quote
- fallback to earlier preflight quote if needed
- if no usable quote exists, block trade

### 14.2 Live contract checks
At execution:
- IV vs HV20 checked again
- pre-execute hook may veto
- if blocked, trade dies

### 14.3 Exact sizing
If reversal trade:
- use `reversal_position_size_multiplier`

If normal trade:
- use normal options multiplier

Additional multipliers:
- regime
- HTF bias penalty
- whale paper-size boost
- VIX penalty
- confirmation-timing penalty
- session-regime multiplier

### 14.4 Premium-cap and headroom checks
Checks:
- max premium
- premium headroom
- trim contracts if required
- block if still too large

### 14.5 EV veto
Compute option economics and veto if poor:
- `ev_veto_reason = _veto_reason_for_option_economics(...)`

### 14.6 Exact-size portfolio risk
Rebuild exact exposure at final contract count and run:
- `portfolio_risk.check_new_entry(...)`

### 14.7 Execution
If all checks pass:
- send `ExecutionIntent`
- record fills
- register stops/pyramids
- update same-cycle option exposure state

---

## Executive conclusions

### 1. `veto` semantics
`veto` does **not** block the trade.
It blocks the **reversal override** and pushes the ticker back into normal Minervini-derived logic.

### 2. `confirm` semantics
`confirm` keeps reversal mode active, which changes:
- option type source
- freshness handling
- HTF handling
- normal whale filter behavior
- size multiplier path

### 3. Normal vs reversal trade differences
Normal trades:
- use Minervini direction
- can be blocked by freshness
- go through normal whale filter
- use normal size multiplier

Reversal trades:
- use market-level reversal direction
- bypass freshness as blocker
- bypass normal whale filter
- use reversal size multiplier
