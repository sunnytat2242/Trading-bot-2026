# CLAUDE.md — AI Session Context for Trading-bot-2026

This file gives Claude Code the persistent context it needs to assist without
re-discovering architecture each session. Keep it in sync when you change
design decisions, add modules, or change thresholds.

---

## Project Overview

AI-driven swing options trading bot on high-volume S&P 500 stocks + ETFs.
Entry DTE window is **14–45 days** (aggressive policy) / **14–30 days** (stable policy).
Holds are managed by a profit ladder + time stop, typically closed within ~10 business
days regardless of expiry. Paper trading in Phase 1; live trading gated behind
performance metrics (150 trades, 3 months, ≥50% win rate, ≥0.8 Sharpe).

**Current phase**: Phase 1 — paper trading. ML (Phase 2) is stubbed.

**Identity note (2026-04-28)**: prior versions of this doc described the bot as
"0-DTE / weekly". That was never the live behaviour — `OptionsModePolicy.min_dte`
has been 14 since the policy was introduced. The 0-DTE wording was removed in the
strategy-audit pass; if you find lingering "0-DTE" claims anywhere, treat them as
documentation drift and update.

---

## Architecture Layers (dependency order, no upward imports)

```
config/          → settings.py (Pydantic v2) + settings.base.yaml
core/            → models.py, events.py, clock.py  (no internal deps)
db/              → connection.py (asyncpg pool)
data/            → connectors: alpaca.py, polygon_client.py, finnhub_client.py,
                   historical.py (yfinance backfill), market.py, normalizer.py
features/        → pipeline.py, technical.py, options_features.py (Phase 2 stub)
ml/              → ALL STUBS — Phase 2 only
engines/         → options/: direction.py, scanning.py, exits.py, models.py
                   scan_cycle.py (main trading loop)
execution/       → order_manager.py, fill_tracker.py
risk/            → position_sizer.py, kill_switch.py
strategy/        → signal_gate.py
monitoring/      → db_queries.py, attribution.py (Phase 5 stub)
scripts/         → leaf nodes; import everything above, never imported back
```

---

## Single Source of Truth for Instruments

**ALWAYS** use `config/instruments.py` for the watchlist.
Do NOT maintain separate lists in `init_db.py`, `full_backfill.py`, or scripts.

```python
from config.instruments import SEED_INSTRUMENTS
```

If you need to add/remove tickers, edit **only** `config/instruments.py`.

---

## Key Design Decisions (Why, not just What)

### RSI — Wilder's smoothing required
Uses EMA (α = 1/14), NOT simple average of gains/losses.
Requires **≥ 29 closes** to seed properly (14 for SMA seed + 15 warm-up bars).
Bar guard: `if len(closes) < 29: return 50.0`
Signal 2 bar guard (uses `closes[:-1]`): `if len(closes) < 30`
**Wrong**: `sum(gains[:14]) / 14` as final value — that's SMA RSI, off by 5-10 pts.

### Reversal trades bypass tape hard-block
`_score_underlying_setup(is_reversal=True)` skips the intraday direction check.
Fading the move IS the trade — tape contradiction is intentional.
Without `is_reversal`, reversal PUTs on up-trending stocks return score 0.0.

### VIX as 5th reversal signal (+0.20)
Bounce (CALL): VIX dropping ≥3% = fear unwinding = bullish confirmation.
Fade (PUT): VIX rising ≥3% = fear building = bearish confirmation.
Non-confirmation adds a note but does NOT block the trade.

### Reversal strength threshold: 0.55 (not 0.40)
At 0.40, a single RSI extreme passes on its own (0.35 + 0.20 VIX = 0.55 > 0.40).
At 0.55, requires at least 2 independent signals.
Configured via `settings.reversal.min_strength` (YAML + Pydantic).

### Gap regime guard (directional, not blanket)
Up-gap >1% blocks CALL bounces (chasing momentum).
Down-gap >1% blocks PUT fades.
Opposite-direction gaps PASS THROUGH — they support the reversal thesis.

### Options entry/exit horizon (NOT 0-DTE)
The bot enters **14–45 DTE** options (aggressive policy: `min_dte=14, max_dte=45`,
`preferred_dte=14–30`). Stable policy: `min_dte=14, max_dte=30`, `preferred_dte=18–28`.
See `strategy/options_policy.py`.

`risk.max_hold_days_options: 0` in `settings.base.yaml` is currently a **dead config
value** — no production code path consumes it. The functional time stop is
`OptionsModePolicy.time_stop_days` (10 business days for aggressive, 14 for stable),
enforced by `ExitStrategy.decide()` via `time_stop_days` / `time_stop_min_gain_pct`
on `ExitRules`. Stock-mode hold limit is `max_hold_days_stocks: 20`.

If you wire up `max_hold_days_options` later, treat it as an upper bound complementary
to the policy time stop — not a same-day expiry constraint.

### 200 MA slope tolerance: ±0.5%/month for Minervini Stage 2/4
The strict "200 MA must be trending up/down" check is relaxed by `_MA200_SLOPE_TOLERANCE = 0.005`
in `strategy/minervini_filter.py`.

- **Stage 4 (PUT entries)**: passes if `ma200 ≤ ma200_month_ago × 1.005` (rising ≤ 0.5%/mo).
  Stocks where the 200 MA has barely risen from prior uptrend momentum still qualify.
- **Stage 2 (CALL entries)**: passes if `ma200 ≥ ma200_month_ago × 0.995` (declining ≤ 0.5%/mo).
  A flat or marginally declining 200 MA no longer blocks call entries — this is a deliberate relaxation.

**Why**: +0.5%/month ≈ +6%/year is still effectively flat. +1%/month ≈ +12%/year is a real structural
bull trend that contradicts the Stage 4 thesis — those are blocked. Example calibration:
AMZN +0.3%, BA +0.4% → pass | TSLA +1.8%, AVGO +3.1% → blocked.

**Comparison window**: `ma200_month_ago = _sma(closes[:-22], 200)` (22 trading days ≈ 1 month).
When `len(closes) < 222`, falls back to `ma200_month_ago = ma200` — slope condition trivially passes
(this code path is unreachable in practice since `MIN_BARS = 252` guards entry to the function).

### Briefing S/R levels: floor pivot from Polygon /prev
DB bars are often stale after bot restarts. S/R is computed from fresh
Polygon `/prev` OHLC using classic floor pivot: `pivot=(H+L+C)/3`, `R1=2p-L`, `S1=2p-H`.
This runs in the existing Phase 8 Polygon refresh loop — no extra API calls.

### Phase 8 timeout = 120s
Polygon free tier = 5 req/min → 12s sleep between calls.
10 tickers × 12s = 120s. Must be wrapped with `asyncio.wait_for(..., timeout=120)`.
Without it, Phase 8 hangs silently and `send_briefing()` is never called.

### PDT limit: 3 day-trades per 5 rolling days
Enforced in `risk/kill_switch.py`. `pdt_limit: 3` in YAML.
Account < $25,000 is PDT-restricted. Gate bypassed if balance ≥ $25,000.

### AI verdict policy: reject if unavailable
`ai_unavailable_policy: reject` — if Claude API is down/over budget, trade is blocked.
Override via `protect_mode.override_ml_threshold: 0.75`.

### Index ETF higher conviction requirement (SPY/QQQ/IWM/DIA/VTI/VOO)
A directional bet on SPY/QQQ is a macro call, not a stock pick — needs more evidence.
The live setup-score path is in `engine/scan_cycle.py` (the main options scan loop);
index ETFs require a 20% higher setup score than single stocks. Effective
`min_setup_score = 0.55 × 1.20 = 0.66` for index ETFs. Tape confirmation threshold
is also tighter: **0.3%** (vs 0.5% for stocks). Index ETF tickers are the constant
`INDEX_ETF_TICKERS` in `engines/options/models.py` (consumed by both the scan
cycle and the freshness gate).

Lesson from 2026-03-25 SPY PUT: index passed 0.55 threshold with marginal signals.

`settings.options.exclude_index_etfs` (default `False`) is the **options-mode**
escape hatch for accounts that delegate index-ETF directional plays to the
dedicated `index_reaction` engine. It is enforced via
`_apply_index_etf_exclusion(merged, trade_mode=..., exclude_index_etfs=...)` in
`engine/scan_cycle.py`, which short-circuits in stock mode — SPY/QQQ/IWM are
valid stock candidates and there is no separate handoff.

### Donchian channel breakout/breakdown replaces proximity check
Setup score check for "pressing highs/lows" was upgraded to require an actual channel break.
- **Confirmed** (price crossed 20-day high/low + volume ≥ 1.3x avg): +0.15 (full weight)
- **Weak break** (price crossed level, volume below threshold): +0.08
- **Approaching** (within 3% but not crossed): +0.03
- **No break**: +0.00

Prior 20 days excludes today (`highs[-21:-1]` / `lows[-21:-1]`) so crossing is a genuine
new event. Volume is compared against the same prior-20-day average — not inflated by
the breakout bar itself.

The live Donchian implementations live in:
1. `engine/scan_cycle.py` (`_passes_freshness_gate`) — entry gating.
2. `features/technical.py` — ML features.

Both use highs/lows. Strategy-audit C3+H1 (2026-04-28) deleted the parallel
`engines/options/scanning.py:ScanFilterEngine._score_underlying_setup` Donchian
implementation, which was unreachable in production AND used closes instead of
highs/lows (an off-by-definition bug that never affected live trades because the
method was never called). If you find any new code referencing
`_score_underlying_setup`, treat it as a regression.

`volume_surge_ratio` in `features/technical.py` is also aliased as `volume_surge` — the key
`scan_cycle.py` confirming-indicators lookup uses. Previously a silent mismatch meant volume
surge never appeared in confirming indicators.

### `flow_qualified` vs `flow_detected` — these are different fields
`flow_detected=True` means the engine *saw flow data rows* for the ticker. It is `True` for
rejected flow (`flow_rejected_low_quality`, `flow_missing_data_blocked`, `flow_conflict_blocked`)
as well as qualified flow. It is `False` only when no flow rows exist at all.

`flow_qualified=True` means the flow *passed all quality filters* (premium ≥ min, ask-side,
volume > OI, DTE ≤ 60, not too far OTM, single direction). Emitted as `flow_primary_result.qualifies`.

**Always use `flow_qualified` in gates that require institutional backing.**
`flow_detected` is useful for logging and near-miss reporting only.

Invariant: *Never allow a first-bar or gap-extension options entry with a wide spread unless
`flow_qualified=True`. Rejected flow (`flow_detected=True, flow_qualified=False`) must not
count as institutional backing.*

Root cause of SOXX 2026-04-24: entry had `flow_detected=True, flow_qualified=False` (rejected
low quality), spread ~8.5% > 8% threshold, `first_bar_exception_used=True`. The
`_first_bar_wide_spread_no_flow` gate checked `flow_detected` instead of `flow_qualified`,
so the gate didn't fire.

Gates that enforce this correctly (both use `flow_qualified`):
- `engine/scan_cycle._first_bar_wide_spread_no_flow` — blocks first-bar/gap-extension wide-spread entries
- `engine/trade_expression/selector._has_stale_rv_bypass_continuation_risk` — blocks stale chop continuations

### Freshness gate: event-based entry filter (not condition-based)
Minervini Stage 2/4 is a multi-week condition. Options are time-limited; entering without a
recent price catalyst means paying theta for stale momentum. The freshness gate blocks options
entries where no fresh breakout/breakdown occurred recently.

Implemented in `engine/scan_cycle._passes_freshness_gate()`:
- **PUT**: requires at least one close at/below the 20-day low within the last N bars.
- **CALL**: requires at least one close at/above the 20-day high within the last N bars.
- **Stocks**: N = 4 bars. **Index ETFs** (SPY/QQQ/IWM/DIA/VTI/VOO): N = 2 bars (stricter).
- **Intraday direction check**: PUT blocked if stock up >0.5% vs prior close; CALL blocked if down >0.5%.
- **Prior 20-day window**: uses `lows[-21:-1]` / `highs[-21:-1]` (excludes today so bar[-1] is always clean).
- **Intraday close proxy**: `closes[-1]` (last completed daily bar). `snap["last"]` is today's live price.
- **Reversal trades bypass the gate entirely** — fading the move IS the trade; the tape contradiction is intentional.
- **`INDEX_ETF_TICKERS`** constant lives in `engines/options/models.py`; imported by both `scanning.py` and `scan_cycle.py`.
- Gate fires only when `settings.trade_mode == "options" and not _is_reversal_trade`.

Test overlap subtlety: bars[-2:] through bars[-4:] appear in BOTH `recent_closes[-max_bars:]` AND
`lows[-21:-1]`. A breakdown bar in that window drags `prior_low20` down to its low — so
`close <= prior_low20` only holds when `close == low` at that bar. Tests use `_make_bar(X, low=X)`.

### High-RV bypass thresholds (chg-2026-04-30)
The `call_continuation_high_rv_bypass` lane in `engine/scan_cycle.py` was tightened
after the MU 2026-04-30 trade #56 — entered at -2.83% below 20-day high with only
+0.03% intraday change and lost. The bypass now requires:
- `intraday_chg >= +0.3%` (was 0.0%) — confirming move, not just "not falling"
- `live_break_distance >= 0%` (was -5%) — at/above 20-day high; bypass is for
  breakouts, not stale stocks
- `minutes_until_close > 60` — disable in last hour (RV ratios are unreliable
  late session because the denominator is full-day average)

Settings: `freshness_gate.call_continuation_high_rv_bypass_intraday_min` (0.003),
`call_continuation_high_rv_bypass_min_break_distance` (0.0),
`call_continuation_high_rv_bypass_max_minutes_before_close` (60).

### Trade Expression: REJECT enforcement (chg-2026-05-05)
The trade_expression layer (`engine/trade_expression/selector.py`) was running
in shadow mode since deployment — every signal got classified as one of
`{long_call, long_put, bull_put_spread, ..., reject}` but the classification
was logged-only; `_trade_expression_block_reason` short-circuited on
`cfg.shadow_mode=True`.

Counter-factual on 14 days of closed trades (n=23, fingerprint joined on DB):

| Setup state | Expression | n | Total P&L | Win rate |
|---|---|---|---|---|
| `extended_continuation` → `long_call` | (legacy passes) | 9 | +$9,592 | 56% |
| `early_breakout` → `long_call` | (legacy passes) | 6 | -$8,573 | 17% |
| `early_breakout` → **REJECT** | would block | 3 | -$2,624 | 33% |
| `invalid` → **REJECT** | would block | 3 | -$1,795 | 0% |
| `early_breakout` → `bull_put_spread` | structure (n=2 only) | 2 | -$4,240 | 0% |

If REJECT had been enforced over the window: 6 trades blocked (5 losers, 1
winner). Net **+$4,419 avoided loss** — period total -$7,640 → -$3,221
(58% reduction).

What changed:
- `trade_expression.shadow_mode: false` in [config/settings.base.yaml](config/settings.base.yaml)
  and [config/settings.paper.yaml](config/settings.paper.yaml)
- Structure conversion stays off — `enable_credit_spreads`, `enable_debit_spreads`,
  `enable_iron_condors` all `false`. Only n=2 historical `bull_put_spread`
  candidates exist (both losers), insufficient to ship that path live. Re-enable
  after a separate backtest of the structure-conversion pipeline.

What's now live:
- `_trade_expression_block_reason` returns a non-None reason whenever the
  selector classifies as `reject` (states: `INVALID`, `REVERSAL_RISK`, plus
  `early_breakout` with `breakout_regime_conflict` or `stale_rv_bypass_no_flow_chop`).
- Reason-coded log line: `BLOCK: <ticker> — trade_expression_reject: <reasons>`.
- The `bars_since_event_invalid` block (which was already firing live in late
  April) continues unchanged.

Test: `test_trade_expression_yaml_defaults_enforce_rejects_in_production` in
[tests/unit/test_trade_expression_phase2.py](tests/unit/test_trade_expression_phase2.py).
Reads YAML on disk (not the `settings` object — a conftest fixture forces
shadow_mode=True at runtime so unrelated tests don't see hard blocks). Pins
all four invariants: `shadow_mode=false`, `enable_credit_spreads=false`,
`enable_debit_spreads=false`, `enable_iron_condors=false`.

Rollback: flip `shadow_mode: true` in both YAML files. Bit-identical to
pre-PR behavior.

### Late CALL high-RV chop override (chg-2026-05-05; default OFF, paper-live admit when enabled)
The 2026-05-05 daily review flagged `late_after_breakout` as the highest
missed-opportunity gate: today alone, six high-RV CALL signals (AMD 47×,
LRCX 22×, BE 17×, ASML 17×, AVGO 17×, GOOG 25×) were rejected and all closed
green. Counter-factual on 30 days of `late_after_breakout` rejections (n=757
distinct date×ticker×side after EOD-close lookup via Alpaca daily bars) shows
the gate is doing its job at the population level (51.3% direction-aware win
rate) — but the **rv≥20× sub-bucket** clears the same gate at **59.6% win
rate, +0.38% median, +0.51% mean** (n=223), and the narrower `rv≥20× AND
brk≥-3% AND intraday≥0% AND chop_no_flow_below_trigger` slice yields
**70.6% win rate post-2026-04-30** (n=17). The signal is real but small —
ships flag-gated; when the operator flips `_enabled=true` the lane admits
live in paper directly, because Phase 1 paper trades ARE the validation
data we'd otherwise generate in shadow mode.

**What it does**: a new admission lane in
[engine/scan_cycle.py](engine/scan_cycle.py)
`_evaluate_late_call_high_rv_chop_override`, called inside the CALL freshness
path's `else:` branch immediately before the HMC lane. Fires only when:

- `_call_rv_bypass_block_reason == "rv_bypass_blocked_chop_no_flow_below_trigger"`
  (the SOLE block reason — narrow, surgical)
- `not is_index_etf` (single-name only — the index-ETF bucket has n<5 in the
  historical dataset, too small to support relaxation)
- `volume_ratio >= 20×` (the threshold below which the edge collapses to a
  coin flip)
- `live_break_distance >= -3%` (within 3% of 20-day high; deeper pullbacks
  carry too much downside in the historical sample)
- `intraday_chg >= 0%` (non-falling stock — admit a stalled-near-high
  candidate, not a fader)
- `> 60 min before close` (consistent with the existing high-RV bypass guard
  — RV ratios are unreliable EOD because the denominator is full-day average)
- `not flow_qualified` (defense-in-depth: real flow already admits via the
  standard rv-bypass path)

When admitted, sets `entry_lane="late_high_rv_chop_override"` and
`late_high_rv_chop_size_multiplier=0.5`. The multiplier composes
multiplicatively with `hmc_size_multiplier` at sizing time
([engine/scan_cycle.py](engine/scan_cycle.py) ~line 8728), on top of existing
VIX/regime/drawdown/streak multipliers — does not replace them.

**Counterexamples — trades correctly cut by the gate**:
the data is direction-aware on the underlying, not option P&L; ~30% of the
proposed admit set were losers in the 30-day window. Notable losers under
the proposed criteria (rv≥20, brk≥-3%, intraday≥0, chop_no_flow blocked):

| Date | Ticker | RV | Intraday | Break | Underlying ret |
|---|---|---|---|---|---|
| 2026-05-04 | AMD | 61× | +0.15% | -2.73% | -3.21% |
| 2026-04-28 | BMO | 137× | +0.08% | -1.64% | -1.11% |
| 2026-05-04 | TSM | 26× | +0.13% | -2.47% | -0.64% |
| 2026-04-29 | GOOGL | 23× | +0.00% | -0.55% | -0.27% |

These five-of-fourteen losers exist; the 70.6% win rate already accounts
for them. Paper trades from the lane will validate the rate in live regime
without putting real capital at risk — when the bot graduates to live
capital, revisit `_shadow_mode` default before flipping `_enabled` there.

**Telemetry**: every override evaluation (admit / shadow_admit / reject)
writes one row to `logs/late_high_rv_chop_review.csv` and emits a
`[late_high_rv_chop_review]` log line. Schema is frozen — append columns,
never reorder. The CSV doubles as the audit trail for "should we keep this
lane on?" decisions and as input for any future tuning.

**Settings**:
- `freshness_gate.late_call_high_rv_chop_override_enabled` (default `false`)
- `freshness_gate.late_call_high_rv_chop_override_shadow_mode` (default `false` — Phase 1 paper)
- `freshness_gate.late_call_high_rv_chop_override_min_rv` (`20.0`)
- `freshness_gate.late_call_high_rv_chop_override_min_break_distance` (`-0.03`)
- `freshness_gate.late_call_high_rv_chop_override_min_intraday` (`0.0`)
- `freshness_gate.late_call_high_rv_chop_override_max_minutes_before_close` (`60`)
- `freshness_gate.late_call_high_rv_chop_override_size_multiplier` (`0.5`)
- `freshness_gate.late_call_high_rv_chop_override_telemetry_path`
  (`logs/late_high_rv_chop_review.csv`)

**Rollback**: set `late_call_high_rv_chop_override_enabled: false` — single
key, bit-identical to pre-change behavior. The lane is fully additive: when
disabled, the helper short-circuits before any state changes and
existing reject paths are preserved.

**Sample-size disclosure**: the 70.6% win rate is computed on n=17 in the
post-2026-04-30 window (after the bypass tightening). The 95% binomial CI
is roughly [0.46, 0.88] — distinguishable from 50% but barely. Phase 1
paper trades from the lane will widen the sample without risking real
capital; the operator-level `_enabled` flag remains the gate.

### thesis_failed_breakout calibration (chg-2026-04-30)
`scripts/run_paper.py::_detect_thesis_failure` requires multi-bar confirmation for
ALL entries, regardless of `first_bar_exception_used`. Previously the first-bar
lane fired on a single bar below failure_level — a hair-trigger that cut healthy
entries on routine intraday noise. Buffer raised from 30bp → 60bp
(`stops.breakout_failure_buffer_pct`, default 0.006) to put the trigger outside
the routine 30-50bp wiggle band. Confirm-bar count configurable via
`stops.breakout_failure_confirm_bars` (default 2). Both apply symmetrically to
PUT thesis-breakdown.

### Time stop: kill theta bleeders
Exit if `holding_days >= time_stop_days AND unrealized_pnl_pct < time_stop_min_gain_pct`.
Defined in `OptionsModePolicy`: aggressive=10d/10%, stable=14d/10%.
`ExitRules` carries the values; `ExitStrategy.decide()` enforces them. `run_paper.py` builds
a policy-aware `ExitStrategy` before the monitoring loop from the active policy.
`holding_days` is computed in `MonitoringEngine.build_snapshot()` from `trades.entry_time`
via `_business_days_held`, which delegates to `core.clock.market_clock.trading_days_between`.
The count uses the NYSE trading calendar (`exchange_calendars` via `core/clock.py`),
excluding both weekends and US market holidays (Thanksgiving, Christmas, July 4
observed, MLK Day, etc.). The 10d / 14d policy values are calibrated against the
same trading-day cadence as `quick_optimize.py`, so a Thanksgiving-week hold no
longer trips the time stop earlier than tuned.

### IV expensiveness filter: reject contracts priced above 1.5x HV20
Buying overpriced IV is a structural edge killer — paying 1.5x HV20 means the market
expects more movement than the stock has historically delivered.
At contract selection in `engine/scan_cycle.py`, after `fetch_live_option_quote`:
`if option_quote.implied_vol > hv_20 * _MAX_IV_OVER_HV (1.5)` → skip.
`hv_20` is computed from the prior 20-bar log returns and stored in the signal fingerprint
during the signal-building loop. Both the mechanical-pre-AI path and the AI execution path
enforce the check. The check is silently bypassed if `hv_20 == 0` (insufficient bars).
**Single source of truth**: `_MAX_IV_OVER_HV` in `scan_cycle.py` reads from
`FilterThresholds().max_iv_over_hv` — change the threshold in `engines/options/models.py`
only. `implied_vol` is read via `getattr(..., 0.0)` to stay safe with partial mock objects.

### VIX trend downgrade: CRISIS → HIGH_VOL when VIX is declining
**Paper-only feature flag** (`settings.regime.vix_trend_downgrade_enabled`).

A VIX reading at the 90th percentile is treated as CRISIS (size_multiplier=0.0, full stop).
But VIX=28.6 and *declining from 33* is fundamentally different from VIX=28.6 and *rising*.
The former signals fear unwinding (bullish); the latter signals stress building (bearish).

When enabled, the classifier checks whether VIX has declined ≥ `min_decline_pct` (default 5%)
from the peak of the last `lookback` daily closes (default 3). If so, and the percentile is
below `max_percentile` (default 95th), CRISIS is downgraded to HIGH_VOL (size_multiplier=0.5).

**Implementation details:**
- Uses `_vix_seed_tail` (last 10 daily closes from `seed_vix_history()`) — NOT the percentile
  deque — because intraday `classify()` calls append duplicates that corrupt the deque's tail.
- Applies to both legacy percentile path and absolute hybrid path (VIX > 35 bucket).
- Extreme crisis (VIX > 50 or ≥ 95th percentile) is never downgraded.
- Config: `settings.regime.vix_trend_downgrade_*` fields.

**Lesson from 2026-03-31:** VIX=28.6 at 94th percentile triggered CRISIS from 10:31–13:30,
blocking all trades during a strong market bounce. The afternoon reclassification to HIGH_VOL
(via absolute thresholds) came too late to capture the move.

### OI bypass when broker returns no OI data
If Alpaca chain returns `open_interest=None` for all contracts, the `min_open_interest=500`
filter is bypassed entirely. Fix: require `min_volume * 5` (500) instead of `min_volume`
(100) when OI data is unavailable from the feed.
Lesson from 2026-03-25 SPY PUT: OI=0 contract passed because `has_open_interest_data=False`.

### Profit-ladder: split-runner giveback + raised hard cap (chg-2026-05-05)
The `post_trim_giveback` rule was systematically cutting winners on volatile names.
Counter-factual analysis on 40 days of paper exits (2026-03 → 2026-05) showed 73%
of post_trim_giveback exits would have been worth more 5 trading days later —
median realized +24%, median +5d counterfactual +43%, **median delta +14pp left
on the table.** Today's MU 600C is the canonical example: exited at +51%
realized, currently at +97% (would have been +$4,524 more if held).

Two changes in this PR:

**1. Split-runner giveback** — controlled by `runner_giveback_split_enabled`
(default `False`). When `post_trim_giveback` would fire on a non-index single
name with ≥2 contracts remaining, exit half and put the other half on a wider
trail (default 25% from new peak instead of 12% from old peak). Reason code:
`post_trim_giveback_partial`. Index ETFs (`INDEX_ETF_TICKERS`) keep full-exit
behavior because they mean-revert too fast — IWM in the dataset was the one
trade where standard giveback correctly cut a position before it deteriorated
further. Reversal trades short-circuit the ladder entirely (existing behavior).

State management: `_runner_armed_trade_ids: set[int]` tracks trades that have
already taken the partial. In-memory only — lost on restart, which is the
conservative fallback (legacy 12% giveback resumes on the runner). Cleared
by `_clear_trade_monitor_state` on trade close and by `_prune_monitor_state`
when a trade no longer appears in open positions. Wired in
[scripts/run_paper.py](scripts/run_paper.py) `_plan_profit_ladder_action` and
the matching call site that runs the ladder action.

The split-runner flag ships off by default. Flip it on after the
`[ladder_review]` log line confirms the giveback-binding pattern persists in
the live regime — see telemetry below.

**2. Raised `final_profit_exit_gain_pct` 1.00 → 2.50.** The +100% hard cap
fired exactly once in 40 days (SOXL #16 — capped a contract that ran to
+703% by expiry). The cap is a sanity stop, not a target; 2.50 lets genuine
fat tails run while still bounding pathological cases.

**Telemetry**: every ladder decision now emits a `[ladder_review]` log line
with `peak_pnl_pct`, `current_pnl_pct`, `runner_armed`, `split_enabled`. Two
weeks of these lines validates (or refutes) the policy change before the
flag flips on. Grep:
```
grep "\[ladder_review\]" logs/run_paper.log | awk ...
```

**Rollback**: set `runner_giveback_split_enabled: false` (default). One-line
revert. Lower `final_profit_exit_gain_pct` back to 1.00 in
[strategy/options_policy.py](strategy/options_policy.py) for the cap revert.

### EOD profit sweep: close profitable positions before market close (chg-2026-05-12)
The monitor loop had no concept of "lock in gains before overnight risk." Positions
that never hit the first profit ladder rung (+15% fresh / +20% standard) were held
overnight unconditionally. Lesson from 2026-05-11 → 2026-05-12: MU #73, TXN #75,
EWY #76 were held overnight with unrealized gains; the May 12 selloff wiped all
three out at -28% to -29%.

**What it does**: 15 minutes before market close (`eod_profit_sweep_minutes_before_close`),
the monitor checks every open position. If `unrealized_pnl_pct >= eod_profit_sweep_min_gain_pct`
(default 0% — any profit), the position is exited with reason `eod_profit_sweep`.

**Settings** (`stops.*` in YAML):
- `eod_profit_sweep_enabled` (default `true`)
- `eod_profit_sweep_minutes_before_close` (default `15`)
- `eod_profit_sweep_min_gain_pct` (default `0.0` — any profit)

**State**: `_eod_sweep_exited_trade_ids` (in-memory set) prevents re-triggering on the
same trade. Cleared on daily reset and by `_clear_trade_monitor_state` / `_prune_monitor_state`.

**Rollback**: set `eod_profit_sweep_enabled: false`. Bit-identical to pre-change behavior.

### Index reaction corridor: minimum spot-to-short buffer + gamma=trend neutral block (chg-2026-05-05)
Two narrow gates added after the 2026-05-04 SPY corridor (-$1,425 stop-out, $1.50 buffer
on each side, gamma=trend with neutral bias).

**Gate 1 — `corridor_min_short_strike_buffer_points`** (default `1.6`):
inside [engines/index_reaction/corridor_engine.py](engines/index_reaction/corridor_engine.py)
`build_iron_corridor_candidate`, every (short_put, short_call) pair must satisfy
`min(spot − short_put.strike, short_call.strike − spot) >= min_buffer`. Disabled by
setting to `0`. Wired into the SPY policy directly; SPX/SPXW policies multiply by 10
to match the index notional.

**Gate 2 — `corridor_block_gamma_trend_neutral`** (default `True`):
inside [engines/index_reaction/runtime.py](engines/index_reaction/runtime.py)
`_corridor_pretrade_block_reason`, reject any plan where
`gamma_regime == "trend" AND directional_bias == "neutral"`. The trend regime
predicts directional movement; a neutral corridor assumes mean reversion — the
two are structurally inconsistent. Bullish/bearish-tilted corridors under
gamma=trend are unaffected.

**Why these and not others**: a 15-trade backtest (2026-04-14..2026-05-04) was
the basis. A 50-bp buffer floor would have blocked 11 of 15 trades (including 7
winners totaling +$5,494) — too aggressive. Confidence floor 0.60 in fallback-only
mode: max historical confidence was 0.58, blocks every trade. Strike-distance
balance 60%: avg historical ratio is 0.88, never fires. The two gates above are
the only ones that catch the May 4 case without false-positives in the historical
dataset; together they would have lifted total P&L from +$2,025 → ~+$3,790.

**Threshold calibration**: `1.6` was chosen so the 2026-05-04 entry (1.50-pt
buffer) is rejected while the next-tightest historical winner (2026-04-29,
1.82-pt buffer) still passes. There is no IV-adaptive component yet; if the
strategy is run on a different underlying with a different strike grid, the
default needs revisiting.

### Corridor bias guard: high-conviction directional alignment (chg-2026-05-06)
The 2026-05-06 SPY corridor (-$713) exposed a structural hole in
`_corridor_bias_guard_reason`: when the morning artifact reports a high-conviction
directional thesis (`direction in {bullish, bearish}` AND `confidence == "high"`),
the guard previously only blocked *opposed* corridors (call-heavy on bullish
days). A perfectly balanced 50/50 corridor on the same morning passed through —
even though that construction ignores the thesis entirely.

**The fix** (`corridor_block_unaligned_high_conviction_directional`, default `True`):
when morning is high-conviction directional AND `live_trend_bias` is not actively
opposing, require the corridor's aligned-side credit share to clear the same
0.55 floor used for the opposed-side ceiling. No new threshold — symmetric reuse
of `corridor_directional_max_opposing_side_credit_share`. Block reasons:
- `unaligned_corridor_against_high_conviction_bullish_bias`
- `unaligned_corridor_against_high_conviction_bearish_bias`

**Counterfactual on the auditable window (2026-04-27..2026-05-06, n=11; pre-4/27
morning_bias artifacts are not preserved)**:

| Window | Trades | Status quo P&L | With fix P&L | Δ |
|---|---|---:|---:|---|
| 4/27..5/6 | 11 | +$1,846 | +$2,559 | +$713 |

**Sample-size disclosure (load-bearing)**: of the 11 audited trades, the new
rule activated on exactly 2:
- 2026-05-05 09:03 (bullish/high, score=2.44, put_share=0.638): aligned tilt,
  PASSES, +$572 winner correctly retained
- 2026-05-06 09:00 (bullish/high, score=3.10, put_share=0.500): balanced,
  BLOCKS, -$713 loser correctly avoided

n=2 activations is too thin to make a statistical claim. The argument for
shipping is **structural** (parity with PR #47's `gamma_trend_neutral`
block — same shape: "thesis ↔ trade construction must agree"), not
empirical. Pre-4/27 trades (4/14, 4/15, 4/16, 4/22, 4/23, 4/24×2) cannot be
audited; their behavior under the new rule is unknown.

**Why not lower confidence to medium**: at `medium`, the rule would have
blocked the 2026-04-29 08:45 trade (bullish/medium, put_share=0.502), which
was a +$714 winner. The `confidence == "high"` floor preserves it.

**Why bypass when `live_bias` opposes morning**: the existing
`call_heavy_corridor_against_bullish_bias` / `put_heavy_corridor_against_bearish_bias`
checks already cover the case where the live tape contradicts the morning. The
new rule should not double-fire and reject corridors that legitimately tilt
toward the live trend.

**Rollback**: set `corridor_block_unaligned_high_conviction_directional: false`.
Bit-identical to pre-PR behavior.

### Directional credit spreads in index_reaction (chg-2026-05-07; default OFF)
On a high-conviction directional morning (e.g. 2026-05-06 SPY: bullish/high,
score=3.1) an iron corridor is structurally compromised — the call wing drags
on the bullish thesis, the put wing has no edge. PR #54 closed the worst case
(50/50 corridor on bullish/high) but the *right* trade is a single-side
credit spread. Engine added in
[engines/index_reaction/directional_spread_engine.py](engines/index_reaction/directional_spread_engine.py)
exposes `build_bull_put_spread_candidate` (PUT_CREDIT_SPREAD_0DTE) and
`build_bear_call_spread_candidate` (CALL_CREDIT_SPREAD_0DTE).

**Routing** (`_should_route_to_directional_spread` in `runtime.py`):
- `directional_spread_enabled == True`, AND
- `morning_market_bias.direction in {bullish, bearish}`, AND
- `morning_market_bias.confidence >= directional_spread_min_confidence` (default `"high"`)

If routing fires but the spread builder rejects (no eligible strikes / credit
below floor / etc), the runtime falls back to the corridor path bit-identically.

**2-leg integration with corridor pipeline**: the spread reuses the same
`StrategyCandidate` shape (just 2 legs instead of 4) and the leg-id naming
(`short_put`/`long_put` for bull put; `short_call`/`long_call` for bear call).
Strategy-type guards short-circuit corridor-specific post-construction checks:
- `_corridor_bias_guard_reason`: skipped — directional spreads are aligned
  with the morning thesis by construction
- `_corridor_range_failure_exit_decision`: skipped — the projected-range
  mean-reversion thesis doesn't apply to single-side spreads
- `_corridor_side_credit_profile`: returns
  `{valid: False, reason: "directional_spread_no_corridor_profile"}` for
  defensive callers

The generic exit logic (50% take-profit, 1.5x credit stop-loss, force-flat
at session end) operates on `entry_net_credit` and total leg debit-to-close
— works for any defined-risk credit structure, no changes needed.

**Strike selection**: short strike sits in the band
`spot * [1 ± buffer_pct, 1 ± max_distance_pct]` (default 50bp–250bp from spot).
Long strike is `wing_width_points` away (default 5pts, matching SPY corridor).
The builder picks the credit-per-width best score, which on a typical SPY
chain is the closest-to-spot strike (highest premium).

**Backtest evidence is thin** (n=2 high-conviction-bullish trades in the
audited 2026-04-27..2026-05-06 window). Counterfactual:

| Subset | n | Corridor | Bull put (sim) | Δ |
|---|---|---:|---:|---|
| All audited | 11 | +$1,376 | +$2,128 | +$752 |
| **High-conviction-bullish** | 2 | -$141 | +$1,550 | **+$1,691** |
| All-bullish (low/med/high) | 8 | +$1,518 | +$1,392 | -$126 |

The headline +$752 is concentrated in the n=2 high-conviction subset; on
all-bullish (n=8) the corridor actually wins by $126. The bull-put-spread
simulation has documented flaws (the put-side stop-out heuristic fires on
brief intraday touches that wouldn't trigger a real stop). The case for
shipping is **structural** (a single-side spread captures a directional
thesis without the opposing-wing drag), not statistical.

**Defaults are conservative**:
- `directional_spread_enabled: false` — operator must opt in
- `directional_spread_min_confidence: "high"` — narrow door
- `directional_spread_short_strike_buffer_pct: 0.005` (50bp OTM)
- `directional_spread_short_strike_max_distance_pct: 0.025` (250bp max)
- `directional_spread_wing_width_points: 5.0` (matches SPY corridor wing)
- `directional_spread_min_credit: 0.25`
- `directional_spread_min_credit_width_ratio: 0.05` (5% = $0.25 on $5 width;
  scales with width so SPX 50-pt spreads need $2.50 minimum)

SPX/SPXW scale `wing_width_points` by 10 in `_directional_spread_policy_for_symbol`.

**Defensive floor in runtime** (`_DIRECTIONAL_SPREAD_DEFENSIVE_FLOOR = 0.20`):
the corridor pipeline's `_should_skip_candidate` adds a $0.20 backstop for
directional spreads. Even if `min_credit` is loosened in a future config change,
sub-$0.20 trades can't reach execution. Lesson from 2026-05-12: restarting the
engine with `min_credit=0.10` allowed a $0.11 credit trade that lost $60 after
slippage ate 36% of the gross credit.

**Rollback**: set `directional_spread_enabled: false`. Routing short-circuits
before any spread builder is called. Bit-identical to pre-PR corridor behavior.

### Direction predictor + router (chg-2026-05-07; telemetry default ON)
The morning_market_bias artifact alone proved unreliable for directional
calls — 2026-05-07 was bullish/low at briefing time but tape went bearish,
costing -$660 on a corridor whose put strike was breached. The naive router
in PR #55 used raw morning_bias + confidence label only; that's noise.

Engine added in [engines/index_reaction/direction_predictor.py](engines/index_reaction/direction_predictor.py)
combines five signals into a single direction call:

| Signal | Weight | Source |
|---|---:|---|
| Morning bias direction × confidence label | 0.25 | morning_market_bias.json |
| Premarket gap (avg of SPY/QQQ/IWM change_pct) | 0.20 | morning_market_bias.premarket_etf |
| Live trend bias (recent intraday bars) | 0.30 | `_live_trend_bias()` |
| Gamma context (signed distance from flip) | 0.15 | gamma snapshot |
| VIX intraday change (inverse — falling=bullish) | 0.10 | currently None (not wired) |

Output: `DirectionDecision(direction, confidence, score, drivers)` where
`score ∈ [-1, +1]` and `confidence = |score|`. `direction` resolves to
neutral when `|score| < neutral_threshold` (default 0.15). The drivers
tuple records each signal's weighted contribution for telemetry/audit.

**Routing**: `_should_route_to_directional_spread` now takes the predictor
output. When `directional_spread_enabled=True` (still default OFF — same
PR #55 flag), the predictor's direction + confidence ≥ `router_min_confidence`
(default 0.50) routes to bull_put_spread / bear_call_spread. Otherwise
falls back to corridor.

**Telemetry — always on** (`direction_predictor_telemetry_enabled: true`).
Writes one row per candidate evaluation to
`logs/direction_predictor_review.csv` with frozen schema (22 columns). The
CSV is the audit trail for "should we flip pivot_enabled?" decisions —
operator can join against realized P&L to evaluate prediction accuracy
before activating any predictor-driven trade behavior.

**Pivot watcher: LIVE in the monitor loop** ([engines/index_reaction/runtime.py](engines/index_reaction/runtime.py)
`_check_predictor_pivot`). After the existing `range_failure_exit` check,
the watcher runs once per cycle for every open directional spread. If
`is_thesis_invalidated(...)` returns True (predictor flipped opposite at
confidence ≥ `direction_predictor_pivot_threshold`), the position is
closed early via `ExitAction.FORCE_FLAT`, BEFORE the standard 1.5x credit
stop. Bounded by:
- `direction_predictor_pivot_enabled` (default `True`)
- `direction_predictor_pivot_min_hold_seconds` (default `300` — no
  first-cycle ping-pong)
- `direction_predictor_max_pivots_per_day` (default `1` — a position
  can flip direction at most once per day)
- 2-leg directional structure required (corridor's range_failure_exit
  handles the corridor case separately; pivot watcher short-circuits
  for `IRON_CONDOR_0DTE`)

**Auto-reopen happens implicitly** via the next orchestration cycle:
when the pivot exit closes the position via `FORCE_FLAT` (not
`STOP_OUT`), `_register_corridor_stop_lockout` does NOT fire — so the
symbol stays eligible for the next entry. Within ~30s the next
`_preview_iron_corridor_candidate` cycle runs, the predictor produces
the now-confirmed direction call, the router picks the opposite-side
spread (e.g. bull_put → bear_call), and a new position opens. One pivot
= one close + one reopen.

**Pivot count tracking**: `_predictor_pivot_count_by_symbol` increments
on each successful close; checked at the top of every pivot evaluation
so a symbol that's already pivoted today won't pivot again. Cleared on
day rollover by `_reset_daily_state_if_needed`.

**Counterfactual on the 2026-05-07 case**:
- Inputs: morning_direction=bullish, confidence=low (vote = +0.075),
  live_trend=bearish (vote = −0.30), premarket_gap negligible, gamma
  uncertain, VIX flat.
- Predicted score = +0.075 - 0.30 ≈ -0.225 → **bearish** at confidence ≈0.23
- With router_min_confidence=0.50, predictor would NOT have routed to
  bear_call_spread (confidence too low) — but it would also have NOT
  routed to bull_put_spread (raw morning_bias would have done that
  if `directional_spread_enabled=True` were set today).
- Net: with predictor + corridor still building (default flow), the
  outcome is the same. The structural improvement is that the
  PREDICTOR'S signal would have flagged the bearish drift, even though
  the morning briefing said bullish.

**Defaults (chg-2026-05-07)**:
- `directional_spread_enabled: True` (was False — flipped to enable
  routing on high-conviction directional days)
- `direction_predictor_router_enabled: True`
- `direction_predictor_pivot_enabled: True` (was False — flipped to
  activate the pivot watcher live)
- `direction_predictor_pivot_auto_reopen: True`
- `direction_predictor_max_pivots_per_day: 1`
- `direction_predictor_telemetry_enabled: True`

**Rollback**:
- `directional_spread_enabled: false` to disable spread routing
  (corridor-only behavior, predictor still logs to telemetry)
- `direction_predictor_pivot_enabled: false` to disable mid-trade
  pivots (positions held to standard 1.5x stop / TP / force_flat)
- `direction_predictor_router_enabled: false` to fall back to PR #55's
  raw-morning-bias router
- `direction_predictor_telemetry_enabled: false` to silence CSV

### Index_reaction auto-tuner (chg-2026-05-08; LIVE, no shadow)
A nightly job that reads predictor telemetry + closed-trade outcomes,
applies decision rules with statistical safety rails, and writes config
overrides that the live bot picks up on next restart. Replaces the
manual "review losses, tweak threshold, restart" loop.

**Files**:
- [engines/index_reaction/auto_tuner.py](engines/index_reaction/auto_tuner.py) — pure decision logic
- [scripts/run_nightly_review.py](scripts/run_nightly_review.py) — cron entry point
- `config/runtime_overrides.json` — auto-mutated overrides (deletable to revert)
- `logs/auto_tuner_audit.csv` — frozen-schema audit trail

**Override layering** (`config/settings.py` `Settings.__init__`): when
`config/runtime_overrides.json` exists, its `index_reaction` keys are
merged on top of the YAML-resolved `index_reaction` raw dict before
`IndexReactionConfig(**...)` constructs the final config. So a tuner
override of `direction_predictor_router_min_confidence: 0.45` lands
on the next bot restart without code changes.

**Safety rails (live, not shadow)**:
- `min_sample_size = 10` per parameter bucket — no change without
  enough observations
- `p_value_max = 0.10` two-proportion z-test against random=0.50
  baseline — accuracy must be statistically distinguishable
- `max_move_per_night = 0.05` absolute — bounded drift, no spirals
- Halt: `consecutive_loss_halt = 3` OR `weekly_drawdown_pct_halt = -5%`
  (against $100k paper account default) → tuner returns halt decision,
  writes nothing
- Audit row written every night regardless (no-op, change, halt)

**Currently tunable parameters** (extending = adding rules):
- `direction_predictor_router_min_confidence` (default 0.50)
  - Lower toward 0.30 if low-confidence band [0.30, 0.50) shows
    accuracy ≥ 0.60 over n ≥ 10 with p < 0.10
  - Raise toward 0.65 if high-confidence band [0.50, 1.0] shows
    accuracy < 0.50 over n ≥ 10 with p < 0.10

**Cron schedule** (recommend launchd; see plist template — separate PR):
```
0 30 16 * * 1-5  # 16:30 ET weekdays, after market close
```
Manual trigger:
```
python scripts/run_nightly_review.py            # apply
python scripts/run_nightly_review.py --dry-run  # show what it would do
python scripts/run_nightly_review.py --revert   # delete overrides
```

**First-run behavior** (validated 2026-05-08): with 3 consecutive
losing days (5/6, 5/7, 5/8 each ≈−$660), the halt condition fires
immediately. Audit row records halt + reason; no overrides written.
Tuner stays frozen until either a winner breaks the streak OR the
operator manually clears state by deleting the audit row's lookback.

**Reversibility**: deleting `config/runtime_overrides.json` reverts
the bot to YAML-only config on next restart. Audit CSV preserves the
history for postmortem.

### HMC admission lane (added 2026-04-28; default OFF)
Controlled bypass inside `_passes_freshness_gate` for late-but-extreme-RV continuations.
When a candidate fails the standard 4-bar freshness check AND the existing RV-bypass paths,
the HMC evaluator may still admit it if RV ≥ Tier-1 (8x) or Tier-2 (25x), with directional
intraday alignment, live break distance ≥ -5%, ADV20 ≥ 50M, and `bars_since_event ≤ 10`.

- **Module**: [engine/hmc_evaluator.py](engine/hmc_evaluator.py) — `HMCEvaluator.evaluate(HMCContext) -> HMCDecision`.
- **Wire-up**: [engine/scan_cycle.py](engine/scan_cycle.py) — `_try_hmc_admission()` is called
  inside both PUT and CALL `else:` branches of `_passes_freshness_gate`, immediately before
  the existing terminal rejects. Insertion is additive: when the lane is disabled or rejects,
  existing reject reasons are preserved bit-identically.
- **Index ETFs require Tier-2** (25x RV minimum) — single stocks may pass at Tier-1.
- **Reversal trades never enter HMC** — call site enforces (reversals already bypass freshness),
  evaluator enforces again as defense-in-depth.
- **Sizing**: `risk/position_sizer.calculate_position_size(lane_multiplier=...)` composes 0.5x
  (default) on top of existing multipliers — does not replace VIX/regime/drawdown/streak.
- **Telemetry**: every HMC decision (admit / shadow_admit / reject) writes one row to
  `logs/hmc_shadow.csv`. Schema is frozen; new columns are appended.
- **Feature flag**: `freshness_gate.high_momentum_continuation_enabled` (default `False`).
  When `True`, `freshness_gate.high_momentum_continuation_shadow_mode` (default `True`) gates
  live admission — first activation is shadow-only by design.
- **Concurrency caps** (`max_concurrent=2`, `max_per_session=3`) are enforced by the evaluator
  when callers pass real counts. The current wire-up passes 0/0 because the lane ships in
  shadow mode (no live admissions to count). **Before flipping `shadow_mode=False`**, hook
  `open_hmc_count` to a positions query (`entry_lane LIKE 'hmc_%'`) and `session_hmc_count`
  to a per-cycle counter that resets at scan_cycle init.
- **Rules + plan + invariants**: [docs/hmc_admission_lane_implementation_rules_2026-04-28.md](docs/hmc_admission_lane_implementation_rules_2026-04-28.md)
  and [docs/hmc_admission_lane_plan_2026-04-28.md](docs/hmc_admission_lane_plan_2026-04-28.md). 12 numbered
  invariants (I1–I12), each with a named test.
- **Rollback**: set `high_momentum_continuation_enabled: false` (single key). Bit-identical
  to pre-change behavior. Lane is fully additive.

---

## Position Sizing: leg parameter

`calculate_position_size(leg=...)` controls the pyramid budget allocation:
- `"options_entry"` → **1.0** (full budget — options enter a complete position at once)
- `"stock_entry"` → **1.0** (full budget — stock single-entry, non-pyramid)
- `"entry_1"` → **0.50** (stock pyramid leg 1 — only for adding to existing stock positions)
- `"pyramid_2"` → **0.30**, `"pyramid_3"` → **0.20**

Always pass `leg="options_entry"` for options in `scan_cycle.py`.
**Never pass `leg="entry_1"` for options** — it silently halves the budget, causing 0 contracts
on expensive underlyings (confirmed: killed META PUT on 2026-03-26 with $92k account).

---

## Known Gotchas (things that WILL cause bugs if forgotten)

1. **`IBKR:FAIL` in morning briefing does NOT block trading**
   `pre_market_prep.py` Phase 1 does a TCP socket test to the TWS/Gateway port and
   reports it in the status line. The actual execution broker is resolved in `run_paper.py`
   as `settings.broker or ("alpaca" if settings.alpaca.enabled else "ibkr")`. With no
   `broker:` key in any config and `alpaca.enabled: true` in `settings.base.yaml`, the
   bot defaults to **Alpaca**. IBKR:FAIL means TWS/Gateway is unreachable — irrelevant
   unless the config explicitly sets `broker: ibkr`.

2. **`market_clock` must be imported explicitly**
   `from core.clock import market_clock` — it's not a global. Missing import
   causes NameError only at the exact time-window check line, crashing silently.

3. **`db` pool must be initialized before any query**
   `await db.init()` must be called before any `db.fetch/fetchval/execute`.
   In scripts: check `if not db.is_initialized: await db.init()`.

4. **asyncpg returns `Record` not `dict`**
   `row["field"]` works, but `row.get("field")` does NOT (no `.get()` method).
   Use `row["field"] if row else None` pattern.

5. **yfinance is sync; wrap in `asyncio.to_thread`**
   `historical.py` uses `asyncio.to_thread(yf.download, ...)` — never call
   yfinance directly in an async function without this wrapper.

6. **IBKR client_id conflicts crash the connection**
   Pre-market prep uses `client_id: 2`, main trading loop uses `client_id: 10`.
   Never run two scripts with the same client_id simultaneously.

7. **Polygon rate limit: 5 req/min free tier**
   Add `await asyncio.sleep(12)` between sequential calls.
   Batch requests where possible.

8. **`options_mode: aggressive` changes strike selection**
   In aggressive mode, delta range shifts to 0.35–0.55 (vs 0.30–0.50 default).
   This is set in YAML, not code.

9. **Daily bars dedup at *date* granularity, not `bar_time`**
   yfinance backfill writes daily bars at 00:00 UTC; Alpaca live cache writes at
   04:00 UTC for the same trading session. The unique constraint
   `uq_bars_instrument_timeframe_bar_time` keys on raw `bar_time`, so different
   sources for the same date silently both pass. Symptom: `compute_hv()` produces
   ~200% HV20 because the 20-bar window mixes adjusted vs unadjusted prices.
   Alpaca is canonical (matches the live broker feed and option strikes).
   Ingestion paths must dedupe by `bar_time::date`:
   - **yfinance** (`scripts/full_backfill.py`, `data/normalizer.store_bars` for `1d`)
     uses `INSERT ... SELECT ... WHERE NOT EXISTS` keyed on the date — first writer
     wins, so yfinance defers to any pre-existing bar (typically Alpaca).
   - **Alpaca cache** (`scripts/pre_market_prep._cache_bars_to_db`) purges any
     non-alpaca same-date bar in a CTE before inserting, so Alpaca always wins.
   If you add a new bar source, replicate this date-level dedup. A single shared
   unique index keyed on `(instrument_id, timeframe, bar_time::date)` is not
   directly supportable on the partitioned table — PG requires the partition
   key column itself in any unique index, not an expression on it.

---

## Module Status

| Module | Status | Notes |
|--------|--------|-------|
| config/ | ✅ complete | Pydantic v2 + YAML layered overrides |
| core/ | ✅ complete | models, events, clock |
| db/ | ✅ complete | asyncpg pool, schema.sql |
| data/ | ✅ complete | Alpaca, Polygon, Finnhub, yfinance backfill |
| engines/options/ | ✅ complete | direction, scanning, exits, models |
| execution/ | ✅ complete | order_manager, fill_tracker |
| risk/ | ✅ complete | position_sizer, kill_switch |
| strategy/ | ✅ complete | signal_gate |
| features/technical.py | ✅ complete | RSI, MACD, Bollinger, ATR, ADX |
| features/pipeline.py | 🔶 partial | DB write works; not triggered pre-market |
| ml/ | ❌ Phase 2 stub | trainer, predictor, ensemble = empty |
| monitoring/attribution.py | ❌ Phase 5 stub | |
| scripts/pre_market_prep.py | ✅ complete | 8-phase morning briefing |
| scripts/full_backfill.py | ✅ complete | yfinance 2yr daily bars, all 58 instruments |

---

## Instrument Universe (58 tickers)

Defined in `config/instruments.py`. Includes:
- Mega-cap tech: AAPL MSFT AMZN NVDA GOOG GOOGL META TSLA AMD NFLX
- ETFs: SPY QQQ IWM
- Financials: JPM BAC GS V MA PYPL SQ COIN
- More: see `config/instruments.py`
- Leveraged ETFs: AGQ UGL (added 2026-03-25)

---

## Running the Bot

```bash
# Initialize DB (first time only)
python scripts/init_db.py

# Backfill all historical bars (run after DB init or after clearing DB)
python scripts/full_backfill.py

# Morning briefing (runs automatically at 07:30 ET via scheduler)
python scripts/pre_market_prep.py

# Paper trading session
python scripts/run_paper.py

# Monitor live
python scripts/monitor_agent.py
```

---

## Testing

```bash
# Run all tests
pytest

# Unit tests only (no Docker needed)
pytest tests/unit/

# Integration tests (requires Docker for Postgres)
pytest tests/integration/

# Single file
pytest tests/unit/test_position_sizer.py -v
```

---

## Config Files (layered, last wins)

1. `config/settings.base.yaml` — base defaults
2. `config/settings.paper.yaml` — paper trading overrides
3. `config/settings.yaml` — local machine overrides (gitignored in production)
4. `config/settings.test-overrides.yaml` — test overrides

---

## Branch / Commit Standards

- Branch: `feature/<description>` or `fix/<description>`
- Commit: imperative subject, ≤72 chars, `Co-Authored-By: Claude Sonnet 4.6`
- Always update this file when design decisions change

---

## What to Check Before Touching a Module

- `engines/options/direction.py` — re-read Wilder's RSI notes above first
- `scripts/pre_market_prep.py` — Polygon rate limit, Phase 8 timeout, S/R pivot logic
- Any file with SEED_INSTRUMENTS — use `config/instruments.py` instead, never duplicate
- `strategy/signal_gate.py` — verify `from core.clock import market_clock` is present
