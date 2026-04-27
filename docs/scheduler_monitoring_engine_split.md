# Scheduler And Monitoring Engine Split

**Branch:** `architecture/phased-production-hardening`  
**Status:** Proposed  
**Scope:** Planning only, no implementation

## Purpose

Define how scheduler and monitoring should behave once `stocks` and `options` become independent engines.

## Design Principle

Scheduler and monitoring are operational layers, not strategy layers.

They should:

- identify engines clearly
- launch and supervise engines safely
- report engine state accurately

They should not:

- infer trading logic from mixed config
- contain asset-class decision logic
- blur stock and options operational state into one service identity

## Current Operational Risk

Today the runtime is still treated mostly as one bot process.

That creates ambiguity in:

- process supervision
- heartbeats
- scan summaries
- Telegram summaries
- restart behavior
- PID/lock ownership

## Target Scheduler Model

Recommended scheduler responsibilities:

- resolve configured engine identity
- launch the correct engine entrypoint
- supervise exactly one engine per runtime
- restart only that engine instance
- label logs and alerts with engine identity

Recommended scheduler inputs:

- `engine_name`
- `instance_id`
- `mode`
- `broker`

Recommended scheduler outputs:

- engine-aware log lines
- engine-aware heartbeats
- engine-aware start/stop alerts

## Identity Source Of Truth

Engine identity should be created once and propagated consistently.

Recommended owner:

- bootstrap/config layer owns `engine_name` and `instance_id`

Propagation rule:

- scheduler reads identity from bootstrap/config
- launched runtime receives the same identity
- monitoring and alerting reuse that exact identity

Scheduler and monitoring should not independently invent instance names.

## Target Monitoring Model

Monitoring should become engine-aware at the record level.

Required fields for shared operational records:

- `engine_name`
- `instance_id`
- `mode`
- `broker`
- `allow_execution`

Recommended record targets:

- service heartbeat
- scan-cycle start
- scan-cycle finish
- dry-run summary
- Telegram operator summary

## Alerting Rules

Alerts should always identify:

- which engine emitted the alert
- whether it is live or paper
- whether execution is enabled

Example operator distinction:

- `stocks / paper / execution disabled`
- `options / paper / aggressive / execution enabled`

## Runtime Artifact Separation

When engines are independent, these artifacts should be engine-specific:

- PID files
- lock files
- log file prefixes or filenames
- heartbeats
- monitor sessions
- restart counters

This prevents one engine from looking healthy because the other one is running.

## Parallel Runtime Note

If stocks and options ever run at the same time:

- each engine must have a separate instance identity
- alerts must not merge them into one summary without labels
- operator dashboards must show them as separate services

## Bridge-Phase Compatibility Rule

During migration, scheduler changes should remain thin wrappers where possible.

That means:

- early scheduler phases may still launch bridge entrypoints
- but engine identity must already be explicit in the runtime and monitoring records

## Go / No-Go Rules

Go only if:

- scheduler can launch exactly one intended engine
- monitoring records carry engine identity
- Telegram/operator messages clearly identify engine and execution state

No-go if:

- one engine can overwrite the other’s runtime artifacts
- alerts are ambiguous about engine identity
- restart logic can attach to the wrong engine process

## Related Docs

- [engine_separation_architecture.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/engine_separation_architecture.md)
- [engine_separation_migration_plan.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/archive/old-rollout-plans/engine_separation_migration_plan.md)
- [stock_parity_contract.md](/Users/sirichaparala/Desktop/Trading-bot-2026/docs/stock_parity_contract.md)
