# Strategy Fix Order

**Date:** 2026-04-02
**Purpose:** Convert the strategy review into an execution order
**Scope:** Main options scan + index reaction engine

---

## Executive Summary

The strategy does not mainly need "one better threshold."

The bigger issues are:

1. some early gates are judging a different trade than the one we actually execute
2. the main scan is still too dependent on 20-day freshness for some intraday options opportunities
3. the index engine has no fallback structure when UW zones are weak
4. some config surfaces imply flexibility that the code does not actually provide

So the fix order should be:

1. clean up gate semantics first
2. add missing structure/fallback logic second
3. only then tune thresholds

---

## Fix Now

These are the highest-ROI changes and are safe to prioritize immediately.

### 1. Make the active paper-options path internally honest

**Problem**

The live paper-options runtime is on the mechanical approval path, but Step 4 still carries an ML-confidence gate built from placeholder confidence.

**Why this matters**

- it creates false precision
- PDT caution logic is using a synthetic confidence
- it makes logs and reviews sound more model-driven than the runtime really is

**Where**

- [settings.alpaca-options.yaml](../config/settings.alpaca-options.yaml)
- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [strategy/signal_gate.py](../strategy/signal_gate.py)

**Change**

- for mechanical paper options mode, neutralize or bypass the ML-confidence check in Step 4
- explicitly label the path as mechanical in logs, telemetry, and docs

**Expected payoff**

- cleaner decision semantics
- better debugging
- fewer false conclusions during replay/review

---

### 2. Stop using fake option economics in Step 4

**Problem**

Step 4 uses placeholder `expected_return` and `execution_cost`, then later Step 10 evaluates the real contract with real economics.

**Why this matters**

- early R/R and edge gates can block good trades for fake reasons
- weak trades can survive early because placeholder execution cost is too forgiving

**Where**

- [engine/scan_cycle.py](../engine/scan_cycle.py)
- [strategy/signal_gate.py](../strategy/signal_gate.py)

**Change**

- downgrade Step 4 for options to "underlying-quality and structure-quality only"
- move real option R/R / edge judgment to the point where a live contract exists
- keep the existing Step 10 option-economics veto as the binding contract-quality layer

**Expected payoff**

- better consistency between approval and execution
- fewer false negatives and false positives caused by placeholder contract assumptions

---

### 3. Clean up misleading config knobs

**Problem**

Some config suggests behavior that is not actually live or not actually supported.

Examples:

- UW side-flexibility config suggests broader behavior than the classifier actually allows
- active profile layering makes it easy to misread what is truly enabled without checking every merged profile

**Why this matters**

- replay tuning becomes misleading
- operator expectations drift away from real code behavior

**Where**

- [config/settings.base.yaml](../config/settings.base.yaml)
- [config/settings.alpaca-options.yaml](../config/settings.alpaca-options.yaml)
- [strategy/whale_filter.py](../strategy/whale_filter.py)

**Change**

- make profile-layered feature flags easier to audit so it is obvious when a path like `macro_momentum` is active through one profile and only tuned in another
- rename or remove config that does not materially change classifier behavior

**Expected payoff**

- more trustworthy configs
- easier strategy review
- cleaner replay interpretation

---

## Fix Next, But Carefully

These are high-value strategy improvements, but they affect trade behavior and should be implemented with targeted replay or staged rollout.

### 4. Broaden the recovery-breakout rescue carefully

**Problem**

The current recovery-breakout rescue is narrower than it sounds. It is effectively tied to a bullish UW-created thesis path.

**Why this matters**

- good stale bullish recoveries can still die if they are not born through the exact UW Minervini-bypass path
- strategy behavior is narrower than the concept described in review conversations

**Where**

- [engine/scan_cycle.py](../engine/scan_cycle.py)

**Change**

- decide whether the recovery-breakout rescue is meant to be:
  - `UW-created-only`, or
  - a broader stale-bullish recovery exception
- if broader, allow it for standard bullish candidates that show the same prior-day-high + VWAP + breakout-quality behavior

**Guardrails**

- keep it `CALL`-only at first
- keep reduced size
- do not remove the breakout-quality checks

**Expected payoff**

- better capture of real intraday recovery names
- less dependence on exact thesis-source plumbing

**Needs replay?**

Yes. This changes what can pass freshness.

---

### 5. Reduce dependence on the single latest 5-minute bar

**Problem**

The current recovery-breakout check can fail a developing move because the latest bar is not the strongest bar, even if the overall reclaim is valid.

**Why this matters**

- strong setups can be rejected for timing noise
- TSLA-style reclaim behavior is often a sequence, not one perfect bar

**Where**

- [engine/scan_cycle.py](../engine/scan_cycle.py)

**Change**

- allow a small confirmation window instead of relying so heavily on just the latest 5-minute bar
- examples:
  - strongest of last 2 bars
  - 2-bar breakout quality
  - latest close above level plus recent-window volume expansion

**Expected payoff**

- fewer false rejections on developing recoveries

**Needs replay?**

Yes.

---

### 6. Add fallback structure to the index engine

**Problem**

When trusted UW zones are weak, especially for `QQQ`, the engine has nothing to trade against.

**Why this matters**

- leads directly to `no_resistance_zone` / `no_support_zone`
- creates many empty cycles even when price is tradable

**Where**

- [engines/index_reaction/runtime.py](../engines/index_reaction/runtime.py)
- [engines/index_reaction/snapshot_builder.py](../engines/index_reaction/snapshot_builder.py)

**Change**

- add fallback structure for indexes:
  - prior-day high/low
  - opening range
  - VWAP reclaim / rejection levels
- use fallback structure only when trusted flow-derived zones are weak or absent

**Expected payoff**

- more usable index setups
- less complete dependency on UW zone quality

**Needs replay?**

Yes, but this is the highest-value index change.

---

### 7. Replace the hard 1-minute volume block with a more stable confirmation model

**Problem**

The index trigger blocks very early on a noisy short-window volume ratio.

**Why this matters**

- borderline-valid tape gets rejected too easily
- a lot of no-trade cycles are volume-noise failures, not thesis failures

**Where**

- [engines/index_reaction/trigger_engine.py](../engines/index_reaction/trigger_engine.py)

**Change**

- replace the current hard gate with something more stable, for example:
  - `1-minute ratio OR 5-minute expansion`
  - or evaluate volume after zone/state screening instead of before

**Expected payoff**

- fewer false no-trades in indexes
- more stable trigger behavior

**Needs replay?**

Yes.

---

### 8. Soften index state classification

**Problem**

The index state model is too binary and falls into `neutral` too often.

**Why this matters**

- even usable directional pressure becomes non-tradable
- the engine loses nuance once low-trust rows are filtered out

**Where**

- [engines/index_reaction/snapshot_builder.py](../engines/index_reaction/snapshot_builder.py)

**Change**

- add softer states like:
  - `lean_bullish`
  - `lean_bearish`
- or reduce the dominance requirement before collapsing to `neutral`

**Expected payoff**

- better survival of real-but-not-perfect index flow states

**Needs replay?**

Yes.

---

## Leave Alone For Now

These are areas I would not change yet.

### 9. Do not loosen broad stale-breakout thresholds globally

**Reason**

Past replay already showed that broad loosening tends to admit too many weak trades.

**What to avoid**

- globally reducing stale breakout distance requirements
- globally weakening continuation follow-through thresholds

**Why**

This changes the meaning of the lane instead of improving the lane.

---

### 10. Do not broaden bearish recovery / breakdown rescue yet

**Reason**

Bullish recovery rescue already has enough moving parts. A mirrored bearish version would add more complexity before we have measured the bullish side cleanly.

**Why**

- downside false starts are common
- options premium burn is fast on failed bearish anticipation

So keep the current recovery logic asymmetric for now.

---

### 11. Do not lower UW strong-premium thresholds globally yet

**Reason**

Today’s misses do not show a clean “premium threshold is slightly too high everywhere” pattern.

**Why**

Many misses were price-confirmation failures, not premium-threshold misses.

Lowering the threshold broadly would likely add noise before it adds edge.

---

## Recommended Order of Work

If we want the cleanest path, I would do this in order:

1. Remove or neutralize fake ML-confidence behavior in mechanical paper mode
2. Move real options R/R and edge judgment closer to real contract availability
3. Clean misleading config surfaces
4. Add index fallback structure
5. Improve index volume confirmation model
6. Soften index state classification
7. Replay-test a broader recovery-breakout rescue
8. Replay-test a less brittle recovery-breakout confirmation window

---

## What should be code changes vs replay work

### Safe code cleanup now

- mechanical-mode ML gate cleanup
- config cleanup / naming cleanup
- strategy docs matching real runtime

### Needs replay before rollout

- broader recovery-breakout rescue
- 2-bar recovery-breakout confirmation
- index fallback structure
- index volume model changes
- index state-model changes

---

## Success criteria

We should judge these fixes by these outputs:

### Main scan

- fewer false “good idea, wrong gate reason” blocks
- cleaner attribution between:
  - structure fail
  - freshness fail
  - contract fail
  - macro fail
- better consistency between Step 4 approval and Step 10 execution

### Index engine

- fewer `no_zone` dead cycles
- fewer `neutral` collapses when directional context exists
- fewer volume-ratio near-miss no-trades
- still low false-entry rate

---

## Bottom line

The strategy does not mainly need looser thresholds. It needs cleaner gate semantics in the main scan, and a more complete structure model in the index engine.
