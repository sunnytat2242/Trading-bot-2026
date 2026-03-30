# Module Doc: `engine/whale_engine.py`

> **Last updated**: 2026-03-30
> **Lines**: 1,193
> **Entry point**: module-level singleton `whale_engine = WhaleEngine()` (line 1193)

---

## Important: This module contains five independent subflows

`whale_engine.py` is NOT a single filter. It contains five distinct behaviors that happen
at different points in the scan cycle and have different callers, inputs, and effects:

1. **Normal per-ticker whale filter** — blocks/allows individual post-macro signals
2. **Reversal confirmation** — session-level market-wide whale vote on the reversal direction
3. **Whale trade alerts** — informational unusual-flow alerts for index and watchlist tickers
4. **Index volume alerts** — informational SPY/QQQ/IWM/DIA volume surge alerts
5. **Paper size boost** — multiplier applied at execution time for high-score confirmed flow

Each subflow has its own enable flag in settings. They do not share runtime state.

---

## 1. Purpose

`WhaleEngine` is the runtime orchestrator for all optional Unusual Whales data behavior.
It acts as a facade between `scan_cycle.py` and the underlying Unusual Whales API client
(`services/unusual_whales_client.py`) and filter logic (`strategy/whale_filter.py`).

A single master switch (`settings.whale_engine.enabled`) gates the entire class.
Callers check `should_run_filter()`, `should_run_reversal_confirmation()`, etc. before
invoking any subflow — the class does not self-guard internally on most methods.

`whale_engine.py` does NOT own the filter logic for individual signals. It delegates
the actual allow/block decision to `strategy/whale_filter.py`. What it owns is:
- the reversal bypass shortcut
- reversal market-context aggregation and verdict
- alert scoring and formatting
- size boost multiplier calculation
- the neutralize helper that clears a reversal decision

---

## 2. Inputs

### Per-ticker subflow inputs
| Input | Type | Source |
|-------|------|--------|
| `signal` | `Signal` (or any object with `.fingerprint.is_reversal_trade`) | Built in scan_cycle Step 3 |
| `enrichment` | `dict` or `None` | Fetched via `fetch_enrichment(ticker)` → `unusual_whales.get_whale_data` |

### Reversal confirmation inputs
| Input | Type | Source |
|-------|------|--------|
| `decision` | `DirectionDecision` | `DirectionEngine.assess()` result |
| `context` | `dict` from `fetch_reversal_context` | 8 parallel Unusual Whales API calls |

**Reversal context sources fetched in parallel** (line ~233–284):
- `market_tide` — 5-min market-wide premium flow intervals
- `spy_tide` — 5-min SPY ETF premium flow intervals
- `qqq_tide` — 5-min QQQ ETF premium flow intervals
- `spx_greek` — SPX aggregate Greek exposure (gamma, charm)
- `spy_greek` — SPY aggregate Greek exposure (gamma, charm)
- `qqq_greek` — QQQ aggregate Greek exposure (**optional source**)
- `spx_strike` — SPX spot exposures by strike (gamma_oi, charm_oi)
- `spy_strike` — SPY spot exposures by strike (gamma_oi, charm_oi)
- `spy_stock_volume` — SPY 1-min OHLC bars (only if `reversal_stock_volume_enabled`)
- `qqq_stock_volume` — QQQ 1-min OHLC bars (only if `reversal_stock_volume_enabled`)

**Core sources** (any missing → verdict = "incomplete_reversal_whale_data"):
`market_tide`, `spy_tide`, `qqq_tide`, `spx_greek`, `spy_greek`, `spx_strike`, `spy_strike`

**Optional sources** (absent → logged warning, not blocking):
`qqq_greek`

### Trade alert inputs
- `watchlist_tickers` — list of ticker strings passed by caller (scan_cycle)
- `settings.whale_engine.alert_flow_limit`, `alert_min_total_premium`, `alert_min_score`

### Index volume alert inputs
- No external inputs — fetches SPY/QQQ/IWM/DIA 1-min OHLC internally
- `settings.whale_engine.index_volume_alert_*` thresholds

### Paper size boost inputs
- `ticker` — string
- `is_reversal_trade` — bool
- `whale_trade_score` — int (from the `WhaleFilterResult.trade_score` stored in fingerprint)

---

## 3. Outputs

### Per-ticker whale filter
`evaluate_signal(signal, enrichment) -> WhaleFilterResult`

```python
@dataclass
class WhaleFilterResult:
    allow: bool        # True = signal proceeds; False = signal blocked
    reason: str        # e.g. "flow_ok", "flow_contradiction", "reversal_bypass", "no_whale_data"
    score_adjust: int  # +5 when flow aligned and npp_zscore >= 1.0, else 0
    trade_score: int   # 0–100 composite score used for paper size boost
```

### Reversal confirmation
`assess_reversal(decision) -> WhaleReversalResult`
`evaluate_reversal(decision, context) -> WhaleReversalResult`

```python
@dataclass
class WhaleReversalResult:
    verdict: str              # "confirm", "veto", or "neutral"
    reason: str               # e.g. "uw_reversal_confirmation", "incomplete_reversal_whale_data"
    confidence: float | None  # 0.0–1.0 or None if confidence disabled
    context: dict             # full telemetry: votes, strictness_mode, failed_sources, ...
```

### Reversal neutralization
`neutralize_reversal_decision(decision, reason) -> DirectionDecision | None`

Returns a **new** `DirectionDecision` with `bias=NEUTRAL`, `confidence=0.5`,
`reversal_info=None`. All other fields from the original decision are preserved.

### Alerts
`collect_unusual_trade_alerts(...) -> list[WhaleTradeAlert]`
`collect_unusual_index_volume_alerts(...) -> list[WhaleIndexVolumeAlert]`

Both return dataclasses with a formatted `message` (HTML, for Telegram) and an `alert_type`
slug. Lists are sorted descending: trade alerts by `(score, total_premium)`, index volume
alerts by `(volume_ratio, recent_volume)`.

### Size boost multiplier
`resolve_paper_size_boost_multiplier(ticker, is_reversal_trade, whale_trade_score) -> float`

Returns `>= 1.0`. Returns exactly `1.0` if boost is disabled, is a reversal trade, or ticker
is an index ETF. Otherwise interpolates linearly from 1.0 to `1.0 + aggressiveness`.

### Telemetry/context
The `WhaleReversalResult.context` dict carries:
- `strictness_mode` — the mode used for this verdict
- `supportive_tides`, `contradictory_tides` — raw vote counts
- `supportive_gamma`, `contradictory_gamma`, `supportive_charm`, `contradictory_charm`
- `supportive_stock_volume`, `contradictory_stock_volume`
- `supportive_category_hits`, `contradictory_category_hits` — the aggregated category score
- `supportive_total_votes`, `contradictory_total_votes` — sum across all raw votes
- `failed_sources`, `missing_core_sources` — audit trail for data quality

---

## 4. Internal Subflows

### 4.1 Normal per-ticker whale evaluation

**Entry**: `evaluate_signal(signal, enrichment)` (line 731, synchronous)

```
is_reversal_trade flag set?
  YES → return WhaleFilterResult(allow=True, reason="reversal_bypass")  [immediate return]
  NO  → extract_whale_data(enrichment)
           ↓ whale_data is None?
           → return WhaleFilterResult(allow=True, reason="no_whale_data")  [from whale_filter.py]
           ↓ whale_data has data
           → evaluate_whale_filter(signal, whale_data, ...)  [strategy/whale_filter.py]
           → return WhaleFilterResult with allow, reason, score_adjust, trade_score
```

`extract_whale_data` (line 710) resolves the enrichment dict in two ways:
- If `enrichment["whale_data"]` is a nested dict → use that
- Otherwise: look for whale field names directly in the top-level enrichment dict

This method's only purpose is to normalize the dict shape before passing to `whale_filter.py`.

### 4.2 Reversal confirmation

**Entry**: `assess_reversal(decision, market_date)` (line 1155, async)

This is a **session-level** subflow, not per-ticker. It runs once per cycle before the
ticker loop if `_direction_decision.is_reversal` is True.

```
should_run_reversal_confirmation()? NO → return neutral("whale_reversal_disabled")
fetch_reversal_context(market_date)
    → 8–10 parallel API calls (return_exceptions=True)
    → exceptions demoted to [] (treated as "missing source")
    → builds _meta with failed_sources, missing_core_sources, missing_optional_sources
    → returns None if ALL sources are empty
evaluate_reversal(decision, context)
    → decision is None or not is_reversal? → neutral("not_reversal")
    → context is None? → neutral("no_reversal_whale_data")
    → any failed_sources OR missing_core_sources? → neutral("incomplete_reversal_whale_data")
    → classify each source into "bullish" / "bearish" / "mixed"
    → count supportive_category_hits / contradictory_category_hits
    → apply strictness rules
    → return WhaleReversalResult(verdict, reason, confidence, context)
```

**Classifier details**:

`_classify_tide_direction(rows)`:
- Takes the last `reversal_required_tide_samples` rows
- Each row: if `abs(net_premium) / total < min_directional_share` → "mixed"
- Consensus rule: if ALL non-mixed bars agree → that direction. One contradictory bar → "mixed".
- Avoids "first-bar anchor": a leading mixed bar does not count against a later consensus.

`_classify_greek_exposure_direction(rows)`:
- Uses `rows[-1]` for current value; uses `rows[-5:]` for significance threshold
- Direction is "mixed" if `abs(current_value) < significance_ratio × median(last5_abs_values)`
- Separately classifies `gamma` and `charm`

`_classify_spot_wall_direction(rows, underlying_price)`:
- Filters to strikes within `reversal_spot_wall_distance_pct` of underlying_price
- Sums `call_gamma_oi + put_gamma_oi` and `call_charm_oi + put_charm_oi` across nearest rows
- **Note**: as of 2026-03-30, `underlying_price` is passed as `None` in `evaluate_reversal`
  (TODOs at lines 968, 971). Proximity filtering is therefore inactive; all strike rows are used.

`_classify_stock_volume_signal(rows, ...)`:
- Groups rows by `(date, session_code)` bucket; picks latest bucket with enough rows
- Computes `recent_volume / (baseline_volume_per_bar × len(recent_window))`
- Direction is "bullish"/"bearish" only if ratio ≥ min_ratio AND abs(price_change) ≥ min_move_pct
- Otherwise → "mixed"

**Strictness mode rules** (from `settings.whale_engine.reversal_strictness_mode`):

| Mode | Veto threshold | Confirm threshold |
|------|---------------|-------------------|
| `strict` | contradictory_category_hits ≥ 3 | supportive ≥ 3 AND contradictory_tides < min_votes AND contradictory_gamma = 0 AND contradictory_charm = 0 |
| `balanced` | contradictory_category_hits ≥ 3 | supportive ≥ 2 AND contradictory_tides < min_votes AND contradictory_gamma = 0 |
| `loose` (default) | contradictory_tides ≥ min_votes AND contradictory_category_hits ≥ 2 | supportive ≥ 2 AND contradictory_tides < min_votes AND contradictory_gamma ≤ 1 |

If neither `should_veto` nor `should_confirm` is True → verdict is "neutral".

### 4.3 Whale trade alerts

**Entry**: `collect_unusual_trade_alerts(watchlist_tickers)` (line 618, async)

```
should_run_trade_alerts()? NO → return []
build targets: INDEX_ALERT_TICKERS ∪ watchlist_tickers (filtered by enable flags)
get_flow_alerts(limit=global_limit, min_premium=min_premium)
for each ticker in targets:
    pick representative row = max(rows by total_premium)
    score via _score_unusual_trade_alert(representative)
    if total_premium >= min_premium AND score >= min_score:
        append WhaleTradeAlert
return sorted descending by (score, total_premium)
```

**Alert scoring** (`_score_unusual_trade_alert`, line 378):
| Condition | Score change |
|-----------|-------------|
| Base | +20 |
| Premium ratio bonus | +0 to +25 (`min(25, round((premium/min_premium - 1) × 10))`) |
| Opening signal | +20 |
| Side = ask | +15 |
| Side = mid | +5 |
| volume_oi_ratio ≥ 2.0 | +15 |
| volume_oi_ratio ≥ 1.2 | +10 |
| Directional (not "mixed") | +10 |
| Typed (call or put) | +5 |
| Is multileg | **-25** |

Score is clamped `[0, 100]`.

Representative selection: one row per ticker (the row with max `total_premium`). Multiple
prints for the same ticker do NOT accumulate — only the largest is scored.

### 4.4 Index volume alerts

**Entry**: `collect_unusual_index_volume_alerts(market_date)` (line 548, async)

```
should_run_index_volume_alerts()? NO → return []
fetch 1-min OHLC for SPY, QQQ, IWM, DIA in parallel
for each ticker:
    _classify_stock_volume_signal(rows, ...)
    if direction == "mixed" OR recent_volume < min_total_volume → skip
    else: append WhaleIndexVolumeAlert
return sorted descending by (volume_ratio, recent_volume)
```

This subflow is purely informational. It does not gate any trade. Its output is returned
to the caller (`scan_cycle.py`) for Telegram dispatch.

### 4.5 Paper size boost

**Entry**: `resolve_paper_size_boost_multiplier(ticker, is_reversal_trade, whale_trade_score)` (line 747, synchronous)

```
should_apply_paper_size_boost()? NO → 1.0
is_reversal_trade? YES → 1.0
ticker is INDEX_ETF or SPX? YES → 1.0
whale_trade_score < min_score? YES → 1.0
score_ratio = (whale_trade_score - min_score) / (100 - min_score)
return round(1.0 + score_ratio × aggressiveness, 4)
```

Only applies in paper mode (`settings.is_paper`). Index ETFs and reversals are excluded.
The multiplier is applied in `scan_cycle.py` by folding it into `_mode_mult` before calling
`calculate_position_size`.

---

## 5. Decisions It Owns

### Reversal bypass shortcut
`evaluate_signal` returns `WhaleFilterResult(allow=True, reason="reversal_bypass", score_adjust=0)`
when `signal.fingerprint["is_reversal_trade"]` is True. The bypass happens before any data
is fetched or evaluated. Reversal signals never go through `evaluate_whale_filter`.

### `neutralize_reversal_decision`
This is a factory method that creates a **new** `DirectionDecision` from the vetoed one:
- `bias` → `MarketBias.NEUTRAL`
- `confidence` → `0.5`
- `reversal_info` → `None`
- `reasons` → original reasons + veto reason string
- All other fields (`intraday_conflict`, `structural_bias`, `vix_level`) preserved

Scan cycle calls this when `WhaleReversalResult.verdict == "veto"`. The decision to call it
belongs to `scan_cycle.py`, not `whale_engine.py`.

### Verdict thresholds (veto / confirm / neutral)
The three-way verdict is determined entirely inside `evaluate_reversal`. The caller receives
only the `WhaleReversalResult` — it does not participate in the classification. Strictness
mode, minimum vote counts, and gamma tolerance are read from settings.

### Trade score and size boost behavior
`trade_score` (from `whale_filter.py`) feeds into `resolve_paper_size_boost_multiplier`.
The paper boost is a one-way amplifier — it can only increase size, never decrease it.
Index ETFs and reversals are unconditionally excluded from the boost (hardcoded, not config).

### Alert scoring behavior
The multileg penalty (-25) is the single largest swing in the alert score formula. A
multileg print with max premium and opening signal scores `20 + 25 + 20 - 25 = 40` —
still above the default min_score threshold. Multileg discounts but does not eliminate.

### Tide consensus rule
`_classify_tide_direction` uses "all non-mixed bars must agree" semantics. A single
directional bar surrounded by mixed bars does NOT form a consensus — it returns "mixed".
But a single contradictory bar among directional bars ALSO returns "mixed". The rule
prevents false confidence from a single data point in either direction.

---

## 6. What It Does NOT Own

### `strategy/whale_filter.py`
The actual per-ticker allow/block logic lives entirely in `whale_filter.py`:
- `npp_zscore` gate (minimum threshold for flow significance)
- Opening/closing signal classification (`infer_opening_signal`)
- Flow direction vs trade direction contradiction check
- `_compute_trade_score` formula (the source of `WhaleFilterResult.trade_score`)
- `score_adjust` calculation (+5 for aligned strong flow)

`whale_engine.py` calls `evaluate_whale_filter` as a black box. It does not re-implement
or shadow any of those rules.

### `scan_cycle.py` owns:
- **When** to call each subflow (guarded by `should_run_filter()`, etc.)
- **Whether** to call `neutralize_reversal_decision` (based on verdict == "veto")
- **Where** in the pipeline each subflow is invoked (alerts early, filter post-macro, boost at execution)
- Writing whale results into `sig.fingerprint` (5 keys per signal)
- Sending `WhaleTradeAlert.message` and `WhaleIndexVolumeAlert.message` via `telegram_alerter`
- The `whale_size_boost_multiplier` fingerprint key that feeds the size cascade
- Deciding whether to drop blocked signals from the post-macro list

---

## 7. Upstream Callers

All production callers are in `engine/scan_cycle.py`. Each subflow is invoked at a
different point in the cycle:

| Subflow | Method | When in scan cycle |
|---------|--------|--------------------|
| Trade alerts | `collect_unusual_trade_alerts` | Early — before Minervini screening (Step 1) |
| Index volume alerts | `collect_unusual_index_volume_alerts` | Early — before Minervini screening |
| Reversal confirmation | `assess_reversal` | Direction assessment phase (before ticker loop) |
| Reversal neutralization | `neutralize_reversal_decision` | Immediately after `assess_reversal` if veto |
| Per-ticker filter | `evaluate_signal` | Step 8b — after macro filter, via `_apply_whale_filter_to_macro_passed` |
| Paper size boost | `resolve_paper_size_boost_multiplier` | Step 10 — inside execution loop, before `calculate_position_size` |
| Enable checks | `should_run_filter`, `reversal_telemetry_enabled`, etc. | Various gate checks throughout |

Test callers:
- `tests/unit/test_behavior_lock_whale_iv.py` — tests `evaluate_signal`, `evaluate_reversal`,
  and `neutralize_reversal_decision` in isolation
- `tests/unit/test_whale_engine.py` — broader coverage of all public methods

---

## 8. Downstream Effects

### Per-ticker filter (`evaluate_signal`)
- `allow=False` → signal dropped from post-macro list in `_apply_whale_filter_to_macro_passed`
- `score_adjust` written to `sig.fingerprint["whale_score_adjust"]`
- `trade_score` written to `sig.fingerprint["whale_trade_score"]`
- `whale_size_boost_multiplier` computed by `scan_cycle.py` from trade_score via
  `resolve_paper_size_boost_multiplier` and folded into `_mode_mult` in the size cascade
- `whale_filter_reason` written to fingerprint for postmortem analysis

### Reversal confirmation (`assess_reversal`)
- `verdict="veto"` → scan_cycle calls `neutralize_reversal_decision` → `_direction_decision`
  is replaced with a neutral decision → `is_reversal` becomes False → no ticker in the
  cycle is classified as a reversal trade → all reversal-specific logic (size discount,
  bypass flags, etc.) is skipped
- `verdict="confirm"` or `"neutral"` → reversal proceeds; the result is stored in
  `_reversal_whale_result` and later written to fingerprint for ALL ticker signals in the cycle
- `verdict` and `confidence` telemetry written to `scan_summary["reversal_whale_verdict"]`
  and `scan_summary["reversal_whale_confidence"]`

### Alerts
- Returned lists are dispatched via `telegram_alerter.send_message` by `scan_cycle.py`
- Purely informational — they do not gate or size any trade

### Paper size boost
- A return value > 1.0 increases `_mode_mult` in the execution loop
- `scan_cycle.py` logs `"whale paper size boost ×%.2f"` when boost > 1.0
- The boost is NOT applied to reversal trades or index ETFs regardless of their flow score

---

## 9. Risk Notes

### Spot wall proximity filter is inactive
`_classify_spot_wall_direction` accepts `underlying_price` for proximity filtering, but
`evaluate_reversal` passes `None` at both call sites (lines 968, 971 — both have `# TODO`
comments). Without a live price, ALL strike rows are summed, not just the nearest. This
means the "spot wall" signal is a full-chain aggregate rather than a near-the-money signal.
The TODO is explicit but unfixed.

### Tide consensus is sensitive to a single contradictory bar
"All non-mixed bars must agree" means one unexpected 5-min bucket flips the reading to
"mixed". In volatile open sessions, a brief directional spike early in the window silences
what is otherwise a clear consensus. There is no weighting by recency within the sample
window.

### Empty source is treated as missing source
In `fetch_reversal_context`, exceptions in `asyncio.gather` are caught and converted to `[]`.
But an API call that succeeds but returns an empty list is also treated as `missing_core_source`
(line ~307: `not isinstance(context.get(name), list) or not context.get(name)`). A valid
endpoint that temporarily returns no data produces the same "incomplete_reversal_whale_data"
verdict as a network error.

### Confidence uses 3 as the denominator with 4 possible categories
`_reversal_confidence` returns `min(dominant_hits / 3.0, 1.0)`. With 4 categories (tides,
gamma, charm, stock_volume), `confidence=1.0` is reached at 3 category hits — the maximum
score of 4 also yields 1.0. The denominator does not reflect the actual maximum. When
`should_use_reversal_stock_volume()` is False, max is 3 categories and the formula is
consistent; when enabled, max is 4 but `confidence=1.0` at 3 either way.

### Stock volume category is conditionally present
The 4th category (`stock_volume`) is included in `supportive_category_hits` and
`contradictory_category_hits` only when `should_use_reversal_stock_volume()` is True.
If disabled, the max possible score is 3/4 categories. The strictness thresholds
(`supportive ≥ 2`, `supportive ≥ 3`) are calibrated assuming up to 4 categories, but
the thresholds are not dynamically adjusted for the enabled category count.

### Paper size boost multiplier is uncapped
`1.0 + score_ratio × aggressiveness`. With `aggressiveness=3.0` (plausible config) and
`whale_trade_score=100`, the multiplier reaches `4.0`. There is no upper bound enforced
in this method. The position size cascade in `scan_cycle.py` does not independently cap
the whale boost component.

### Alert representative selection ignores flow recency
One row per ticker, chosen by max `total_premium`. A large overnight print or early-morning
print could dominate over more recent smaller prints from the current session. No time-window
filter is applied before the representative selection.

### Reversal strictness mode read twice with normalization interleaved
In `evaluate_reversal` (line 928), `strictness_mode` is read directly from settings and
then validated: `if strictness_mode not in {"loose", "balanced", "strict"}: strictness_mode = self.reversal_strictness_mode()`.
This means invalid config values fall back via `reversal_strictness_mode()`, but the
`details` dict at line 1091 writes `settings.whale_engine.reversal_strictness_mode` (the
raw value), not the normalized value. The telemetry may show an invalid/empty string if
the config is misconfigured.

---

## 10. Candidate Cleanup Notes

### `_coerce_float`, `_normalize_text`, `_coerce_bool` duplicated in `whale_filter.py`
All three utilities are implemented identically in both modules (compare lines 73–108 here
vs lines 17–50 in `whale_filter.py`). They are not shared from a common utility module.
Any future divergence between the two copies is a latent bug — for example, if `_coerce_float`
adds special-case handling in one file but not the other, different code paths produce
different parsing results for the same raw API data.

### Trade alert scoring and filter trade scoring are structurally similar but distinct
`_score_unusual_trade_alert` (line 378, this file) and `_compute_trade_score` (in
`whale_filter.py`) both start with `score = 20` and both add for premium, opening signal,
and side. They serve different purposes (alert prioritization vs position sizing signal)
but their structural similarity makes them easy to confuse during maintenance. They are
NOT the same number — `_score_unusual_trade_alert` produces the alert's Telegram score;
`_compute_trade_score` produces `WhaleFilterResult.trade_score` that drives the paper size
boost.

### Two separate async entry points for reversal data and evaluation
`assess_reversal` (async, fetches + evaluates) and `evaluate_reversal` (sync, pure evaluation
given pre-fetched context) follow a clean split. But the naming is inconsistent with the
per-ticker subflow, where `fetch_enrichment` (async) and `evaluate_signal` (sync) handle
the same separation. The reversal pair uses `assess_`/`evaluate_`; the per-ticker pair uses
`fetch_`/`evaluate_`. Consistent naming would make the pattern more recognizable.

### `collect_unusual_trade_alerts` and `collect_unusual_index_volume_alerts` are fully independent
They share no state, no API calls, and no output format. They happen to live in the same
class and follow the same `should_run_*` guard pattern. These could be extracted to a
lightweight `WhaleAlertCollector` if the class grows further, to keep alert logic separate
from filter and reversal logic.

### `fetch_reversal_context` converts all exceptions to empty lists silently
The `return_exceptions=True` in `asyncio.gather` (line 283) combined with the list
comprehension `if isinstance(value, list) else []` (line 299) means a thrown exception is
silently demoted to an empty source. The `_meta.failed_sources` audit trail captures the
names, but the log message is not emitted at this layer — only `evaluate_reversal` logs
at INFO when it encounters `missing_core_sources`. A network failure during `fetch_reversal_context`
produces the same external behavior as "API returned empty results."
