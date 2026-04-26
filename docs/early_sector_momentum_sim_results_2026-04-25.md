# Early Sector Momentum Simulation Results - 2026-04-25

## Purpose

This is a pre-implementation experiment for the proposed:

1. sector detection
2. early entry watchlist
3. ORB trigger
4. risk-capacity reservation

The experiment runs on local artifacts only. It does not change the live trading
engine.

Experiment branch:

- `experiment/early-sector-momentum-sim`

Script:

- `scripts/simulate_early_sector_momentum.py`

Output:

- `data/analysis/early_sector_momentum_sim_20260425.json`
- `data/analysis/early_sector_momentum_sim_20260425_limit100.json`

## Method

The simulation uses two local evidence sources.

### 1. Near-Miss Forward Returns

Source:

- `logs/near_miss_rejections.csv`

The script scans rejected candidates and asks:

- would the proposed early-sector lane have promoted this as a shadow candidate?
- what happened over the available 15-minute / 30-minute forward-return window?

Because this source does not contain complete ORB bars, ORB is proxied by the
near-miss timestamp and candidate structure. This is a candidate-quality test,
not a full execution replay.

### 2. Live Paper Logs

Source:

- `logs/run_paper.log`
- `logs/run_paper.log.1`

The script extracts selected option quotes and fills for `AMD`, `INTC`, and
`SOXL`.

This answers:

- when did the bot first see the trade?
- when did it actually fill?
- did portfolio capacity prevent later entries?

## Simulation Rules

The shadow lane is intentionally narrow:

- semiconductor bullish proxy only
- `AMD`, `INTC`, `MU`, `NVDA`, `SOXL` CALLs
- `SOXS` PUTs as inverse semiconductor bullish proxy
- time-adjusted RVOL must be at least `1.2x`
- CALL candidates must be within `5%` below the 20-day high and not more than
  `3%` above it
- adverse intraday move worse than `-0.3%` blocks CALL candidates
- inverse ETF PUTs require extreme RVOL behavior

This approximates the proposed lane without loosening the production freshness
gate.

## Result 1: Near-Miss Candidate Quality

Command:

```bash
.venv/bin/python scripts/simulate_early_sector_momentum.py --limit 100 --output data/analysis/early_sector_momentum_sim_20260425_limit100.json
```

Summary:

- shadow candidates: `30`
- by symbol:
  - `SOXS`: `11`
  - `INTC`: `9`
  - `MU`: `8`
  - `AMD`: `2`
- 15-minute forward-return coverage: `2`
- 30-minute forward-return coverage: `2`
- covered 15-minute win rate: `100%`
- covered 30-minute win rate: `100%`
- average covered 15-minute side-correct return: `+1.32%`
- average covered 30-minute side-correct return: `+1.69%`

Important limitation:

The high win rate is not statistically meaningful because only two shadow
candidates have forward-return coverage. The useful finding is qualitative:
the proposed lane correctly finds the exact family we care about, including
`INTC CALL` and inverse-semi `SOXS PUT` events that the existing freshness gate
classified as late.

Notable covered examples:

| Time | Symbol | Side | Existing Reject | Shadow Reason | 15m | 30m |
|---|---|---|---|---|---:|---:|
| 2026-04-01 10:01 ET | INTC | CALL | late_after_breakout | semi CALL near breakout with RVOL | +1.74% | +1.88% |
| 2026-04-01 10:01 ET | SOXS | PUT | late_after_breakdown | inverse semi ETF PUT with extreme RVOL | +0.91% | +1.50% |

## Result 2: Live Log Timing

The live logs are more useful for the late-entry issue.

### April 24 Semiconductor Move

The bot saw all three hot names early:

| Date | Symbol | First Seen | First Contract | First Mid | First Fill | Fill Price |
|---|---|---:|---|---:|---:|---:|
| 2026-04-24 | AMD | 09:01:45 | AMD 2026-05-15 340C | 25.68 | 09:34:44 | 25.50 |
| 2026-04-24 | INTC | 09:01:46 | INTC 2026-05-15 82C | 6.34 | none | none |
| 2026-04-24 | SOXL | 09:01:46 | SOXL 2026-05-15 115C | 20.76 | none | none |

Interpretation:

The bot was not blind to the move on April 24. It identified AMD, INTC, and
SOXL early. The main failure was selection and capacity:

- AMD filled.
- INTC and SOXL continued appearing throughout the day.
- Later INTC/SOXL candidates were often blocked by option exposure limits.

This strongly supports adding risk-capacity reservation and top-N opportunity
selection. Sector detection alone is not enough if the account is already full
or if the execution path picks only one of several hot-sector names.

### April 22 SOXL

| Date | Symbol | First Seen | First Contract | First Mid | First Fill | Fill Price | Fill vs First Mid |
|---|---|---:|---|---:|---:|---:|---:|
| 2026-04-22 | SOXL | 09:01:56 | SOXL 2026-05-15 101C | 11.67 | 09:34:09 | 13.10 | +12.25% |

Interpretation:

This is the clearest late-entry pattern in the logs. The bot saw SOXL around
`09:01`, but the fill came around `09:34` at a materially higher option price.

An early-sector + ORB trigger would not necessarily enter at `09:01`, but it
would make SOXL a top-ranked watchlist name and prevent lower-ranked ideas from
using capacity before the ORB window completed.

### April 8 SOXL

| Date | Symbol | First Seen | First Contract | First Mid | First Fill | Fill Price |
|---|---|---:|---|---:|---:|---:|
| 2026-04-08 | SOXL | 09:01:34 | SOXL 2026-04-24 70C | 4.05 | 09:01:45 | 6.80 |

Interpretation:

The selected contract changed quickly around execution, so this row should not
be read as pure slippage. It still shows why the plan should include explicit
contract-stability and spread-quality checks for leveraged ETFs.

## What The Simulation Says

### Supported Changes

1. **Risk reservation is high value**

The April 24 logs show the bot saw AMD, INTC, and SOXL early, but capacity and
selection meant only AMD filled. A reserved bucket for hot-sector names would
have protected room for INTC or SOXL.

2. **Top-N sector ranking is high value**

The bot should rank hot-sector opportunities together before executing. On a
semiconductor day, AMD/INTC/SOXL should compete against each other and against
the rest of the book.

3. **Early watchlist is useful**

Near-miss rows show `INTC`, `AMD`, `MU`, and inverse `SOXS` repeatedly appearing
as late-after-breakout/breakdown despite extreme RVOL. That is exactly the
pattern the new lane is meant to surface earlier.

4. **ORB should be a trigger, not a scanner**

The simulation does not prove ORB alpha by itself. It supports using ORB only
after sector heat and early-watchlist ranking have already narrowed the universe.

### Not Yet Proven

1. **Full ORB payoff**

We need historical 5-minute bars for the candidate universe to measure exact
ORB entry price, ORB failure rate, and MFE/MAE.

2. **Sector heat score calibration**

The current simulation assumes semiconductor heat from local candidate clusters.
The real implementation should compute heat from ETF relative strength, basket
breadth, volume, catalysts, and flow.

3. **Leveraged ETF options safety**

`SOXL` options can move fast and have wider spreads. The first implementation
should either block leveraged ETF options or size them much smaller.

## Recommendation

Implement the plan in this order:

1. Shadow-mode sector heat and early watchlist.
2. Top-N opportunity ranking and risk-capacity reservation.
3. ORB trigger only for top-ranked watchlist names.
4. Long calls only, with leveraged ETF options disabled initially.

Do not start by broadening freshness rules. The simulation supports a separate
early-sector lane, not a looser global breakout gate.

## Playback Addendum

After the initial simulation, I ran the existing playback/replay tools against
the local near-miss artifacts.

Commands:

```bash
.venv/bin/python scripts/optimize_high_momentum_replay.py \
  --input logs/near_miss_rejections.csv \
  --output data/analysis/high_momentum_replay_playback_20260425.md \
  --min-events 2

.venv/bin/python scripts/analyze_near_miss_lanes.py \
  --input logs/near_miss_rejections.csv \
  --output data/analysis/near_miss_lane_playback_20260425.md

.venv/bin/python scripts/analyze_high_momentum_validation.py \
  --input logs/near_miss_rejections.csv \
  --output-csv data/analysis/high_momentum_validation_playback_20260425.csv \
  --output-md data/analysis/high_momentum_validation_playback_20260425.md
```

Generated artifacts:

- `data/analysis/high_momentum_replay_playback_20260425.md`
- `data/analysis/near_miss_lane_playback_20260425.md`
- `data/analysis/high_momentum_validation_playback_20260425.csv`
- `data/analysis/high_momentum_validation_playback_20260425.md`

### Playback Findings

The threshold replay found:

- eligible replay events with 30-minute forward return: `61`
- current high-momentum proxy picks: `7`
- current proxy 30-minute win rate: `71.43%`
- current proxy 30-minute payoff hit rate: `28.57%`
- current proxy average directional 30-minute return: `+0.13%`

Current proxy picks included:

- `2026-04-01 SOXS PUT late_after_breakdown`: `+1.50%` 30-minute directional move
- `2026-04-01 SOXS PUT first_bar_breakdown_lacks_confirmation`: `+0.94%`
  30-minute directional move

The high-momentum validation playback found:

- events analyzed: `45`
- mode mix:
  - `unclassified_hm`: `20`
  - `recent_impulse_memory`: `12`
  - `same_bar_extreme_flow`: `13`

Mode-level result:

| Mode | Events | 30m Underlying Avg | Option Coverage | 30m Option Avg | 30m Option Positive |
|---|---:|---:|---:|---:|---:|
| same_bar_extreme_flow | 13 | +0.50% | 12 | +0.71% | 16.67% |
| recent_impulse_memory | 12 | -0.09% | 8 | -3.81% | 12.50% |
| unclassified_hm | 20 | -0.12% | 11 | -0.93% | 18.18% |

### Playback Interpretation

This is not strong enough to justify auto-trading every high-RVOL continuation.

It does support a narrower conclusion:

- same-bar extreme-flow has the best short-term underlying behavior
- recent impulse memory is weaker when translated into options
- options outcomes are noisy and often flat/negative even when the underlying
  move is directionally right
- therefore the new lane should be a ranking/watchlist layer first, with ORB
  and liquidity checks before any entry

In other words:

- **yes** to sector heat + top-N ranking
- **yes** to ORB confirmation
- **yes** to reserved risk capacity
- **no** to broad high-momentum auto-entry
- **no** to using this lane for credit spreads

I also tried the broader daily `replay_filter_impact.py` over `AMD`, `NVDA`,
`QQQ`, and `SPY` for `2026-03-01` through `2026-04-24`. It produced zero
stage-passing candidates for that slice, so it did not add useful evidence for
the early-sector question.

## Synthetic Scenario Stress Test

I also added a synthetic scenario harness:

- `scripts/simulate_early_sector_scenarios.py`

This generates hand-built and randomized scenarios for:

- clean hot-sector ORB
- hot sector but no ORB confirmation
- isolated single-stock move with weak sector
- already-extended `SOXL`
- wide-spread leveraged ETF options
- crowded-book/risk-capacity cases
- below-VWAP fakeouts
- extreme same-bar flow

The scenario outcomes are sampled from the local high-momentum validation
playback distributions, so this is a stress test of strategy shape, not a
price-perfect market replay.

Commands run:

```bash
.venv/bin/python scripts/simulate_early_sector_scenarios.py \
  --random-scenarios 5000 \
  --seed 20260425 \
  --min-entry-score 70 \
  --output-json data/analysis/early_sector_scenario_playback_20260425_score70.json \
  --output-md data/analysis/early_sector_scenario_playback_20260425_score70.md

.venv/bin/python scripts/simulate_early_sector_scenarios.py \
  --random-scenarios 5000 \
  --seed 20260425 \
  --min-entry-score 75 \
  --output-json data/analysis/early_sector_scenario_playback_20260425_score75.json \
  --output-md data/analysis/early_sector_scenario_playback_20260425_score75.md

.venv/bin/python scripts/simulate_early_sector_scenarios.py \
  --random-scenarios 5000 \
  --seed 20260425 \
  --min-entry-score 80 \
  --output-json data/analysis/early_sector_scenario_playback_20260425_score80.json \
  --output-md data/analysis/early_sector_scenario_playback_20260425_score80.md
```

Threshold sweep:

| Min Score | Starter Entries | Entry Rate | Avg Sampled Underlying 30m | Avg Sampled Option 30m | Option Positive Rate |
|---:|---:|---:|---:|---:|---:|
| 70 | 126 | 2.52% | +0.38% | -1.21% | 19.84% |
| 75 | 83 | 1.66% | +0.05% | -1.09% | 19.28% |
| 80 | 37 | 0.74% | +0.62% | -0.88% | 24.32% |

The stress test reinforces the same conclusion:

- stricter scoring reduces overtrading
- stricter scoring improves sampled underlying behavior
- option outcomes remain too noisy to justify full-size entries
- `SOXL` options are often blocked by extension/spread rules, which is good
- crowded-book scenarios validate reserved capacity and top-N ranking

Implementation implication:

Start with `min_entry_score >= 80` in shadow mode, or `>= 75` if the goal is to
collect more observations. For actual paper entries, use `>= 80`, tiny starter
size, and avoid leveraged ETF options until we have more evidence.
