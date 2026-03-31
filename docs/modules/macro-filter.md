# Module Doc: `strategy/macro_filter.py`

> **Last updated**: 2026-03-30
> **Lines**: 275
> **Entry point**: `macro_filter.check(regime, vix, ticker, spy_intraday_return)` — singleton `macro_filter = MacroFilter()`

---

## 1. Purpose

`macro_filter.py` is the **market-level environment gate**. It enforces conditions
under which no trade should be opened regardless of signal quality — conditions that
are systemic, not stock-specific. By the time a signal reaches this filter it has
already cleared the mechanical signal gate, which evaluates setup structure. The macro
filter asks a different question: even if the setup is valid, is today a day we should
be in the market at all?

It is the last environmental veto before AI conviction is used. It does not score signals
or assess setup quality — it is a binary gate with one optional partial-size reduction.

The filter is deliberately separate from the signal gate to keep responsibilities
distinct: signal gate = "is the setup structurally sound?" macro filter = "is the
environment safe enough to trade today?"

---

## 2. Inputs

### `check` parameters

| Parameter | Type | Source |
|-----------|------|--------|
| `regime` | `Regime` | `RegimeClassifier` result, passed from scan_cycle |
| `vix` | `float` | Current VIX level from live snapshot |
| `ticker` | `str` | Ticker being evaluated (used for earnings lookup) |
| `spy_intraday_return` | `float \| None` | SPY % change from today's open; `None` → circuit breaker skipped |

### Internal state
`self._earnings_cache: dict[tuple[str, str], bool]` — `(ticker, date_str)` → `date | None`.
Populated per call; cleared by `clear_cache()` at the start of each trading day.

### Settings consumed
- `settings.earnings.entry_blackout_days_before` — how many calendar days before earnings to block
- `settings.is_paper` + `settings.paper_test_ignore_fomc` — paper-mode FOMC day override (does NOT bypass staleness guard)
- `_FOMC_DATES` — hardcoded module-level set of FOMC statement release dates (currently 8 dates for 2026)

---

## 3. Outputs

```python
@dataclass
class MacroFilterResult:
    allowed: bool
    size_multiplier: float  # 1.0 = full, 0.5 = half, 0.0 = blocked
    reason: str
    checks: dict[str, bool]  # keys: regime_crisis, fomc_clear, earnings_clear,
                              #       circuit_breaker_clear, all_passed
```

- `allowed=False` with `size_multiplier=0.0` on any hard block.
- `allowed=True` with `size_multiplier=0.5` on HIGH_VOL regime.
- `allowed=True` with `size_multiplier=1.0` when all checks pass and regime is NORMAL.
- `checks` dict records each check result for audit regardless of early exit.

---

## 4. Decisions It Owns

### Complete check sequence

The five hard blocks execute in fixed order. The first block encountered returns
immediately — later checks are NOT evaluated after a block.

```
1. CRISIS regime
   └── regime == Regime.CRISIS → BLOCK "Regime is CRISIS (VIX=X)"
       checks["regime_crisis"] = False

2a. FOMC calendar staleness guard
    ├── _fomc_year_is_covered(today.year) is False?
    │   └── BLOCK "fomc_dates_stale: no FOMC dates configured for <year>
    │          (covered years: [...]) — update _FOMC_DATES in macro_filter.py"
    │       checks["fomc_clear"] = False
    └── covered → proceed to 2b

2b. FOMC meeting day
   ├── today in _FOMC_DATES?
   │   ├── settings.is_paper AND paper_test_ignore_fomc → LOG override, continue
   │   └── otherwise → BLOCK "FOMC meeting day (YYYY-MM-DD)"
   └── checks["fomc_clear"] = not is_fomc

3. Earnings blackout
   ├── _find_upcoming_earnings(ticker, today) returns a date?
   │   ├── days_away == 0 → BLOCK "{ticker} reports earnings today"
   │   └── days_away > 0 → BLOCK "{ticker} reports earnings in N days — entry blocked X days before"
   ├── API error → assume no earnings (fail-open), cache None, continue
   └── checks["earnings_clear"] = (earnings_date is None)

4. Circuit breaker
   ├── spy_intraday_return is None → SKIP (check not evaluated)
   ├── spy_intraday_return <= -0.07 → BLOCK "Circuit breaker: SPY down X% intraday"
   └── checks["circuit_breaker_clear"] = not circuit_breaker

Size reduction (not a block):
   ├── regime == Regime.HIGH_VOL → size_multiplier = 0.5
   │   "HIGH_VOL regime — size reduced to 50% (VIX=X)"
   └── else → size_multiplier = 1.0

→ MacroFilterResult(allowed=True, ...)
```

### FOMC calendar and staleness guard

`_FOMC_DATES` is a module-level set containing statement release days (the second day
of each two-day meeting). Currently covers 2026 (8 dates). Must be manually extended
each calendar year before trading begins. There is no dynamic calendar API fetch.

When `today.year` has no entries in `_FOMC_DATES`, hard block 2a fires immediately with
reason `fomc_dates_stale: no FOMC dates configured for <year> (covered years: [...]) —
update _FOMC_DATES in macro_filter.py`. This turns a silent regression into an
observable, logged block. The block fires before earnings and circuit-breaker checks.

Helper functions:
- `_fomc_covered_years() -> frozenset[int]` — set of years with at least one entry
- `_fomc_year_is_covered(year: int) -> bool` — True when year is represented

Paper override: `settings.paper_test_ignore_fomc = True` causes FOMC day (2b) to log a
warning but not block. This only applies when `settings.is_paper` is also True. The
staleness guard (2a) is NOT bypassed by the paper override.

### Earnings blackout window

The check covers `today` through `today + entry_blackout_days_before` calendar days.
The soonest upcoming earnings date within that window blocks the trade. This means:
- If today = earnings day (days_away == 0): blocked with "today" message.
- If earnings is in 1–N days: blocked with "N days" message.
- If earnings is beyond the window: not blocked.

Earnings data comes from `finnhub.get_earnings_calendar(ticker)`. On any exception,
the function returns `None` (fail-open), caches the `None`, and continues. This prevents
Finnhub API degradation from halting all trading.

### Circuit breaker

Uses SPY intraday return (open-to-current) compared against `_CIRCUIT_BREAKER_PCT = -0.07`
(NYSE Level 1 halt threshold). If `spy_intraday_return is None`, the check is skipped
entirely — not failed. The caller (scan_cycle) is responsible for providing this value.

### HIGH_VOL size reduction

When regime is `Regime.HIGH_VOL` and all hard blocks pass, `size_multiplier` is set to
`0.5`. The trade is allowed but at half size. This multiplier is consumed in
`scan_cycle.py` as a separate factor stacked on top of the position sizer's multipliers.

---

## 5. What It Does NOT Own

- **Regime classification** — `Regime` is determined by `RegimeClassifier` (NORMAL / HIGH_VOL /
  CRISIS / MEAN_REVERSION); macro_filter only reads it
- **VIX level sourcing** — VIX is fetched by scan_cycle from live snapshots and passed in
- **Signal quality** — confirming indicators, ML confidence, setup structure, R/R are all
  evaluated in signal_gate before this filter runs
- **Per-trade risk sizing** — the `size_multiplier` is returned for the caller to apply;
  this module does not modify position size directly
- **FOMC calendar sourcing** — `_FOMC_DATES` is hardcoded; no external calendar fetch; must be extended annually
- **Earnings data sourcing** — delegates to `finnhub.get_earnings_calendar`; does not compute
  or cache earnings estimates

---

## 6. Upstream Callers

**Production**: `engine/scan_cycle.py` — Step 6, once per signal that passed AI verdict:

```python
macro_result = await macro_filter.check(
    regime=regime,
    vix=vix_level,
    ticker=sig.ticker,
    spy_intraday_return=spy_intraday_return,
)
if not macro_result.allowed:
    # signal dropped; recorded in scan_summary["gate_blocked"]
```

`clear_cache()` is called at the start of each trading day from `run_paper.py` or
the scan cycle's pre-market phase.

**Tests**: `tests/unit/test_macro_filter.py`.

---

## 7. Downstream Effects

- `allowed=False` → scan_cycle drops signal; records to `scan_summary["gate_blocked"]`
  with reason from `macro_result.reason`
- `allowed=True` with `size_multiplier < 1.0` → scan_cycle writes
  `macro_result.size_multiplier` to `signal.fingerprint["macro_size_multiplier"]`;
  `portfolio_constructor` reads this per-signal and multiplies it into the allocation
  risk budget, which then flows to the position sizer via `risk_budget_override`
- `macro_result.checks` dict is included in the structured log line per signal for
  postmortem analysis

---

## 8. Risk Notes

### FOMC dates require annual maintenance

`_FOMC_DATES` currently covers 2026 (8 dates). If the bot runs in 2027 without adding
that year's dates, the staleness guard (hard block 2a) fires on the first trade attempt
and blocks all trading until the set is updated. This is observable in logs at ERROR
level and in Telegram alerts. Silent pass-through is prevented by design.

### Earnings check is fail-open on API errors

Any exception from `finnhub.get_earnings_calendar` causes the filter to assume no
earnings and continue. This is an explicit design choice (noted in the code comment)
to prevent Finnhub outages from blocking all trading. The tradeoff: if Finnhub is
consistently returning errors, earnings-day trades will not be blocked.

### Circuit breaker check requires caller to provide SPY return

If `spy_intraday_return is None`, the circuit breaker check is silently skipped without
logging. Scan_cycle must supply this value; if it is missing due to a snapshot fetch
failure, market crashes on SPY will not trigger the hard block.

### HIGH_VOL multiplier is 0.5x — but CRISIS is 0.0x (different code paths)

CRISIS is a hard block (returns `allowed=False`). HIGH_VOL is a size reduction
(`allowed=True, size_multiplier=0.5`). MEAN_REVERSION regime has no effect here —
macro_filter treats it the same as NORMAL. MEAN_REVERSION's trading implications
(blocking directional reversals) are enforced in `signal_gate.py` check 10.

### Earnings cache is per-day per-ticker, not invalidated between cycles

The cache key is `(ticker, date_str)`. Within a single trading day, the same
(ticker, date) result is returned from cache on every subsequent call. If an earnings
date is announced or revised mid-day, the cached value is stale until `clear_cache()`
is called (typically only at day start).

---

## 9. Candidate Cleanup Notes

- `_FOMC_DATES` must be extended each year before trading begins; the staleness guard
  (hard block 2a) provides an observable failure when this is missed — but it blocks
  all trading rather than gracefully degrading; loading from an external calendar source
  would eliminate the annual maintenance burden entirely
- The `paper_test_ignore_fomc` attribute is accessed via `getattr(settings, ..., False)`,
  which means it is not validated by Pydantic and has no schema guarantee — it should be
  a proper field on the settings model
- `_find_upcoming_earnings` picks the **soonest** earnings date in the blackout window.
  If a ticker has two events in the window (e.g., pre- and post-market on different days),
  only the soonest blocks. This is correct but the logic iterates all entries linearly
  rather than breaking early
- `get_status()` provides a diagnostic dict for monitoring but is not called from
  scan_cycle or any dashboard connector — it is dead production code until wired up
- The `clear_cache()` call responsibility is split: the method exists on the singleton
  but the call site is in run_paper.py. If a new entry point (e.g., live trading) is
  added without calling `clear_cache()`, stale earnings results persist indefinitely
