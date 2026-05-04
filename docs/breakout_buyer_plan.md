# Breakout Buyer — Plan

A small, focused app that does one thing: **find charts that look primed to break up or break down, and buy a directional option on them.**

No regimes, no AI verdict, no profit ladder ML, no pyramid sizing. One signal family, one entry rule, one exit rule.

---

## Goal

For a small watchlist (~20 liquid tickers), at the open and once mid-morning:

1. Score each chart's "primed-ness" to break out (CALL) or break down (PUT).
2. If the score clears a threshold → buy a single, simple option contract.
3. Manage exit with a hard time stop + a hard stop-loss + a take-profit.

That's the entire app.

---

## What "primed to break" means (symmetric CALL / PUT definition)

A chart is primed when **price is coiling against a level with rising pressure**. The logic is fully symmetric: a CALL setup looks for a coil **under** the 20-day high, a PUT setup looks for a coil **above** the 20-day low. Both directions use the same four conditions, evaluated independently per ticker per scan.

| # | Condition | CALL (breakout) | PUT (breakdown) | Why |
|---|---|---|---|---|
| 1 | **Coil at the level** | Price within **1.5%** of 20-day high, **has not closed above** it in the last 5 sessions | Price within **1.5%** of 20-day low, **has not closed below** it in the last 5 sessions | Coil at the level, not a stale post-break bar |
| 2 | **Squeeze** | Bollinger Band width in the bottom **25%** of the last 60 sessions | *(same — squeeze is direction-agnostic)* | Volatility contraction precedes expansion |
| 3 | **Pressure building** | Last 3 bars' volume ≥ **1.2× prior 20-day avg**, AND last 3 closes' average ≥ middle of their daily range | Last 3 bars' volume ≥ **1.2× prior 20-day avg**, AND last 3 closes' average ≤ middle of their daily range | Buyers (CALL) / sellers (PUT) absorbing supply at the level |
| 4 | **Momentum lean** | RSI(14) between **50–70** (Wilder's smoothing) | RSI(14) between **30–50** (Wilder's smoothing) | Leaning the right way without being already extended |

Score = 0–4 per direction. **Trade fires at score = 4 in exactly one direction.** A ticker that scores 4/4 in *both* directions (rare — implies massive squeeze with no directional lean) is skipped — ambiguous setups are not edge.

This is deliberately stricter than the existing bot's freshness gate. Fewer trades, cleaner setups.

### PUT-specific notes (lessons carried over from the existing bot)

- **Reversals are not in scope.** This app trades *continuation* breakdowns (price coiling above support, then breaking it). Fading rallies / catching falling knives is a different setup family — explicitly excluded. If a ticker is RSI < 30 and falling, it does **not** qualify; condition 4 already enforces this.
- **Down-gap awareness for PUTs.** If the ticker gaps **down > 1%** at the open *and* condition 1's "5 sessions without a close below" still holds, that is the freshest possible signal — log it, but the standard rule still applies (must be score 4/4). No special "gap entry" lane.
- **Index ETFs (SPY/QQQ/IWM) on the PUT side**: tighter level proximity — within **1.0%** instead of 1.5%. Index breakdowns are macro calls; require closer coil. (Symmetric to the existing bot's index-tighter logic.)
- **PUT IV is usually elevated near support.** The 1.5× HV20 IV ceiling will reject more PUTs than CALLs. That is the correct behaviour — paying a fear premium kills the trade's edge — but expect roughly 1 PUT entry for every 1.5–2 CALL entries over time.

---

## Reuse from `Trading-bot-2026`

We borrow components, not the architecture. Each is a tight, well-tested unit:

| Component | File | Purpose |
|---|---|---|
| Wilder RSI | `features/technical.py` | RSI(14) for condition 4 |
| Donchian highs/lows | `features/technical.py` | 20-day high/low for condition 1 |
| Bollinger band width | `features/technical.py` | squeeze for condition 2 |
| ATR(14) | `features/technical.py` | sizing the stop-loss |
| Polygon /prev + Alpaca quotes | `data/polygon_client.py`, `data/alpaca.py` | daily bars + live snapshot |
| Alpaca options chain + quote fetch | `data/alpaca.py` | strike selection, IV |
| `OrderManager` for paper orders | `execution/order_manager.py` | submit option orders |
| `core/clock.py` (NYSE calendar) | `core/clock.py` | market-day math for the time stop |
| `config/instruments.py` watchlist subset | `config/instruments.py` | source the ~20 tickers |

Everything else — kill switch tiers, AI verdict, multi-lane scan cycle, regime classifier, HMC lane, signal gate, attribution, ML stubs — is **excluded**. The new app is roughly 500–800 lines.

---

## Architecture (flat, four files)

```
breakout_buyer/
├── config.yaml          # watchlist, thresholds, account size
├── scanner.py           # one function: scan() -> list[Setup]
├── trader.py            # one function: enter(setup) and manage(positions)
└── main.py              # while loop: scan at 09:35 + 11:30; manage every minute
```

No DB. Open positions persist in a single `state.json` file (ticker, contract, entry_time, entry_price, stop, target). On crash, reload from disk.

---

## Entry rules (apply identically to CALL and PUT)

When a setup scores 4/4 in one direction:

- **Direction**: CALL if the breakout side scored 4, PUT if the breakdown side scored 4.
- **Strike**: nearest-to-the-money with delta in **0.40–0.55** (absolute value — i.e. PUT delta of −0.40 to −0.55).
- **Expiry**: closest expiry **≥ 21 calendar days out** (no 0-DTE, no LEAPS).
- **IV sanity**: skip if option IV > **1.5× HV20** (reuse existing rule). Applied symmetrically — PUTs get rejected more often here, by design.
- **Size**: fixed **1% of account equity** per trade, rounded down to whole contracts. No pyramid, no Kelly, no regime multiplier.
- **Spread sanity**: skip if bid-ask spread > **8%** of mid.
- **One position per ticker, per direction.** A ticker may not hold a CALL and PUT simultaneously. Max **3 open positions** total across the book.

---

## Exit rules (symmetric for CALL and PUT)

For each open position, every minute during market hours:

| Trigger | CALL meaning | PUT meaning | Action |
|---|---|---|---|
| **Thesis broken** on a closed 5-min bar | Underlying closes **back below** the 20-day high it broke (level - 0.25 × ATR buffer) | Underlying closes **back above** the 20-day low it broke (level + 0.25 × ATR buffer) | Close at market |
| **Option stop-loss** | Option price ≤ 50% of entry | *(same)* | Close at market |
| **Option take-profit** | Option price ≥ 200% of entry (i.e. 2×) | *(same)* | Close at market |
| **Time stop** | Held 5 trading days with < 20% gain | *(same)* | Close at market |
| **Expiry day** | 2 hours before expiry | *(same)* | Force-close |

The ATR buffer on "thesis broken" matters: a clean breakout often retests the level. Without the buffer, every retest stops us out. ATR(14) is already in `features/technical.py`. CALL exits when `close < (high20_at_entry - 0.25 × ATR)`; PUT exits when `close > (low20_at_entry + 0.25 × ATR)`.

No trailing stop, no partial exits, no runner. Every exit is a full-position market order.

---

## What we are explicitly NOT building (yet)

- No backtest framework. We paper-trade for 6–8 weeks first, then decide if it's worth a backtester.
- No regime / VIX / kill-switch logic. If the setup doesn't fire, no trade — that's the regime filter.
- No flow data, no AI verdict, no Minervini stage filter.
- No pyramid sizing, no winner re-entry block, no PDT counting (we're trading options, not day-trading equities).
- No web UI. Logs go to a single CSV: one row per trade.

If the simple version works, we add complexity. If it doesn't, simpler ≠ the problem.

---

## Build order (each step is a single PR, testable on its own)

1. **`scanner.py` skeleton** — input: list of tickers; output: list of `Setup` objects with score and direction (`"call"` or `"put"`). Pure function, fed mock bars in tests. **Test both directions**: include fixture bars for a clean CALL coil at highs and a clean PUT coil at lows; verify ambiguous double-4 setups are skipped.
2. **Wire daily bars** — Polygon `/prev` + a 60-day backfill on first run, cached in a parquet file.
3. **Wire live snapshot** — Alpaca latest quote for the within-1.5% check.
4. **`trader.enter()`** — strike selection + IV sanity + spread sanity + paper order via `OrderManager`. Persist to `state.json`.
5. **`trader.manage()`** — exit rule loop. One unit test per exit trigger.
6. **`main.py`** — schedule scan twice a day, manage every minute; log to CSV.
7. **One week of paper running** — 0 live dollars. Read every trade by hand. Adjust the four conditions based on what we see.

---

## Success criteria for the simple version

After 6 weeks of paper trading:

- ≥ 30 closed trades (otherwise the watchlist or thresholds are too tight)
- Win rate ≥ 45%
- Average winner ≥ 1.3× average loser
- No trades held past the time stop (a sign exits are working)

If we hit those, we keep it. If we don't, we kill it — not patch it.

---

## Open questions (decide before starting build)

1. Watchlist: take the existing 58, or trim to ~20 most-liquid (SPY/QQQ/IWM + 17 single names)?
2. Account size for the 1% sizing — $25k paper? Real number?
3. Run from the existing repo as a second `scripts/` entry point, or stand it up as a separate repo?
