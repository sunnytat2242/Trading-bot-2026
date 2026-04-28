# Module Doc: `engines/options/direction.py`

> **Last updated**: 2026-04-28 (strategy-audit H2: symmetric direction scoring)
> **Lines**: 449
> **Entry point**: `DirectionEngine(broker).assess()` — instantiated per session in scan_cycle

---

## 1. Purpose

`direction.py` is the **market-level direction assessment engine**. It answers one
question each scan cycle: what is the current macro directional environment, and
should the bot be looking for CALL entries, PUT entries, or neither?

It is the first decision in the scan pipeline — every downstream module that references
`direction` (signal building, reversal detection, scanning, whale engine reversal check)
depends on the `DirectionDecision` this engine produces. Signal direction, the is-this-a-
reversal-trade flag, and reversal strength all flow from here.

The engine evaluates SPY and QQQ — the two broadest equity proxies — across two
time horizons: multi-day structural trend (daily bars) and today's intraday tape
(live snapshots). When those two horizons conflict AND counter-trend confluence is
strong enough, it identifies a reversal opportunity instead of blocking the trade.

---

## 2. Inputs

### `assess` method

No call parameters. All inputs are fetched internally:

| Data | Fetch method | Coverage |
|------|-------------|---------|
| SPY daily bars | `broker.get_bars("SPY", "1Day", start, end, limit=60)` | 45-day window (up to 60 bars) |
| QQQ daily bars | `broker.get_bars("QQQ", "1Day", start, end, limit=60)` | Same window |
| SPY live snapshot | `broker.get_snapshots(["SPY", "QQQ", "VIX"])` | `last`, `prev_close`, `day_open`, `day_high`, `day_low` |
| QQQ live snapshot | Same call | Same fields |
| VIX live snapshot | Same call | `last` (level), `prev_close` (for reversal VIX signal) |

### Settings consumed
- `settings.reversal.min_strength` — minimum reversal confluence score to return a `ReversalInfo`
- `settings.reversal.gap_block_threshold` — overnight gap size that blocks reversal trades
- `settings.reversal.vix_confirm_drop_pct` — VIX % change required for VIX signal (+0.20)

---

## 3. Outputs

```python
@dataclass
class DirectionDecision:
    bias: MarketBias           # BULLISH | BEARISH | NEUTRAL
    confidence: float          # 0.0–1.0 (ratio of dominant score to max_score, or reversal strength)
    reasons: list[str]         # Narrative reasons for the bias
    intraday_conflict: bool    # True when structural and intraday tape disagree
    structural_bias: MarketBias  # Bias from multi-day structure alone
    reversal_info: ReversalInfo | None  # None unless a reversal opportunity was detected
    vix_level: float           # Current VIX level (0.0 if unavailable)

@dataclass
class ReversalInfo:
    reversal_type: str     # "bounce" (CALL on bearish structure) or "fade" (PUT on bullish structure)
    strength: float        # Confluence score 0.0–1.0
    signals: list[str]     # Human-readable signals that contributed to the score
```

`DirectionDecision.is_reversal` (property on the dataclass): `True` when `reversal_info is not None`.

The output drives the rest of the scan pipeline:
- `bias = BULLISH` → scan looks for CALL setups
- `bias = BEARISH` → scan looks for PUT setups
- `bias = NEUTRAL` → no trades (directional edge unclear)
- `reversal_info is not None` → the bias in `bias` is the counter-trend direction; scan_cycle
  applies the reversal path (bypass freshness gate, bypass Minervini, use reversal signal score)

---

## 4. Decisions It Owns

### Daily trend scoring (per symbol: SPY and QQQ)

Three binary checks, each contributing ±1 to bullish or bearish score. Max 3 bullish + 3 bearish
per symbol.

```
Signal 1: Price vs SMA-20
  last > sma_20  → bullish +1  "{symbol} above 20-day trend"
  last <= sma_20 → bearish +1  "{symbol} below 20-day trend"

Signal 2: SMA-5 vs SMA-20 (short-term momentum)
  sma_5 > sma_20  → bullish +1  "{symbol} short-term momentum is up"
  sma_5 <= sma_20 → bearish +1  "{symbol} short-term momentum is down"

Signal 3: 5-day return threshold (> ±1%)
  5d_return > +1% → bullish +1  "{symbol} gained over the last week"
  5d_return < -1% → bearish +1  "{symbol} lost over the last week"
  |5d_return| <= 1% → neither (neutral)
```

Requires `len(bars) >= 21` — signals for a symbol with insufficient history are skipped.

### Intraday tape scoring (per symbol: SPY and QQQ)

Three checks using live snapshot, each contributing ±1 (post-H2 fix, 2026-04-28).
Max 3 bullish + 3 bearish per symbol.

```text
Signal 1: vs prior close (±0.5% threshold)  [±1 weight]
  intraday_chg >= +0.5% → bullish +1
  intraday_chg <= -0.5% → bearish +1
  |intraday_chg| < 0.5% → neither

Signal 2: vs today's open (±0.3% threshold)  [±1 weight]
  open_change >= +0.3% → bullish +1  "trading above today's open"
  open_change <= -0.3% → bearish +1  "trading below today's open"

Signal 3: Range location (day_high / day_low)  [±1 weight]
  (last - low) / (high - low) >= 0.75 → bullish +1  "pressing intraday highs"
  (last - low) / (high - low) <= 0.25 → bearish +1  "pressing intraday lows"
```

Pre-H2 (before 2026-04-28), Signal 1 used a `±2` weight, giving an asymmetric
+4 max per side per symbol vs the +3 daily max. That asymmetry produced a
systematic CALL bias on green-tape days, papered over by `bearish_threshold=3`
in low-VIX bull regimes. The +1 weight here keeps the intraday side at the
same per-branch granularity as the daily side; the asymmetric threshold guard
is gone.

If snapshot is None: all three checks score 0 (no error, just missing contribution).

### Aggregate scoring: structural bias determination

Scores across both symbols are summed. `max_score = 12.0` (6 per symbol after the
2026-04-28 H2 symmetry fix; previously 14.0 due to the asymmetric +2 intraday weight).

```text
BULLISH:   bullish_score >= bearish_score + 2
BEARISH:   bearish_score >= bullish_score + 2
NEUTRAL:   neither condition met
```

Per-side max contribution per symbol:
  - Daily trend:    up to +3 (above-SMA-20, SMA-5>SMA-20, 5-day return)
  - Intraday tape:  up to +3 (vs prior close, vs day open, range location)
  - Total:          up to +6 per side per symbol, +12 across SPY+QQQ.

History (audit finding H2, fixed 2026-04-28): the intraday-vs-prev-close
weight used to be +2 instead of +1, making the intraday max-per-side +4 vs
the daily max of +3. Combined with the symmetric +2 threshold this produced
a systematic CALL bias on green-tape days, which prior versions papered
over with `bearish_threshold = 3` in low-VIX bull regimes. With the +2
intraday weight reduced to +1, both sides are weight-symmetric and the
asymmetric threshold is no longer needed.

### Intraday conflict detection

After determining structural bias, the engine checks whether the intraday tape
contradicts the structural direction:

```
Structural BULLISH + net bearish intraday tape (intraday_bearish_total > intraday_bullish_total):
  → intraday_conflict = True
  → call _assess_reversal(structural=BULLISH, ...)
    → returns ReversalInfo (fade PUT setup)? → bias = BEARISH, reversal_info set
    → returns None?                         → bias = NEUTRAL

Structural BEARISH + net bullish intraday tape (intraday_bullish_total > intraday_bearish_total):
  → intraday_conflict = True
  → call _assess_reversal(structural=BEARISH, ...)
    → returns ReversalInfo (bounce CALL setup)? → bias = BULLISH, reversal_info set
    → returns None?                              → bias = NEUTRAL

No conflict: bias = structural bias, reversal_info = None
```

### Reversal confluence scoring (`_assess_reversal`)

Five independent signals, max raw score 1.20, capped to 1.0:

```
Signal 1: RSI-14 extreme (SPY)
  bounce: rsi < 30 → +0.35  "SPY RSI-14 oversold (X)"
  fade:   rsi > 70 → +0.35  "SPY RSI-14 overbought (X)"

Signal 2: RSI-14 2-bar confirmation (SPY)
  requires len(closes) >= 30
  bounce: rsi_prev < 30 AND rsi < 30 → +0.15  "SPY RSI-14 oversold 2 consecutive bars"
  fade:   rsi_prev > 70 AND rsi > 70 → +0.15  "SPY RSI-14 overbought 2 consecutive bars"

Signal 3: Intraday magnitude (SPY vs prior close)
  bounce: intraday_chg >= +1.5% → +0.25  "SPY bouncing +X% intraday vs prior close"
  fade:   intraday_chg <= -1.5% → +0.25  "SPY fading X% intraday vs prior close"

Signal 4: QQQ confirmation
  bounce: qqq_chg >= +1.0% → +0.25  "QQQ confirming bounce +X%"
  fade:   qqq_chg <= -1.0% → +0.25  "QQQ confirming fade X%"

Signal 5: VIX direction
  bounce: vix_chg_pct <= -threshold → +0.20  "VIX confirming bounce (dropped X%)"
  fade:   vix_chg_pct >= +threshold → +0.20  "VIX confirming fade (rose X%)"
  non-confirmation: logged in signals but no score change (does not block)
```

If `score >= min_strength` → return `ReversalInfo(type, min(1.0, score), signals)`.
If `score < min_strength` → return `None`.

At `min_strength = 0.55`: requires at least 2 independent signals to pass.
A single RSI extreme (+0.35) alone does not reach 0.55. RSI extreme + VIX confirmation
(+0.35 + 0.20 = 0.55) just barely reaches the threshold.

### Gap regime guard (inside `_assess_reversal`)

Runs **before** any scoring, as a pre-filter:

```
bounce (CALL on bearish structure):
  gap_pct = (day_open - prev_close) / prev_close
  gap_pct > gap_block_threshold (e.g., +1%) → return None  (up-gap on a bounce = chasing)

fade (PUT on bullish structure):
  gap_pct < -gap_block_threshold (e.g., -1%) → return None  (down-gap on a fade = chasing)

day_open unavailable (0 or None): → return None  (gap unknown = skip to be safe)

Opposite-direction gaps: PASS THROUGH (support the reversal thesis)
```

A small gap (|gap_pct| ≤ 0.2%) is logged in signals as "high fade probability" but
does not modify the score.

### Wilder's RSI-14 (`_rsi14`)

```
if len(closes) < 29: return 50.0  (neutral fallback)
deltas = closes[i] - closes[i-1] for i in 1..n
avg_gain = SMA of max(0, d) for first 14 deltas
avg_loss = SMA of max(0, -d) for first 14 deltas
for each remaining delta:
    avg_gain = (avg_gain × 13 + max(0, d)) / 14
    avg_loss = (avg_loss × 13 + max(0, -d)) / 14
if avg_loss == 0: return 100.0
return 100.0 - (100.0 / (1 + avg_gain / avg_loss))
```

This is standard Wilder (1978) smoothing — NOT the simple-average RSI common in
many libraries (which differs by 5–10 points). Requires ≥29 closes so the
2-bar check (`closes[:-1]`) also has sufficient data (29 closes → still ≥29 after
dropping one).

---

## 5. What It Does NOT Own

- **Per-ticker direction** — `DirectionEngine` assesses SPY and QQQ only; individual
  stock direction is assessed in `engines/options/scanning.py` via `_score_underlying_setup`
- **Reversal entry constraints** — the time window (09:30–10:30 ET), max concurrent count,
  and enabled flag are enforced by `signal_gate._check_reversal_constraints`
- **Reversal whale confirmation** — `whale_engine.assess_reversal` is a separate call in
  scan_cycle that can veto a reversal decision produced here
- **Setup scoring** — confirming indicators, Donchian breakout, volume surge are per-ticker
  in `scanning.py`; this engine only scores market-level direction
- **Options mode (aggressive/stable)** — policy selection is in scan_cycle; this engine
  does not read options policy
- **Signal fingerprint population** — `is_reversal_trade`, `reversal_strength` fields in
  signal.fingerprint are written by scan_cycle when it processes the DirectionDecision

---

## 6. Upstream Callers

**Production**: `engine/scan_cycle.py` — Step 1, once per cycle before ticker scanning:

```python
direction_engine = DirectionEngine(broker)
direction = await direction_engine.assess()
```

The `DirectionDecision` is then used throughout the cycle:
- To route each ticker to CALL or PUT scanning
- To set `is_reversal_trade` on individual signals when `direction.is_reversal` is True
- To pass `reversal_info.strength` into signal fingerprints
- As context for the AI verdict prompt (`regime` field encodes the direction)

The `DirectionEngine` is instantiated fresh per cycle — it holds no state between
calls; all inputs are fetched inside `assess()`.

**Tests**: `tests/unit/test_direction_engine.py`.

---

## 7. Downstream Effects

- `direction.bias = NEUTRAL` → scan_cycle skips all ticker scanning; logs "no directional
  edge" and ends the cycle early
- `direction.bias = BULLISH` → scanning.py searches for CALL candidates
- `direction.bias = BEARISH` → scanning.py searches for PUT candidates
- `direction.reversal_info is not None` → scan_cycle enters reversal mode:
  - `is_reversal_trade = True` written to each signal's fingerprint
  - Freshness gate bypassed per signal
  - Minervini check skipped in signal_gate
  - Tape check bypassed in scanning
  - Reversal size multiplier used in position sizer
  - Reversal constraints (time window, max concurrent) enforced in signal_gate
  - `whale_engine.neutralize_reversal_decision` called if whale engine vetos
- `direction.vix_level` is stored and forwarded to AI verdict context and VIX multiplier logic
- `direction.intraday_conflict = True` but `reversal_info = None` → bias is set to NEUTRAL
  (conflict detected but reversal confluence insufficient)

---

## 8. Risk Notes

### NEUTRAL bias on snapshot failure silently kills the cycle

If `_load_market_snapshots` raises an exception, it returns `{}`. With no snapshot data,
intraday tape scores are 0 for both SPY and QQQ. If daily bars also trend toward parity
(e.g., mixed signals), the engine returns NEUTRAL. No error is surfaced — the cycle
simply finds no directional edge. A broker snapshot outage during active market conditions
can suppress all trading for that cycle without any explicit error log.

### Bull market PUT-bias guard removed (2026-04-28, audit H2)

The previous `bearish_threshold = 3` low-VIX bull-regime guard was removed
when the underlying CALL bias was fixed at the source (intraday-vs-prev-close
weight reduced from +2 to +1). The threshold is now symmetric at +2 in all
regimes. Stale-VIX behaviour is no longer a concern for direction scoring;
it remains relevant for `regime_classifier` and reversal VIX-confirmation
signals, which are documented separately.

### Gap guard treats unknown day_open as a hard skip

`day_open = float(spy_snapshot.day_open or 0.0)` — if `day_open` is None or 0, the
guard returns `None` immediately, blocking all reversals for that cycle. This is
intentionally conservative ("better to skip one valid setup than enter on unknown gap
risk") but means any broker feed issue with the `day_open` field suppresses all
reversal detection.

### RSI-14 2-bar confirmation requires 30 closes, not 29

Signal 1 requires `len(closes) >= 29`. Signal 2 requires `len(closes) >= 30` (one extra
bar needed for `closes[:-1]`). If SPY has exactly 29 bars in the 45-day fetch window
(e.g., early in a new trading calendar), signal 1 can fire but signal 2 is silently
skipped — the +0.15 confirmation is unavailable. This rarely matters but can produce
asymmetric reversal scores near the data boundary.

### VIX non-confirmation is logged but invisible in the score

When VIX moves counter to the reversal direction, `signals` contains a non-confirmation
note but `score` is unchanged. A caller inspecting only `reversal_info.strength` has no
way to distinguish "score=0.55 with VIX confirmation" from "score=0.55 without VIX
confirmation." The `signals` list carries this information, but nothing downstream
currently parses it.

---

## 9. Candidate Cleanup Notes

- `DirectionEngine` is instantiated fresh per cycle in scan_cycle (`DirectionEngine(broker)`).
  Since it holds no mutable state, it could alternatively be a module-level function or
  a stateless singleton; the class structure exists for dependency injection of the broker
- `_rsi14` is a static method that duplicates the Wilder RSI implementation already in
  `features/technical.py`. Both implementations should be identical, but divergence risk
  exists. A single shared implementation in `features/technical.py` or `core/` would
  eliminate this
- The 5-day return uses `closes[-6]` as the prior value (looks back 5 bars from `closes[-1]`).
  Silently returns 0.0 if `closes[-6] == 0` — could also silently return 0 if the bar
  list has exactly 5 bars (boundary case at `len(bars) == 6`)
- Intraday tape scoring returns 0 for both bullish and bearish when snapshot is None,
  contributing nothing to the conflict check. A missing snapshot is treated identically
  to a flat market day — there is no "data unavailable" signal in the `reasons` list
  unless snapshot is None at the beginning of `_score_intraday_tape` (it does append
  "{symbol} intraday snapshot unavailable" to reasons)
- The `reasons` list is built inside `_score_daily_trend` and `_score_intraday_tape` and
  collected via `reasons.extend(...)` in `assess`. The list can become long in cycles with
  many signals logged; no truncation exists
