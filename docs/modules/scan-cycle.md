# Module Doc: `engine/scan_cycle.py`

> **Last updated**: 2026-03-30 (updated after code changes)
> **Lines**: ~3,796
> **Entry point**: `run_scan_cycle(deps: ScanCycleDependencies) -> None`

---

## 1. Purpose

`scan_cycle.py` is the per-cycle trading loop orchestrator. It executes once per scheduled
scan interval and owns the end-to-end pipeline from candidate discovery through trade
execution. It connects every major subsystem (data, features, filtering, AI, risk, execution)
in a single sequential pass.

It is NOT a library. Nothing imports it. It imports everything else.

---

## 2. Inputs

### Injected via `ScanCycleDependencies` (dataclass, line ~94)

| Dep | Type | Purpose |
|-----|------|---------|
| `ensure_db_ready` | `async () -> bool` | Confirm DB pool is live before starting |
| `enrich_candidate` | `async (ticker, price) -> dict` | Fetch fundamentals, news, sentiment (AI path) |
| `build_risk_state` | `async () -> RiskState` | Load account value, drawdown multipliers, streak |
| `fetch_live_option_quote` | `async (Signal, price) -> OptionQuote \| None` | Select best-fit contract + live quote |
| `logger` | `Logger` | Passed-in logger (allows test capture) |
| `allow_execution` | `bool` | False in off-hours dry-run; skips execution after allocation |
| `pre_execute_signal` | `async (Signal, OptionQuote \| None) -> (bool, str)` | Optional pre-execution hook |

### Global singletons (module-level, created at import time)

- `settings` — Pydantic v2 config; drives every threshold and mode flag
- `execution_broker` — live positions, account equity, scanner results
- `signal_gate` — mechanical quality gate
- `ai_verdict` — Claude API verdict service
- `macro_filter` — VIX + regime macro check
- `whale_engine` — whale flow filter + reversal confirmation
- `portfolio_constructor` — allocation across approved signals
- `portfolio_risk` — Greek exposure limits
- `regime_classifier` — SPY-based intraday regime
- `stop_manager`, `pyramid_manager` — post-fill lifecycle
- `execution_service` — order routing
- `telegram_alerter`, `event_bus` — alerting + observability

### External reads during cycle

- IBKR scanner results (live, via `execution_broker.get_scanner_results`)
- DB watchlist (`instruments` table)
- DB daily bar history (per ticker)
- Live price snapshots (broker API)
- Live portfolio positions (`execution_broker.get_positions`)
- Account equity (`execution_broker.get_account`)
- Live option quotes (via `deps.fetch_live_option_quote`)

---

## 3. Outputs

### Primary output: trade execution

`execution_service.execute(ExecutionIntent(...))` — sends live or paper orders. One call per
allocated trade that clears all gates.

### Secondary outputs

| Output | Where |
|--------|-------|
| `scan_summary` dict (40+ keys) | Logged + published to Telegram via `send_scan_summary` |
| Hard-block audit trail | `scan_summary["hard_blocks"]` list, one entry per blocked signal |
| Telegram alerts | Fills, reversal fills, whale trade alerts |
| Event bus events | `TRADE_EXECUTED`, `AI_VERDICT_APPROVED`, `AI_VERDICT_REJECTED` |
| Stop registrations | `stop_manager.register_stop` per filled trade |
| Pyramid initializations | `pyramid_manager.start_pyramid` per filled trade |
| Signal fingerprint | `sig.fingerprint` dict written to DB via execution service |

### `scan_summary` key families

- **Funnel counts**: `minervini_passed`, `minervini_ambiguous_count`, `signals_built_count`,
  `gate_passed`, `ai_evaluated`, `trades_allocated`, `trades_executed`, `reversal_trades_executed`
- **Freshness telemetry**: `freshness_passed_count`, `freshness_blocked`, `freshness_blocked_count`,
  `freshness_block_reasons` (dict of bucketed reason → count)
- **Source/price pipeline**: `merged_count`, `merged_count_raw`, `symbol_hygiene_filtered_count`,
  `priced_count`, `priced_count_raw`, `price_floor_filtered_count`
- **Block counts**: `freshness_blocked`, `ai_timeouts`, plus per-stage entries in `hard_blocks`
- **Reversal telemetry**: `reversal_whale_verdict`, `reversal_whale_confidence`,
  `reversal_whale_strictness_mode`, `reversal_whale_supportive_tides`, etc.
- **Intraday session regime**: `intraday_session_regime` metadata dict + `size_multiplier_default`
- **Approval mode**: `"mechanical_options"` or `"ai"`
- **Per-stage candidate lists**: `gate_passed`, `gate_blocked`, `ai_approved`, `ai_rejected`,
  `macro_blocked`, `contract_blocked`, `ev_veto_blocked`

---

## 4. Decisions It Owns

These are business-logic choices implemented inline in `scan_cycle.py` — not delegated to
another module.

### 4.1 Reversal direction override
When `direction_decision.is_reversal` is True, the option type is forced from the
market-level bias (`DirectionDecision.bias`), NOT from Minervini Stage 2/4. A Stage 4
ticker gets a CALL if the session is flagged bullish reversal. The ticker's own Minervini
stage only provides the entry pool; direction is overridden entirely.

### 4.1a Symbol hygiene filter (Step 1, after merge)
After merging DB watchlist and scanner results, candidates are normalized (strip/upper)
and filtered through `_filter_live_scan_candidate_tickers` before snapshot scan.
- Deduplicates the merged list
- Removes tickers that fail `_is_live_scan_warmup_eligible_ticker`: must match
  `[A-Z]{1,5}(?:\.[A-Z])?` and not end in `R`, `U`, or `W` (rights/units/warrants)
- Only active in options mode (`settings.trade_mode == "options"`)
- Filtered count tracked in `scan_summary["symbol_hygiene_filtered_count"]`

### 4.1b Price floor filter (Step 1, after snapshot scan)
After fetching live snapshots, tickers whose last price is below `options_policy.min_underlying_price`
are filtered out before the readiness pass via `_filter_snapshot_prices_by_min_price`.
- Floor resolved from `_resolve_live_scan_snapshot_price_floor()` (falls back to $10.0 if no policy)
- Filtered count tracked in `scan_summary["price_floor_filtered_count"]`; raw count in `priced_count_raw`

### 4.2 Freshness gate (`_passes_freshness_gate`)
Blocks options entries where the underlying has drifted into Stage 2/4 without a recent
price catalyst (close at/beyond the 20-day high or low within the last N bars).
- Stocks: N = 4 bars. Index ETFs (SPY/QQQ/IWM/DIA/VTI/VOO): N = 2 bars.
- Reversal trades bypass entirely.
- Computed for all options candidates; only blocks non-reversal trades.
- Telemetry fields (`bars_since_event`, `prior_level`, `entry_intraday_chg`) always written
  to fingerprint regardless of pass/fail.

**PUT continuation exception** (new): if no close at/below the 20-day low within the
N-bar window, the gate still passes when ALL three live conditions hold:
1. `live_break_distance >= put_continuation_break_distance_min` (default 1.0%) — price still materially through the breakdown level
2. `volume_ratio >= put_continuation_volume_ratio_min` (default 1.2×) — time-adjusted RV still elevated
3. `intraday_chg <= -first_bar_put_intraday_follow_through_min` (default −0.75%) — live follow-through confirmed

Meta key `put_continuation_exception_used` written to fingerprint on this path.

**CALL strong-break exception** (new): for first-bar CALL entries, a second pass condition
exists alongside the classic high-RV exception:
- Classic: `volume_ratio > 3.0× AND break_distance > 0.5%`
- Strong-break: `break_distance >= 1.9% AND volume_ratio >= 0.4×`

Strong-break exception allows low-RV entries when the breakout magnitude is extreme.
Meta key `call_first_bar_relaxed_exception_used` written to fingerprint when this path fires.

Freshness block telemetry now bucketed: `_record_freshness_block` normalises the reason
string to its prefix (e.g., `"late_after_breakdown"`) and accumulates counts in
`scan_summary["freshness_block_reasons"]` for the Telegram summary.

### 4.2a Macro size multiplier wiring
After `macro_filter.check()` passes, the `size_multiplier` from `MacroFilterResult`
(1.0 normally, 0.5 in HIGH_VOL) is written to `signal.fingerprint["macro_size_multiplier"]`.
`portfolio_constructor` reads this value when computing each allocation's risk budget,
so the HIGH_VOL size reduction now flows through to the dollar risk budget used by the
position sizer. Previously the multiplier was computed by macro_filter but not applied
to the allocation budget.

### 4.3 HTF SMA-50 bias check (lines ~2033–2060)
Computes whether live price is on the "correct" side of the 50-day SMA for the option type.
Misalignment is NOT a hard block — it applies a `settings.sizing_cascade.htf_bias_penalty`
multiplier to position size. Written to fingerprint as `htf_bias_aligned`.

### 4.4 IV/HV expensiveness gate (`_iv_is_too_expensive`, line ~671)
Rejects contracts where `option_quote.implied_vol > hv_20 * 1.5` (threshold from
`FilterThresholds().max_iv_over_hv`). Bypassed when `hv_20 == 0`.
Enforced in **two places**: the mechanical-approval preflight path (Step 5) and the
execution path (Step 10). Both must be kept in sync.

### 4.5 Approval mode selection (line ~2424)
`_use_mechanical_paper_aggressive_approval(options_policy)` switches between:
- **`mechanical_options`**: AI advisory disabled; underlying quality + option quote
  sufficiency replace AI verdict. Used when `options_mode == "aggressive"` in paper mode.
- **`ai`**: Full Claude API evaluation with enrichment (fundamentals, news, sentiment).

### 4.6 Candidate ranking for approval queue (line ~2417)
Gate-passed signals are sorted by `snapshot_volume` descending before entering the
approval step. This determines which signals get evaluated first under any concurrency
or budget limit.

### 4.7 Size cascade (Step 10)
The final contract count uses `risk_budget_override=alloc.allocated_risk_budget` — the
dollar budget pre-computed by `portfolio_constructor`, which already incorporates
`effective_size_multiplier × macro_size_multiplier`. The sizer then applies additional
multipliers on top:

```
risk_budget   = alloc.allocated_risk_budget          # from portfolio_constructor
              = account_value × max_risk_pct × effective_size_multiplier × macro_size_multiplier

contracts     = floor(risk_budget / (effective_stop × 100) × combined_multiplier)

combined_multiplier = regime_multiplier              # SPY regime (regime_classifier)
    × mode_multiplier                                # options mode or reversal discount
    × htf_bias_penalty                               # SMA-50 alignment (not a hard block)
    × whale_size_boost                               # whale flow boost (1.0 if none)
    × vix_multiplier                                 # penalizes high-VIX entries
    × confirmation_multiplier                        # penalizes bar-0/bar-1 entries
    × session_regime_multiplier                      # intraday session overlay
```

`streak_multiplier` and `drawdown_multiplier` are passed as `1.0` — those components
are already embedded in `alloc.allocated_risk_budget` and must NOT be re-applied here.

`leg="options_entry"` is still hard-coded in the `calculate_position_size` call as a
guard against the pyramid default trap. When `risk_budget_override` is active, the leg
parameter has no effect on the budget (override bypasses pyramid allocation), but it
remains set for defensive correctness.

### 4.8 Premium headroom enforcement (lines ~3174–3237)
Tracks cumulative option premium committed during the cycle (`cycle_option_premium_reserved`).
New trades are trimmed (not blocked outright) if proposed premium exceeds remaining headroom.
A trade is skipped only if headroom cannot support even 1 contract.

### 4.9 Step 10 portfolio risk re-check (lines ~3280–3315)
The signal gate (Step 4) uses a normalized 1-contract exposure for Greek limits.
Step 10 repeats the same `portfolio_risk.check_new_entry` with the exact planned contract
count and includes any same-cycle fills in the portfolio snapshot. This is the binding
check; Step 4 is a cheap early screen.

### 4.9a Step 4 reversal concurrency view
The signal gate's reversal cap is fed by a separate typed `open_positions` view:
- broker-held positions come from `_build_live_portfolio_state(...)`
- broker-held reversal identity is hydrated from `trades.status='open' AND is_reversal_trade=TRUE`
  because the broker payload itself does not reliably carry reversal metadata
- after a reversal signal passes Step 4, scan-cycle appends a lightweight typed
  `OpenPosition` placeholder to the gate view so later candidates in the same cycle
  see that accepted reversal immediately

This gate-only view is intentionally separate from the Step 10 exact-size Greek snapshot.
It exists only to make `reversal_max_concurrent` accurate across restarts and within a
single scan cycle.

### 4.10 Whale trade alert timing
Unusual Whales alerts are sent early in the cycle (before Minervini screening), not after
execution. This is intentional — the alerts are informational about market activity, not
trade confirmations.

---

## 5. What It Does NOT Own

These decisions are delegated — scan_cycle calls the result, does not implement the logic:

| Decision | Delegated to |
|----------|-------------|
| Minervini Stage 2/4 classification | `strategy/minervini_filter.py` |
| Signal quality checks (R/R, regime, sector limits, Greek limits at 1-contract) | `strategy/signal_gate.py` |
| AI trade verdict (conviction score, recommendation) | `engine/ai_verdict.py` |
| Macro regime block (VIX, regime label) | `engine/macro_filter.py` |
| Individual signal whale flow evaluation | `engine/whale_engine.py` → `strategy/whale_filter.py` |
| Session-level reversal whale confirmation | `engine/whale_engine.py.evaluate_reversal` |
| Portfolio allocation (which signals and budget split) | `engine/portfolio_constructor.py` |
| Order routing, fills, DB trade record | `execution/order_manager.py` |
| Position sizing math | `risk/position_sizer.py` |
| Portfolio Greek limit math | `risk/kill_switch.py` (PortfolioRisk) |
| Direction detection (reversal vs trend, bias, strength) | `engines/options/direction.py` |
| Intraday session regime classification | `engines/options/scanning.py` (classify_intraday_session_regime) |
| Bar feature computation (RSI, MACD, ATR, etc.) | `features/technical.py` |
| Stop loss level math | `engine/stop_manager.py` |
| Pyramid plan initialization | `engine/pyramid_manager.py` |
| Option contract economics (theta/delta ratio, EV veto threshold) | `_compute_option_economics_metrics` + `_veto_reason_for_option_economics` (helpers in scan_cycle, but threshold values come from `engines/options/models.py`) |

---

## 6. Upstream Callers

Only one production caller:

- **`scripts/run_paper.py`** — constructs `ScanCycleDependencies` and calls
  `run_scan_cycle(deps)` on a schedule (typically every N minutes during market hours).

Test callers:
- Unit and integration tests that inject mock `ScanCycleDependencies`.

No other module imports or calls `run_scan_cycle`.

---

## 7. Downstream Dependencies

Direct module imports and calls (first-degree):

```
engine/scan_cycle.py
  ├── config/settings.py                  (settings singleton)
  ├── config/instruments.py               (INDEX_ETF_TICKERS via models.py)
  ├── core/models.py                      (Signal, Direction, OptionType, Regime, ...)
  ├── core/events.py                      (event_bus, EventType)
  ├── core/clock.py                       (market_clock.now_et)
  ├── engines/options/models.py           (FilterThresholds, DirectionDecision, INDEX_ETF_TICKERS)
  ├── engines/options/direction.py        (DirectionEngine.assess)
  ├── engines/options/scanning.py         (classify_intraday_session_regime,
  │                                        resolve_intraday_session_regime_size_multiplier,
  │                                        _score_underlying_setup via scanning helpers)
  ├── strategy/signal_gate.py             (signal_gate.evaluate)
  ├── strategy/minervini_filter.py        (minervini_filter.check_stage2/4)
  ├── engine/whale_engine.py              (whale_engine.evaluate_signal,
  │                                        whale_engine.evaluate_reversal,
  │                                        whale_engine.should_run_filter,
  │                                        whale_engine.reversal_telemetry_enabled)
  ├── engine/ai_verdict.py                (ai_verdict.evaluate)
  ├── engine/macro_filter.py              (macro_filter.check)
  ├── engine/portfolio_constructor.py     (portfolio_constructor.construct)
  ├── engine/stop_manager.py              (stop_manager.register_stop, get_stop)
  ├── engine/pyramid_manager.py           (pyramid_manager.start_pyramid)
  ├── risk/position_sizer.py              (calculate_position_size, max_premium_check)
  ├── risk/kill_switch.py                 (portfolio_risk.check_new_entry, update_positions)
  ├── execution/order_manager.py          (execution_service.execute)
  ├── features/technical.py              (feature extraction helpers)
  ├── data/market.py                      (regime_classifier)
  └── monitoring/db_queries.py            (finalize_cycle, send_scan_summary)
```

---

## 8. Risk Notes

### Two IV/HV check locations — keep in sync
`_iv_is_too_expensive(quote_iv, hv_20)` is a named helper (extracted in current code) called
in both the mechanical-approval preflight (Step 5) and the execution path (Step 10).
The helper centralises the `hv_20 > 0 and quote_iv > hv_20 * _MAX_IV_OVER_HV` guard. If
the call sites are removed asymmetrically, one path will silently stop enforcing the check.

### Signal gate uses 1-contract normalization; Step 10 uses actual count
The signal gate (Step 4) intentionally uses `contracts=1` to avoid over-blocking. Step 10
is the binding check. If Step 10 is removed or skipped, the Greek exposure limits become
unenforceable for multi-contract positions. The comment at line ~3280 documents this intent.

### `leg="options_entry"` must never be changed
Changing to `"entry_1"` silently halves the position budget. This killed a META PUT trade
on a $92k account (2026-03-26 incident). The only safe value for options is `"options_entry"`.

### Premium headroom is cycle-scoped, not session-scoped
`cycle_option_premium_reserved` accumulates only within a single cycle call. If the process
restarts mid-session, already-live premium from earlier cycles is read from
`execution_broker.get_positions` via `current_live_option_premium`. There is a window where
a crash-and-restart could double-count if the broker position fetch lags.

### Reversal bypass scope
Reversal trades bypass the freshness gate and the individual ticker whale filter. They do
NOT bypass: Minervini screening (to get into the candidate pool), signal gate, AI/mechanical
approval, macro filter, IV/HV gate, size cascade, premium cap, portfolio risk (Step 10).
The session-level reversal whale confirmation runs before the ticker loop and can veto
all reversal trades via `neutralize_reversal_decision`.

### Mechanical approval path has no AI cost but weaker signal validation
In `mechanical_options` mode, `ai_verdict.evaluate` is never called. The underlying quality
check (`_passes_mechanical_underlying_quality`) replaces it with a simpler conviction score
built from confirming indicators, OI, and volume. Edge cases that a language model would
flag (earnings in 2 days, recent management change, etc.) are invisible in this path.

### `scan_summary` schema is consumed downstream
`send_scan_summary` and Telegram templates depend on specific key names in `scan_summary`.
Renaming or removing keys breaks the briefing output without raising an exception at the
source — the rendering simply silently omits the field.

### Off-hours dry-run exits before execution
When `deps.allow_execution` is False, the cycle runs through portfolio construction but
exits before Step 10. This is the correct behavior for testing the pipeline off-hours.
However, option quotes fetched during Step 4 and Step 5 may be stale or synthetic in this
mode — dry-run output is indicative, not executable.

---

## 9. Candidate Cleanup Notes

These are observed structural issues — not bugs, but areas where the module has grown
beyond a clean orchestration role.

### Mixed orchestration and inline business logic
The freshness gate (`_passes_freshness_gate`), IV/HV check, HTF bias check, size cascade,
premium headroom math, and EV veto are all implemented inline or as private module-level
functions in `scan_cycle.py`. They are testable only by calling the full async cycle or
extracting them separately. `_iv_is_too_expensive`, `_filter_live_scan_candidate_tickers`,
`_filter_snapshot_prices_by_min_price`, `_record_freshness_block`, and
`_format_reversal_status_line` are all examples of the extract-to-pure-function pattern
applied in recent changes.

### Step numbering is non-contiguous
Steps are labeled 1–10 in log messages but Steps 6 and 7 do not exist as labeled blocks —
macro filter is labeled "Step 8" immediately after AI approval ("Step 5"). This makes
grep/log correlation confusing during incident review.

### Mechanical vs AI approval paths share ~80% logic
Both paths iterate the same `ranked_for_selection` list, both check underlying quality and
IV/HV, both build `ai_approved`, both log to the same `scan_summary` keys. They differ only
in how `verdict` is produced. Unifying the two paths behind a common verdict interface would
reduce duplication and make future changes apply to both modes automatically.

### Candidate ranking by snapshot volume only
`ranked_for_selection` is sorted by `snapshot_volume` descending. This is a single proxy
for liquidity/interest. A composite rank (volume + OI + setup strength) would select
better candidates for the AI budget cap without changing the filter logic.

### `_apply_whale_filter_to_macro_passed` tuple contract
This module-level helper takes a list of 5-tuples `(sig, verdict, enrichment, macro_mult,
option_quote)` and returns the same structure. This coupling to the internal tuple layout
means any change to the tuple shape (e.g., adding a new field) requires updating both the
caller and the helper. A named container (dataclass) would make the interface explicit.

### `_resolve_live_vix_value` called multiple times per signal
Called during feature computation, signal construction, AI context building, and the size
cascade — four separate call sites per signal, each with the same inputs. Caching the value
per signal at construction time would eliminate the redundant calls.
