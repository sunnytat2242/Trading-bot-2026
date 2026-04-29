# HMC Admission Lane — Implementation Plan (2026-04-28)

Companion to `hmc_admission_lane_implementation_rules_2026-04-28.md`. Plan is in execution order. Every phase has a checkpoint; do not advance with red tests.

## Phase 1 — Research (read-only)

**Goal:** Confirm assumed integration points and existing scaffolding.

Files to read end-to-end before any edit:

- `engine/scan_cycle.py` — confirm `_passes_freshness_gate` shape; locate insertion point between standard continuation reject and `late_after_breakout` terminal reject for both CALL (≈line 4015) and PUT (≈line 3680) paths.
- `config/settings.py` — confirm Pydantic settings root and pattern used by adjacent gate configs (e.g. `FreshnessGateConfig`).
- `config/settings.base.yaml` — confirm existing `high_momentum_continuation_*` keys (lines 529–542). **Decision after Phase 1 read: REUSE existing keys.** They already live in `FreshnessGateConfig` with sensible defaults (enabled=False, max_bars=10, vol_min=8.0, extreme_vol_min=25.0, retrace_tolerance=0.03, adverse_intraday_tolerance=0.003, min_adv20=50M). New lane-behavior keys are added under the same `high_momentum_continuation_*` prefix to match repo style.
- `engines/options/models.py` — confirm `INDEX_ETF_TICKERS` constant location.
- `learning/high_momentum_validation.py` — confirm prior research signal definitions and reuse where possible.
- `engine/early_momentum.py` and `scripts/enrich_early_sector_shadow.py` — match the shadow-CSV pattern (header schema, append idempotency).
- `tests/unit/test_scan_cycle_early_sector_shadow.py` — match the integration-test pattern.

**Checkpoint:** Confirm or update the plan's file paths and line numbers. If insertion point differs, revise plan before Phase 3.

## Phase 2 — Design (no code edits, only design notes inline in the plan if changes)

### 2.1 Settings model

**Reuse** existing `high_momentum_continuation_*` keys in `FreshnessGateConfig` (settings.py lines 1039–1059). **Add** these new keys under the same prefix:

```python
# In FreshnessGateConfig (config/settings.py):
high_momentum_continuation_shadow_mode: bool = True                      # I10
high_momentum_continuation_size_multiplier: float = Field(default=0.5, gt=0.0, le=1.0)  # I7
high_momentum_continuation_max_concurrent: int = Field(default=2, ge=0, le=10)          # I8
high_momentum_continuation_max_per_session: int = Field(default=3, ge=0, le=20)         # I8
high_momentum_continuation_intraday_alignment_min: float = Field(default=0.001, ge=0.0, le=0.10)  # I3
high_momentum_continuation_live_break_distance_floor: float = Field(default=-0.05, ge=-1.0, le=0.0)  # I3
high_momentum_continuation_telemetry_path: str = "logs/hmc_shadow.csv"   # I11
```

Reuse mapping (existing key → invariant):
- `high_momentum_continuation_enabled` → I1, I2
- `high_momentum_continuation_max_bars_since_event` (10) → I9
- `high_momentum_continuation_volume_ratio_min` (8.0) → Tier-1 threshold
- `high_momentum_continuation_extreme_volume_ratio_min` (25.0) → Tier-2 threshold
- `high_momentum_continuation_min_adv20` (50M) → liquidity gate

The five existing keys not reused for admission decisions (`high_vol_chop_only`, `lookback_bars`, `break_distance_min`, `same_bar_break_distance_min`, `recent_retrace_tolerance`, `adverse_intraday_tolerance`, `cumulative_move_min`, `last_bar_move_min`) were defined for the original research-only validation and remain available for that lane. The admission lane consults `recent_retrace_tolerance` and `adverse_intraday_tolerance` for the intraday-alignment check; the others are not currently consumed.

### 2.2 Evaluator API

New module `engine/hmc_evaluator.py`:

```python
@dataclass(frozen=True)
class HMCDecision:
    admit: bool
    tier: Literal["tier1", "tier2"] | None
    reason: str
    telemetry: dict[str, Any]

class HMCEvaluator:
    def __init__(self, cfg: HMCConfig, *, clock=market_clock): ...

    def evaluate(
        self,
        *,
        ticker: str,
        option_type: OptionType,
        bars: list[Bar],
        snap: dict,
        near_miss_context: dict,
        market_regime: Regime | None,
        session_regime_label: str | None,
        is_reversal_trade: bool,
        open_hmc_count: int,
        session_hmc_count: int,
    ) -> HMCDecision: ...
```

Internally:

1. **Disabled short-circuit (I1, I2):** if `not cfg.enabled` → return `HMCDecision(False, None, "hmc_disabled", {})`.
2. **Reversal exclusion (I5):** if `is_reversal_trade` → reject `hmc_rejected_reversal_excluded`.
3. **Concurrency caps (I8):** check counts; reject if exceeded.
4. **Context check (I12):** required keys present; else `hmc_rejected_insufficient_context`.
5. **Stale ceiling (I9):** `bars_since_event > cfg.max_bars_since_event` → reject.
6. **Tier qualification (I3, I4):** compute tier from RV, intraday, break distance, HV20; index ETFs require tier-2.
7. **Shadow mode (I10):** if qualified but `cfg.shadow_mode=True` → return `admit=False, tier=tier, reason="hmc_shadow_admit_<tier>"` (telemetry recorded; live admit suppressed).
8. **Live admit:** `admit=True, tier=tier, reason="hmc_admit_<tier>"`.
9. **Telemetry (I11):** every path returns a populated `telemetry` dict; the call site writes to CSV.

### 2.3 Integration point

In `engine/scan_cycle.py::_passes_freshness_gate`, insert HMC evaluation:

- **CALL path:** between line ~3996 (high-RV bypass `elif` failure) and line ~4015 (terminal `late_after_breakout` reject).
- **PUT path:** symmetric position before terminal `late_after_breakdown` reject.

Pseudocode:

```python
if cfg.high_momentum_continuation_enabled and not is_reversal_trade:
    decision = hmc_evaluator.evaluate(...)
    write_hmc_telemetry(decision, cfg.high_momentum_continuation_telemetry_path)
    if decision.admit:
        meta["entry_lane"] = f"hmc_{decision.tier}"
        meta["hmc_size_multiplier"] = cfg.high_momentum_continuation_size_multiplier
        return True, decision.reason, meta
    if decision.tier is not None:  # qualified but suppressed by shadow_mode
        meta["hmc_shadow_admit"] = decision.tier
    # fall through to existing terminal reject
```

The fall-through ensures rejected HMC candidates still hit the existing `late_after_breakout` reject path with their original reason intact — no behavior change when HMC rejects.

### 2.4 Telemetry sink

`logs/hmc_shadow.csv` schema (column order frozen):

```text
ts_iso, ticker, side, decision, tier, reason, rv, intraday_chg, live_break_distance, bars_since_event, regime, session_regime, flow_qualified, account_value, scan_cycle_id
```

Implementation: small `write_hmc_telemetry(decision, path)` helper using `csv.DictWriter` with header-on-first-write idempotency (check file existence). Match existing `enrich_early_sector_shadow.py` style.

### 2.5 Sizing wiring

Position sizer reads `meta["hmc_size_multiplier"]` if present and multiplies it into the existing multiplier stack. **No** replacement of existing multipliers (per I7). Implementation point: `risk/position_sizer.py` where confirmation/regime/streak/drawdown multipliers are composed.

**Checkpoint:** Plan reviewed by user before Phase 3 starts.

## Phase 3 — Tests First (TDD, per parent §9)

Create test files in this order. Each file is committed only when all its tests fail with the expected reason (no `NotImplementedError` shortcuts; tests must drive the implementation shape).

1. `tests/unit/test_hmc_evaluator.py` — invariant + boundary tests (I1–I12 + boundaries).
2. `tests/unit/test_hmc_scan_cycle_integration.py` — integration through `_passes_freshness_gate`.
3. `tests/unit/test_hmc_sizing_integration.py` — sizing multiplier composition.

Test fixtures needed:

- Synthetic bar series long enough for HV20 (≥21 bars) with controllable last-bar RV and intraday move.
- A factory for `near_miss_context` with sensible defaults and per-test overrides.
- Mocks for `flow_qualified` true/false.

Before Phase 4: every new test fails with the specific reason it's meant to. (Run: `pytest tests/unit/test_hmc_*.py -v`.)

## Phase 4 — Implementation (smallest safe steps)

In order. After each step: rerun the corresponding focused tests.

1. Add `HMCConfig` to `config/settings.py`. Add `hmc:` block to `config/settings.base.yaml` with `enabled: false, shadow_mode: true`.
2. Create `engine/hmc_evaluator.py` with the `HMCEvaluator` class and `HMCDecision` dataclass. Implement disabled-short-circuit + reversal-exclusion + context-check first; run `test_hmc_disabled_flag_blocks_all_admissions`, `test_hmc_reversal_trade_skips_evaluator`, `test_hmc_missing_context_fails_closed`.
3. Implement tier-qualification logic. Run all `test_hmc_*_volume_*` and `test_hmc_*_intraday_*` tests.
4. Implement concurrency caps. Run cap tests.
5. Implement stale-ceiling. Run stale test.
6. Implement shadow-mode behavior + telemetry writer. Run shadow + telemetry tests.
7. Wire evaluator into `_passes_freshness_gate` (CALL path first, then PUT). Run integration tests + freshness regression.
8. Wire sizing multiplier into `risk/position_sizer.py`. Run sizing test.

After step 8: full `pytest tests/unit/` should be green.

## Phase 5 — Smoke Test

In order:

1. `pytest tests/unit/ -x` — full unit suite green.
2. `pytest tests/integration/ -k "freshness or hmc" -x` if integration tests exist for these paths.
3. `python -c "from engine.hmc_evaluator import HMCEvaluator; from config.settings import settings; e = HMCEvaluator(settings.hmc); print(e)"` — import + construction works.
4. Synthetic dry-run: a small script that constructs a synthetic candidate (SOXL-like, 25× RV, 6 bars since event) and calls the evaluator; verify shadow CSV is written.
5. Confirm no regressions: `git diff main -- tests/` shows only additions; no existing tests modified.

## Phase 6 — Commit, Push, PR

Commit structure (one logical commit per phase, not one giant commit):

1. `docs(hmc): add implementation rules and plan`
2. `feat(hmc): add HMCConfig settings model and YAML defaults`
3. `test(hmc): add evaluator unit tests (failing)`
4. `feat(hmc): implement HMCEvaluator and decision dataclass`
5. `test(hmc): add scan_cycle integration tests`
6. `feat(hmc): wire HMC evaluator into freshness gate`
7. `feat(hmc): apply HMC size multiplier in position sizer`
8. `feat(hmc): write shadow telemetry CSV on every decision`
9. `docs(hmc): update CLAUDE.md with HMC lane design notes`

Each commit should pass tests on its own (no broken intermediate states). Use the standard `Co-Authored-By` trailer per repo convention.

Push: `git push -u origin feature/hmc-admission-lane`.

PR body must include:

- Summary (1 paragraph linking to rules + plan docs).
- Invariants list (I1–I12).
- Files changed with one-line per-file justification.
- Test results (pytest output snippet).
- Residual risk section.
- Rollback steps.
- Verification checklist from rules doc Definition of Done.

## Phase 7 — Self-review + Merge

1. Open the PR diff; add inline `gh pr review --comment` annotations on each non-trivial decision point (tier thresholds, shadow-mode default, fall-through behavior). Aim ≥1 comment per file changed.
2. Address any concrete findings. Rerun tests.
3. Confirm `high_momentum_continuation_enabled: false` in the merged YAML — lane ships dormant.
4. Merge via `gh pr merge --squash` (or repo convention; check recent merges).
5. Post-merge: confirm `main` builds and tests are green.

## Risks (called out, not deferred)

- **Sample size for HMC research is small** (5 events in prior validation report). Default thresholds may need tuning. Mitigation: ship in shadow mode; tune from telemetry over 5–10 sessions before live.
- **Sizing interaction.** The 0.5× multiplier compounds with existing VIX/regime/drawdown multipliers; on a high-VIX day with confirmation=0.5 already applied, total size could be 0.125× — possibly too small to be meaningful. Mitigation: telemetry includes the final composed multiplier; if it's degenerate, raise `high_momentum_continuation_size_multiplier` rather than skip the existing multipliers.
- **Telemetry CSV growth.** One row per decision per scan; on a 365-reject day, this is ~50–100 HMC rows. Acceptable for a single CSV file for ≥6 months; reassess later.
- **Concurrency state.** `open_hmc_count` and `session_hmc_count` need a source of truth. Plan: query existing positions table for `entry_lane LIKE 'hmc_%'` for open count; track session count in a per-process counter (resets at scan_cycle init each morning). If multi-process, this could under-count — accept this as a known limitation in shadow mode and revisit before live.

## Definition of Done

See rules doc Section "Definition of Done". This plan is complete only when every box there is checked.
