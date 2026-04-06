# Dealer Tape Flow Paper Trial

## Why We Are Doing This

The existing ambiguous-name discovery paths were built around:

- Minervini trend health
- unusual flow creating the thesis early enough
- stale breakout freshness rescue

That works better for healthy trend continuation names than for damaged liquid names that:

- break down hard first
- then reverse violently from a washout
- or keep extending lower intraday before unusual flow fully confirms

`MU` around `2026-03-30` and `2026-03-31` is the reference case:

- `03/30`: valid downside continuation PUT tape
- `03/31`: valid capitulation reversal CALL tape

Those were real options trades, but they did not fit the old ambiguous-name discovery logic cleanly.

## What We Changed

We added a new paper-only discovery path called `dealer_tape_flow`.

This is not a separate engine. It only changes how a damaged liquid name becomes a candidate.

Once the candidate is created, it still uses the existing downstream pipeline:

- signal gate
- portfolio risk
- option contract selection
- option EV / spread checks
- sizing cascade
- execution and exits

## What We Disabled By Config

We are not deleting old logic.

In the active paper config we disable the older ambiguous-name discovery branches with toggles:

- `macro_momentum.enabled: false`
- `uw.enable_flow_primary_mode: false`
- `uw.enable_recovery_probe_override: false`

We keep `unusual_whales.enabled: true` because we still want:

- flow context
- flow clustering
- premium / side diagnostics
- gamma / GEX data

## New Discovery Gates

The new path is for damaged liquid names only.

### Common Eligibility Gate

The name must be:

- in paper mode
- enabled in the `dealer_tape_flow.tickers` list
- liquid enough on 20-day average dollar volume
- structurally damaged enough relative to `SMA20`

### Breakdown Continuation

This is the bearish `PUT` setup.

Required:

- price below prior-day low
- latest 5-minute close below prior-day low
- price below VWAP
- latest 5-minute close below VWAP
- strong negative intraday move
- 5-minute volume expansion
- breakdown bar closes weak, near its lows

Optional confirmation:

- bearish unusual flow context
- gamma alignment

### Capitulation Reversal

This is the bullish `CALL` setup.

Required:

- prior damage already exists
- session flushes below prior-day low
- price reclaims prior close
- price reclaims VWAP
- latest 5-minute bar closes strong and green
- 5-minute volume expansion
- either:
  - reclaims the first-30-minute high, or
  - breaks recent closing structure after the reclaim

Optional confirmation:

- bullish unusual flow context
- gamma alignment

## Gamma / GEX Usage

We reuse existing unusual-whales gamma helpers instead of duplicating a second gamma stack.

For this flow we record:

- gamma availability
- gamma regime
- flip level
- GEX sign
- nearest wall
- gamma confidence

When `dealer_tape_flow.require_gamma_alignment` is enabled:

- `CALL` setups want price above the gamma flip
- `PUT` setups want price below the gamma flip
- if `require_trend_gamma_regime` is enabled, the regime must be `trend`

## Freshness Behavior

Dealer-tape names do not use the old 20-day freshness gate as the primary entry gate.

Instead, they use event freshness from the tape setup itself:

- prior-day high / low
- prior close
- VWAP reclaim or reject
- recent 5-minute bar quality

The code logs this explicitly as a dealer-tape freshness bypass so it is easy to audit in paper.

## Sizing

The new flow reuses existing sizing infrastructure.

We carry a generic `thesis_size_multiplier` into the signal fingerprint instead of adding special-case sizing code.

Current behavior:

- `breakdown_continuation`: normal multiplier
- `capitulation_reversal`: reduced multiplier from config

## Logging

The paper trial adds explicit logs for:

- dealer tape acceptance
- dealer tape rejection reason
- dealer tape freshness bypass
- gamma regime / flip / wall context
- setup-specific size reduction

The scan summary now also reports:

- dealer tape passed count
- dealer tape rejected count
- breakdown count
- reversal count
- top dealer tape reject reasons

## Why This Is Safer Than Loosening The Old Paths

We are not weakening the old breakout system globally.

Instead, we are:

- keeping Minervini for healthy trend names
- keeping the old code available behind toggles
- using a separate paper-only discovery path for damaged liquid names
- reusing the same downstream risk and execution checks

That gives us clean observation for a few sessions before deciding whether this flow deserves broader rollout.
