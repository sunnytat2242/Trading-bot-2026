# AI Breakout Bot — Plan

A small, always-on bot that scans a user-supplied watchlist (stocks only — no ETFs), pulls market data + indicators + news from the broker, lets **Claude give a verdict that weighs price action AND news/sentiment**, and auto-executes options trades with hard 25% stop / 50% target rules. **The broker is the only source of state.**

---

## The spec, exactly as given

| # | Rule |
|---|---|
| 1 | Take the watchlist as input |
| 2 | Pull indicators + volume + supporting data from the broker |
| 3 | Send everything to Claude for a verdict — include **news and sentiment** alongside the technicals |
| 4 | Trade on the verdict |
| 5 | **10% of account equity** per trade |
| 6 | Up to the entire account may be deployed — no concurrent-position cap |
| 7 | Auto entry |
| 8 | Auto exit |
| 9 | Hard stop loss at **−25%** of entry option price |
| 10 | Hard take profit at **+50%** of entry option price |
| 11 | A given ticker can be traded **only once per trading day** |
| 12 | **No ETFs** — single stocks only |
| 13 | **No local state.** Everything we need is queryable from the broker. |

---

## Rule 13 (no local state) — what this means

Anything the bot needs to decide must be derivable from a broker API call. No `state.json`, no SQLite, no in-memory dict that survives restarts.

| Question the bot asks each cycle | How we answer it from the broker |
|---|---|
| What's my equity? | `GET /v2/account` → `equity` |
| How much cash do I have? | `GET /v2/account` → `cash` |
| Do I have an open position on NVDA? | `GET /v2/positions` → filter to option contracts whose underlying = NVDA |
| Did I already trade NVDA today? | `GET /v2/orders?after=<today_open_ET>&symbols=...` → any non-cancelled BUY order whose underlying = NVDA |
| When did I enter this position? | The corresponding entry order's `filled_at` |
| What price did I fill at? | The entry order's `filled_avg_price` |
| How long have I held it? | `trading_days_between(filled_at, now)` via `core/clock.py` |
| Is this symbol an ETF? | `GET /v2/assets/{symbol}` → check `attributes` for `"etf"` |

The only thing that doesn't live in the broker is **Claude's verdict at entry time**. We deliberately don't try to persist it (see "Claude state" below). Each cycle is a fresh evaluation of broker reality.

---

## Claude state (the one piece of non-broker info, and how we handle it statelessly)

Claude returns thesis + invalidation level at entry. We **don't store them** anywhere. Instead:

- For exits, we **re-ask Claude from scratch** every N minutes per open position: "given the current chart and current option price, is this position still worth holding?". Claude doesn't need to remember its previous thesis — the position itself is the input, the broker provides current price/bars, Claude gives a fresh yes/no.
- Hard 25% stop and 50% target run in code from broker price data alone — no Claude needed.

This makes the bot fully restartable: kill the process mid-day, start it again, it picks up exactly where the broker says it is and runs the same logic. Zero recovery code.

---

## Capital deployment math (consequence of rules 5 + 6)

- Each entry sizes to `0.10 × account.equity` (broker-sourced), rounded down to whole contracts.
- 10% × 10 trades = 100% — the budget self-bounds at ~10 concurrent positions. The 11th candidate naturally skips when `cash < 0.10 × equity`.
- Sizing reads **fresh equity from the broker** each entry — no frozen "equity at start of day".

---

## Architecture (flat, four files — no state file)

```
ai_bot/
├── watchlist.txt        # one ticker per line, hot-reloaded each cycle
├── config.yaml          # alpaca keys, claude key, cadence, thresholds
├── ai.py                # Claude calls (entry verdict + exit re-check)
├── trader.py            # enter() + exit() — strike pick, order submit, broker queries
└── main.py              # the loop: scan + manage, market-hours-aware
```

That's it. No `state.json`, no DB. The broker is the database.

---

## Watchlist + ETF filter (rule 12)

User edits `watchlist.txt` freely. At every cycle:

- For each symbol → `GET /v2/assets/{symbol}` (Alpaca caches metadata; cheap).
- Drop if `class != "us_equity"` OR `"etf"` in `attributes`.
- Keep the result in a process-local dict for the cycle (transient, not persisted) so we don't query 20 times per cycle.

---

## The loop

```
every CYCLE_MINUTES (default 10) during market hours:
    account = broker.get_account()                           # equity, cash
    positions = broker.list_option_positions()               # current holdings
    todays_orders = broker.list_orders(after=today_open_ET)  # for rule 11
    held_underlyings = { p.underlying for p in positions }
    traded_today = { o.underlying for o in todays_orders
                     if o.side == "buy" and o.status not in ("canceled","expired","rejected","suspended") }

    candidates = []
    for ticker in load_watchlist_excluding_etfs():
        if ticker in traded_today: continue                   # rule 11
        if ticker in held_underlyings: continue               # already in a position
        if account.cash < 0.10 * account.equity: break        # no budget
        ctx = build_context(ticker)                           # broker data + news
        verdict = ai.ask_entry(ctx)
        if verdict.direction in (call, put) and verdict.confidence >= CONF:
            candidates.append((ticker, verdict))

    candidates.sort(by confidence desc)
    for ticker, verdict in candidates:
        if account.cash < 0.10 * account.equity: break
        contract = pick_contract(ticker, verdict.direction)
        trader.enter(contract, dollars=0.10 * account.equity)
        account.cash -= ...                                   # local approximation; truth is broker on next loop

every MINUTE during market hours:
    for pos in broker.list_option_positions():
        check_exits(pos)                                       # 5 triggers, first wins
```

Entry scans every 10 min (Claude $$). Exit checks every minute (broker API only; AI re-check inside this is hourly).

---

## Rule 11 enforcement (broker-derived)

A ticker is "traded today" if there's a non-cancelled **buy** order today (ET) for any option contract whose underlying matches. Concretely:

```
buys_today = [o for o in broker.list_orders(after=today_open_ET)
              if o.side == "buy"
              and o.asset_class == "option"
              and o.status not in ("canceled","expired","rejected","suspended")]
traded_today = { extract_underlying(o.symbol) for o in buys_today }
```

- An entry that filled, then exited at +50% → still in `traded_today` (the buy order exists). Cannot re-enter NVDA today.
- An order that was rejected by the broker (e.g. no liquidity) → NOT in `traded_today`. We can try again later in the day if Claude refires.
- Sells (exit orders) don't count — they're not "trading the stock fresh".

The trading-day boundary is **09:30 ET**: after that timestamp passes, prior-day orders fall out of the `after` filter and the slate is clean.

---

## Build context (rule 2 + 3) — what goes to Claude per ticker

All from the broker, packaged into the user prompt:

**Price + indicators**
- 60 daily bars `[date, o, h, l, c, v]` (Alpaca `/v2/stocks/{symbol}/bars`)
- Today's 5-min bars
- Live quote `{bid, ask, last}`
- 20-day high / 20-day low
- HV20
- ATM call IV + ATM put IV (nearest ≥21 DTE)

**Volume**
- Last 3 bars vs 20-day avg ratio
- Today's cumulative volume vs 20-day avg

**News + sentiment** (rule 3)
- Last **24 hours** of headlines from Alpaca News API for this ticker
- 5 most recent only (keeps prompt tight)
- Claude does the sentiment read in-prompt

~2 KB per ticker.

---

## The AI prompts

**Entry prompt** — system prompt cached, per-ticker user prompt swapped:

System (cached): "Weigh price action and recent news with equal seriousness. Strong technical setup with a hostile catalyst → downgrade. Clean coil with supportive earnings → upgrade." Defines the JSON schema.

Output:
```json
{
  "verdict": "call" | "put" | "none",
  "confidence": 0.0-1.0,
  "trigger_level": float,
  "thesis": "Two-week coil under 1024, range tightening. Earnings beat 3 days ago.",
  "news_factor": "supportive" | "neutral" | "hostile",
  "urgency": "now" | "watch" | "later"
}
```

We enter when `verdict ∈ {call, put}` AND `confidence ≥ 0.70` AND `urgency == "now"`.

(No `invalidation_level` field — we don't store it, the hourly re-check handles thesis-tracking.)

**Exit re-check prompt** — runs hourly per open position, fully stateless:

Inputs: ticker, direction (derived from broker contract type), broker entry price, broker filled_at, current bars, current option quote, fresh news.

Output: `{action: "hold" | "exit", reason: str}`. If `exit` → market-close the position.

---

## Entry mechanics

- **Direction**: from Claude.
- **Strike**: nearest delta in **0.40–0.55** (PUT side absolute value).
- **Expiry**: nearest **≥ 21 calendar days** out.
- **Size**: `floor((0.10 × account.equity) / (mid_price × 100))` contracts. If < 1, skip.
- **Order type**: limit at mid + 1 tick, fall back to marketable limit if no fill in 30s.

---

## Exit path (every minute, market-hours)

Per open position, in order. **First trigger wins.**

| # | Trigger | Source |
|---|---|---|
| 1 | Option price ≤ **75% of entry** (−25% loss, rule 9) | Code (broker quote vs broker fill price) |
| 2 | Option price ≥ **150% of entry** (+50% gain, rule 10) | Code |
| 3 | Held **5 trading days** | Code (`now - broker.filled_at`) |
| 4 | Expiry day, **2 hours before close** | Code |
| 5 | Claude re-check says exit (hourly) | AI |

Every exit is a market order. After fill, the position disappears from `broker.list_option_positions()` — bot state self-corrects on the next loop.

---

## Reuse from `Trading-bot-2026`

| Component | File | Purpose |
|---|---|---|
| Alpaca quotes + bars | `data/alpaca.py` | Price data |
| Alpaca options chain + order submit | `data/alpaca.py`, `execution/order_manager.py` | Strike pick + paper/live orders |
| Alpaca news API | new wrapper, ~30 lines | Rule 3 |
| Alpaca asset metadata | new wrapper, ~10 lines | Rule 12 |
| Alpaca account / positions / orders | new wrappers, ~50 lines | **Rule 13 — broker-as-state** |
| NYSE clock | `core/clock.py` | Market hours, holidays, trading-day math, today-open-ET |
| Settings layering | `config/settings.py` | YAML config |

Total new code ~500–700 lines.

---

## Cost (Claude API)

Watchlist 20 tickers × 39 cycles/day = 780 entry-call slots, but rule 11 + held-position skipping cut deeply: realistic = **~300–500 entry calls/day**, plus ~5 open positions × 6 hourly re-checks = ~30 exit calls/day.

With prompt caching on Sonnet 4.6: **~$1.50–$3.50 per trading day**.

Broker API calls (positions, orders, account) are essentially free within Alpaca's generous rate limits.

---

## Failure modes

| Failure | Behavior |
|---|---|
| Claude API down | Skip entry cycle. Open positions exit on hard rules only (1–4), no AI re-check. |
| Broker data fetch fails for a ticker | Skip that ticker, continue. |
| Broker order rejected | Log; don't retry; nothing to clean up — broker has no record so no state drift. |
| **Process crash** | systemd auto-restart. Next loop queries broker for positions/orders/account → bot is instantly correct. **No reconcile code needed.** |
| Claude returns malformed JSON | Treat as "none". Log raw response. |
| Watchlist edited mid-session | Hot reload at next cycle. ETF re-check applied. |
| News API down | Send context with `news: unavailable`. Claude weighs accordingly. |
| Two bot instances accidentally running | Both query the same broker → both see the same positions/orders → second instance treats first's entries as "already done" and skips. Harmless. (Don't rely on this; just don't run two.) |

---

## Build order

1. **Broker plumbing** — Alpaca paper: account, positions, orders, bars, chain, asset metadata, news, order submit + cancel. Confirm `list_orders(after=today_open_ET)` works as the rule-11 source. (3 hr.)
2. **`ai.py` with mocked verdicts** — wire the loop including ETF filter, broker-derived `traded_today`, sizing, fake fills (paper canary order against live broker). (2 hr.)
3. **Real Claude entry calls** with caching on a 3-ticker stock-only watchlist, **no orders** — hand-read every verdict for a session. Confirm news appears in prompt and Claude weighs it. (1 day.)
4. **Wire `trader.enter()`** to Alpaca paper. Confirm fills, sizing, and that broker-derived `traded_today` blocks repeats. (3 hr.)
5. **Wire `trader.exit()`** — all 5 triggers. Mock-test each, then verify against real broker positions. (3 hr.)
6. **Run end-to-end** on full stock-only watchlist for 2–3 weeks paper. Kill the process at random times to verify zero-state restart works. (2–3 weeks.)
7. **Flip to live** when paper hits criteria. Same code, one config flag.

---

## Success criteria (paper, 3 weeks)

- ≥ 20 closed trades
- Win rate ≥ 50%
- Average winner ≥ 1.4× average loser (50%-target / 25%-stop math needs ≥ 33% wins to break even — we want real edge above that)
- Zero rule violations (no ETF trades, no same-ticker same-day repeats, no oversizing)
- **Crash-and-restart at any point of the day produces identical behavior to never crashing** (the rule-13 acid test)

If hit → flip live. If not → prompt is the suspect.

---

## Open questions before build

1. **Watchlist** — provide it now, or take a stock-only subset of the existing 58?
2. **Run where** — laptop or $5/mo cloud VM? Multi-position auto-trade strongly favors always-on.
3. **Claude model** — Sonnet 4.6 (cheap) or Opus 4.7 (smarter, ~5×)? Sonnet recommended.
4. **Cycle cadence** — 10 min default. Faster = catch moves earlier, ~2× cost. Slower = cheaper, more stale.
5. **Confidence threshold** — 0.70 default. Lower = more trades / more noise.
