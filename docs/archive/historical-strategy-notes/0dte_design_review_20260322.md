# 0DTE Design Review

Date: 2026-03-22

Reviewed source documents:
- `/Users/sirichaparala/Downloads/0dte_system_design_detailed.md`
- `/Users/sirichaparala/Downloads/0dte_system_design_fastapi_addendum.md`

## Summary

The 0DTE design is directionally strong, but it is not build-ready for this repository as written.

What is strong:
- narrow product scope
- SPX-first instead of broad symbol sprawl
- defined-risk only
- condor-first rollout
- explicit separation of context, strategy, risk, execution, and management

What is not ready:
- the docs assume a framework/platform rewrite at the same time as a strategy rewrite
- multi-leg execution is underspecified
- persistence is too thin for combo-order reconciliation
- several core decisions are still qualitative rather than deterministic
- there is no migration plan from the current directional-options runtime

Recommendation:

Use these documents as the target product design, but do not implement them as a literal "replace the repo with a FastAPI app" plan. Build a parallel 0DTE engine inside the current repo, keep the existing runtime alive, and only add a FastAPI control plane after the 0DTE domain, persistence, and combo-order paths are proven.

## Findings

### High: the docs combine a strategy rewrite with a framework rewrite

The addendum proposes FastAPI, SQLAlchemy, Alembic, and Redis as the new base platform. That is a separate project from building the 0DTE engine itself. In this repo, the current runtime already has:
- Pydantic-based settings in `config/settings.py`
- async PostgreSQL access via `db/connection.py`
- an existing `app/` package already used for runtime bootstrap
- a large active runtime centered on `scripts/run_paper.py`, `engine/scan_cycle.py`, and `execution/order_manager.py`

If the rewrite starts by swapping the platform, the team will spend most of its effort rebuilding plumbing instead of validating 0DTE trading logic.

Required correction:
- treat FastAPI as an optional control-plane layer, not the first milestone
- keep existing config and DB patterns unless they directly block the 0DTE engine
- build the 0DTE engine in parallel, not as an in-place app/package replacement

### High: multi-leg execution is not actually specified enough

The detailed design requires defined-risk structures and multi-leg execution. The addendum introduces `OptionLeg`, but the execution contract remains too thin. Missing specifics include:
- combo order payload shape
- leg-level broker identifiers
- fill handling for partially acknowledged combo orders
- safe-cancel behavior when one leg is acknowledged and another is not
- mark-to-close model for spreads and condors
- broker capability matrix for SPX + combo orders in paper mode

This repo currently exposes a single-leg broker interface and a single-leg option entry flow:
- `data/brokers/base.py` only defines `place_option_order(...)`
- `execution/order_manager.py` executes single-leg entries around one `OptionQuote`

Required correction:
- define a first-class combo-order abstraction before building routes or workers
- define broker-specific support for SPX index options and multi-leg credit orders
- define reconciliation states for submitted, acknowledged, partially-open, open, closing, and broken-state combos

### High: the proposed storage model is too thin for safe combo trading

The document tables mostly store `structure_json` plus a small set of trade-level fields. That is not enough for operationally safe multi-leg 0DTE trading. You need durable, queryable fields for:
- candidate metadata and rejection reasons
- per-leg identifiers and OCC symbols
- per-leg fill prices and quantities
- combo order lifecycle events
- intraday marks and debit-to-close history
- force-close and kill-switch provenance
- replay inputs and snapshot lineage

If this stays JSON-heavy, debugging broken combos and validating exits will be painful and error-prone.

Required correction:
- add dedicated zero-DTE tables for candidates, orders, order legs, positions, position legs, marks, and risk events
- use JSON only for extra metadata, not the primary execution state

### High: the docs do not include a coexistence or cutover plan for this repo

The design correctly says the 0DTE system should be separate from the current swing/options bot. But the addendum then proposes a new `app/` layout that collides conceptually with the existing repo structure. This codebase already has:
- `app/`
- `config/`
- `db/`
- `data/`
- `execution/`
- `engine/`
- `engines/options/`

Required correction:
- create the 0DTE system as a parallel package boundary
- do not reuse the current `engine/scan_cycle.py` as the implementation home
- do not repurpose the current `app/` package into a FastAPI app

### Medium: several core rules are still qualitative, not deterministic

The documents use phrases like:
- "successful reclaim"
- "strong bid support"
- "premium adequate"
- "expected move still mostly intact"
- "if one side gets pressured too quickly"

Those are valid trading ideas, but they are not yet implementation-grade logic. A rewrite should not start until these are reduced to configuration-backed thresholds and reason codes.

Required correction:
- define exact thresholds for day-type classification
- define one explicit expected-move formula and fallback order
- define exact premium-state thresholds for VIX/VIX1D
- define exact take-profit and stop rules per strategy

### Medium: research/replay is underspecified because the data source is underspecified

The docs include a replay engine and promotion workflow, which is correct. But they do not define the historical source of:
- intraday SPX option chain snapshots
- VIX1D history
- intraday debit-to-close estimates for multi-leg structures

Without this, research can easily degrade into replaying only underlying bars, which is not enough for 0DTE spread behavior.

Required correction:
- define the paper/live market data provider
- define the historical research data provider
- specify the granularity and retention needed for replay

### Medium: the API design trusts caller-supplied trading objects too much

The addendum exposes endpoints that accept full candidates for risk validation and execution. That is acceptable for internal prototypes, but it is a weak production contract. Risk and execution should operate on server-built, persisted candidates by ID, not arbitrary payloads sent back by a client.

Required correction:
- `build-candidate` persists a candidate row
- `risk/validate` accepts `candidate_id`
- `execution/submit` accepts `candidate_id`
- the server re-loads and re-checks the candidate immediately before submission

## Strong Parts Worth Keeping

- SPX-first scope
- defined-risk only
- condor-first rollout
- explicit entry window
- explicit force-flat behavior
- separation between candidate generation and risk approval
- requirement that stale data must be visible, not silent

## Rewrite Direction For This Repo

1. Build the 0DTE engine in parallel with the current runtime.
2. Reuse the current settings, DB access style, and broker adapter pattern where possible.
3. Add a new combo-order abstraction before building any 0DTE execution path.
4. Add dedicated zero-DTE persistence tables before writing orchestration loops.
5. Keep FastAPI optional and late. It should be a control plane, not the core architecture decision.
6. Keep the first executable milestone narrow:
   - SPX only
   - iron condor only
   - paper only
   - dry-run candidate + risk evaluation before broker submission
