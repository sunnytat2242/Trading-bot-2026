# HMC Admission Lane — Implementation Rules (2026-04-28)

## Scope

This document governs the implementation of the **High-Momentum Continuation (HMC)** admission lane in the freshness gate. It is change-specific and inherits from:

- `docs/production_code_change_standard.md` (parent — sections 1–15 apply in full)
- `docs/agent_workflow_standard.md` (parent — plan → review → TDD → implement → test → push loop)

If anything in this document conflicts with the parents, the parents win.

## Failure Class Being Addressed

**Class:** Signal classification / freshness too strict for extreme-RV continuation regime.

**Evidence (frozen per parent §1):**
- 2026-04-27 daily review: 271 rejects, 2 trades (both losers), `late_breakout_recovery_reroute` 123 rejects @ 79.7% miss, `late_after_breakout` 90 rejects @ 68.9% miss.
- 2026-04-28 daily review: 365 rejects, 0 trades, `late_after_breakout` 155 rejects @ 65.8% miss, `late_breakout_recovery_reroute` 129 @ 69.8% miss.
- Cross-day repeat tickers (SOXL, AMD, NVTS, SMH) showed 25×–138× RV signatures and were 8/9 winners EOD while rejected.
- Existing `rv_bypass_shadow_mode=true` records detection but does not admit.

## Invariants (the rules the code must enforce)

Each invariant is a test name. Numbering is stable; tests will reference these IDs.

- **I1 — Default-off.** Lane is disabled by default. `high_momentum_continuation_enabled=false` is the shipped default; live admission requires explicit YAML override **and** `high_momentum_continuation_shadow_mode=false`.
- **I2 — Reversibility.** Setting `high_momentum_continuation_enabled=false` (no other change) disables the entire lane. No code path emits an HMC admission when the flag is false.
- **I3 — Tier qualification mandatory.** No admission without (a) volume ratio meeting Tier-1 or Tier-2 threshold, (b) intraday move directionally aligned at the configured minimum, (c) live break distance within the configured envelope, (d) ADV20 ≥ `high_momentum_continuation_min_adv20` (liquidity gate).
- **I4 — Index ETFs require Tier-2.** Tickers in `INDEX_ETF_TICKERS` only qualify at Tier-2 (stricter volume threshold). Single-stock candidates may qualify at Tier-1 or Tier-2.
- **I5 — Reversal exclusion.** Reversal-tagged candidates are never evaluated by HMC. Reversals already bypass freshness; HMC is for continuations only.
- **I6 — No downstream-gate bypass.** HMC admits past the freshness gate only. `signal_gate`, `kill_switch`, PDT, drawdown, sector concentration, IV expensiveness (`max_iv_over_hv`), and OI/spread checks all still apply.
- **I7 — Sizing reduction mandatory.** Every HMC admission carries a `size_multiplier` ≤ `high_momentum_continuation_size_multiplier` (default 0.5). The multiplier is applied in addition to existing multipliers (VIX, confirmation, regime, drawdown), never replacing them.
- **I8 — Concurrency cap.** No new admission when `count(open HMC positions) >= high_momentum_continuation_max_concurrent` or `count(today's HMC admissions) >= high_momentum_continuation_max_per_session`.
- **I9 — Stale-event ceiling.** `bars_since_event > high_momentum_continuation_max_bars_since_event` rejects with `hmc_rejected_too_stale`. The lane is for "late but not abandoned" — not for resurrecting week-old breakouts.
- **I10 — Shadow mode default ON.** When `high_momentum_continuation_enabled` first flips to `true`, `high_momentum_continuation_shadow_mode` must be `true`. Live admission is a deliberate second flip.
- **I11 — Telemetry mandatory.** Every HMC decision (admit, shadow-admit, reject) writes one row to `logs/hmc_shadow.csv` with: timestamp, ticker, side, tier, decision, reason, RV, intraday_chg, live_break_distance, bars_since_event, regime, flow_qualified, account_value snapshot. Schema is stable; column additions are append-only.
- **I12 — Fail-closed on missing inputs.** If `near_miss_context`, `bars`, or `snap` is missing required fields, the evaluator returns reject with reason `hmc_rejected_insufficient_context`. Never admit on partial data.

## Guardrails (per parent §5 — two layers)

**Primary guard:** `engine/hmc_evaluator.HMCEvaluator.evaluate()` invoked from `_passes_freshness_gate` *after* the standard continuation and existing RV-bypass paths fail, *before* the terminal `late_after_breakout` / `late_breakout_recovery_reroute` rejects. Returns admit-or-reject with full reason string.

**Secondary guard:** Existing `strategy/signal_gate.py` checks remain in force. The `entry_lane="hmc_tier1|hmc_tier2"` label is propagated so downstream gates can apply lane-specific policy if needed (initially they apply default policy — no special-casing).

## Test Requirements (per parent §9)

Minimum coverage. Each test name encodes the invariant it proves.

**Reproduction tests (must fail without the change, pass with it):**
- `test_hmc_admits_soxl_class_25x_rv_call_late_continuation`
- `test_hmc_admits_amd_class_10x_rv_call_late_continuation`
- `test_hmc_admits_soxs_class_67x_rv_put_late_breakdown`

**Guard-rail tests (one per invariant):**
- `test_hmc_disabled_flag_blocks_all_admissions` (I1, I2)
- `test_hmc_below_tier1_volume_rejects` (I3)
- `test_hmc_no_intraday_alignment_rejects` (I3)
- `test_hmc_below_min_adv20_rejects` (I3)
- `test_hmc_index_etf_tier1_volume_rejects_tier2_admits` (I4)
- `test_hmc_reversal_trade_skips_evaluator` (I5)
- `test_hmc_admission_does_not_bypass_kill_switch` (I6)
- `test_hmc_admission_does_not_bypass_iv_expensiveness` (I6)
- `test_hmc_size_multiplier_applied_in_addition_to_others` (I7)
- `test_hmc_concurrent_cap_blocks_new_admission` (I8)
- `test_hmc_per_session_cap_blocks_new_admission` (I8)
- `test_hmc_stale_event_ceiling_rejects` (I9)
- `test_hmc_shadow_mode_records_but_does_not_admit_live` (I10)
- `test_hmc_telemetry_row_written_on_every_decision` (I11)
- `test_hmc_missing_context_fails_closed` (I12)

**Positive (intended valid behavior preserved):**
- `test_freshness_gate_fresh_breakout_unchanged_with_hmc_disabled` (regression)
- `test_freshness_gate_fresh_breakout_unchanged_with_hmc_enabled` (regression)
- `test_existing_rv_bypass_shadow_mode_unchanged` (regression)

**Boundary:**
- `test_hmc_volume_ratio_at_tier1_threshold_admits` (RV == tier1 exactly)
- `test_hmc_volume_ratio_just_below_tier1_rejects` (RV == tier1 - epsilon)
- `test_hmc_bars_since_event_at_ceiling_admits` (bars_since_event == max exactly)

## Definition of Done

A change is complete when **all** are true:

- [ ] Every invariant I1–I12 has a passing unit test using the names above.
- [ ] All reproduction tests pass.
- [ ] All boundary tests pass.
- [ ] Existing freshness-gate test suite passes unchanged (regression).
- [ ] `pytest tests/unit/` is green on the working branch.
- [ ] Shadow CSV `logs/hmc_shadow.csv` is appended on at least one synthetic decision in a smoke run.
- [ ] `CLAUDE.md` has an HMC-lane section under "Key Design Decisions".
- [ ] PR opened with body listing: invariants, files changed, test results, residual risk.
- [ ] Self-review pass: at least one inline comment per non-trivial decision point in the diff.
- [ ] Merge only after `high_momentum_continuation_enabled=false` is confirmed in the merged YAML (lane ships dormant).

## Rollback

Two levels:

1. **Soft rollback (no code change):** Set `high_momentum_continuation_enabled=false` in `config/settings.base.yaml`. Lane is dormant; no telemetry, no admissions. Existing freshness behavior is bit-identical to pre-change.
2. **Hard rollback (revert merge):** `git revert <merge-commit>`. The lane is additive (no existing code paths are modified except the freshness-gate insertion point, which short-circuits on `high_momentum_continuation_enabled=false`).

## Out-of-Scope (deliberate)

Listed so a future reviewer knows what was *not* changed:

- Existing `rv_bypass_shadow_mode` flag and code path. Untouched. (Note: HMC introduces a separate `high_momentum_continuation_shadow_mode` flag — different lane, different telemetry, different sink.)
- `late_breakout_recovery_reroute` -6% cliff. Untouched.
- Sizing for non-HMC trades. Untouched.
- Reversal lane. Untouched.
- Credit/debit spread / iron condor enablement. Untouched.
- Corridor / range-premium engine wiring. Untouched.
- ML model training. Untouched (Phase 2).

A separate change can address any of the above with its own rules doc.
