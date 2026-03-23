# Multi-Agent Strategy Review

Date: 2026-03-22

Scope reviewed:
- `scripts/run_local_options_daily_backtest.py`
- `docs/SYSTEM_DESIGN_REVIEW.md`
- `logs/local_options_daily_backtest_20260322_071029_472661.json`
- `logs/local_options_daily_backtest_20260322_071804_114681.json`
- `logs/etf_sweep_20260322_073312_682427.json`

Review personas:
- trend-following systematic trader
- options risk manager / vol trader
- skeptical quantitative researcher
- live trading portfolio manager / execution operator

## Executive Takeaway

The reviewers agreed on the main point: the failures are real and mostly algorithmic, but the current backtest harness is not realistic enough to justify a large strategy rewrite from one round of results alone.

There was strong agreement on two different levels of work:
- the strategy logic has real problems, especially ETF bearish entries, stale stock entries, extension-biased ranking, and premium-only exits
- the research harness also has real problems, especially same-day signal/entry coupling, daily-only exit sampling, and weak portfolio-state modeling

That means the next step should stay feedback-driven:
- fix the research validity gaps that can invalidate conclusions
- then change only the strategy components that all reviewers independently converged on
- then rerun lane-specific validation with a cleaner protocol

## Consensus Findings

### 1. ETF bearish logic is the weakest part of the system

Consensus:
- the ETF sleeve is structurally bad in the reviewed runs
- the ETF engine is effectively a one-sided bearish lane
- the current ETF trigger is too weak for buying puts

Why reviewers agreed:
- ETF direction is constrained to puts only
- the ETF trigger requires only mild short-term weakness
- there is no strong higher-timeframe bearish requirement in the ETF-specific rule
- the ETF sweep stayed negative across all tested variants

Implication:
- do not treat the ETF issue as a simple parameter problem
- treat it as a lane design problem

### 2. Stock entries are condition-based, not event-based

Consensus:
- stock calls are often entered on names that satisfy trend conditions but do not have fresh entry confirmation
- the current implementation does not really use the logged short-term freshness knobs

Why reviewers agreed:
- the stock signal logic is dominated by trend/RS/proximity checks
- the ranking logic still rewards recent movement and extension
- the worst stock losses include calls entered with weak or negative short-term confirmation

Implication:
- separate "trend condition" from "entry event"
- add explicit freshness/confirmation logic before ranking and execution

### 3. The ranking function is biased toward extension

Consensus:
- `abs(ret5)` plus distance/proximity is not a good universal trade-quality score
- the same score is being used for both stock longs and ETF puts even though the failure modes differ

Implication:
- replace the current score with lane-specific ranking
- penalize stale or overextended setups

### 4. Premium-only exits are not controlling risk

Consensus:
- fixed option-premium TP/SL on daily marks is a major problem
- the configured stop is not the realized stop
- small wrong-way underlying moves are turning into outsized option losses

Implication:
- use underlying invalidation as the primary risk control
- keep premium stops as fail-safe protection, not the main trade manager
- do not trust current stop/take-profit labels as proof of live behavior

### 5. The stock sleeve is not robust yet

Consensus:
- the positive stock result is too concentrated in TSLA
- excluding TSLA, the stock sleeve is negative in the reviewed sample

Implication:
- require symbol breadth in future validation
- do not accept a redesign as successful if one symbol is carrying the book

## Consensus On Research Gaps

### 1. The reviewed backtest is not a faithful test of the live system

Common concerns:
- same-day close-derived features are used with same-day option-selection inputs
- exits are sampled daily, not on the live monitoring cadence
- design doc assumptions and tested config do not match

Implication:
- current results are still useful for diagnosis
- current results are not strong enough to justify broad architectural claims by themselves

### 2. Portfolio-state realism is too thin

Common concerns:
- open-book risk and gross premium are not modeled the way live trading claims to manage them
- ETF and stock sleeves can coexist without a clear hedge budget or sleeve intent
- cooldowns are symbol/contract-local rather than thesis- or sleeve-level

Implication:
- research should track aggregate open-book state
- ETF intent must be explicit: hedge sleeve or standalone alpha sleeve

## Disagreements And Qualifications

### 1. "Add IV rank check" is not the main next fix for this harness

The reviewers largely agreed that:
- the design doc is right that the live design review mentions a missing IV rank check
- but this backtest script already computes and uses an `iv_percentile` filter

Consolidated conclusion:
- IV logic may still need redesign
- IV gating is not the primary explanation for the reviewed losses

### 2. "Add regime alignment" is only partially right

The reviewers split here:
- trend/risk reviewers said ETF-specific regime alignment is clearly missing
- quant reviewer noted the script already has some market-bias logic for stocks, so "add regime alignment" is too vague

Consolidated conclusion:
- generic regime work is not the answer
- lane-specific regime logic is the answer
- ETF bearish logic specifically needs a stronger higher-timeframe downtrend requirement

### 3. Adaptive exits are plausible but not fully proven by this harness

The reviewers agreed that the current exit logic is weak.
They disagreed on how much the present daily backtest can prove about a better exit engine.

Consolidated conclusion:
- improving exits is justified
- claiming success from intraday-style exit ideas without a causal intraday replay would be premature

## Feedback-Driven Action Order

### Phase 1: Research validity fixes before broad strategy rewrites

Do first:
- define one exact decision timestamp for the backtest
- eliminate same-bar lookahead
- align code, docs, and logged parameters so active logic matches reported logic
- split ETF and stock evaluation into separate research tracks
- add portfolio-state accounting for open-book premium, open risk, lane caps, and concentration
- introduce a holdout-oriented validation protocol with ablations

Do not do yet:
- broad parameter tuning
- major exit-engine claims based only on daily-mark backtests
- global strategy rewrites justified by a single in-sample year

### Phase 2: Strategy changes that are already justified by reviewer consensus

ETF lane:
- require a real bearish regime before bearish ETF entries
- redesign ETF entries as fresh breakdown / failed-bounce setups, not shallow pullback shorts
- make ETF research separate from stock research
- consider defined-risk structures for bearish ETF exposure rather than assuming outrights are appropriate

Stock lane:
- require a fresh entry event on top of trend condition
- add short-term confirmation/freshness explicitly in code, not only in config fields
- penalize overextension and stale setups in ranking

Shared:
- replace one-size-fits-all ranking with lane-specific ranking
- move from premium-primary exits to underlying-invalidation-first exits
- replace symbol-only cooldowns with thesis- or sleeve-level cooldown logic

## Validation Standard Before Acting On Any "Improvement"

All reviewers converged on a stricter proof standard:
- lane-specific results must improve separately
- results must survive holdout periods
- results must not depend on one symbol
- stopped losses should resemble the intended stop more closely
- trade logs should include enough state to explain why the new rules are better

Required metrics in the next validation pass:
- by-lane expectancy
- by-symbol contribution
- concentration after removing top symbol
- MAE / MFE
- 1-day / 3-day / 5-day underlying follow-through
- stop overshoot distribution
- losses that occur on less than 1% adverse underlying move
- ablation results for each new rule

## Consolidated Recommendation

Do not jump straight from these reviews into a full application rewrite.

Use the reviews to drive a narrower sequence:
1. make the research harness causal and aligned with the documented strategy
2. isolate ETF and stock sleeves
3. implement only the strategy changes supported by consensus
4. rerun validation with explicit holdout and ablation rules

That preserves the feedback-driven approach and avoids swapping one unproven rule set for another.
