# Trade Review - 2026-04-20

## Purpose

This document is a third-party review packet for the trading activity on `2026-04-20`.
It summarizes:

- what the bot traded today
- why each trade was taken, based on the stored trade fingerprint and runtime context
- the current status of each trade
- the main control issues discovered during review

This is written to be readable without needing to inspect the database or logs directly.

## Scope

Trades listed below were opened on `2026-04-20` and are pulled from the `trades` table.

Current broker positions were pulled separately from Alpaca after the latest restart. Those positions include some trades that may have been opened before today. In particular, `IWM` is still open at the broker but was not opened today, so it is shown only in the broker snapshot section.

## Executive Summary

The bot opened six trades on `2026-04-20`:

1. `MRVL` long call
2. `GS` long call
3. `GFS` long put
4. `SOXS` bear call spread
5. `MXL` bull put spread
6. `NKTR` bull put spread

Current high-level status:

- `MRVL` is still open and modestly profitable at the broker.
- `GS` is still open and roughly flat to slightly down at the broker.
- `GFS` was closed the same day on `trend_reversal` for a small loss.
- `SOXS` is still open and moderately underwater as a spread.
- `MXL` is still open and is the most concerning remaining credit spread.
- `NKTR` has been closed and recorded as a large realized loss.

Main review conclusion:

- The app is now operationally more stable than it was earlier in the day.
- The biggest remaining concern is not trade execution stability but trade policy quality for credit spreads opened in weak conditions.
- `NKTR` is the clearest example of a structurally poor spread trade.
- `MXL` remains the closest open analog to the `NKTR` problem pattern.

## Trades Opened Today

### 1. MRVL

Trade details:

- `trade_id`: `36`
- structure: long call
- direction: bullish
- strike / expiry: `146C`, `2026-05-08`
- contracts: `1`
- entry price: `9.15`
- entry time: `2026-04-20 15:24:58 UTC`
- status: `open`

Why the bot traded it:

- entry lane: `fresh_breakout`
- setup type: `impulse`
- thesis source: `minervini`
- session regime at entry: `chop`
- bars since event: `0`
- prior breakout level: `139.9`

Important review note:

- the stored flow context was not supportive
- `flow_primary_direction = bearish`
- `flow_primary_reason_code = flow_conflict_with_thesis`

Simple interpretation:

- The bot treated MRVL as a fresh upside breakout and bought a call.
- However, the options flow snapshot attached to the trade conflicted with that bullish thesis.

Current status:

- still open at broker
- broker mark: about `10.05`
- unrealized P&L: about `+$90`

Review assessment:

- trade is currently profitable
- thesis quality is mixed because flow conflicted with direction at entry

### 2. GS

Trade details:

- `trade_id`: `37`
- structure: long call
- direction: bullish
- strike / expiry: `955C`, `2026-05-08`
- contracts: `3`
- entry price: `18.85`
- entry time: `2026-04-20 15:53:05 UTC`
- status: `open`

Why the bot traded it:

- expression type: `long_call`
- entry lane: `fresh_breakout`
- setup type: `impulse`
- thesis source: `minervini`
- session regime at entry: `chop`
- bars since event: `0`
- prior breakout level: `928.785`
- flow reason: `flow_not_present`

Simple interpretation:

- The bot saw GS as a fresh bullish breakout and took a standard long call.
- There was no confirming options flow attached to the trade.

Current status:

- still open at broker
- broker mark: about `18.60`
- unrealized P&L: about `-$75`

Review assessment:

- currently near flat
- not a severe loss
- lower conviction than a trend-aligned trade because it was opened in `chop`

### 3. GFS

Trade details:

- `trade_id`: `38`
- structure: long put
- direction: bearish
- strike / expiry: `55P`, `2026-05-15`
- contracts: `13`
- entry price: `2.70`
- entry time: `2026-04-20 16:15:43 UTC`
- status: `closed`

Why the bot traded it:

- fingerprint metadata available in the sampled row was limited
- the trade was directionally bearish and expressed as a long put

Exit status:

- exit price: `2.45`
- realized P&L: `-$325.00`
- stop type hit: `trend_reversal`
- exit time: `2026-04-20 18:31:00 UTC`

Review assessment:

- This is an example of exit logic working as intended.
- The trade was closed with a manageable loss instead of being left to drift.

### 4. SOXS

Trade details:

- `trade_id`: `39`
- structure: bear call spread
- direction: bearish expression on the underlying
- short / long strikes: `20C / 25C`
- expiry: `2026-05-08`
- contracts: `8`
- net credit at entry: `0.73`
- entry time: `2026-04-20 16:17:44 UTC`
- status: `open`

Why the bot traded it:

- stored expression type: `bear_call_spread`
- the reduced fingerprint suggests this trade predates the newer richer metadata path
- detailed lane / setup / regime metadata was not present in the sampled row

Simple interpretation:

- The bot sold a bearish call credit spread on SOXS.
- The current row does not preserve as much thesis detail as newer trades do.

Current broker status:

- short leg `20C` marked around `1.62`
- long leg `25C` marked around `0.56`
- estimated close cost: about `1.06`
- estimated spread P&L: about `-$264`

Review assessment:

- still open
- currently losing, but not yet a large outlier
- metadata quality is weaker than the newer trades, which makes later forensic review harder

### 5. MXL

Trade details:

- `trade_id`: `41`
- structure: bull put spread
- direction: bullish expression on the underlying
- short / long strikes: `31P / 26P`
- expiry: `2026-05-15`
- contracts: `11`
- net credit at entry: `1.65`
- entry time: `2026-04-20 16:29:49 UTC`
- status: `open`

Why the bot traded it:

- expression type: `bull_put_spread`
- entry lane: `fresh_breakout`
- setup type: `impulse`
- thesis source: `minervini`
- session regime at entry: `chop`
- bars since event: `0`
- prior breakout level: `27.25`
- flow reason: `flow_not_present`
- short option delta at entry: about `0.568`

Simple interpretation:

- The bot judged MXL bullish and, because the session was `chop`, expressed that view as a bullish put credit spread instead of a long call.

Current broker status:

- short `31P` marked around `3.80`
- long `26P` marked around `1.05`
- estimated close cost: about `2.75`
- estimated spread P&L: about `-$1,210`

Review assessment:

- This is currently the most concerning open spread.
- It has several traits that resemble the bad `NKTR` pattern:
  - same-day `fresh_breakout` labeling
  - `chop` session regime
  - no supportive flow
  - aggressive short strike placement
  - short delta at entry was high for a premium-selling spread

Important note:

- Under current rules, MXL is not yet a mandatory exit.
- The underlying is still above the short put strike, so the short-strike breach rule does not fire.
- It is still below the newer `adverse expansion` threshold that exits when close cost reaches `2.0x` entry credit.

### 6. NKTR

Trade details:

- `trade_id`: `42`
- structure: bull put spread
- direction: bullish expression on the underlying
- short / long strikes: `105P / 100P`
- expiry: `2026-05-15`
- contracts: `8`
- net credit at entry: `0.40`
- entry time: `2026-04-20 16:29:51 UTC`
- status: `closed`

Why the bot traded it:

- expression type: `bull_put_spread`
- entry lane: `fresh_breakout`
- setup type: `impulse`
- thesis source: `minervini`
- session regime at entry: `chop`
- bars since event: `0`
- prior breakout level: `86.75`
- flow reason: `flow_not_present`
- short option delta at entry: about `0.5293`

Simple interpretation:

- The bot treated NKTR as a bullish fresh breakout and sold a bullish put spread.
- Later review showed this was not a truly fresh breakout at the time of entry. It had already gapped and extended significantly.

Exit status:

- exit price recorded: `4.60`
- realized P&L: `-$3360.00`
- stop type hit: `credit_spread_stop_loss`
- exit time: `2026-04-20 18:54:01 UTC`

Review assessment:

- NKTR is the clearest failed trade of the day.
- It exposed multiple design issues:
  - gap-extension trades were being labeled as fresh breakouts
  - spreads in `chop` could still be placed too close to the money
  - credit spread exit handling had runtime failure paths before later fixes were applied

## Current Broker Position Snapshot

Open broker positions observed after the latest restart:

- `GS260508C00955000`: `3` contracts, about `-$75` unrealized
- `IWM260508C00276000`: `8` contracts, about `+$632` unrealized
- `MRVL260508C00146000`: `1` contract, about `+$90` unrealized
- `MXL260515P00026000`: `+11` long hedge puts
- `MXL260515P00031000`: `-11` short puts
- `SOXS260508C00020000`: `-8` short calls
- `SOXS260508C00025000`: `+8` long hedge calls

Important note:

- `IWM` is in the broker account but was not opened today, so it is not part of the same-day trade list above.

## Key Issues Identified During Review

### 1. Fresh breakout classification was too loose

The review found that some same-day gap-and-go moves were being labeled `fresh_breakout` even after a substantial extension had already occurred.

This was most clearly visible in `NKTR`.

### 2. Credit spread entries were too aggressive in chop conditions

The bot was willing to express bullish trades in `chop` as bull put spreads even when:

- the short strike was too close to the underlying
- short delta was too high
- the reward-to-risk profile was poor

This is the main structural concern behind `NKTR` and `MXL`.

### 3. Credit spread exits were operationally fragile earlier in the day

Earlier live behavior showed:

- fingerprint parsing issues
- non-atomic spread exit behavior
- partial unwind problems
- broker rejection edge cases

Those implementation issues were later patched, but they materially affected the `NKTR` outcome during the live session.

### 4. Credit spread policy is improved but still conservative in some bad trades

Newer protections now include:

- short-strike breach exits
- tighter spread loss thresholds
- an adverse-expansion exit when close cost reaches `2.0x` entry credit

Even with those improvements, a spread like `MXL` can still remain open while materially underwater if it has not yet crossed those specific thresholds.

## Review Priority Recommendations

If a third party is reviewing the bot, these are the most important areas to challenge:

1. Whether `fresh_breakout` logic is still too permissive for same-day extensions.
2. Whether credit spreads should be allowed at all in `chop` without stronger confirmation.
3. Whether short delta limits for spread entries should be stricter than they are today.
4. Whether spread exits should include a spread-aware thesis degradation rule, not only hard math triggers.
5. Whether the bot should preserve richer metadata for every spread trade, especially legacy-shaped rows like `SOXS`.

## Bottom Line

The strongest evidence from `2026-04-20` is:

- single-leg exits can work acceptably when the thesis is invalidated (`GFS`)
- directional long calls can remain manageable (`GS`, `MRVL`)
- bullish credit spreads entered in weak conditions created the largest problems (`NKTR`) and remain the main open risk (`MXL`)

For third-party review, `NKTR` should be treated as the primary case study in what went wrong, and `MXL` should be treated as the active open case study for what still needs policy tightening.
