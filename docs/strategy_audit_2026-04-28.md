# Strategy-Logic Audit — Trading-bot-2026

**Reviewer:** Independent code review
**Date:** 2026-04-28
**Scope:** Strategy logic only — direction, signals, entries, exits, stops, sizing-as-it-touches-strategy, and the freshness gate. Risk plumbing, telemetry, brokers, and infrastructure are out of scope unless they affect strategy correctness.
**Files read:** `engine/scan_cycle.py` (mapped, not read in full — 8,583 LOC), `engines/options/{direction,scanning,exits,models}.py`, `strategy/{signal_gate,minervini_filter,options_policy}.py`, `features/technical.py`, `risk/position_sizer.py`, `config/settings.base.yaml`, `scripts/run_local_options_daily_backtest.py`, `README.md`, `CLAUDE.md`.

---

## TL;DR

The bot is a thoughtfully-designed multi-stage options scanner with sensible architectural intent (freshness gate, EV-aware ranking, AI verdict, Greek-aware portfolio limits). However, four classes of issue undermine the strategy's actual edge: **documentation drift from live behaviour**, **two parallel strategy code paths where the documented one is dead**, **a freshness-gate that has accreted 7+ exception lanes that are almost certainly overfit to recent paper trades**, and **a backtest harness whose entry timing model does not match live execution**. Several smaller correctness issues stack on top — a Donchian channel computed on closes instead of highs/lows, an asymmetric "bearish threshold" used as a band-aid for a known structural CALL bias, and TP/SL defaults sitting near the structural break-even win rate the bot's own logs report.

None of the findings are silent strategy-killing bugs; the bot will trade. But the gap between "what CLAUDE.md says the strategy is" and "what the live code actually does" is wide enough that any backtested or tuned threshold should be treated as suspect until verified end-to-end.

---

## CRITICAL — fix before treating live PnL as informative

### C1. Documented "0-DTE focus" contradicts the live DTE policy

`CLAUDE.md` (lines 12–13, 82–84):

> AI-driven options trading bot targeting 0-DTE and weekly options …
> `max_hold_days_options: 0` in YAML.

Reality in `strategy/options_policy.py`:

- `aggressive` mode: `min_dte=14, max_dte=45, preferred_dte_min=14, preferred_dte_max=30` (lines 100–102)
- `stable` mode: `min_dte=14, max_dte=30, preferred_dte_min=18, preferred_dte_max=28` (lines 153–155)

`config/settings.base.yaml` line 73 still says `max_hold_days_options: 0`.

The bot is not a 0-DTE bot. It is a 14–45-DTE swing options bot. Every reference to "0-DTE" in CLAUDE.md and downstream comments (e.g. exits.py line 14 "`min_dte_exit: int = 3`" combined with the 0-DTE claim is internally inconsistent — you cannot exit at "DTE ≤ 3" if you only enter at DTE = 0) is wrong. **Anyone reading CLAUDE.md to set thresholds is calibrating against the wrong instrument.**

**Recommendation.** Decide which is intended, and update the other side. If 0-DTE was abandoned, rewrite CLAUDE.md and remove `max_hold_days_options: 0` (which is a no-op for entries at DTE ≥ 14).

---

### C2. Documented "1% per trade" risk is actually 5% by default; nowhere in the active config is it 1%

`risk/position_sizer.py` lines 4–6:
```
risk_budget = account_value × 0.01 (hard cap: 1% per trade)
```
But `config/settings.base.yaml` line 46:
```yaml
risk:
  max_risk_per_trade_pct: 0.05    # 5%
```
The aggressive options policy overrides to `0.02` (`aggressive_max_risk_per_trade_pct: 0.02`, line 92). Stable mode pulls from `risk.max_risk_per_trade_pct` directly, which is 5%. Stocks and any non-options paths inherit the 5%.

Position-sizer call sites that pass `max_risk_pct` through the policy use the override; call sites that do not (and they exist — review `engine/scan_cycle.py` near the `calculate_position_size` call at line 8265) get **5x the documented risk per trade**.

**Why this is critical.** The TP=100%/SL=50% defaults in `engines/options/exits.py` (line 12-13, with the in-code comment "break-even win rate = 33%") were sized assuming 1% risk per trade. At 5% per trade, a single drawdown sequence chews through the kill-switch threshold faster than the streak/drawdown ladders are calibrated for.

**Recommendation.** Either change the YAML default to 0.01 to match the docstring, or change the docstring/CLAUDE.md to reflect the live values. Verify every call site of `calculate_position_size` either passes `max_risk_pct` explicitly or accepts the YAML default. Ideally, make it impossible to call the sizer without an explicit risk budget.

---

### C3. Two parallel strategy stacks; the documented one is dead

`engines/options/scanning.py` line 333–337 contains this self-deprecating comment:
```python
class ScanFilterEngine:
    # NOT called by engine/scan_cycle.py (the live options scan loop).
    # The live tape gate is _passes_freshness_gate() in engine/scan_cycle.py.
    # Any tape-gating logic meant to affect live trades must be added there.
```

But the file is 812 lines, contains the `_score_underlying_setup` "Donchian / 20-day / RSI / volume confirmation" logic, defines `_INDEX_ETF_TICKERS` and `_INDEX_ETF_SETUP_SCORE_MULTIPLIER = 1.20`, and is referenced extensively in `CLAUDE.md` (`### Donchian channel breakout/breakdown replaces proximity check`, lines 130–138). It is also imported by `scripts/run_paper.py` (`from engines.options.scanning import infer_option_setup_type, resolve_setup_preferred_dte_window`).

So:
- The live loop does not score setups via this code.
- CLAUDE.md describes the design as if it does.
- `run_paper.py` only consumes helpers (DTE preference) from it, not the scoring.
- The setup-score logic in this file (Donchian-on-closes, +0.20 weight for "setup score" in candidate ranking, etc.) is a parallel reality.

**Why this matters for strategy auditing.** Anything written about "the bot's setup logic" — including any tuning, backtest validation, or behavioural claim — has to specify which path is meant. The audit-time risk is that you'll change `engines/options/scanning.py` thinking you're patching live behaviour and nothing changes.

**Recommendation.** Either (a) delete `ScanFilterEngine` and its callers and move the still-used helpers into a thin module, or (b) restore it as the live path. Pick one. Update CLAUDE.md to describe the actually-live path (the freshness gate + signal_gate.py funnel in `engine/scan_cycle.py`).

---

### C4. Backtest entry-timing model does not match live execution

`scripts/run_local_options_daily_backtest.py` line 21:
```python
DECISION_TIMING_MODEL = "signal_close_enter_next_session_close"
```

This means: signal fires on day-N close → trade enters at day-(N+1) close. Live, the bot fires on a 15-minute scan cycle (per `regime.update_interval_min: 15`) and submits orders intraday. The two timings sample very different parts of the option's premium decay, IV-of-day dynamics, and underlying realised move.

In addition, in the backtest:
- `prior_high20 = df["high"].rolling(20).max().shift(1)` — high-based, shifted (correct, no look-ahead).
- But `high20 = df["close"].rolling(20).max()` (line 125) — close-based, **un-shifted**. Two different fields, both called things that look like 20-day highs, with different semantics. If any downstream rule uses `high20` instead of `prior_high20`, you have look-ahead.

**Recommendation.** (i) Ship a backtest mode that reproduces 15-minute scan cadence with intraday option fills if you want backtest results to be predictive of live. (ii) Search the backtest for usages of `high20` / `low20` (close-based) vs `prior_high20` / `prior_low20` (high/low + shifted) and confirm only the shifted versions are used in entry rules. (iii) In the meantime, treat the `+$615 / +$205` numbers cited in `_passes_freshness_gate`'s docstring (line 3513–3515) as suggestive, not validating.

---

## HIGH

### H1. Donchian channel on closes, not highs/lows (in the dead engine; consistency risk)

`engines/options/scanning.py` lines 688–689:
```python
prior_20_high = max(closes[-21:-1]) if len(closes) >= 22 else max(closes[-20:])
prior_20_low  = min(closes[-21:-1]) if len(closes) >= 22 else min(closes[-20:])
```
A Donchian channel is by definition the rolling max of **highs** and min of **lows**. The dead-code engine compares today's close to the 20-prior-closes-max, which:
- Is harder to break (close-of-day requires conviction; intraday breakout doesn't get credit).
- Is more easily satisfied on a low-volatility uptrend (closes drift higher each day; highs don't necessarily expand).

Compare with `features/technical.py` lines 159–167, which **does** use `np.max(highs[-21:-1])` and `np.min(lows[-21:-1])`. So the ML-features Donchian and the (dead) ScanFilterEngine Donchian disagree by definition.

Live, the freshness gate at `engine/scan_cycle.py` line 3541–3542 uses lows/highs:
```python
prior_low20 = min(lows[-21:-1])
prior_high20 = max(highs[-21:-1])
```

So the dead engine is wrong, the live gate is right, the ML features are right. The bug is contained but it is documentation/test bait — anyone fixing "the Donchian logic" will pick the wrong file.

**Recommendation.** Delete the dead engine (see C3) or correct lines 688–689 to use highs/lows. Then add a unit test that guards against this regression in either spot.

---

### H2. Asymmetric `bearish_threshold = 3` papers over a structural CALL bias

`engines/options/direction.py` lines 56–64:
```python
bearish_threshold = 2
if len(spy_bars) >= 20 and vix_level > 0 and vix_level < 20:
    spy_closes = [float(b.close) for b in spy_bars]
    spy_sma20 = sum(spy_closes[-20:]) / 20
    if spy_closes[-1] > spy_sma20:
        bearish_threshold = 3
```

The fact that this band-aid was needed at all is a tell. `_score_daily_trend` (lines 165–201) is in fact **symmetric** (every bullish branch has a mirror bearish branch). The bias is coming from `_score_intraday_tape` (lines 203–251), which adds **+2** to whichever side wins the prev-close comparison plus **+1** for above/below open and **+1** for range location. In a bull regime where SPY is up small intraday with the day_high near the close, the intraday side reliably scores +2/+1/+1 = +4 bullish vs 0 bearish, swinging the +2 threshold even when the daily side is mixed.

The asymmetric +3-vs-+2 threshold doesn't fix the bias; it shifts where it shows up. In bear regimes (SPY < SMA20), `bearish_threshold` resets to 2 and you trade PUTs symmetrically — which is also when you most need the BULLISH path to keep working for reversals and you've structurally weighted entries against it.

**Recommendation.** Rebalance `_score_intraday_tape` so its max contribution per side is symmetric and matches the daily-side weight (e.g. cap at +2 each). Drop `bearish_threshold = 3`. Then validate on the same daily replay set that produced the original asymmetry.

---

### H3. Reversal trades are gated to ~30 minutes per day

Combined effect of:
- `strategy/signal_gate.py` lines 564–578: reversal allowed only 09:30–10:30 ET.
- `README.md` line 192: "first 30 minutes after open: no new entries" → 09:30–10:00 ET excluded.
- `strategy/signal_gate.py` lines 593–600: `reversal_max_concurrent: 1`.
- `direction.py` line 278: `_MIN_STRENGTH = 0.55`, requiring ≥2 of {RSI extreme, RSI 2-bar, intraday magnitude, QQQ confirmation, VIX confirmation}.

The intersection is approximately **10:00–10:30 ET, max one open at a time, only when SPY has both RSI-extreme and another confirming signal**. That's a narrow opportunity set. With ~21 trading days/month, and reversals being relatively rare events, the bot will plausibly fire fewer than 5 reversal trades a month. This is fine if intentional, but it means the reversal code path will collect very thin paper-trade evidence — not enough for the auto-promotion thresholds in `auto_learning` (15 shadow trades over 5 days).

**Recommendation.** Either widen the window (research-supported) or accept that reversal will never reach statistical significance under the current promotion criteria. Add an explicit reversal trade-count counter to operator dashboards so the slow accumulation is visible.

---

### H4. The freshness gate has 7+ "exception lanes" — overfit risk is high

In `engine/scan_cycle._passes_freshness_gate` (lines 3490–3950), I count the following entry lanes:

1. `fresh_breakout` (default — close has crossed prior 20-day high/low within `max_bars`)
2. `macro_momentum_continuation_exception` (override when macro context confirms)
3. `put_continuation_exception` and three RV-bypass tiers
4. `put_grinding_continuation_exception`
5. `mega_cap_same_bar_override` (one-off PUT exception for mega-caps with strong RV+break)
6. `recovery_reroute` (live break too small → reject lane)
7. `late_breakdown_recovery_reroute`
8. CALL-side mirror lanes (first-bar relaxed, continuation, RV-bypass)

Each lane has its own thresholds in `config/settings.base.yaml` under `freshness_gate:`. The change-log comments (`chg-001 (2026-04-19): lowered from 0.010 to -0.005`, `chg-006 (2026-04-20): lowered from 1.5 → 1.2`) show these knobs are being adjusted in response to recent paper-trade outcomes. That is the textbook recipe for **overfitting your gate to the last month of market regime**.

You also have `near_miss_rejections.csv` and `near_miss_analyzer` infrastructure — that's the right tool — but it's only useful if the gate is *not* simultaneously being widened to admit recent rejections.

**Recommendation.** Pick a freshness-gate version, freeze it for a quarter, and measure forward returns of rejected vs admitted candidates without changing the thresholds. The richer the lane structure, the more important this discipline is. Also: every threshold whose change-log says "wire-up required: scan_cycle.py L3319" is a smell — at least one config value (`late_breakout_live_break_min`) is currently a config value that the live code may not actually read.

---

### H5. ExitRules defaults sit near the bot's own observed break-even

`engines/options/exits.py` lines 11–13:
```python
# TP=100%/SL=50% → break-even win rate = 33%.  Prior defaults (35%/25%)
# required 42% win rate — structurally unprofitable at the bot's observed 36%.
take_profit_pct: float = 1.00
stop_loss_pct:    float = 0.50
```

Break-even for an asymmetric TP=A, SL=B with no slippage and equal trade size is `B/(A+B) = 0.50/(1.50) = 33.3%`. The comment cites observed 36% — that's a **2.7 percentage-point margin over break-even before commissions, before bid-ask half-spread on every fill, before slippage**.

For options:
- Spread tax averages ~5–10% of premium per round trip on the bot's `max_spread_pct: 0.10` defaults.
- Commissions on Alpaca are ~$0 but Alpaca paper assumes mid fills, which is generous.
- Theta decay between entry and stop is also unaccounted for.

Realistically the break-even is closer to 38–40% after costs, and the bot is at 36%. **The strategy as currently parameterised has negative expected value on these exit rules until win rate improves.**

**Recommendation.** Either (a) raise win rate (better entries — possible but slow) or (b) widen TP / tighten SL until expected value is positive at 36% wr. At 36% wr with TP/SL ratio R, EV per unit risk = `0.36*R - 0.64*1`. For positive EV you need R > 1.78, i.e. TP=2× SL or wider. The current 2:1 (1.0/0.5) is the bare minimum.

---

### H6. `holding_days` is calendar; time-stop was tuned in trading days

CLAUDE.md lines 188–197 acknowledges this:

> Calendar vs trading-day gap: live counts calendar days; quick_optimize.py iterates trading bars. 10 calendar days ≈ 7 trading days — live stops fire ~30% earlier than the tuned values imply.

Acknowledged tech debt but unfixed. For a strategy where the time stop is the dominant exit (CLAUDE.md's "kill theta bleeders"), firing 30% earlier than your tuned threshold means systematically cutting trades during the period where mean reversion is most likely. This is a correctness issue, not a tuning issue.

**Recommendation.** Either compute `holding_days` in trading days (skip weekends and US holidays — `core/clock.py` already has the calendar) or re-tune the policy values in calendar days. Trading-day counting is the cleaner fix since all the optimisation harnesses already use it.

---

## MEDIUM

### M1. DirectionEngine sets the bias for **all 58 tickers** from SPY+QQQ alone

`engines/options/direction.py` line 31: `for symbol, bars in (("SPY", spy_bars), ("QQQ", qqq_bars)):`. Per-stock bias relies on `_score_underlying_setup`, which (per H1/C3) lives in dead code. The live freshness gate is direction-agnostic in the sense that it gates on the *option_type* the caller passes, but the option_type itself is decided upstream by the macro DirectionEngine for non-reversal trades. So **on a day where SPY+QQQ score bullish but a specific name is breaking down on flow**, the bot will reject the PUT because direction is BULLISH, regardless of the name's setup.

`scan_cycle.py` partly compensates with macro_momentum and dealer_tape match overrides (per the agent's structural map of lines 5720–5746), but these are overrides on top of a fundamentally market-direction model.

**Recommendation.** Either accept this as the design ("we're a market-direction bot that picks the best option vehicle on the chosen side") and document it, or layer a per-name bias check into the freshness gate so a strong bearish setup on one stock can override the SPY-bullish macro call.

---

### M2. `closes = [float(b.close) for b in spy_bars if b.close]` silently drops zero/None bars

`direction.py` line 285. `if b.close` is falsy for `0`, `None`, `0.0`. If a single bar comes back with `close=0.0` (data feed glitch), it's filtered out. Then `closes[-21:-1]` slices a contiguous-time-series assumption against a non-contiguous list — the "20 prior days" might actually span 21 calendar days. Same issue at line 678 in `scanning.py`'s `_score_underlying_setup`, and in many other places.

**Recommendation.** Either fail the assessment when a bar is invalid (return NEUTRAL with a "bad data" reason), or replace with `if b.close is not None and b.close > 0`. Filtering and then slicing is the dangerous path.

---

### M3. Intraday tape gate at 0.5% (0.3% for index ETFs) cuts the universe in half

`engines/options/scanning.py` line 610–650. PUTs are blocked when the stock is up >0.5% intraday; CALLs are blocked when it's down >0.5%. This is sensible **for non-reversal trades** and is bypassed for reversals (line 651–676). But: in a typical session, a substantial fraction of names are >0.5% in one direction by 10:00 ET. With direction set by SPY+QQQ (per M1), on bullish-SPY days the bot looks for CALLs across all 58 names; the gate then rejects every name that's down 0.5%, leaving the universe to names already up — which are precisely the names whose CALLs are most expensive (already moved) and most likely to mean-revert during the day. This is the textbook "buy after the move" pattern.

**Recommendation.** Either (a) require intraday confirmation but allow flat names through (e.g. ±0.3%), or (b) add an explicit "intraday mature" sub-rule that down-weights names that have already extended through their typical session move (`avg_abs_ret20`-relative). The current rule effectively chases.

---

### M4. Mechanical-approval mode bypasses ML confidence and PDT-caution checks

`strategy/signal_gate.py` lines 263–264 and 627–629. When `mechanical_approval_mode=True`, ML confidence is "skipped". Likewise PDT caution. There is also `ai_verdict.paper_aggressive_mechanical_approval_enabled: false` in YAML — so it's off by default, but it is callable.

This is fine if mechanical mode is genuinely a deterministic bypass (e.g. for a specific high-conviction setup), but it deserves an audit-trail entry that names which mode is active per trade. Currently the `passed.append("ml_confidence_skipped_mechanical_mode")` does this; just make sure that string is part of every trade's persisted reason chain.

**Recommendation.** Add a "mode-bypass" alarm to the daily summary: count how many trades each day were approved via a mechanical bypass vs the full gate. Drift is the early warning.

---

### M5. `reversal.take_profit_pct: 0.20` (YAML) vs `reversal_take_profit_pct: 0.50` (ExitRules default)

`config/settings.base.yaml` line 455 sets `reversal.take_profit_pct: 0.20`. `engines/options/exits.py` line 18 sets `reversal_take_profit_pct: float = 0.50`. Whichever wins depends on whether `ExitRules` is constructed from policy or from defaults. There is a 2.5x discrepancy in reversal exit speed depending on path.

**Recommendation.** Trace the construction of `ExitRules` in `run_paper.py` and confirm the policy value flows in. If both paths can fire, this is a real correctness bug.

---

### M6. `_check_kill_switch` and `_check_drawdown` rely on global singletons

`strategy/signal_gate.py` lines 518–544. `kill_switch.triggered` and `drawdown_tracker.can_trade()` are module-level singletons. Process-level singletons are reasonable, but they make per-test isolation hard, and any state that survives a restart (or fails to be reset on a fresh paper session) silently blocks trading. Operationally, the only signal a user has is "no trades fired today" — easy to diagnose as bad market regime when actually the kill switch is stuck.

**Recommendation.** Surface kill-switch and drawdown-tracker state in the daily startup log and the Telegram heartbeat. A daily "kill_switch=clear, drawdown_tracker=clear" line costs nothing and prevents days of debugging.

---

## LOW

### L1. `engine/scan_cycle.py` is 8,583 lines

This is mostly an audit/maintainability concern, not a strategy correctness one — but it does mean any audit (including this one) is necessarily partial. The 10 entry lanes in the freshness gate alone are >450 lines of conditional logic, and the file is also responsible for orchestration, AI verdict consultation, sizing, and execution wiring.

**Recommendation.** Split into at minimum: scan-cycle orchestrator, freshness gate, contract preflight, AI verdict step, execution step. Each <1500 lines. Re-run the test suite to confirm no behavioural drift.

### L2. `engine/` (singular) and `engines/` (plural) coexist

Architecture-decision drift. CLAUDE.md "Architecture Layers" lists `engines/options/` but the live scan loop is in `engine/scan_cycle.py`. Both folders contain Python modules. Easy footgun for a reader.

### L3. Some YAML keys describe wire-ups that may not exist

E.g. `freshness_gate.late_breakout_live_break_min: -0.005` with comment "Wire-up required: scan_cycle.py ~L3319 (CALL) and ~L3075 (PUT) must read this field instead of the hardcoded 1.0% threshold." If this wire-up was never completed, the YAML value is a lie. Recommend a test that fails when a config key is unread by any module.

### L4. RSI implementation is correct but redundant code paths exist

`features/technical._rsi` and `features/technical.wilder_rsi14` both implement Wilder's RSI; `direction._rsi14` delegates. CLAUDE.md says "single source of truth: `features.technical.wilder_rsi14`". OK in practice, but the inner `_rsi` function still computes the SMA-fallback path for `len(gains) < period` (lines 232–235), which is dead code given the 29-bar guard above it. Cosmetic.

### L5. `_hurst_exponent` uses non-overlapping chunks

`features/technical._hurst_exponent` (line 435). For `closes[-60:]` with `max_lag=20`, only 3 chunks of size 20. R/S over 3 samples is noisy. Acceptable as a regime input, but the `hurst_trending_threshold: 0.55` / `hurst_mean_rev_threshold: 0.45` thresholds have low statistical power at this sample size. Worth flagging if/when the regime classifier gets unstable.

---

## What I would do next, in order

1. **Decide and document the strategy.** Is this a 0-DTE bot or a 14-45 DTE bot? Update CLAUDE.md, settings, and policy to agree. (C1)
2. **Trace the live position-sizing path.** Confirm `max_risk_per_trade_pct` is always passed explicitly; tighten the YAML default to match the docstring. Add a regression test. (C2)
3. **Delete or restore `engines/options/scanning.py`.** (C3 + H1)
4. **Add a per-trade "mode" tag** to every persisted trade record: `mode=fresh_breakout|put_continuation|rv_bypass_tier1|...`. Then run a 1-month freeze on the freshness gate config and look at forward returns by mode. Most overfit lanes will reveal themselves. (H4)
5. **Re-tune TP/SL** for the bot's actual win rate plus realistic costs, or re-tune entries to push win rate above ~38%. (H5)
6. **Fix `holding_days` to count trading days.** (H6)
7. **Backtest at 15-min cadence** with intraday option fills. The current daily-close-to-next-close model can over-attribute or under-attribute PnL by a multiple of the actual signal-to-fill window. (C4)

---

*— end of audit*
