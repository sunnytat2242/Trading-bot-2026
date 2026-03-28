# strategy/ — Strategy Module

**Status:** Active runtime package

## Purpose

Implements the strategy layer used by the live options-first trading runtime: market regime classification, signal qualification, macro/trend filters, options-mode policy, AI verdict handling, and portfolio construction.

This file replaces the older phase-based stub description. When this overview and code disagree, trust the code and tests in this package.

## Main Files

### `regime_classifier.py`

Rules-based regime classifier using ADX, Hurst, VIX history, and SPY return context. Publishes regime-change events and exposes regime-specific size multipliers and active-model hints.

### `signal_gate.py`

Final pre-trade checklist. Enforces confirmation, edge, risk/reward, portfolio-risk, PDT, drawdown, and options-exposure checks before a candidate can move toward execution.

### `minervini_filter.py`

Trend-template helpers used by the signal gate and scan flow.

### `macro_filter.py`

Macro and event-level filters used to reduce or block exposure in riskier environments.

### `options_policy.py`

Resolves runtime options-mode policy from active settings and profiles. Used to adjust caps and behavior for aggressive vs stable options workflows.

### `ai_verdict.py`

Shared AI-approval types and helpers used when converting approved candidates into execution-ready decisions.

### `portfolio_constructor.py`

Ranks approved signals, applies portfolio caps, and produces allocation decisions with explicit reasons.

## Primary Consumers

- `engine/scan_cycle.py`
- `scripts/run_paper.py`
- manual or operator-triggered flows that need signal approval and allocation decisions

## Notes

- Older design notes in `docs/` with dated or phase-oriented filenames are historical context only.
- The package is no longer “stubs only”; the docstrings and tests are the best source for exact behavior.
