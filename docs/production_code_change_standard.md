# Production Code Change Standard

This standard applies to every production-impacting change in this repo: scan logic, signal gates, risk, sizing, broker execution, monitoring, config, database reconciliation, alerts, scheduler behavior, and paper/live trading workflows.

The goal is simple: fix the earliest wrong decision, add a later guard rail, prove the intended behavior still works, and leave enough evidence that the next review does not need to reverse-engineer the incident.

## 1. Freeze The Facts

Before changing code, capture the evidence.

- Exact user-visible failure or surprising behavior.
- Relevant timestamps in exchange/local time.
- Broker state, especially open positions, cost basis, orders, fills, and account exposure.
- Database state for trades, snapshots, decisions, and local state files.
- Logs around signal creation, gates, sizing, order placement, fills, exits, and alerts.
- Active runtime config and whether the process has the latest code.
- Current git state, including unrelated dirty files.

Do not assume the database is truth when the broker is the source of truth for positions and orders.

## 2. Classify The Failure

Name the failure class before fixing it.

- Data freshness or missing data.
- Signal classification or stale setup.
- Risk gate missed a constraint.
- Sizing/portfolio exposure error.
- Broker execution/order semantics issue.
- Local state/DB state disagrees with broker state.
- Monitoring or exit behavior mismatch.
- Alerting/noise side effect.
- Runtime/deployment mismatch.

If the class is unclear, keep digging until the first wrong decision is identified.

## 3. State The Invariant

Write the production rule the system must not violate.

Examples:

- Never enter stale continuation without independent confirmation.
- Never depend on local DB state when broker open positions are the authority.
- Never market-buy a wide option after a stale signal.
- Never allow a local lockout file to block broker-flat entries.
- Never send Telegram from a monitor unless explicitly enabled.
- Never treat high relative volume as real institutional flow unless actual flow data confirms it.

The invariant should be clear enough to become a test name.

## 4. Fix The Earliest Wrong Decision

Prefer fixing the first layer that made the bad outcome possible.

Typical order:

1. Input/data validation.
2. Freshness or setup classification.
3. Signal gate.
4. Risk gate.
5. Portfolio construction and sizing.
6. Execution preflight.
7. Monitoring and exit.
8. Alerting/reporting.

Do not rely on exits to compensate for bad entries. Do not rely on portfolio risk to compensate for bad signal quality. Do not rely on logs to compensate for missing guard rails.

## 5. Add A Second Guard Rail

Production fixes should usually have two layers:

- Primary guard at the correct decision point.
- Defensive guard later in the path in case a future change bypasses the first guard.

Examples:

- Freshness gate blocks stale/no-flow/chop continuation.
- Trade expression rejects stale extended continuation long calls.
- Execution preflight refuses a newly wide option spread even if the signal passed earlier.

Keep the second guard narrow and auditable.

## 6. Preserve Valid Behavior

Every safety fix must explicitly protect valid cases.

For trading logic, tests should show both sides:

- The exact failure is blocked.
- A valid fresh setup still passes.
- A stale setup with real confirmation still passes, if that is intended.
- Boundary values behave intentionally.
- Missing data behavior is fail-closed or fail-open by explicit design, not accident.

Avoid broad clamps that make the system safe by disabling the strategy.

## 7. Use Config For Tunable Policy

Thresholds and rollout behavior should be config-driven when they may need tuning.

Good config candidates:

- Max bars or max age.
- Minimum confirmation.
- Max spread.
- Minimum volume/open interest.
- Min/max DTE.
- Size multipliers.
- Fail-open versus fail-closed behavior.
- Feature enable/shadow flags.

Avoid hidden magic numbers inside hot production paths. If a hard-coded constant is truly safer, name it clearly and test it.

## 8. Keep Changes Scoped

Change only what is required for the production issue.

- Prefer additive guards over wide refactors.
- Do not move unrelated logic while fixing an incident.
- Do not change unrelated config defaults.
- Do not revert unrelated user or generated changes.
- Avoid touching shared modules unless the behavior is explicitly guarded for the affected engine/mode.

If a broader refactor is needed, document it separately and do the immediate safety fix first.

## 9. Test Requirements

Minimum test coverage for production-impacting fixes:

- Reproduction test for the exact failure.
- Guard-rail test proving it now blocks.
- Positive test proving intended valid behavior still passes.
- Boundary test for the threshold or state transition.
- Missing/stale data test when data quality is involved.
- Side-effect test when alerts, orders, state files, or broker calls are affected.

For trading-entry fixes, prefer tests with realistic fingerprints and names like:

- `test_blocks_wmt_like_stale_no_flow_chop_rv_bypass`
- `test_allows_rv_bypass_with_real_flow`
- `test_execution_rejects_wide_spread_after_signal_passes`
- `test_broker_positions_override_local_database_lockout`

## 10. Verification Order

Run verification from narrow to broad.

1. Focused unit tests for changed functions.
2. Neighboring unit tests for the affected module.
3. Integration or scenario tests for the full path.
4. Config validation tests if settings changed.
5. Lint/format checks on touched files.
6. Dry-run or paper-only scan when useful.

Do not move to broad verification while focused tests are failing.

## 11. Runtime Safety Checks

Before restart or deploy, verify:

- Config loads and the intended settings file is active.
- The running process will pick up the changed code.
- No duplicate bot processes are running.
- Broker positions match assumptions.
- Local state files are not stale or authoritative when they should not be.
- Alerts are enabled only where intended.
- Dirty git files are understood and unrelated changes are not mixed into the fix.

For this repo, be especially careful with:

- `scripts/run_paper.py`
- `scripts/run_index_reaction.py`
- `scripts/scheduler.py`
- `scripts/monitor_agent.py`
- Telegram alert paths
- broker position snapshots
- local lockout/state JSON files in `logs/`

## 12. Deployment Steps

When code changes affect a running engine:

1. Confirm tests passed.
2. Identify the exact process to restart.
3. Stop only the affected process.
4. Start it through the normal project path.
5. Confirm new PID and startup logs.
6. Confirm config values in logs or behavior.
7. Watch the first full scan/monitor cycle.
8. Confirm the fixed bad case now blocks with the expected reason.

Do not leave old and new engine processes running together.

## 13. Post-Fix Review

After the fix is live or ready to merge, record:

- What happened.
- Root cause.
- Why existing tests missed it.
- Files changed.
- New guard rails.
- Tests run and results.
- Residual risk.
- Whether a restart/deploy was performed.

Keep this short, but make it concrete enough that a later review can trust the reasoning.

## 14. Production Change Checklist

Use this before calling a production-impacting change complete.

- [ ] I captured broker, DB, log, config, and git evidence.
- [ ] I identified the first wrong decision.
- [ ] I wrote the invariant the code must enforce.
- [ ] I fixed the earliest correct layer.
- [ ] I added a later defensive guard where appropriate.
- [ ] I preserved intended valid behavior.
- [ ] I used config for tunable thresholds.
- [ ] I avoided unrelated refactors and unrelated file changes.
- [ ] I added failure, positive, boundary, and side-effect tests as applicable.
- [ ] I ran focused tests, neighboring tests, config validation if needed, and lint.
- [ ] I checked runtime side effects, especially broker truth and alerts.
- [ ] I restarted only affected processes if runtime behavior needed the new code.
- [ ] I documented the result and remaining risk.

## 15. Default Bias

When in doubt:

- Broker truth beats local DB truth for live positions and orders.
- Failing closed beats accidental entries.
- Additive guard rails beat broad rewrites.
- Tests that reproduce the incident beat tests that only check happy paths.
- Clear block reasons beat silent skips.
- Small, reversible production changes beat clever strategy rewrites.
