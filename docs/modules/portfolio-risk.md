# Module Doc: `risk/portfolio_risk.py`

> **Last updated**: 2026-03-30
> **Lines**: 582
> **Entry point**: `portfolio_risk.check_new_entry(...)` — singleton `portfolio_risk = PortfolioRisk()`

---

## 1. Purpose

`portfolio_risk.py` is the portfolio-level risk enforcement layer. It answers one
question: is it safe to open a new position *given the current portfolio state*?

It enforces **eight distinct rule families** across two stages:
- Pre-execution normalized candidate screening (Step 4 in scan_cycle — uses 1 contract)
- Exact-size execution gate (Step 10 in scan_cycle — uses actual contract count)

It is not a filter on signal quality. It is not responsible for position sizing.
It is the last structural safety net before an order is placed.

---

## 2. Inputs

### State held internally
`self.open_positions: list[OpenPosition]` — updated each cycle via `update_positions`.
Each `OpenPosition` carries:
- `ticker`, `gics_sector`, `beta`, `contracts`
- `daily_returns: list[float] | None` — recent daily returns for EWMA correlation
- `asset_class` — `"us_equity"` or `"option"`
- `option_exposures: list[OptionExposure]`
- `option_greeks_complete: bool`

### Per-call inputs to `check_new_entry`

| Parameter | Type | Purpose |
|-----------|------|---------|
| `ticker` | `str` | Duplicate check |
| `gics_sector` | `str` | Sector limit check |
| `beta` | `float` | Beta cap contribution |
| `daily_returns` | `list[float] \| None` | Correlation check (skipped if None or < 3 points) |
| `asset_class` | `str` | `"option"` activates Greek exposure caps |
| `candidate_option_exposure` | `OptionExposure \| None` | Pre-built exposure record for the candidate |
| `account_value` | `float \| None` | Required for premium % caps |
| `fail_closed_on_missing_option_greeks` | `bool` | Hard-block when Greeks are missing/incomplete |

### Settings consumed
- `settings.risk.*` — max open, sector, beta, correlation, all Greek caps
- `settings.trade_mode` — routes to options policy limits when in options mode
- `is_aggressive_paper_options_mode()` — if True, bypasses constraints 4–7 after Greek caps pass

---

## 3. Outputs

```python
@dataclass
class PortfolioCheckResult:
    allowed: bool
    reason: str
    sector_count: int = 0
    max_correlation: float = 0.0
    portfolio_beta: float = 0.0
    portfolio_greek_snapshot: PortfolioGreekSnapshot | None = None
    post_trade_portfolio_greek_snapshot: PortfolioGreekSnapshot | None = None
    candidate_option_exposure: OptionExposure | None = None
```

`portfolio_greek_snapshot` — the book state before adding the candidate.
`post_trade_portfolio_greek_snapshot` — the book state after adding the candidate
(only populated when option caps were evaluated).

Both snapshots are passed back to `scan_cycle.py` and written into the
`ExecutionIntent` for audit purposes.

---

## 4. Decisions It Owns

### Complete check order in `check_new_entry`

```
0.  Duplicate ticker
    └── any(p.ticker == ticker) → BLOCK "duplicate ticker: X already open"

0b. Option exposure caps (only when asset_class == "option")
    ├── candidate_option_exposure is None AND fail_closed → BLOCK "missing option exposure"
    ├── open book or candidate has missing Greeks AND fail_closed → BLOCK (lists missing symbols)
    ├── account_value is None or <= 0 → BLOCK "missing account value"
    └── _check_option_exposure_caps(post_snapshot) → BLOCK on first cap exceeded
            │
            ├── abs(portfolio net delta) > max_abs_portfolio_net_delta_shares
            ├── abs(ticker net delta)    > max_abs_ticker_net_delta_shares
            ├── gross premium            > account_value × max_gross_premium_pct_equity
            ├── ticker gross premium     > account_value × max_ticker_gross_premium_pct_equity
            ├── single-expiry premium    > account_value × max_single_expiry_premium_pct_equity
            ├── front-week premium       > account_value × max_front_week_premium_pct_equity
            ├── gross vega               > max_gross_vega_dollars_per_iv_point  (if cap > 0)
            ├── ticker gross vega        > max_ticker_gross_vega_dollars_per_iv_point  (if cap > 0)
            └── gross gamma (1% move)    > max_gross_gamma_1pct_dollars  (if cap > 0)

    [NOTE: steps 0 and 0b always run. Aggressive paper does NOT skip them.]

    is_aggressive_paper_options_mode()? → PASS "ok_aggressive_paper_options"
    [Steps 1–4 below are BYPASSED in aggressive paper mode]

1.  Max open positions
    └── len(open_positions) >= max_pos → BLOCK

2.  Sector limit
    └── sector_count >= max_sector → BLOCK

3.  Correlation
    └── max EWMA correlation with any open position > correlation_block_threshold → BLOCK

4.  Portfolio beta cap
    └── current_beta + abs(beta) > beta_cap → BLOCK

    → PASS "ok"
```

### Duplicate ticker rule
Enforced unconditionally — no mode bypass. A ticker is either open or it is not.
This is the only rule that uses equality on the ticker string rather than counting.

### Sector limit
Counts open positions by `gics_sector` string (exact match). The limit is
`max_per_sector` from the active options policy or stock risk config.
A second position in the same sector is allowed up to the limit (e.g., limit=2 means
positions 1 and 2 are allowed, position 3 is blocked).

### Portfolio beta cap
Uses **sum of absolute underlying betas** — one weight per underlying, not delta-weighted.
Rationale (documented in code): raw contract count is a poor proxy for directional
risk exposure. A 5-contract option position counts the same as a 1-contract position
in the beta sum. The cap is a name-count proxy for broad market directionality, not
a dollar-delta calculation.

### Correlation check
EWMA correlation (span=`correlation_lookback_days`) between the candidate's daily returns
and each existing position's daily returns. If any pairwise correlation exceeds
`correlation_block_threshold`, the entry is blocked. The check requires `daily_returns`
to be provided and have at least 3 data points; if not provided, the check is silently
skipped (max_corr stays 0.0).

### Option-book concentration caps
Nine separate caps are checked in sequence; the first exceeded produces a hard block.
All caps are evaluated against the **post-trade snapshot** (existing book plus the
candidate exposure). This means: if the book is already near a cap, even a small
candidate can trigger the block.

Premium caps are expressed as percentages of `account_value`. Vega and gamma caps are
absolute dollar amounts. All three (vega, gamma) are conditionally enforced — the cap
only applies when the configured threshold is > 0.

### Normalized candidate precheck vs exact-size recheck
`check_new_entry` does not know whether it is being called as a precheck or the binding
check. The caller decides what `candidate_option_exposure.contracts` is.
- **Step 4 (signal gate)**: caller passes `contracts=1` — cheap early screen to catch
  clear overloads before AI evaluation.
- **Step 10 (execution)**: caller passes actual planned contracts plus same-cycle
  already-filled positions — binding enforcement.

The same `_check_option_exposure_caps` runs in both stages. Any cap that passes at
`contracts=1` could still fail at the exact size.

### Aggressive paper bypass scope
When `is_aggressive_paper_options_mode()` is True:
- Steps 0 and 0b (duplicate ticker + option caps) **still run**.
- Steps 1–4 (max open, sector, beta, correlation) are **bypassed**.

This means aggressive paper mode trades can pile up same-sector and high-beta positions,
but Greek concentration is still enforced.

---

## 5. What It Does NOT Own

- **Position sizing** — does not compute contracts, risk budget, or multipliers
- **Signal quality** — does not evaluate IV, setup strength, or directional conviction
- **Allocation ranking** — does not score or prioritize candidates against each other
- **Portfolio construction** — does not decide how many total trades to allocate
- **PDT enforcement** — `risk/pdt_counter.py` owns that
- **Kill-switch drawdown** — `risk/drawdown_tracker.py` and `risk/kill_switch.py` own that
- **Sector/beta tracking during allocation** — `portfolio_constructor.py` maintains its
  own running counters during the allocation pass (see overlap note in Section 8)

---

## 6. Upstream Callers

Both calls are in `engine/scan_cycle.py`:

**Step 4 — signal gate precheck** (line ~2357 region):
```python
candidate_option_exposure = _build_candidate_option_exposure(signal, option_quote, contracts=1)
result = await signal_gate.evaluate(
    ..., candidate_option_exposure=candidate_option_exposure, ...
)
```
The signal gate internally calls `portfolio_risk.check_new_entry` with the 1-contract
normalized exposure. `fail_closed_on_missing_option_greeks=True`.

**Step 10 — execution gate** (line ~3295 region):
```python
portfolio_risk.update_positions(option_check_positions)
exposure_check = portfolio_risk.check_new_entry(
    ticker=..., contracts=contracts_for_execution, ..., fail_closed_on_missing_option_greeks=True
)
```
Uses exact contract count plus same-cycle fills in the position list.

`portfolio_risk.update_positions(...)` is called multiple times per cycle:
- At Step 4 start (with live broker positions)
- At Step 10 for each candidate (with same-cycle fills appended)

---

## 7. Downstream Effects

- `allowed=False` → signal is dropped at the current pipeline stage; not retried
- `portfolio_greek_snapshot` and `post_trade_portfolio_greek_snapshot` are passed into
  `ExecutionIntent` for audit logging
- `candidate_option_exposure` is forwarded to fill tracking for book-keeping

---

## 8. Risk Notes

### `resolve_active_portfolio_limits` is duplicated
An identical function `resolve_active_portfolio_limits` exists in both `risk/portfolio_risk.py`
(line 33) and `strategy/portfolio_constructor.py` (line 247). They read from the same
settings and return the same values. Any change to limit resolution must be applied in
both files or the two stages will diverge.

### Constructor and portfolio_risk apply the same rules against different state
`portfolio_constructor.py` checks sector and beta during the allocation pass using
`risk_state` (built at cycle start from DB). `portfolio_risk.check_new_entry` checks the
same rules against live broker positions fetched by `execution_broker.get_positions`.
If the DB state is stale relative to live positions, the two passes can produce different
results for the same candidate. The execution gate (portfolio_risk) is binding; the
constructor pass is advisory.

### Correlation check is silently skipped when returns are absent
If `daily_returns` is None or has fewer than 3 points, the correlation check does not run
and does not log a warning. A portfolio of highly correlated positions will not be detected
if return history is missing for any position. This is a data-quality dependency that is
easy to miss since the function returns `max_corr=0.0` rather than signaling the skip.

### Option Greek caps use the `post_trade` snapshot, not an incremental check
The entire existing book's Greek exposure is re-aggregated on every call to
`check_new_entry`. For a cycle with many candidates, this is O(n) per candidate where n
is the size of the options book. There is no incremental update path.

### `fail_closed_on_missing_option_greeks=True` can over-block in live trading
When the Alpaca/broker feed returns partial Greeks (common during illiquid hours), the
hard-close flag causes any candidate to be blocked if the existing book OR the candidate
has incomplete Greeks. In paper mode this is conservative; in live mode it can block
legitimate trades when feed quality degrades.

---

## 9. Candidate Cleanup Notes

- `resolve_active_portfolio_limits` should be extracted to a single shared location (e.g.,
  `risk/limits.py`) and imported by both `portfolio_risk.py` and `portfolio_constructor.py`
- `_check_option_exposure_caps` has nine sequential checks; each is independent but all
  return the same type. A list-of-checks pattern would make it easier to add new caps
  without touching the method body
- `build_option_exposure` and `build_portfolio_greek_snapshot` are pure builder functions
  but live in `portfolio_risk.py`. They are also called directly from `scan_cycle.py`.
  These utility builders would be cleaner in `core/models.py` or a dedicated `risk/builders.py`
- The `OpenPosition` dataclass is defined here even though it is used as input by both
  this module and the signal gate. It is conceptually a data model, not a risk-policy type
