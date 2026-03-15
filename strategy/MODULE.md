# strategy/ — Strategy Module

**Status:** Stubs only (Phase 2-3)
**Phase:** 2 (regime classifier) / 3 (signal gate, filters, portfolio construction)

## Purpose

Implements the trading rulebook — regime classification, signal qualification, trend filters, macro context, and portfolio construction. This is where trading rules become code.

## Files

### `regime_classifier.py` — Regime Detection (Stub)

**Import:** `from strategy.regime_classifier import regime_classifier`

**TODO: Implement in Phase 2** — Rule 9: Determines market regime before any trade.

**Regime classification rules:**
| Regime | Conditions |
|---|---|
| Trending | ADX > 25 |
| Mean-Reversion | Hurst < 0.45, ADX < 20 |
| High-Vol | VIX 70-89th percentile |
| Low-Vol | VIX < 20th percentile |
| Crisis | VIX >= 90th percentile OR SPY down > 3% |

Crisis = full stop. Each regime activates specific strategy components.

---

### `signal_gate.py` — Pre-Trade Checklist (Stub)

**Import:** `from strategy.signal_gate import signal_gate`

**TODO: Implement in Phase 3** — Rule 4: Every trade must pass ALL:
1. Minervini trend template (Stage 2 or Stage 4)
2. ML confidence >= 60%
3. 2+ confirming indicators
4. 3:1 R/R minimum (hard floor, no exceptions)
5. Edge threshold: expected return >= 2x execution cost
6. Pattern historical win rate >= 55% (or 80%+ confidence if < 30 occurrences)

---

### `minervini_filter.py` — Trend Template (Stub)

**Import:** `from strategy.minervini_filter import check_stage2, check_stage4`

**TODO: Implement in Phase 3** — Rule 4 trend filter:

**Stage 2 (bullish/calls):**
- Price above 50/150/200 MA
- Proper MA stack (50 > 150 > 200)
- 200 MA trending up 1+ month
- Price 30%+ above 52-week low

**Stage 4 (bearish/puts):** Mirror of Stage 2.

---

### `macro_filter.py` — Macro Context Filter (Stub)

**Import:** `from strategy.macro_filter import macro_filter`

**TODO: Implement in Phase 3** — Rule 5:
- **Hard sit-out:** VIX 90th pctile, FOMC day, earnings, circuit breaker
- **Reduced size:** VIX 70-89th pctile, sector weakness, Fed speech

---

### `portfolio_constructor.py` — Capital Allocation (Stub)

**Import:** `from strategy.portfolio_constructor import portfolio_constructor`

**TODO: Implement in Phase 3** — Rule 10:

Separates signal generation from allocation. Ranks candidates by:
```
alpha_score = (expected_return * confidence) / (risk_score * execution_cost)
```

Applies 6 portfolio constraints at allocation time:
1. Max 5 open positions
2. Max 2 per sector
3. Max 3 correlated positions
4. Portfolio beta cap (2.0)
5. Premium at risk cap (8%)
6. Daily slippage budget (0.5%)

## Dependencies

- `core/models` (Regime, Signal, FeatureVector)
- `config/settings` (all thresholds)
- `features/` (feature vectors as input)
- `risk/` (risk state for constraint checking)

## Consumed By

`scripts/run_paper.py` (main loop), `execution/` (qualified signals → orders).
