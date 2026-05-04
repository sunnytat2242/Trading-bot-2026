# Trading Bot Pipeline Architecture Analysis

**Date:** 2026-04-27  
**Scope:** Full options scan cycle — logic correctness, gating interactions, unintended consequences  
**Files analysed:** `engine/scan_cycle.py`, `engines/options/scanning.py`, `engines/options/direction.py`, `engines/options/exits.py`, `engines/options/models.py`, `strategy/signal_gate.py`, `strategy/minervini_filter.py`, `risk/kill_switch.py`, `risk/position_sizer.py`

---

## CRITICAL FINDINGS SUMMARY

Three issues warrant immediate attention before any other remediation.

**Issue A (smoking gun — negative expectancy driver).** The reversal override forces direction at the market level across all tickers, Minervini is skipped for reversal trades, and no downstream gate validates per-stock structural contradiction. A confirmed Stage 4 stock can enter a CALL with zero sanity check. This is the most likely mechanical explanation for the observed loss skew: +42.3% wins when the macro reversal genuinely lands, but systematic losses from trades that should never have been entered. Fix this first.

**Issue G (survival risk).** Kill switch P&L resets to 0.0 on restart, with up to a 30-second gap before the broker poll fires. A restart after a -4% session can accept new positions with no breach detection. This is not a P&L calibration issue — it is an account-survival issue. It is also cheap to fix. It should jump the queue ahead of everything except Issue A.

**Issues F and M (funnel collapse reinterpretation).** Prior analysis of the 7,348 → 405 → 4 funnel concluded "aggressive filtering, not over-filtering." Issues F and M partially reverse that read. An empty features dict from <200 bars silently produces a `confirming_indicators (have: [])` gate block, and an AI API outage is indistinguishable from a genuine AI rejection in the log stream. Some portion of funnel collapse may be data/infra failure rather than gate logic correctly rejecting signals. The funnel statistics are not reliable as a measure of gate calibration until both are instrumented.

**Issue C (reframe before fixing).** Using close-against-low for BSE is defensible as a "confirmed breakdown" definition — close-vs-close would just relocate the strictness. The real question is whether the exception chain handling `bse=-1` is calibrated correctly. Do not treat this as a gate logic bug. Audit the exception chain thresholds against backtest outcomes instead.

**Issue A — design intent caveat.** The "Incorrect logic" label assumes per-stock structure should override the macro reversal. Some systems deliberately take macro-reversal trades against single-name structure. Whether this is a bug depends on explicit design intent. That question is worth resolving before the fix is written. What is not defensible regardless of design intent is the absence of any reconciliation step: the Minervini skip combined with no per-stock direction check means the system cannot distinguish a macro-aligned reversal from a structurally contradictory one.

---

## STEP 1: FLOW WALKTHROUGH

The full pipeline runs as a single async scan cycle. Steps correspond to the logged "Step N" labels.

### Step 1 — Market readiness + direction

`DirectionEngine.assess()` (`engines/options/direction.py:16`) fetches SPY/QQQ daily bars (45-day window, 60 bar limit) and live snapshots for SPY, QQQ, VIX. It produces a **single** `DirectionDecision` used for the entire scan cycle. Reversal detection (`_assess_reversal`) fires only when the structural bias conflicts with the intraday tape. This decision is a market-level call that downstream code applies uniformly to all 58 tickers.

### Step 2 — Ticker scan (thesis → freshness)

For each ticker in `snap_prices`:

1. **Local bar load** + readiness check (`_classify_local_readiness`)
2. **Minervini** — `check_stage2` / `check_stage4` on `bar_list` (`engine/scan_cycle.py:5331`)
3. **Thesis source resolution** — if both fail: try UW flow primary → dealer tape → macro momentum; if all fail → `continue` (`engine/scan_cycle.py:5374`)
4. **Direction override** — if `_direction_decision.is_reversal` → override `option_type` for ALL tickers (`engine/scan_cycle.py:5613`)
5. **HTF SMA-50 check** — sets `_htf_bias_aligned` flag; size penalty only, no block (`engine/scan_cycle.py:5696`)
6. **ORB trigger** — optional bypass of freshness; sets `orb_bypass_freshness = True` (`engine/scan_cycle.py:5795`)
7. **Freshness gate** — `_passes_freshness_gate()` (`engine/scan_cycle.py:3458`); blocked unless: clean BSE ≤ max_bars, or continuation exception, or grinding exception, or ORB bypass, or UW flow override, or core intraday structure override
8. **Intraday crash flip** — if Stage 2 CALL blocked by freshness and intraday ≤ -2%: evaluate as PUT via macro momentum (`engine/scan_cycle.py:6231`)
9. **Qualified list** — appended at `engine/scan_cycle.py:6331` with full metadata dict including `bypass_minervini_gate`, `is_reversal_trade`, `htf_bias_aligned`, `freshness_meta`

### Step 3 — Signal building

Qualified candidates are enriched with features and the signal fingerprint is populated. `bars_since_event`, `htf_bias_aligned`, `bypass_minervini_gate`, `is_reversal_trade` are all stored in fingerprint at this step.

### Step 4 — Signal gate

For each signal:

1. **Trade expression block** checked first
2. **Option quote prefetch** — 1-contract normalized `OptionExposure` built (`engine/scan_cycle.py:7005`)
3. **`signal_gate.evaluate()`** (`strategy/signal_gate.py:86`) — 10 checks in order: Minervini (skipped if reversal or bypass), ML confidence, confirming indicators, R/R, edge threshold, portfolio risk (1-contract), kill switch, drawdown, PDT, reversal constraints
4. Passed reversals added immediately to `gate_open_positions` for concurrency cap enforcement (`engine/scan_cycle.py:7047`)

### Steps 5–7 — AI / Mechanical verdict

Signals ranked by `snapshot_volume` then `flow_primary_rank_score` (`engine/scan_cycle.py:7076`). AI evaluates up to `max_calls_per_cycle` (8). Conviction ≥ `min_ai_conviction` required. `ai_unavailable_policy: reject` means no fallback — no AI = no trade.

### Step 8 — Macro filter + Whale filter

`macro_filter.check()` with current regime, VIX, AI recommendation, and features (`engine/scan_cycle.py:7700`). VIX regime gates (CRISIS, HIGH_VOL) apply here. Whale filter is additive, disabled by default.

### Step 9 — Portfolio construction

`portfolio_constructor.construct()` — allocations with signal-level sizing budgets.

### Step 10 — Execution

Final contract selection with live option quote, IV/HV re-check, exact contract count position-sizing (reads `htf_bias_aligned` penalty at `engine/scan_cycle.py:8061`), and order submission.

---

## STEP 2: ROOT CAUSE MAPPING

### Issue A — Reversal direction override applies to ALL tickers irrespective of per-stock structure

**Location:** `engine/scan_cycle.py:5613–5641`

```python
if _direction_decision is not None and _direction_decision.is_reversal:
    option_type = (
        OptionType.CALL if _direction_decision.bias == MarketBias.BULLISH else OptionType.PUT
    )
    _is_reversal_trade = True
```

`_direction_decision` is computed once from SPY/QQQ data. When a reversal fires (e.g., SPY bounce), every ticker that survives the Minervini check — including S4-only stocks (bearish structure) — gets its `option_type` overridden to CALL. Their individual chart structure is irrelevant. Because signal_gate skips Minervini for reversal trades (`is_reversal_trade = True`), this structural contradiction is never validated downstream.

**Observed behavior:** A ticker that passed only S4 (inverted MA stack, price below all MAs) enters a CALL reversal trade. The stock-level chart is structurally bearish. The macro reversal thesis and the per-stock thesis are contradictory with no reconciliation.

---

### Issue B — Reversal concurrency cap is enforced in scan order, not conviction order

**Location:** `strategy/signal_gate.py:517–523`, `engine/scan_cycle.py:7044–7047`

The `max_reversal = 1` cap is evaluated sequentially as each signal passes the gate. The first reversal to pass is appended to `gate_open_positions`. The second reversal sees 1 already open and is blocked. But the ranking by volume/flow score happens at `engine/scan_cycle.py:7076` — **after** gate evaluation. The highest-conviction reversal is not guaranteed to be the one that passes; it depends on ticker scan order from `snap_prices.items()`.

**Observed behavior:** Lower-conviction reversal trades can block higher-conviction ones if they appear earlier in the scan order.

---

### Issue C — Freshness BSE uses CLOSE vs LOW-derived `prior_low20`; exception chain calibration is the real question

**Location:** `engine/scan_cycle.py:3509–3543`

```python
prior_low20 = min(lows[-21:-1])   # daily bar LOWS
bse = next((i for i, c in enumerate(reversed(closes)) if c <= prior_low20), -1)  # CLOSES
```

The 20-day level is derived from bar LOWS, but the "did we break" check uses CLOSES. A bar that trades below `prior_low20` intraday but closes above it returns `bse = -1`, triggering the "no breakdown found" path.

**Reframe:** Requiring a close-confirmation before counting a breakdown is a defensible design choice — it filters noise and avoids entering on intraday wicks that reverse. Replacing it with close-vs-close would just move the strictness to a different threshold. The primary check is not wrong in principle.

**The actual question is calibration of the exception chain.** When `bse = -1`, the trade is admitted via `put_continuation` (volume ratio ≥ 1.2, intraday ≤ -0.3%, live break ≥ 0.5%), `grinding_put_continuation`, or `rv_bypass`. These thresholds were set by config, not derived from backtest outcomes. Before treating this as a gate logic bug, audit the exception chain win rate against the clean-path win rate. If the exception paths perform similarly, the current structure is correct. If they underperform, the thresholds need tightening — not the primary close-vs-low definition.

---

### Issue D — `intraday_crash_flip` only fires inside the UW flow override failed path

**Location:** `engine/scan_cycle.py:6225–6292`

The crash flip block is inside the `else` branch of `can_use_flow_freshness_override` — specifically under the path where freshness failed AND all UW flow overrides also failed. This means the crash flip only attempts when:

1. Ticker was originally a Stage 2 CALL
2. Freshness gate failed
3. All UW flow overrides also failed

If the UW flow override succeeds (even for a different reason), the crash flip never runs, even though an intraday -2%+ crash in a Stage 2 stock is a valid PUT signal regardless of UW flow status.

**Observed behavior:** A Stage 2 stock with an intraday crash ≥ 2% and active UW flow override (but bullish direction conflict) neither enters as a CALL (freshness failed) nor gets evaluated as a PUT (crash flip path not reached).

---

### Issue E — `ScanFilterEngine._score_underlying_setup` tape block is dead code in the live path

**Location:** `engines/options/scanning.py:628–671`

The live scan cycle imports `compute_hv`, `compute_option_economics_metrics`, `infer_option_setup_type`, and `veto_reason_for_option_economics` from scanning.py but does **not** instantiate or call `ScanFilterEngine`. The tape hard-block logic, `_score_intraday_setup()`, and the full `_score_underlying_setup()` composite score are unreachable from the live options path. The freshness gate's intraday direction check is the only active tape gate.

**Risk:** Any scoring or blocking logic added to `ScanFilterEngine` is invisible in production. Code changes there have no effect on live behavior.

---

### Issue F — Confirming indicator count can silently drop to 0 on feature pipeline miss

**Location:** `strategy/signal_gate.py:270–291`, `engines/options/models.py:213`

`build_signal_from_candidate` uses `candidate.reasons[:3]` as `confirming_indicators`. In the live scan_cycle.py inline signal build, confirming indicators must be explicitly populated from the features dict and freshness metadata. If `compute_technical_features` returns `{}` due to insufficient bars (<200), or if a feature key lookup has a mismatch, the confirming indicators list may have fewer than 2 items, blocking the signal at the gate.

The `volume_surge_ratio`/`volume_surge` aliasing in `features/technical.py:88–90` is a documented prior instance of this class of bug: a key mismatch silently reduced the confirming indicator count without a visible error.

---

### Issue G — Kill switch P&L not restored on restart; account-survival gap on mid-session restart

**Location:** `risk/kill_switch.py:44–48`, `risk/kill_switch.py:169–184`

`load_state()` restores `triggered = True/False` from DB on startup. But `daily_realized_pnl` and `daily_unrealized_pnl` are **not** restored — they start at `0.0`. If the bot restarts mid-session after taking a large loss, the kill switch starts with `kill_switch_pnl = 0.0` and accepts new trades until the first position update event fires and calls `_refresh_pnl_from_account()`.

**Severity: survival risk, not P&L calibration.** A session that has lost 4.9% of equity (just below the 5% daily cap) restarts and immediately accepts new positions. The gap is at most 30 seconds under normal conditions but could be longer if the broker connection is slow to re-establish. The existing `triggered = True` DB restore correctly handles the case where the cap was already breached before restart. The gap is specifically in the window between restart and first broker poll — the cap can be breached *within that window* by a fast-moving existing position updating its unrealized P&L. This is cheap to fix (restore P&L from the DB or broker on startup synchronously before allowing any cycle to run) and should be prioritised immediately after Issue A.

---

## STEP 3: INTERACTION RISKS

### Interaction 1 — Minervini + Reversal override + Signal gate Minervini skip

Flow: ticker passes S4 → reversal fires → `option_type = CALL`, `_is_reversal_trade = True` → signal_gate path: `if not is_reversal and not bypass_minervini: self._check_minervini()` → Minervini SKIPPED (`minervini_skipped (reversal trade)`).

**Result:** A stock in confirmed Stage 4 (bearish structure, price below all MAs, inverted stack) enters a CALL trade with no structural validation. The scanner explicitly qualified it based on S4 but the trade direction is CALL. No gate sees this contradiction.

---

### Interaction 2 — UW flow Minervini override + Freshness gate + Intraday crash flip

When `thesis_source = "uw_flow"` and `bypass_minervini_gate = True` (Minervini failed), the freshness gate still applies unless `enable_flow_override = True` AND strong premium AND intraday confirmation. The crash flip at `engine/scan_cycle.py:6231` only fires when `thesis_source == "minervini"` — so a UW flow thesis that fails freshness cannot benefit from the crash flip even if the stock is crashing. The crash flip is Minervini-thesis-exclusive.

---

### Interaction 3 — Dealer tape freshness bypass + Signal gate Minervini check

Dealer tape sets `bypass_minervini_gate = True` (`engine/scan_cycle.py:5417`) AND bypasses the freshness gate (`engine/scan_cycle.py:5860`). When signal_gate runs, it reads `bypass_minervini_gate` from the fingerprint and routes to the bypass label (`strategy/signal_gate.py:115`). This is the intended path.

**But:** if the fingerprint population step fails to carry `bypass_minervini_gate = True` into the fingerprint dict, the signal_gate will run Minervini on a ticker explicitly selected because Minervini failed. The double-block is silent — the log says `minervini_stage2: price <= 50 MA` without indicating that a Minervini bypass was expected.

---

### Interaction 4 — VIX trend downgrade + Macro filter CRISIS block

VIX trend downgrade (`vix_trend_downgrade_enabled = false` in base config) would downgrade CRISIS → HIGH_VOL when VIX declined ≥5% from peak. The macro filter's CRISIS policy is `block_all`. If the downgrade fires and reduces the regime to HIGH_VOL, trades are allowed at 0.5× size. But when re-enabled during a volatile session, the `_vix_seed_tail` (last 10 daily closes) may have a stale tail if the seed was loaded pre-session — the VIX decline detected at the gate may not reflect current intraday VIX movement.

---

### Interaction 5 — PDT caution mode + ML confidence threshold

`pdt_counter.caution_mode` (1 slot remaining) requires `ml_confidence ≥ 0.80` (`strategy/signal_gate.py:554`). But `ml_confidence` on signals built in the live scan cycle equals `candidate.score` — a blended setup + economics score. The economics blend includes spread, theta, and IV penalties. A legitimate high-conviction setup with a wide spread can score below 0.80, causing it to be blocked as "low confidence" when the real issue is spread width. The error message says `pdt_caution: confidence X% < 80%` — this looks like a model confidence failure but is actually a liquidity penalty.

---

### Interaction 6 — `intraday_crash_flip` + `_htf_bias_aligned` recompute

When the crash flip converts a Stage 2 CALL to a PUT (`engine/scan_cycle.py:6279–6281`):

```python
if _sma50 is not None:
    _cur_price_flip = float(snap.get("last") or bar_list[-1].close)
    _htf_bias_aligned = _cur_price_flip < _sma50
```

If the stock just crashed 2%+ intraday, it may now be below SMA-50, making `_htf_bias_aligned = True` and assigning a neutral (1.0×) size multiplier. This means the crash flip PUT can receive full position sizing immediately after a large intraday move — the scenario where reduced sizing might be more appropriate.

---

## STEP 4: SILENT FAILURE MODES

### SF-1 — HTF SMA-50 misalignment logged at DEBUG only

**Location:** `engine/scan_cycle.py:5710`

```python
logger.debug("  %s: HTF bias misaligned ...")
```

The 20% size penalty is applied silently. In production with INFO-level logging, a PUT entry on a stock above SMA-50 is never flagged in the standard log stream. The only evidence is in the fingerprint `htf_bias_aligned: False` field, readable only via DB query or scan summary JSON.

---

### SF-2 — `bse = -1` silently pushes legitimate setups into exception chains

When `bse = -1`, the code enters the `put_continuation` / `grinding` / `rv_bypass` exception chain. Each exception has its own thresholds. If any exception passes, the trade proceeds with `_fresh = True`. The block reason logged is the specific exception that passed, not "bse=-1 required fallback." Operators see `"put_continuation: rv=1.3x, break=0.6%, intraday=-0.4%"` without knowing that the primary freshness check failed entirely.

---

### SF-3 — Confirming indicator failure message misattributes data failure as signal failure

**Location:** `strategy/signal_gate.py:286–291`

```python
failed.append(
    f"confirming_indicators {count} < {min_required} "
    f"(have: {signal.confirming_indicators})"
)
```

If this list is empty because `compute_technical_features` returned `{}` due to bar history issues, the log shows `(have: [])`. This appears to mean "no signals confirmed the setup" but the real cause is a data quality issue — insufficient bars for indicator warmup.

---

### SF-4 — AI verdict `reject` policy is indistinguishable from "AI said no" in logs

**Location:** `config/settings.base.yaml: ai_verdict.ai_unavailable_policy: reject`

If the Anthropic API is unavailable, all signals that passed the mechanical gate are discarded. The scan cycle returns `"AI did not approve any gated signals."` — identical in the log to "AI reviewed and rejected." There is no distinguishing log line between "API down" and "AI said no." The only observable difference is in the scan summary `approval_mode` field.

---

### SF-5 — Kill switch P&L gap on restart allows new entries despite prior session losses

**Location:** `risk/kill_switch.py:44–48`

```python
self.daily_realized_pnl: float = 0.0
self.daily_unrealized_pnl: float = 0.0
```

On restart, `load_state()` restores `triggered = True/False` from DB, but the P&L accumulators are always initialized to `0.0`. Until the first fill or position update event fires and calls `_refresh_pnl_from_account()`, the kill switch uses zero P&L. During this gap, `is_breached()` returns False regardless of actual session losses.

---

### SF-6 — `ScanFilterEngine` tape block is unreachable; changes there have no production effect

**Location:** `engines/options/scanning.py:628–671`

Since `ScanFilterEngine` is not called in the live path, the entire tape hard-block and `_score_intraday_setup()` are dead code. Any developer who adds tape-confirmation logic to `ScanFilterEngine` expecting it to take effect in production will be silently incorrect.

---

### SF-7 — Crash flip audit trail attributes origin as `macro_momentum`, concealing the S2 crash path

**Location:** `engine/scan_cycle.py:6251–6256`

When the crash flip succeeds, it sets `thesis_source = "macro_momentum"` and `bypass_minervini_gate = True`. At signal_gate, the bypass label fires: `minervini_skipped (macro momentum setup)`. The actual origin — Stage 2 CALL blocked by freshness, UW flow override failed, 2%+ crash detected — is not represented in any log line or fingerprint field.

---

## STEP 5: ISSUE CLASSIFICATION

| ID | Issue | Location | Classification | Severity |
|---|---|---|---|---|
| A | Reversal override applies market direction to per-stock entries without structural validation | `engine/scan_cycle.py:5613` | **Incorrect logic** — no per-stock reconciliation step regardless of design intent | **P1 — negative expectancy driver** |
| G | Kill switch P&L not restored on restart; zero-gap before first broker poll | `risk/kill_switch.py:44–48` | **Missing path** — P&L restore on startup is incomplete | **P1 — account survival risk** |
| F | Confirming indicators can silently drop to 0 on feature pipeline miss | `strategy/signal_gate.py:270`, `engines/options/models.py:213` | **Silent failure mode** — gate message misattributes data failure as signal failure | **P2 — funnel statistics unreliable** |
| M | `ai_unavailable_policy: reject` is indistinguishable from "AI said no" in standard log output | `config/settings.base.yaml` + scan_cycle finalize | **Silent failure mode** — API outage and genuine rejection produce identical cycle outcomes | **P2 — funnel statistics unreliable** |
| E | `ScanFilterEngine._score_underlying_setup` tape block is dead code in live path | `engines/options/scanning.py:628–671` | **Incorrect logic** — code change expectations vs actual execution path mismatch | **P2 — blocks future remediation from taking effect** |
| B | Reversal concurrency cap enforced in scan order, not conviction order | `engine/scan_cycle.py:7044`, `strategy/signal_gate.py:517` | **Unintended interaction** — gate ordering and ranking ordering are decoupled | **P3 — suboptimal selection within reversal budget** |
| D | Intraday crash flip only reachable when UW flow override also fails | `engine/scan_cycle.py:6225–6292` | **Missing path** — crash flip scope should be independent of flow override outcome | **P3 — missed entries on crash + flow conflict** |
| I | PDT caution block message implies ML confidence failure when real cause is spread/economics penalty | `strategy/signal_gate.py:554` | **Incorrect logic** — `ml_confidence` at that point is a composite economics score, not model confidence | **P3 — misleading diagnostics** |
| J | Dealer tape / UW / macro momentum freshness bypass behavior inconsistent across the three paths | `engine/scan_cycle.py:5860` vs `6103` vs macro path | **Unintended interaction** — no unified bypass policy; behavior depends on which path fired | **P3 — operational unpredictability** |
| C | Freshness BSE computed from CLOSES against LOW-derived `prior_low20` | `engine/scan_cycle.py:3509–3543` | **Correct but too strict** — reframe: audit exception chain calibration before changing primary check | **P3 — calibration review, not logic fix** |
| H | HTF SMA-50 misalignment penalty logged at DEBUG only | `engine/scan_cycle.py:5710` | **Silent failure mode** — 20% size penalty invisible in standard log monitoring | **P4 — defer; low operational impact** |
| K | Crash flip POST-bypass fingerprint attributes origin as `macro_momentum`, concealing the S2 crash path | `engine/scan_cycle.py:6251` | **Silent failure mode** — audit trail is misleading | **P4 — defer until nearby code touched** |
| L | `bse = -1` stored in fingerprint is an ambiguous sentinel (means "no event found" but appears as -1 in telemetry) | `engine/scan_cycle.py:3543` | **Correct but too strict** — ambiguous sentinel value in telemetry | **P4 — defer until nearby code touched** |
| N | `ScanFilterEngine` and live scan_cycle maintain parallel tape-check logic with divergent implementations | `engines/options/scanning.py:604–671` vs freshness gate | **Unintended interaction** — two canonical paths exist; only one is live | **P2 — blocks future remediation from taking effect (same as E)** |

---

## STEP 6: REMEDIATION ORDER

Ordered by P&L impact and survivability. Issues H, K, L are explicitly deferred.

### 1. Issue A — Reversal structural validation (P1, fix first)

**What to resolve before coding:** Confirm design intent. If the system is supposed to take macro-reversal trades against single-name structure, the fix is adding a reconciliation step (not removing the override). If per-stock structure is meant to govern direction, the override should be conditional on directional agreement.

**Minimum viable fix regardless of intent:** Add a per-stock direction validation step between the reversal override and the `_is_reversal_trade = True` assignment. At minimum, log a structured warning when `option_type` after override contradicts the Minervini stage that was used to admit the ticker. The Minervini skip in signal_gate should not silently eat the contradiction.

**Location:** `engine/scan_cycle.py:5613`, `strategy/signal_gate.py:113–118`

---

### 2. Issue G — Kill switch P&L gap on restart (P1, fix second)

**Fix:** In the startup sequence (before the first scan cycle is permitted to run), call `_refresh_pnl_from_account()` synchronously and block cycle start until either the broker responds or a configurable timeout elapses. If the timeout elapses without a response, fail closed (treat kill switch as triggered) rather than proceeding with zero P&L.

**Location:** `risk/kill_switch.py:169–184` (extend `load_state()`)

---

### 3. Issue F — Confirming indicator silent failure (P2)

**Fix:** Distinguish feature-pipeline miss from genuine signal absence. When `compute_technical_features` returns `{}`, log at WARNING level with the bar count as the reason. Add a separate check upstream: if `len(bars) < 200`, record the ticker as `data_insufficient` in the scan summary rather than letting it fall through to a gate block with `(have: [])`.

**Location:** `engine/scan_cycle.py` signal-building step, `features/technical.py:37–39`

---

### 4. Issue M — AI unavailable vs AI rejected (P2)

**Fix:** Capture the rejection source. When `ai_unavailable_policy: reject` fires due to an API failure, set `approval_skip_reason = "AI unavailable (API error) — cycle aborted"` and record a distinct `ai_unavailable` counter in `scan_summary`. The cycle finalize and Telegram summary should surface the word "unavailable," not "did not approve."

**Location:** `engine/scan_cycle.py` Steps 5–7, `strategy/ai_verdict.py`

---

### 5. Issue E (+ N) — Dead code in ScanFilterEngine (P2, prerequisite for future fixes)

**Fix:** Either delete `ScanFilterEngine._score_underlying_setup` and `_score_intraday_setup` entirely, or add a module-level docstring noting that the class is not called from the live path and marking it as legacy/test-only. Do the same for the parallel tape-check in `scanning.py:604–671`. Any future gate logic intended to affect live trades must be added to `_passes_freshness_gate()` or the inline scan loop, not to `ScanFilterEngine`.

**Location:** `engines/options/scanning.py:333–808`

---

### Deferred: H, K, L

Touch when adjacent code is being modified. None of these affect P&L or survivability in their current state. Issue C (BSE close-vs-low) should be moved to a calibration task, not a code fix: pull the exception-chain win rate from the trade DB and compare against the clean-path win rate before any threshold changes are made.
