# Strategy Review Packet

**Date:** 2026-04-16  
**Scope:** paper-trading system review with emphasis on `index_reaction`, recent SPY corridor trades, and system-level readiness

## Executive Verdict

The system is **not yet strategy-validated**.

The strongest current statement is:

- execution integrity is materially better than it was earlier this week
- reconciliation is improving, but recent results were contaminated by system bugs
- strategy selectivity is better after the latest gating changes
- the actual edge is still **not proven**

In plain terms: we are now closer to a fair paper test, but we do not yet have enough clean evidence to say the strategy itself is trustworthy.

## What A Skeptical Reviewer Would Likely Conclude

1. The system had real operational failures that polluted recent paper results.
2. The strategy was too willing to trade weak `compression/range` setups built from fallback structure instead of actionable flow.
3. Recent fixes are directionally correct, especially around:
   - blocking low-confidence corridor trades
   - avoiding fallback-compression corridor entries
   - hardening partial-entry rollback
4. The strategy still needs a clean observation window before any strong conclusion about edge can be made.

## Current Strategy Lanes

The broader bot is not a single strategy. It contains multiple lanes that need to be reviewed separately.

- `index_reaction`
  - intraday index positioning logic
  - now includes an iron-corridor path for `SPY`
  - paper execution currently enabled
- `macro_momentum`
  - continuation-style lane for strong damaged names and directional follow-through
- `dealer_tape_flow`
  - paper-only lane for concentrated flow-driven names
- older options / monitoring / exit logic
  - shared infrastructure still matters because execution and reconciliation bugs can contaminate any strategy lane

For a clean review, these lanes should not be blended into a single performance claim.

## What Went Wrong Recently

### 1. Contaminated Win On 2026-04-15

The runtime logged a successful take-profit corridor:

- [logs/index_reaction.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/index_reaction.log:3234)
- [logs/index_reaction.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/index_reaction.log:3528)

Logged result:

- opened `qty=9`
- logged `realized_pnl=+644.00`

But broker fill reconstruction showed that the position was actually closed one contract at a time across repeated monitoring cycles, turning the trade into roughly a flat-to-small-loss outcome instead of a real win.

Reviewer takeaway:

- this trade should be classified as **contaminated**
- it cannot be used as evidence that the corridor strategy worked

### 2. Valid Strategy Loss On 2026-04-16

This is the clearest example of an actual low-quality trade:

- snapshot had `actionable=0` and only blocker flags:
  - [logs/index_reaction.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/index_reaction.log:7264)
- runtime then applied fallback structure:
  - [logs/index_reaction.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/index_reaction.log:7267)
- corridor still opened:
  - [logs/index_reaction.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/index_reaction.log:7303)
- trade then stopped out almost immediately:
  - [logs/index_reaction.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/index_reaction.log:7365)

Reviewer takeaway:

- this looks like a **real strategy-quality loss**
- the engine entered a weak range trade with little genuine supporting flow
- this is exactly the class of trade the newer corridor gate is meant to block

### 3. Partial Entry And Rollback Fragility On 2026-04-16

Earlier the same morning, a corridor entry partially filled long wings before a short leg was rejected:

- short-put rejection:
  - [logs/index_reaction.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/index_reaction.log:6764)
- rollback then failed with position-intent mismatch:
  - [logs/index_reaction.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/index_reaction.log:6775)

Reviewer takeaway:

- this was not a strategy-edge problem
- this was a **partial-entry execution integrity** problem
- any performance during this bug window must be treated cautiously

## What Has Been Fixed

### A. Low-Confidence Corridor Gate

The system now explicitly blocks corridor trades when confidence is too low:

- config threshold:
  - [config/settings.base.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.base.yaml:306)
- fallback compression block:
  - [config/settings.base.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.base.yaml:307)
- runtime enforcement:
  - [engines/index_reaction/runtime.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/index_reaction/runtime.py:344)

This is the most important recent strategy-quality improvement.

### B. Partial-Entry Rollback Hardening

The corridor runtime now retries rollback when Alpaca briefly reports `position intent mismatch` before the broker position is fully visible:

- rollback logic:
  - [engines/index_reaction/runtime.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/index_reaction/runtime.py:488)
- broker-state polling helpers:
  - [engines/index_reaction/runtime.py](/Users/sirichaparala/Desktop/Trading-bot-2026/engines/index_reaction/runtime.py:882)
- regression test for the Apr 16 pattern:
  - [tests/unit/test_index_reaction_runtime.py](/Users/sirichaparala/Desktop/Trading-bot-2026/tests/unit/test_index_reaction_runtime.py:1383)

This does not prove the strategy is good. It does reduce a major source of fake losses and orphan exposure.

### C. Evidence That The New Gate Is Actually Working

At 12:19 PM CDT on 2026-04-16, a fresh one-shot live paper cycle skipped SPY rather than forcing a weak trade:

- corridor skipped due to confidence below minimum:
  - [logs/index_reaction.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/index_reaction.log:8768)
- explicit no-trade outcome:
  - [logs/index_reaction.log](/Users/sirichaparala/Desktop/Trading-bot-2026/logs/index_reaction.log:8769)

Reviewer takeaway:

- this is a positive sign
- the system now appears more willing to do nothing when the evidence is weak

## What Is Still Not Proven

### Strategy Edge

We still do not have clean proof that the strategy consistently captures real edge rather than monetizing noise.

Open questions:

- does `index_reaction` have a durable advantage in `range` conditions?
- are fallback-derived corridors ever worth trading?
- is `macro_momentum` genuinely additive, or just another path to overtrading?
- does `dealer_tape_flow` improve selectivity, or does it simply create another reason to enter trades?

### Broker-Truth Reconciliation

The system has improved, but reviewer confidence should still depend on broker-truth verification:

- every opened trade should match broker fills
- every closed trade should match broker cashflow
- DB-estimated PnL should not be treated as final if broker fill data is incomplete

### Clean Sample Size

We do not yet have enough post-fix paper trades to say:

- which lanes are genuinely working
- which losses are normal strategy variance
- which losses are still hidden system defects

## Trade Classification For Review

Use these buckets when presenting recent results:

### Contaminated Trades

- 2026-04-15 SPY corridor trade
  - logged as `+644`
  - actual broker behavior indicates repeated 1-lot closes
  - should not be used to claim strategy success

### Execution-Contaminated Trades

- 2026-04-16 early failed entry / rollback sequence
  - partial long-wing entry
  - short leg rejected
  - rollback race with Alpaca position visibility

### Strategy-Relevant Trades

- 2026-04-16 9:57 AM SPY corridor stop-out
  - weak range setup
  - fallback structure
  - no actionable flow support
  - this is a legitimate example of poor trade selection

## What A Non-Biased Reviewer Should Test Next

1. Review only post-fix paper trades where broker fills reconcile exactly.
2. Separate results by strategy lane:
   - `index_reaction`
   - `macro_momentum`
   - `dealer_tape_flow`
3. Measure how often the system:
   - takes trades
   - skips trades
   - blocks weak trades for the right reasons
4. Specifically review:
   - fallback-compression corridor candidates
   - corridor confidence just above threshold
   - partial fills and rollback behavior
   - exit fill quality versus modeled exit quality
5. Require a paper sample where losses are explainable as market outcomes, not software defects.

## Suggested Reviewer Questions

Use these questions in a strategy review meeting or external memo:

1. What is the actual source of edge for each lane?
2. Under what market regime should each lane explicitly refuse to trade?
3. Which historical results are invalid because of execution or persistence bugs?
4. Are we overfitting to fallback heuristics after real flow signals disappear?
5. Does the bot now skip enough bad setups, or is it still structurally too permissive?
6. What minimum clean paper sample is required before trusting the strategy more broadly?

## Recommended Near-Term Standard

The right operating standard for now is:

- trust the system more to **skip**
- trust it only selectively to **trade**
- do not claim strategy readiness until:
  - fill-based reconciliation is clean
  - low-quality fallback trades stay blocked
  - post-fix paper results are reviewed lane by lane

## Bottom Line

The recent work has moved the system from:

- "too bug-contaminated to judge"

toward:

- "finally clean enough to begin judging"

That is real progress, but it is **not the same thing as proving the strategy works**.
