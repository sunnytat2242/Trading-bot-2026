# Early Sector Momentum + ORB Plan - 2026-04-25

## Purpose

This plan addresses the late-entry problem observed in fast semiconductor moves
such as `SOXL`, `AMD`, and `INTC`.

The current live strategy is strongest after a move has already proven itself.
That protects the bot from many false starts, but it also means the bot can
enter after the best option convexity is gone.

The goal is to add an earlier, measurable strategy family:

1. detect which sector is currently leading
2. build a narrow early-entry watchlist from that sector
3. use ORB as the intraday trigger
4. reserve risk capacity for the highest-ranked opportunities

This is a directional long-premium strategy family. It should not create credit
spread entries.

## Core Thesis

The bot should not try to predict every move.

It should detect when a sector is becoming institutionally active, then wait for
the first clean intraday confirmation before taking a small starter position.

Simple decision order:

1. Is a sector hot relative to the market?
2. Which liquid names inside that sector are setting up before the full daily
   breakout?
3. Did the opening range confirm the direction?
4. Is there enough risk capacity for this to be one of today's best ideas?
5. If yes, enter small. Add only after stronger confirmation.

## P0: Sector Detection

### Objective

Create a `sector_heat_score` that ranks sectors before individual trade
selection.

### Proposed Sector Baskets

Start narrow. Semiconductors should be first because the recent miss was there.

Suggested initial baskets:

- `semiconductors`: `SMH`, `SOXX`, `SOXL`, `NVDA`, `AMD`, `INTC`, `MU`, `AVGO`,
  `ASML`, `ARM`, `QCOM`, `TSM`
- `mega_cap_tech`: `QQQ`, `XLK`, `AAPL`, `MSFT`, `NVDA`, `META`, `GOOGL`,
  `AMZN`
- `financials`: `XLF`, `JPM`, `GS`, `BAC`, `MS`, `C`
- `energy`: `XLE`, `XOM`, `CVX`, `COP`

Add more sectors after the first rollout proves useful.

### Sector Heat Inputs

Score each sector from `0` to `100`.

Suggested first-pass weights:

- `30%` ETF relative strength vs `QQQ`
- `20%` ETF relative strength vs `SPY`
- `20%` basket breadth
- `15%` time-adjusted volume / RVOL
- `10%` catalyst score
- `5%` options-flow alignment

Minimum hot-sector gate:

- `sector_heat_score >= 70`
- sector ETF green on the day
- sector ETF outperforming `QQQ` or `SPY`
- at least `60%` of basket names green or above VWAP

### Implementation Shape

Add a small module:

- `engine/sector_heat.py`

Core objects:

- `SectorBasket`
- `SectorHeatResult`
- `score_sector_heat(...)`
- `rank_hot_sectors(...)`

Metadata to persist into candidate fingerprints:

- `sector_heat_score`
- `sector_heat_rank`
- `sector_heat_basket`
- `sector_etf_return_1d`
- `sector_vs_qqq_1d`
- `sector_breadth_green_pct`
- `sector_breadth_above_vwap_pct`
- `sector_volume_ratio`
- `sector_catalyst_score`
- `sector_flow_alignment`

## P1: Early Entry Watchlist

### Objective

Promote names before the normal 20-day breakout gate fully confirms them.

This should be a watchlist and ranking layer, not automatic execution.

### Candidate Requirements

For a name to enter `early_sector_momentum`:

- sector is hot
- ticker is in the hot sector basket
- ticker is liquid enough for options
- price is not already too extended
- price is near a key breakout level
- time-adjusted RVOL is supportive
- direction agrees with the sector ETF

Suggested first-pass gates:

- average dollar volume >= `$100M`
- optionable and contract preflight available
- price within `-2.0%` to `+1.0%` of prior 20-day high for bullish setups
- price above VWAP or reclaiming VWAP
- intraday change >= `0.3%`
- time-adjusted RVOL >= `1.2x`
- no earnings event inside the configured danger window unless explicitly
  allowed

For leveraged ETFs like `SOXL`:

- prefer shares or smaller-risk long calls
- block credit spreads
- use lower max premium per trade

### Ranking Inputs

Rank early-entry candidates by:

- sector heat score
- ticker relative strength vs sector ETF
- distance to 20-day high
- VWAP reclaim quality
- ORB readiness
- time-adjusted RVOL
- options liquidity
- flow quality when clearly opening and directional
- catalyst read-through

Suggested metadata:

- `entry_lane = early_sector_momentum`
- `early_momentum_score`
- `early_momentum_rank`
- `early_momentum_reason_codes`
- `relative_strength_vs_sector`
- `distance_to_20d_high_pct`
- `vwap_relation_pct`
- `premarket_gap_pct`
- `time_adjusted_rvol`
- `catalyst_readthrough_source`

## P2: ORB Trigger

### Objective

Use ORB to enter early watchlist names without waiting for a full daily breakout.

The repo already has an ORB detector in:

- `engine/intraday_trigger.py`

Do not run ORB across the whole universe. Run it only for names that already
passed sector heat and early-entry ranking.

### ORB Entry Rules

For bullish early-sector entries:

- ticker is on early watchlist
- first 15-minute opening range has formed
- latest completed 5-minute bar closes above ORB high
- trigger bar volume >= `1.3x` opening-range average
- price above VWAP
- sector ETF still green and leading
- no severe market-regime contradiction

For bearish sector entries, use the mirror image. Keep bearish rollout disabled
until bullish flow is proven.

### ORB Metadata

Persist:

- `orb_enabled`
- `orb_triggered`
- `orb_direction`
- `orb_high`
- `orb_low`
- `orb_trigger_time_et`
- `orb_trigger_volume_ratio`
- `orb_reason_code`

### Entry Expression

Allowed first rollout expressions:

- long call
- small shares / ETF position if stock-mode support is active

Blocked first rollout expressions:

- bull put spread
- bear call spread
- iron condor
- debit spread unless separately enabled

## P3: Risk Capacity Reservation

### Objective

Avoid filling the book with mediocre trades before the best momentum setup
appears.

The bot has already shown cases where strong candidates were blocked by duplicate
ticker or gross premium exposure. The early momentum lane needs opportunity-cost
control.

### Rules

Add a daily reservation bucket:

- reserve `25%` to `35%` of daily premium capacity for top-ranked early momentum
  names until a cutoff time
- cutoff example: `11:30 ET`
- max early-sector entries per day: `2`
- max one entry per ticker
- max one leveraged ETF entry per day

Add top-N selection:

- rank all approved candidates before execution
- only the top `N` early-sector candidates may consume the reserved bucket
- lower-ranked candidates are skipped with `opportunity_cost_lower_rank`

Optional later:

- allow replacing a weak pending candidate before execution
- do not auto-close existing positions for this lane until we have measured data

### Risk Metadata

Persist:

- `reserved_momentum_capacity_used`
- `momentum_capacity_remaining`
- `opportunity_rank`
- `opportunity_cost_skip_reason`

## P4: Catalyst Read-Through

### Objective

Catch peer moves like:

- `INTC` earnings beat -> `AMD`, `MU`, `SOXL`, `SMH`
- `NVDA` strength -> `AMD`, `AVGO`, `SOXL`, `SMH`
- `TSM` / `ASML` strength -> broad semiconductors

### First-Pass Catalyst Model

Add a simple, explainable map:

- catalyst ticker
- affected sector basket
- affected peers
- direction
- freshness window
- confidence

Example:

```yaml
semiconductor_readthrough:
  leaders: ["NVDA", "INTC", "AMD", "TSM", "ASML", "AVGO", "MU"]
  peers: ["SMH", "SOXX", "SOXL", "AMD", "INTC", "MU", "AVGO", "ARM", "QCOM", "TSM"]
  freshness_minutes: 390
```

This should start as metadata and ranking boost only. It should not bypass ORB.

## P5: Monitoring And Review

### Daily Report Additions

Add a section:

- hot sectors detected
- sector heat scores
- early watchlist names
- ORB passes / rejects
- early entries taken
- names skipped by risk reservation

### Review Metrics

Track:

- time from first sector heat detection to entry
- entry price vs ORB high
- entry price vs 20-day breakout level
- 15m / 30m / EOD MFE and MAE
- option premium change after 15m / 30m / EOD
- missed top-ranked candidates
- skipped candidates due to capacity

Success is not more trades. Success is earlier high-quality entries with
controlled adverse excursion.

## Rollout Plan

### Phase 1: Shadow Mode

No trades.

Implement sector heat, early watchlist, and ORB metadata.

Output:

- Telegram/report section
- persisted fingerprints or scan artifacts
- no execution authority

Duration:

- at least `5` trading sessions

### Phase 2: Paper Starter Entries

Allow tiny starter entries only.

Limits:

- max `1` early-sector trade per day
- max `0.25x` normal option size
- long calls only
- no leveraged ETF options unless explicitly enabled
- no credit spreads

### Phase 3: Add-On Confirmation

Allow adding only if:

- trade is profitable
- sector heat remains high
- price holds above VWAP
- daily breakout confirms

### Phase 4: Broader Sector Support

After semiconductors are measured, add other sectors one at a time.

## File Plan

Likely files:

- `engine/sector_heat.py`
- `engine/scan_cycle.py`
- `engine/intraday_trigger.py`
- `config/settings.py`
- `config/settings.base.yaml`
- `monitoring/telegram_text.py`
- `monitoring/telegram_alerts.py`
- `tests/unit/test_sector_heat.py`
- `tests/unit/test_scan_cycle_early_sector_momentum.py`
- `tests/engine/test_intraday_trigger.py`

Possible helper:

- `engine/early_momentum.py`

## Config Plan

Suggested config block:

```yaml
early_sector_momentum:
  enabled: false
  shadow_mode: true
  sector_heat_threshold: 70
  max_hot_sectors: 2
  max_watchlist_names_per_sector: 5
  max_entries_per_day: 1
  latest_orb_entry_minute: 120
  opening_range_bars: 3
  orb_volume_multiple: 1.3
  min_time_adjusted_rvol: 1.2
  min_intraday_move_pct: 0.003
  min_avg_dollar_volume_20: 100000000
  min_distance_to_20d_high_pct: -0.02
  max_distance_above_20d_high_pct: 0.01
  reserved_premium_capacity_pct: 0.30
  reservation_release_time_et: "11:30"
  allow_leveraged_etf_options: false
  allow_credit_spreads: false
```

## Test Plan

Minimum tests:

1. Sector heat ranks semiconductors above QQQ when `SMH/SOXX` outperform and
   basket breadth is strong.
2. Sector heat blocks a one-stock move when the sector basket is weak.
3. Early watchlist admits a near-breakout ticker with RVOL and VWAP support.
4. Early watchlist rejects an already-extended ticker.
5. ORB trigger only runs for early-watchlist names.
6. ORB bullish break creates `early_sector_momentum` metadata.
7. Credit spread expressions are blocked for this lane.
8. Risk reservation skips lower-ranked candidates once capacity is held for a
   top-ranked setup.
9. Shadow mode produces telemetry but no order intent.

## Guardrails

- No automatic earnings gamble.
- No credit spreads from this lane.
- No broad stale-continuation widening.
- No ORB trades without sector heat.
- No full-size first entry.
- No more than one leveraged ETF exposure at a time.
- Skip when options spreads are wide or quotes are stale.

## Success Criteria

After shadow plus paper rollout:

- entries occur closer to the first intraday confirmation
- average entry is not more than `1%` above ORB high for normal stocks
- 30m MFE improves versus old late-breakout entries
- option premium slippage does not dominate expected move
- fewer top-ranked hot-sector names are blocked by used-up risk capacity

## Open Questions

1. Should the first rollout trade `SOXL` directly, or should `SOXL` only be used
   as a sector signal while entries use `SMH`, `SOXX`, `AMD`, `INTC`, `MU`, or
   `NVDA`?
2. Should premarket ORB be supported later, or should the first version only use
   regular-session 5-minute bars?
3. Should sector heat be computed every scan cycle, or cached for a short window
   such as five minutes?
4. Should catalyst read-through use news only, earnings-calendar events only, or
   both?
