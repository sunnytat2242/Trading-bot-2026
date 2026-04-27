# Early Sector + B2 TDD Workflow - 2026-04-26

## Purpose

This document records the first test-driven implementation slice for the
early-sector momentum upstream workflow and the downstream B2 credit-spread
selector.

The design keeps the lifecycle separated:

1. early sector heat finds where institutions are active
2. early momentum ranks names inside the hot sector
3. ORB confirms the intraday entry
4. shadow telemetry feeds auto-promotion
5. B2 evaluates credit spreads only later, after a setup is `late_stable`

Early-sector entries must not directly create credit spreads.

## Tests Added First

Added focused unit tests for:

- sector heat ranking and broad-breadth requirements
- early momentum candidate admission and leveraged ETF option blocking
- ORB confirmation handoff only for admitted early-sector candidates
- top-N risk reservation and lower-rank skips
- shadow telemetry rows used by auto-promotion
- shadow forward-return enrichment using the existing near-miss return helper
- B2 environment blocking before spread ranking
- B2 multi-strike short-leg ranking and metadata persistence

Test files:

- `tests/unit/test_sector_heat.py`
- `tests/unit/test_early_momentum_workflow.py`
- `tests/unit/test_scan_cycle_early_sector_shadow.py`
- `tests/unit/test_credit_spread_b2_selector.py`

## Production Code Added

Added:

- `engine/sector_heat.py`
- `engine/early_momentum.py`
- `engine/credit_spread_b2.py`
- `scripts/enrich_early_sector_shadow.py`

Updated config:

- `config/settings.py`
- `config/settings.base.yaml`
- `config/settings.yaml`

Updated learning workflow:

- `learning/learning_runner.py`

## Guardrails

Early-sector momentum:

- requires sector heat
- requires near-breakout location
- requires VWAP support
- requires time-adjusted RVOL
- blocks leveraged ETF options by default
- blocks credit spreads from this lane
- uses a reserved premium bucket for only top-ranked candidates
- writes stable CSV rows for promotion review

B2 selector:

- blocks non-credit-spread expressions
- blocks non-`late_stable` setups
- blocks direct early-sector lane spreads
- blocks impulse setups
- blocks high intraday velocity
- blocks event-like IV/HV regimes
- blocks earnings proximity
- ranks multiple short strikes from the option chain
- persists spread environment and selected-strike metadata

## Current Boundary

This slice now implements tested production seams and scan-cycle shadow wiring.

Implemented scan-cycle shadow behavior:

- ranks early sector heat from the current snapshot set
- evaluates hot-sector basket names before the existing Minervini skip
- keeps the existing live trade path unchanged
- appends admitted shadow rows to `logs/early_sector_shadow.csv`
- de-duplicates rows by date, ticker, ORB reason, and ORB time
- records the shadow entry underlying price for later return measurement
- active config enables early-sector only as `shadow_mode: true` and
  `paper_only: true`

Implemented review/enrichment behavior:

- `scripts/enrich_early_sector_shadow.py` enriches shadow CSV rows in place
- enrichment reuses `engine.near_miss.compute_forward_returns_from_bars`
- enriched rows include `fwd_5m_return`, `fwd_15m_return`,
  `fwd_30m_return`, and `underlying_return_30m`
- the learning runner enriches `logs/early_sector_shadow.csv` before running
  the auto-promotion evaluator

Still intentionally separate:

- paper starter order creation for early-sector entries
- option-contract shadow tracking for `option_return_30m`
- B2 selector replacement of the legacy credit-spread contract fetcher

The next implementation slice should add exact shadow option-contract tracking
if we want `option_return_30m` from live shadow observations. Until then, live
shadow rows can support underlying-return review, while option-return promotion
checks still depend on playback or later contract-tracking data.
