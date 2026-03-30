# Module Doc: `strategy/ai_verdict.py`

> **Last updated**: 2026-03-30
> **Lines**: 729
> **Entry points**: `ai_verdict.evaluate(...)` — singleton `ai_verdict = AIVerdict()`; `is_ai_trade_approved(result, min_conviction)` — module-level helper

---

## 1. Purpose

`ai_verdict.py` is the **AI conviction layer** — the final quality gate before a trade
proceeds to capital allocation. It takes a signal that has already passed all mechanical
checks (signal gate, macro filter, whale filter) and asks Claude to evaluate whether the
setup is actually worth trading.

Its role is nuanced judgment that the mechanical pipeline cannot perform: catching
setups where the technical structure passes all checks but something contextual makes
the trade inadvisable (earnings in 2 days the macro filter missed, news that directly
contradicts the thesis, a VIX level that makes directional options impractical).

It is not a re-evaluation of the mechanical checks. Those are passed into the prompt
as confirmed context. The AI acts as a final sanity check, not a parallel audit.

This module also owns the **approval semantics** contract that the rest of the pipeline
depends on: the mapping from `verdict` / `conviction` / `recommendation` fields to
a binary approved/rejected decision.

---

## 2. Inputs

### `evaluate` parameters

| Parameter | Type | Source |
|-----------|------|--------|
| `ticker` | `str` | Signal ticker |
| `price` | `float` | Current underlying price |
| `technicals` | `dict` | Technical indicators from feature pipeline |
| `fundamentals` | `dict` | Fundamental data (P/E, market cap, etc.) |
| `news_headlines` | `list[str]` | Recent headlines (capped to 10 in prompt) |
| `sentiment_score` | `float` | Sentiment score −1 to +1 |
| `analyst_consensus` | `dict` | Buy/hold/sell counts + mean price target |
| `earnings_calendar` | `list` | Upcoming earnings (first 3 shown in prompt) |
| `regime` | `str` | Current regime label (string form of `Regime` enum) |
| `signal_gate_checks` | `list[str]` | Checks passed in signal gate (e.g., `["minervini_stage2", "ml_confidence (75%)"]`) |
| `trade_context` | `dict \| None` | Trade expression dict (see below) |

### `trade_context` fields consumed

| Key | Usage |
|-----|-------|
| `trade_mode` | "options" or "stock" — activates options semantics section |
| `options_mode` | Mode label (aggressive/stable) |
| `thesis_direction` | "long" or "short" — underlying directional thesis |
| `position_side` | "long" — long premium expression |
| `option_type` | "call" or "put" |
| `setup` | "stage2" or "stage4" — Minervini stage label |
| `rationale` | Human-readable strategy intent |
| `confirming_indicators` | List of confirmed signal names |
| `hv_20` | 20-day historical volatility (annualised) |
| `vix` | VIX at scan time |
| `beta` | Beta to SPY |
| `bars_since_event` | Bars since the triggering breakout/breakdown event |
| `entry_intraday_chg` | Intraday % move at scan time |

### Settings consumed
- `settings.anthropic.api_key`, `.model`, `.max_tokens`
- `settings.ai_verdict.max_latency_ms` — Claude API timeout
- `settings.ai_verdict.min_conviction` — used by `is_ai_trade_approved` callers
- `settings.ai_verdict.ai_unavailable_policy` — logged on timeout
- `core.ai_budget.check_daily_budget` / `log_api_usage` — budget tracking

---

## 3. Outputs

```python
@dataclass
class AIVerdictResult:
    conviction: int = 0       # 0–100 (secondary signal; kept for logging + backward compat)
    recommendation: str = "neutral"  # strong_buy | buy | neutral | avoid
    verdict: str = ""         # approve | reduce_size | reject (primary gate — "" = no verdict returned)
    reasoning: str = ""       # 2–3 sentence explanation
    key_risk: str = ""        # single biggest risk factor
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
```

On any error path (budget exceeded, timeout, billing, parse failure), returns:
```python
AIVerdictResult(conviction=0, recommendation="avoid", ...)
```
`conviction=0` ensures `is_ai_trade_approved` returns `False` safely for every error type.

---

## 4. Decisions It Owns

### Approval semantics: `is_ai_trade_approved`

```python
def is_ai_trade_approved(result: AIVerdictResult, min_conviction: int) -> bool:
    verdict = result.verdict
    if verdict in ("approve", "reduce_size"):
        return True
    if verdict == "reject":
        return False
    # Fallback: no verdict field (old-style response)
    return result.conviction >= min_conviction and recommendation in {"buy", "strong_buy"}
```

The `verdict` field is the **primary gate**:
- `"approve"` or `"reduce_size"` → approved regardless of conviction score
- `"reject"` → blocked regardless of conviction score
- `""` (missing/unparsed) → conviction threshold + recommendation label (fallback path)

`reduce_size` is an approval — it signals the trade should proceed at smaller size, not
that it should be blocked. The actual size reduction is handled by the AI prompt
guidance and any downstream `size_multiplier` logic in scan_cycle; the approval decision
itself is True.

### AI prompt structure

The system prompt establishes role and decision criteria:
- **APPROVE**: clean technical setup, no obvious news risk, no regime mismatch
- **REDUCE_SIZE**: marginal but tradeable — elevated VIX 22–28, high beta >1.5, only 1–2 confirming signals
- **REJECT**: earnings in <3 days, news contradiction, VIX >30, VIX <12 on a put thesis,
  or a flaw the mechanical gate would miss

The user prompt provides 8 sections: trade expression, options semantics, setup context,
technicals, fundamentals, news/sentiment, analyst consensus, upcoming earnings, market
regime, and signal gate checks passed. Signal gate checks are listed as confirmed
facts — not for the AI to re-evaluate.

### Options semantics injection

Because LLMs systematically misread "BUY PUT" as bullish (treating "long" as directional
rather than a premium position), the prompt includes an authoritative options semantics
section:

```
BUY CALL = bullish long-premium expression.
BUY PUT = bearish long-premium expression.
'Long' means owning option premium, not directional bias.
```

This is injected both in the system prompt and repeated in the user prompt as a
dedicated `=== OPTIONS SEMANTICS ===` section for every options trade.

### Semantic retry mechanism

`_needs_semantic_retry` detects the known failure mode where the model approves the
wrong direction:

- **PUT + SHORT thesis**: model reasoning contains "long put"/"buy put" AND explicitly calls
  this contradictory or "actually bullish" → misread detected
- **CALL + LONG thesis**: same pattern inverted

On detection, a retry prompt is built by appending the corrected semantics section to
the original prompt with an explicit "IMPORTANT CORRECTION" header. The retry replaces
the original result (token costs are summed). If the retry itself fails, the original
result is kept.

The retry only fires once. There is no recursive retry guard.

### Response parsing: three-level fallback

```
1. Strict JSON parse of the raw response
   ↓ (if fails)
2. Regex search for JSON object `{...}` anywhere in the text
   ↓ (if fails)
3. Regex extraction of `verdict` keyword → synthesize result with default conviction
   If verdict keyword not found: look for `conviction` integer → synthesize minimal result
   If nothing found: raise ValueError → error path returns conviction=0
```

When the regex fallback fires (level 3), the synthesized conviction values are:
- `approve` → 70
- `reduce_size` → 55
- `reject` → 20

These are heuristic defaults, not AI-scored values.

### Budget guard

`check_daily_budget()` runs before every API call. If the daily dollar budget is
exhausted, `evaluate` returns `conviction=0` without calling the API. Budget tracking
is handled by `core.ai_budget` and persisted across calls.

If the budget check itself throws (e.g., DB unavailable), the exception is caught
and logged, and the API call proceeds cautiously.

### Billing failure notification

On `anthropic.PermissionDeniedError` (403 = billing issue), a Telegram alert is sent
via `_notify_billing_failure`. The `_billing_alert_sent` module-level flag ensures the
alert fires at most once per process lifetime, preventing flood on every scan cycle.

---

## 5. What It Does NOT Own

- **Mechanical checks** — signal gate, macro filter, whale filter all run before this
  module; the AI receives their results as confirmed context, not questions to resolve
- **Conviction scoring scale** — the 0–100 scale is defined in the system prompt but is
  advisory; the `verdict` field is the actual gate
- **Position sizing** — `AIVerdictResult` has no sizing fields; `reduce_size` verdict
  signals the preference but does not directly set a multiplier
- **Retry policy configuration** — the semantic retry is hardcoded (1 attempt, same
  timeout); there is no setting to enable/disable it
- **Budget limits** — daily budget is configured in `core.ai_budget` settings, not here
- **Model selection** — model is read from `settings.anthropic.model`; not set in this file

---

## 6. Upstream Callers

**Production**: `engine/scan_cycle.py` — Step 5 (AI approval path), once per signal
that passed the signal gate:

```python
ai_result = await ai_verdict.evaluate(
    ticker=sig.ticker,
    price=snap["last"],
    technicals=technicals_dict,
    fundamentals=fundamentals_dict,
    news_headlines=news_headlines,
    sentiment_score=sentiment_score,
    analyst_consensus=analyst_consensus,
    earnings_calendar=earnings_calendar,
    regime=str(regime),
    signal_gate_checks=gate_result.checks_passed,
    trade_context=trade_context_dict,
)
approved = is_ai_trade_approved(ai_result, settings.ai_verdict.min_conviction)
```

The mechanical approval path (when `ai_unavailable_policy == "approve_mechanical"` and
API is unavailable) bypasses this entirely.

**Tests**: `tests/unit/test_ai_verdict.py`.

---

## 7. Downstream Effects

- `is_ai_trade_approved(result, min_conviction) == False` → scan_cycle drops signal;
  recorded in `scan_summary["gate_blocked"]` with AI reason
- `is_ai_trade_approved(...) == True` → signal proceeds to macro filter (Step 6)
- `ai_result.conviction` is passed to `portfolio_constructor` as `ai_conviction` in the
  `AllocationResult` and logged in Telegram trade alerts
- `ai_result.cost_usd` is logged per call; `log_api_usage` records to DB for budget tracking
- `ai_result.reasoning` and `key_risk` are logged at INFO level per signal for postmortem

---

## 8. Risk Notes

### `verdict=""` silently falls back to conviction + recommendation

If Claude returns a response that doesn't contain a parseable `verdict` field (e.g.,
old-format response, partial parse), `is_ai_trade_approved` uses the conviction
threshold path. A model that consistently omits `verdict` but returns `conviction=75`
and `recommendation="buy"` would appear to function correctly while actually operating
on the secondary semantics. The system prompt mandates `verdict`, but there is no
hard failure if it is absent.

### Semantic retry fires on keyword heuristics, not semantic understanding

`_needs_semantic_retry` uses string matching (`"actually bullish" in reasoning`,
`"contradiction" in reasoning`). A model response that misreads the direction but
uses different phrasing (e.g., "the directional thesis seems misaligned") would not
trigger the retry. Conversely, a valid response that uses one of the trigger phrases
in a non-contradictory context (e.g., "the thesis is not actually bullish, it is
correctly bearish") could trigger a false retry. The `"not contradictory" in reasoning`
early-exit guard catches the most common false-positive case.

### Budget guard failure is non-blocking

If `check_daily_budget()` raises an exception, the code logs and proceeds to the API call.
This means a DB outage can cause the budget guard to be silently bypassed, allowing
unconstrained API calls.

### Anthropic SDK is synchronous; called in asyncio.to_thread

`self.client.messages.create(...)` is a synchronous call wrapped in `asyncio.to_thread`.
If the thread pool is exhausted (many concurrent signals), this can deadlock. The
`asyncio.wait_for` timeout guards against indefinite waits.

### `reduce_size` verdict does not automatically reduce contracts

The `reduce_size` verdict returns `is_ai_trade_approved = True`. The AI's intent to
reduce size is expressed only in the reasoning text — there is no direct multiplier
output. Scan_cycle does not currently inspect the verdict string to apply a reduction.
The AI's guidance is informational unless the scan_cycle explicitly handles `reduce_size`
as a separate code path.

### Token cost accumulation on semantic retry

When a semantic retry fires, `input_tokens` and `output_tokens` are summed in the
returned result. This means a retried call costs roughly 2× the base cost and the
single `cost_usd` reflects the total. The `log_api_usage` call at the end uses the
summed values — this is correct for budget tracking but means a retry is not separately
distinguishable in the DB usage log from a single high-token call.

---

## 9. Candidate Cleanup Notes

- The system prompt hardcodes conviction-to-recommendation mappings (80–100 → strong_buy,
  etc.) in plain text. These thresholds are not linked to `settings.ai_verdict.min_conviction`.
  If the settings threshold changes, the prompt guidance stays inconsistent with the code gate
- `_needs_semantic_retry` is a pure function of `trade_context` and `result` but lives as
  a module-level function. It would be cleaner as a method on `AIVerdict` if it ever needs
  to be configurable (e.g., disable retries in test mode)
- The Anthropic client is lazily initialized on first access via the `client` property.
  This means the first API call in a session incurs initialization overhead. In a high-
  throughput cycle with many concurrent signals, all first calls initialize simultaneously
- `_format_earnings` casts dict entries only for the first 3 calendar entries. If
  `earnings_calendar` is a list of non-dict objects (e.g., strings from a different
  source), the dict branch is skipped silently, and the fallback `str(entry)` path fires
- The `recommendation` field is validated against `{"strong_buy", "buy", "neutral", "avoid"}`
  and defaults to `"neutral"` on unknown values. But the regex fallback in level 3 parsing
  always sets `recommendation="buy"` when verdict is "approve" — not the model's actual
  recommendation, which was unparseable
