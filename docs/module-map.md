# Module Map — Trading-bot-2026

*Phase 1 architecture inventory. Describes current state; does not prescribe changes.*
*Last updated: 2026-03-30*

---

## 1. Major Modules

### Orchestration

| Module | Lines | Role |
|--------|-------|------|
| `engine/scan_cycle.py` | 3,433 | **Primary orchestrator.** `run_full_scan_cycle()` owns the entire trading pipeline: regime classification → Minervini screening → signal building → mechanical gate → AI gate → macro gate → whale filter → portfolio construction → sizing → execution. The largest single file; contains both inline business logic and orchestration glue. |
| `execution/service.py` | 270 | Execution dispatcher. Receives an `ExecutionIntent`, logs the attempt, routes to `order_manager` by asset class (stock vs. option), and records the result. |

### Signal Generation / Candidate Scanning

| Module | Lines | Role |
|--------|-------|------|
| `engines/options/direction.py` | 448 | **Market bias assessment.** `DirectionEngine.assess()` evaluates SPY/QQQ tape (daily trend + intraday price action) and returns a `DirectionDecision` (BULLISH / BEARISH / NEUTRAL) with optional `ReversalInfo`. Entry point for the reversal detection path. |
| `engines/options/scanning.py` | 808 | **Candidate building.** `ScanFilterEngine.scan()` iterates the watchlist, applies Donchian breakout/breakdown checks, computes 20-day HV, ATR, DTE preference, spread cost, and option economics. Returns ranked `OptionCandidate` objects. |
| `strategy/minervini_filter.py` | ~130 | **Trend template gate.** `check_stage2()` / `check_stage4()` enforce the Minervini MA stack (8/21/50/150/200 SMA), 52-week proximity, and 200-MA slope. No internal imports below `core`. |
| `features/technical.py` | — | Technical feature extraction (RSI, MACD, Bollinger, ATR, ADX, Donchian). Fed into signal fingerprints consumed by the gate and AI layers. |
| `engine/intraday_session_regime.py` | 245 | Intraday session regime snapshot (chop / trending / reversal). Tracks breadth balance and proxy-vs-VWAP. Stored in the signal fingerprint for telemetry and downstream filtering. |

### Reversal Logic

| Module | Lines | Role |
|--------|-------|------|
| `engine/whale_engine.py` | 1,193 | **Whale reversal evaluation.** `evaluate_reversal()` aggregates market tide, ETF tide, Greek exposure, and spot-wall data from Unusual Whales to produce a `WhaleReversalResult` (confirm / veto / neutral). Owns paper-size boost multipliers for whale-confirmed trades. |
| `engines/options/direction.py` | (shared) | Also detects reversal setups inside `assess()`. `DirectionDecision.reversal_info` triggers the reversal-specific paths in scan_cycle and signal_gate. |

### Whale Logic

| Module | Lines | Role |
|--------|-------|------|
| `engine/whale_engine.py` | (shared) | Runtime wrapper for all whale-flow behaviour (filter, reversal, alerts, size boost). Thin adapter over `strategy/whale_filter.py` and `services/unusual_whales_client.py`. |
| `strategy/whale_filter.py` | 301 | **Deterministic whale filter.** Validates a single whale-data row: npp_zscore gate → opening/closing classification → multileg check → flow aggressiveness → contradiction check. Returns `WhaleFilterResult` (allow, reason, score_adjust, trade_score). No async; no external calls. |
| `services/unusual_whales_client.py` | 389 | Unusual Whales API client. Fetches and normalises external flow data into the fields that `whale_filter` expects: `ncp_net`, `npp_zscore`, `uwd_direction`, `flow_structure`, `side`, `is_multileg`, `volume`, `open_interest`. |

### Macro Gating

| Module | Lines | Role |
|--------|-------|------|
| `strategy/macro_filter.py` | 274 | **Market-level hard block.** Rejects trades on CRISIS regime, FOMC day, earnings day, or SPY circuit breaker (>7% drawdown). Size-reduces in HIGH_VOL. Fetches earnings calendar from Finnhub with a 30-minute TTL cache. |

### Signal Gating

| Module | Lines | Role |
|--------|-------|------|
| `strategy/signal_gate.py` | 506 | **Pre-trade mechanical checklist.** 10 sequential checks: Minervini stage, ML confidence, confirming indicators, R/R ratio, edge threshold, portfolio risk, kill switch, drawdown, PDT limit, reversal-specific constraints. Returns `GateResult` with a per-check audit trail. |
| `strategy/ai_verdict.py` | 728 | **AI conviction gate.** Calls Claude API with signal context; parses conviction (0–100), recommendation, and reasoning. Minimum conviction threshold enforced per policy. Blocked if AI unavailable and `ai_unavailable_policy: reject`. |

### Portfolio Risk

| Module | Lines | Role |
|--------|-------|------|
| `risk/portfolio_risk.py` | 581 | **Option-book concentration + correlation.** Checks: duplicate ticker, option Greek exposure caps (delta, gamma, theta, vega, premium), sector limit, EWMA correlation threshold, portfolio beta cap. Aggressive paper mode relaxes all gates except duplicate and Greek caps. |
| `risk/kill_switch.py` | 266 | **Daily loss kill switch.** P&L = realised + min(unrealised, 0). Fires on fills, position updates, and 30-second heartbeat. Blocks all new entries when daily cap is breached. |
| `risk/drawdown_tracker.py` | — | Trailing peak-to-trough drawdown monitor. Feeds the `signal_gate` drawdown check. |
| `risk/pdt_counter.py` | — | Rolling 5-day day-trade counter. Enforces the PDT limit (default: 3 round trips per 5 days). |

### Sizing

| Module | Lines | Role |
|--------|-------|------|
| `risk/position_sizer.py` | 241 | **Formula-driven position sizing.** `contracts = floor(risk_budget / effective_stop_per_contract)`. Risk budget = account × max_risk_pct. Options enter full position at once (`leg="options_entry"`). Pyramid legs for stocks use `entry_1` / `pyramid_2` / `pyramid_3` fractions. |

### Allocation

| Module | Lines | Role |
|--------|-------|------|
| `strategy/portfolio_constructor.py` | 277 | **Final ranking and capital allocation.** Ranks AI-approved, macro-passed, whale-passed signals by composite score `(conviction × expected_return) / (risk_score × execution_cost)`, adjusted by `whale_score_adjust`. Enforces max open positions and held-ticker deduplication. |
| `strategy/options_policy.py` | ~180 | **Mode policy table.** Owns the "aggressive" vs. "stable" options-mode parameters (delta range, DTE range, spread limits, profit ladder exits, time stop, reversal sizing). Consumed by scan_cycle, signal_gate, portfolio_constructor, and order_manager. |
| `strategy/regime_classifier.py` | ~250 | **Regime classification.** Classifies market into TRENDING / MEAN_REVERSION / HIGH_VOL / LOW_VOL / CRISIS / UNKNOWN. Phase 1 uses rules (ADX, Hurst, VIX, SPY returns). Provides a position-size multiplier per regime. |

### Execution

| Module | Lines | Role |
|--------|-------|------|
| `execution/order_manager.py` | 2,533 | **Broker adapter and order routing.** Places entries and exits via Alpaca or IBKR. Handles spread-aware option routing, partial fill management, and urgent risk-reduction exits. |
| `execution/pyramid_manager.py` | 311 | Manages stock pyramid add-legs. Not on the critical options path. |
| `execution/stop_manager.py` | 241 | Manages trailing/hard stop orders at the broker. |
| `execution/fill_tracker.py` | 211 | Listens to broker fill events; writes fills to DB; publishes `FILL_RECEIVED` events. |
| `execution/reconciliation.py` | 691 | Broker-vs-DB position reconciliation at startup and on demand. |

### Telemetry / Support

| Module | Lines | Role |
|--------|-------|------|
| `engine/near_miss.py` | 213 | Records signals that almost passed but were rejected at one gate. Computes forward returns for offline analysis. |
| `engine/mega_cap_override_tracker.py` | 480 | Tracks mega-cap same-bar override events. Logs forward returns for the learning loop. |
| `core/models.py` | ~405 | Shared dataclasses and enums: `Signal`, `Bar`, `OptionQuote`, `RiskState`, etc. Zero internal imports. |
| `core/events.py` | 179 | Async pub/sub event bus. Used for fills, kill-switch, regime changes, signal blocks. |
| `core/clock.py` | 346 | Market calendar and session-boundary utilities. Single source of time truth. |
| `config/settings.py` | ~854 | Layered Pydantic v2 settings. base → paper → settings.yaml → test-overrides. |
| `engines/options/models.py` | ~252 | Shared dataclasses for the options engine layer: `DirectionDecision`, `FilterThresholds`, `OptionCandidate`, `MonitoredPosition`, `ExitDecision`. |
| `engines/options/exits.py` | 82 | `ExitStrategy.decide()` — rule-table for take-profit, stop-loss, time-stop, DTE-aware exits. |

---

## 2. Classification Summary

| Module | Classification |
|--------|---------------|
| `engine/scan_cycle.py` | orchestration |
| `engine/whale_engine.py` | inference, policy |
| `strategy/whale_filter.py` | inference, policy |
| `strategy/signal_gate.py` | policy |
| `strategy/macro_filter.py` | policy |
| `strategy/portfolio_constructor.py` | allocation |
| `strategy/ai_verdict.py` | inference |
| `strategy/minervini_filter.py` | policy |
| `strategy/options_policy.py` | policy |
| `strategy/regime_classifier.py` | inference, policy |
| `engines/options/direction.py` | inference |
| `engines/options/scanning.py` | inference, policy |
| `engines/options/exits.py` | policy |
| `engines/options/models.py` | telemetry / support |
| `risk/portfolio_risk.py` | risk |
| `risk/position_sizer.py` | sizing |
| `risk/kill_switch.py` | risk |
| `risk/drawdown_tracker.py` | risk, telemetry |
| `risk/pdt_counter.py` | risk |
| `execution/service.py` | execution |
| `execution/order_manager.py` | execution |
| `execution/pyramid_manager.py` | execution |
| `execution/stop_manager.py` | execution |
| `execution/fill_tracker.py` | execution, telemetry |
| `execution/reconciliation.py` | execution, telemetry |
| `engine/near_miss.py` | telemetry / support |
| `engine/mega_cap_override_tracker.py` | telemetry / support |
| `engine/intraday_session_regime.py` | inference, telemetry |
| `core/models.py` | telemetry / support |
| `core/events.py` | telemetry / support |
| `core/clock.py` | telemetry / support |
| `config/settings.py` | telemetry / support |
| `services/unusual_whales_client.py` | telemetry / support |
| `features/technical.py` | inference |

---

## 3. Module Interaction Map (Main Scan Cycle)

The following describes the data flow in a single `run_full_scan_cycle()` invocation. Module names are shortened for readability.

```
run_full_scan_cycle()
  │
  ├─① regime_classifier.classify()
  │    Uses: SPY bars, VIX
  │    Produces: Regime (TRENDING / HIGH_VOL / CRISIS / ...)
  │    Publishes: REGIME_CHANGED event → kill_switch, signal_gate, portfolio_constructor
  │
  ├─② DirectionEngine.assess()     [engines/options/direction.py]
  │    Uses: SPY/QQQ daily bars + intraday snapshots
  │    Produces: DirectionDecision (bias, reversal_info, confidence)
  │
  ├─③ Per-ticker candidate loop:
  │    a. minervini_filter.check_stage2/4()
  │       Uses: 252 daily bars
  │       Produces: stage 2 (CALL) or stage 4 (PUT) candidate list
  │
  │    b. ScanFilterEngine.scan()   [engines/options/scanning.py]
  │       Uses: option chain, bars, direction decision
  │       Produces: OptionCandidate list (with HV, economics, score)
  │
  │    c. _passes_freshness_gate()  [inline in scan_cycle.py]
  │       Uses: closes, option_type, reversal flag
  │       Blocks: stale setups (no recent breakout/breakdown bar)
  │
  │    d. compute_technical_features()  [features/technical.py]
  │       Uses: bars
  │       Produces: RSI, MACD, ADX, Donchian → signal fingerprint
  │
  │    e. signal_gate.evaluate()    [strategy/signal_gate.py]
  │       Uses: Signal, RiskState, kill_switch, portfolio_risk, drawdown_tracker, pdt_counter
  │       Checks: Minervini, ML confidence, confirming indicators, R/R,
  │               edge threshold, portfolio risk, kill switch, drawdown,
  │               PDT limit, reversal constraints
  │       Produces: GateResult (pass / fail + per-check audit)
  │
  │    f. ai_verdict.evaluate()     [strategy/ai_verdict.py]
  │       Uses: signal fingerprint, option economics, conviction threshold
  │       Calls: Claude API
  │       Produces: AIVerdictResult (conviction 0–100, recommendation, reasoning)
  │
  ├─④ Post-AI batch processing:
  │    a. macro_filter.check()      [strategy/macro_filter.py]
  │       Uses: regime, VIX, ticker (for earnings lookup via Finnhub)
  │       Blocks: CRISIS, FOMC, earnings day, circuit breaker
  │       Reduces: size in HIGH_VOL
  │
  │    b. _apply_whale_filter_to_macro_passed()  [inline in scan_cycle.py]
  │       Calls: whale_engine.evaluate_signal()  [engine/whale_engine.py]
  │         → evaluate_whale_filter()            [strategy/whale_filter.py]
  │       Produces: whale_filter_allow, whale_filter_reason,
  │                 whale_score_adjust, whale_trade_score,
  │                 whale_size_boost_multiplier in fingerprint
  │
  │    c. whale_engine.assess_reversal()  (reversal trades only)
  │       Calls: unusual_whales_client API (market_tide, greek_exposure, spot_exposures)
  │       Produces: WhaleReversalResult (confirm / veto / neutral)
  │       If veto: neutralize_reversal_decision() clears reversal_info
  │
  ├─⑤ portfolio_constructor.construct()  [strategy/portfolio_constructor.py]
  │    Uses: AI-approved, macro-passed, whale-passed signals + RiskState
  │    Ranks: by composite score (conviction × expected_return)
  │             adjusted by whale_score_adjust
  │    Enforces: max_open_positions, held_ticker deduplication
  │    Produces: ordered AllocationResult list
  │
  ├─⑥ Contract selection + IV/HV gate  [inline in scan_cycle.py]
  │    Calls: fetch_live_option_quote() via broker
  │    Checks: OI, spread, volume; _iv_is_too_expensive() guard
  │    Produces: option_quote attached to signal
  │
  ├─⑦ calculate_position_size()  [risk/position_sizer.py]
  │    Uses: account_value, max_risk_pct, option premium, stop_loss
  │    Leg: "options_entry" for all options (full budget, no pyramid)
  │    Produces: PositionSizeResult (contracts, total_risk)
  │
  ├─⑧ portfolio_risk.check_new_entry()  [risk/portfolio_risk.py]
  │    Final portfolio-level guard: sector, correlation, beta, Greek caps
  │    Produces: PortfolioCheckResult (allowed, reason)
  │
  └─⑨ execution_service.execute()  [execution/service.py]
       Calls: order_manager.place_entry()  [execution/order_manager.py]
       Publishes: FILL_RECEIVED → fill_tracker, kill_switch
```

### Key cross-cutting dependencies

- **`config/settings.py`** — read by almost every module; never written at runtime.
- **`core/models.py`** — `Signal`, `Bar`, `RiskState` flow through all layers.
- **`core/events.py`** — `event_bus` used by `kill_switch`, `regime_classifier`, `fill_tracker`, `signal_gate`.
- **`core/clock.py`** — market session checks called by `scan_cycle`, `signal_gate`, `kill_switch`.
- **`engines/options/models.py`** — `DirectionDecision`, `FilterThresholds` shared between scan_cycle, direction, scanning, and whale_engine.

### Ambiguous / boundary notes

- `scan_cycle.py` contains both **orchestration glue** and **inline business logic** (freshness gate, IV/HV gate, Donchian score, intraday direction check). These are not in separate modules — this is the primary refactor surface.
- `engines/options/scanning.py` overlaps with `scan_cycle.py` in candidate scoring. The exact split of "who owns the setup score" is diffuse; both files apply scoring rules.
- `strategy/portfolio_constructor.py` returns an ordered list but does **not** call `position_sizer` or `portfolio_risk`; those are called by `scan_cycle` after construction. The constructor does allocation ranking only.
- `execution/order_manager.py` (2,533 lines) handles both entry routing and exit routing and is significantly larger than any other execution module. It is the primary execution complexity concentration point.

---

## 4. Documentation Plan — Per-Module Docs to Create

The following per-module documents should be created next (in priority order).

### Tier 1 — Critical path, high complexity

| Doc to create | Module | Reason |
|---------------|--------|--------|
| `docs/modules/scan-cycle.md` | `engine/scan_cycle.py` | 3,433 lines; owns ~8 distinct pipeline stages inline; highest refactor risk |
| `docs/modules/order-manager.md` | `execution/order_manager.py` | 2,533 lines; split between entry routing, exit routing, fill handling |
| `docs/modules/whale-engine.md` | `engine/whale_engine.py` | 1,193 lines; owns reversal + filter + alerts + size boost; behaviour is subtle |

### Tier 2 — Gate logic, directly on signal path

| Doc to create | Module | Reason |
|---------------|--------|--------|
| `docs/modules/signal-gate.md` | `strategy/signal_gate.py` | 10-check pipeline; each check has distinct inputs/outputs that need to be explicit |
| `docs/modules/ai-verdict.md` | `strategy/ai_verdict.py` | AI gate; documents conviction threshold, unavailability policy, prompt structure |
| `docs/modules/scanning.md` | `engines/options/scanning.py` | Candidate scoring rules; overlap with scan_cycle scoring needs to be mapped |
| `docs/modules/direction.md` | `engines/options/direction.py` | Reversal detection logic; feeds every downstream decision about trade direction |

### Tier 3 — Risk and allocation

| Doc to create | Module | Reason |
|---------------|--------|--------|
| `docs/modules/portfolio-risk.md` | `risk/portfolio_risk.py` | Greek caps and aggressive-mode bypass are non-obvious; docs needed before touching |
| `docs/modules/position-sizer.md` | `risk/position_sizer.py` | Pyramid vs. options leg semantics (known bug vector — see `leg="entry_1"` incident) |
| `docs/modules/portfolio-constructor.md` | `strategy/portfolio_constructor.py` | Ranking formula; interaction with `whale_score_adjust` |
| `docs/modules/macro-filter.md` | `strategy/macro_filter.py` | Hard-block rules and size-reduction logic |

### Tier 4 — Support and policy

| Doc to create | Module | Reason |
|---------------|--------|--------|
| `docs/modules/whale-filter.md` | `strategy/whale_filter.py` | Trade-score formula; opening-signal hierarchy; used independently of whale_engine |
| `docs/modules/options-policy.md` | `strategy/options_policy.py` | Mode tables; delta/DTE/spread limits consumed by 6+ modules |
| `docs/modules/exit-rules.md` | `engines/options/exits.py` | Profit ladder and time-stop parameters; referenced in CLAUDE.md but no dedicated doc |
| `docs/modules/kill-switch.md` | `risk/kill_switch.py` | P&L formula and event-driven breach logic |
