# Agent Workflow Standard

**Purpose:** Define the default operating standard for non-trivial agent work in this repo.

**Applies to:** Code changes, bug fixes, refactors, workflow changes, scheduler/runtime changes, and any work that can affect trading behavior, monitoring, or operations.

## Core Rule

Non-trivial work should follow this loop:

1. Understand the request and gather local context first.
2. Write a short implementation plan before editing files.
3. Get at least one secondary agent review of the plan when the change affects runtime behavior, trading logic, monitoring, scheduling, or shared infrastructure.
4. Prefer test-first changes when fixing a bug or adding safety behavior.
5. Implement in the smallest safe step.
6. Run targeted tests immediately after the step.
7. Get another review of the actual code change.
8. Act on concrete feedback, then rerun tests.
9. Only push after the changed behavior, test results, and residual risks are explicit.

## Required Planning Standard

Before editing code, the working agent should capture:

- objective
- affected files/modules
- stock-flow or options-flow safety constraints, if relevant
- test plan
- rollback or containment strategy if the change is operationally sensitive

For small tasks, this can be a short checklist in the working notes or user update.  
For larger tasks, add or update a repo doc under `docs/`.

## Required Review Standard

Use a secondary agent review when any of the following are true:

- the change affects order execution, scheduling, monitoring, startup, shutdown, or broker integration
- the change touches shared orchestration code
- the change can affect both stocks and options paths
- the user explicitly asks for review or multi-agent review
- the change introduces new runtime behavior, not just docs/tests

Review should happen twice when feasible:

- plan review before implementation
- code review after tests pass

## Required Testing Standard

At minimum, every non-trivial change should include:

- focused tests for the new behavior or bug fix
- regression checks for nearby behavior that must stay unchanged
- explicit note when something could not be tested

When a live or operational path is involved, prefer this order:

1. targeted unit tests
2. targeted integration or smoke tests
3. safe runtime validation such as off-hours or dry-run execution

## Feedback Handling Standard

Secondary-agent feedback should be handled explicitly:

- fix concrete correctness or safety findings before push
- document non-blocking residual risks instead of silently ignoring them
- rerun the affected tests after each meaningful fix

If a review finding is intentionally deferred, state why.

## Safety Rules

- never revert unrelated user changes
- isolate commits to the intended change set
- preserve protected flows when the task says they must not change
- prefer additive safety guards over wide refactors when fixing operational bugs
- if runtime behavior was surprising in production-like validation, add a test that would have caught it

## Enforcement Point

This standard should be treated as the default workflow for future non-trivial agent work in this repo.

Working references:

- [README.md](/Users/sirichaparala/Desktop/Trading-bot-2026/README.md)
- [scripts/MODULE.md](/Users/sirichaparala/Desktop/Trading-bot-2026/scripts/MODULE.md)

Any future rollout plan or implementation note should either follow this standard directly or explicitly say why an exception is safe.
