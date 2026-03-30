# Module Doc: `strategy/whale_filter.py`

> **Last updated**: 2026-03-30
> **Lines**: 301
> **Entry point**: `evaluate_whale_filter(trade, whale_data, ...)` (line 226)

---

## 1. Purpose

`whale_filter.py` is the **policy owner** for the normal per-ticker whale flow filter.
It answers a single yes/no question: does the Unusual Whales flow data for this ticker
support or contradict entering this specific trade?

It is a pure stateless module — no class, no singletons, no async, no external calls.
Given a trade object and a `whale_data` dict, it returns a `WhaleFilterResult`.

It does NOT orchestrate when to run, whether to run, or what data to fetch. It does NOT
handle reversal confirmation. It owns only the filter policy rules.

---

## 2. Inputs

### `trade` (any object with `.option_type` or `.direction`)

The signal being evaluated. Only two attributes are read:
- `trade.option_type` — `OptionType.CALL` or `OptionType.PUT` (preferred)
- `trade.direction` — fallback if `option_type` is absent; expected to normalize to "CALL" or "PUT"

If neither resolves, `trade_direction` is `""` — alignment checks return False (neither
contradiction nor alignment).

### `whale_data` (dict or None)

A flat dict of flow fields for the ticker. Expected keys:

| Key | Type | Used for |
|-----|------|---------|
| `npp_zscore` | float-coercible | Flow significance gate; drives the primary pass/fail |
| `ncp_net` | float-coercible | Strong flow threshold (absolute dollar value) |
| `uwd_direction` | str | Flow direction: `"bullish"`, `"bearish"`, or `"mixed"` |
| `flow_structure` | str | `"one_sided"` or `"two_sided"` — used for event risk and score |
| `volume` | float-coercible | Fallback opening signal (volume > OI × 1.2) |
| `open_interest` | float-coercible | Fallback opening signal |
| `volume_oi_ratio` | float-coercible | Native opening signal proxy (> 1.2 = opening) |
| `vol_greater_oi` | bool-coercible | Native opening signal vote |
| `size_greater_oi` | bool-coercible | Native opening signal vote |
| `all_opening_trades` | bool-coercible | Strongest native opening signal (highest priority) |
| `is_multileg` / `has_multileg` | bool-coercible | Multileg uncertainty check |
| `side` | str | Aggressiveness: `"ask"` = aggressive, `"bid"` = passive |
| `total_ask_side_prem` | float-coercible | Fallback side inference (if `side` is absent) |
| `total_bid_side_prem` | float-coercible | Fallback side inference |

**None or non-dict `whale_data`** → immediate pass-through with `reason="no_whale_data"`.

### Parameters

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `strong_ncp_net_threshold` | `25_000_000.0` | Dollar threshold for `ncp_net` to qualify as "strong flow" |
| `prefer_native_opening_signals` | `True` | When True, use `all_opening_trades`/`vol_greater_oi`/`size_greater_oi`/`volume_oi_ratio` first; when False, use only `volume > OI × 1.2` |

Both are passed from `whale_engine.evaluate_signal` using `settings.whale_filter.*` values.

---

## 3. Outputs

```python
@dataclass(slots=True)
class WhaleFilterResult:
    allow: bool        # True = signal may proceed; False = hard block
    reason: str        # machine-readable reason code
    score_adjust: int  # +5 when flow is aligned and npp_zscore >= 1.0; else 0
    trade_score: int   # 0–100 composite signal quality score
```

### Reason codes

| `reason` | `allow` | Meaning |
|----------|---------|---------|
| `"no_whale_data"` | True | `whale_data` was None or not a dict, or `npp_zscore` was missing |
| `"weak_flow"` | True | `npp_zscore < 0.8` — flow is not statistically significant |
| `"likely_closing_flow"` | True | Opening signal tests all failed — likely closing/rolling position |
| `"multileg_unknown_high_zscore"` | **False** | No multileg key present AND `npp_zscore > 1.5` — ambiguous high-zscore print |
| `"multileg_uncertain"` | True | Print confirmed as multileg — strategy is uncertain |
| `"not_aggressive"` | True | Side is bid (or mid) — passive fill, not directional initiation |
| `"event_risk_flow"` | **False** | `npp_zscore > 2.5` AND `flow_structure == "two_sided"` — likely hedging around event |
| `"flow_contradiction"` | **False** | Strong flow (`ncp_net` and `npp_zscore > 1.5`) directly opposes trade direction |
| `"flow_ok"` | True | All checks passed |
| `"reversal_bypass"` | True | Set by `whale_engine.evaluate_signal`, not this module |

**Hard blocks** (allow=False): `multileg_unknown_high_zscore`, `event_risk_flow`, `flow_contradiction`.

**Soft passes** (allow=True, non-"flow_ok"): `no_whale_data`, `weak_flow`, `likely_closing_flow`,
`multileg_uncertain`, `not_aggressive`. These all permit the trade to proceed without
whale confirmation.

---

## 4. Decisions It Owns

### Full decision tree

```
evaluate_whale_filter(trade, whale_data)
│
├── whale_data not dict OR npp_zscore missing
│   └── PASS  reason="no_whale_data"  score_adjust=0  trade_score=0
│
└── is_valid_flow(whale_data)
    │
    ├── npp_zscore < 0.8
    │   └── PASS  reason="weak_flow"  score_adjust=0  trade_score=0
    │
    ├── opening_signal == False
    │   └── PASS  reason="likely_closing_flow"  score_adjust=0  trade_score=0
    │
    ├── no multileg key present AND npp_zscore > 1.5
    │   └── BLOCK  reason="multileg_unknown_high_zscore"  allow=False
    │
    ├── is_multileg == True
    │   └── PASS  reason="multileg_uncertain"  score_adjust=0  trade_score=0
    │
    └── side is not "ask"
        └── PASS  reason="not_aggressive"  score_adjust=0  trade_score=0

    [all is_valid_flow checks passed — flow is valid]
    │
    ├── npp_zscore > 2.5 AND flow_structure == "two_sided"
    │   └── BLOCK  reason="event_risk_flow"  allow=False
    │
    ├── strong_flow = (abs(ncp_net) > threshold AND npp_zscore > 1.5)
    │   ├── strong_flow AND CALL AND uwd_direction == "bearish"
    │   │   └── BLOCK  reason="flow_contradiction"  allow=False
    │   └── strong_flow AND PUT AND uwd_direction == "bullish"
    │       └── BLOCK  reason="flow_contradiction"  allow=False
    │
    ├── score_adjust:
    │   ├── npp_zscore >= 1.0 AND CALL AND uwd_direction == "bullish" → +5
    │   ├── npp_zscore >= 1.0 AND PUT AND uwd_direction == "bearish"  → +5
    │   └── otherwise → 0
    │
    ├── trade_score = _compute_trade_score(...)  [see below]
    │
    └── PASS  reason="flow_ok"  allow=True
```

### Rule details

#### Missing / no whale data pass-through
Two separate entry points, same result:
1. `whale_data` is not a `dict` (line 233) — covers `None`, `[]`, strings, etc.
2. `npp_zscore` cannot be coerced to float (line 242) — covers API returning `""` or `null`

Both return `allow=True, reason="no_whale_data"`. The absence of data is not a block —
the trade proceeds without whale confirmation.

#### Weak flow (`npp_zscore < 0.8`)
First check inside `is_valid_flow`. Threshold is hardcoded at 0.8. Below this, the flow
is treated as statistical noise. This is a soft pass — the trade is allowed to proceed.

#### Opening-signal validation
Two modes controlled by `prefer_native_opening_signals`:

**prefer_native_signals=True** (default):
Resolution order (stops at first non-None result):
1. `all_opening_trades` field (explicit API boolean)
2. `any(vol_greater_oi, size_greater_oi)` (native vote fields)
3. `volume_oi_ratio > 1.2` (ratio field)
4. `volume > open_interest × 1.2` (computed fallback, via `infer_opening_signal`)

**prefer_native_signals=False**:
Only uses `volume > open_interest × 1.2` (the `is_opening_flow` function).

If `opening_signal` is False → `reason="likely_closing_flow"`. This is a soft pass
(allow=True). A closing print means someone is exiting a position, not initiating one —
less directional signal value.

#### Multileg uncertainty (two sub-rules)

**Rule 1** — missing multileg key at high zscore:
If NEITHER `"is_multileg"` NOR `"has_multileg"` is present in `whale_data`, AND
`npp_zscore > 1.5` → **hard block**, `reason="multileg_unknown_high_zscore"`.
Rationale: a high-zscore print with no structural metadata is ambiguous — could be a
multileg spread. The risk is too high to allow it through.

**Rule 2** — confirmed multileg:
If `is_multileg` (or `has_multileg`) resolves to True → soft pass,
`reason="multileg_uncertain"`. Note the asymmetry: *confirmed* multileg is a soft pass
(allow=True), while *unknown* multileg at high zscore is a hard block (allow=False).

#### Aggressiveness check
`side` is resolved:
- If `side` field is present and non-empty → use directly
- Otherwise infer from `total_ask_side_prem` vs `total_bid_side_prem`; tie → `"mid"`

`is_aggressive_flow(side)` returns True only when `side == "ask"`. Bid-side fills
(buyers hitting the bid → bearish intent) and mid fills both return False.
Non-aggressive → soft pass, `reason="not_aggressive"`.

#### Event-risk flow
After `is_valid_flow` passes. Two conditions must BOTH hold:
- `npp_zscore > 2.5` (anomalously high)
- `flow_structure == "two_sided"` (call and put buying simultaneously)

This pattern indicates institutional hedging ahead of a known catalyst — the direction
is ambiguous. **Hard block**, `reason="event_risk_flow"`.

#### Flow contradiction
Only fires when **strong flow** is confirmed: `abs(ncp_net) > strong_ncp_net_threshold`
(default $25M) AND `npp_zscore > 1.5`. Weak or moderate opposing flow does NOT block.

Strong opposing flow:
- CALL trade + `uwd_direction == "bearish"` → **hard block**, `reason="flow_contradiction"`
- PUT trade + `uwd_direction == "bullish"` → **hard block**, `reason="flow_contradiction"`

Mixed direction (`uwd_direction == "mixed"`) never triggers this block.

#### Score adjustment
Computed only after all blocks have been avoided (the trade will be allowed).

`score_adjust = +5` when:
- `npp_zscore >= 1.0` AND
- direction is aligned: (CALL + bullish) or (PUT + bearish)

Otherwise `score_adjust = 0`. This is a soft bonus written to the signal fingerprint.
It does NOT affect whether the trade is blocked.

#### Trade score (`_compute_trade_score`)

```
score = 20  (base)
      + min(30, round((npp_zscore - 0.8) × 18))  (zscore bonus, 0–30)
      + 10 if flow_structure == "one_sided"
      + 25 if aligned (CALL+bullish or PUT+bearish)
      + 15 if aligned AND strong_flow
      + 5  if uwd_direction == "mixed" (partial credit for non-contradictory)
```

Clamped to `[0, 100]`. Returns 0 if `not valid_flow` or `npp_zscore is None`.

Example calibration (CALL, bullish, npp_zscore=1.8, one_sided, strong_flow):
`20 + min(30, round(1.0 × 18)) + 10 + 25 + 15 = 20 + 18 + 10 + 25 + 15 = 88`

This score is passed back to `whale_engine` and ultimately used by
`resolve_paper_size_boost_multiplier` to compute a size multiplier. It is NOT used
directly in the allow/block decision.

---

## 5. What It Does NOT Own

### Reversal confirmation
`whale_filter.py` has no knowledge of reversal trades. It never sees the
`is_reversal_trade` flag. The reversal bypass (`reason="reversal_bypass"`) is set by
`whale_engine.evaluate_signal` before this module is ever called — reversal trades
never reach `evaluate_whale_filter`.

### Orchestration
`whale_filter.py` does not decide:
- when to run
- whether Unusual Whales is enabled
- whether to fetch enrichment
- whether to drop or pass the signal from the scan cycle pipeline

All of those decisions live in `whale_engine.py` and `scan_cycle.py`.

### Alert collection
This module has no knowledge of `WhaleTradeAlert`, `WhaleIndexVolumeAlert`, or anything
related to Telegram notifications. Alert formatting and dispatch are owned by
`whale_engine.py` and `scan_cycle.py`.

### Reversal market-wide context
The tides, Greek exposure, spot-wall analysis, and confidence scoring in
`whale_engine.evaluate_reversal` are entirely separate from this module.

---

## 6. Upstream Callers

### Production caller
`whale_engine.WhaleEngine.evaluate_signal` (line 740 of `engine/whale_engine.py`):

```python
def evaluate_signal(self, signal, enrichment) -> WhaleFilterResult:
    if bool(getattr(signal, "fingerprint", {}).get("is_reversal_trade")):
        return WhaleFilterResult(allow=True, reason="reversal_bypass", score_adjust=0)
    whale_data = self.extract_whale_data(enrichment)
    return evaluate_whale_filter(
        signal,
        whale_data,
        strong_ncp_net_threshold=settings.whale_filter.strong_ncp_net_threshold,
        prefer_native_opening_signals=settings.whale_filter.prefer_native_opening_signals,
    )
```

`evaluate_whale_filter` is always called with the two threshold parameters sourced from
`settings.whale_filter.*`. The module-level defaults (`25_000_000.0` and `True`) are
fallbacks for direct calls in tests.

### Test callers
- `tests/unit/test_whale_filter.py` — 419 lines of direct unit tests
- `tests/unit/test_behavior_lock_whale_iv.py` — behavior-lock tests asserting exact
  structured output (allow, reason, score_adjust, trade_score)

### `infer_opening_signal` is also called directly from `whale_engine.py`
`whale_engine._opening_signal_from_alert_row` (line 331) calls `infer_opening_signal`
directly for the trade alert scoring path. This function is therefore shared between
two distinct subflows: the per-ticker filter and the alert scorer.

---

## 7. Downstream Effects

`evaluate_whale_filter` returns a `WhaleFilterResult`. The scan cycle's
`_apply_whale_filter_to_macro_passed` (in `scan_cycle.py`) handles the result:

| `allow` | Effect |
|---------|--------|
| False | Signal is dropped from the post-macro list; never reaches portfolio construction |
| True | Signal proceeds; result fields are written to `sig.fingerprint` |

When `allow=True`, the following are written to `sig.fingerprint`:
- `whale_filter_result.allow` → `whale_filter_allowed`
- `whale_filter_result.reason` → `whale_filter_reason`
- `whale_filter_result.score_adjust` → `whale_score_adjust`
- `whale_filter_result.trade_score` → `whale_trade_score`
- `whale_size_boost_multiplier` → computed by `whale_engine.resolve_paper_size_boost_multiplier(trade_score)`

`whale_trade_score` feeds the paper size boost path in the execution loop (Step 10 of
`scan_cycle.py`). `score_adjust` is fingerprinted but currently has no direct effect
on execution logic — it is available for postmortem analysis but is not added to any
ML confidence or conviction score at runtime.

---

## 8. Risk Notes

### Hard block vs soft pass asymmetry is subtle

Three of nine reason codes are hard blocks (`allow=False`):
- `multileg_unknown_high_zscore` — absence of a field blocks the trade
- `event_risk_flow` — ambiguous hedging pattern blocks
- `flow_contradiction` — strong opposing flow blocks

The remaining six are soft passes (`allow=True`), including `multileg_uncertain` (confirmed
multileg). This means a print explicitly tagged as multileg PASSES, but a print with no
multileg metadata at high zscore BLOCKS. This asymmetry is intentional (documented in
CLAUDE.md: multileg is structurally uncertain, but at least we know what it is), but it
is easy to misread as a bug when reviewing test cases.

### `score_adjust` is fingerprinted but not used in execution logic
`score_adjust = 5` for aligned strong flow, but this value is stored in the fingerprint
and never added to any conviction score, size calculation, or gate threshold at runtime.
Its only current use is postmortem analytics. The name implies it adjusts something, but
as of 2026-03-30, it adjusts nothing at execution time.

### `strong_flow` threshold is fixed at `npp_zscore > 1.5` regardless of context
The `strong_flow` bool (used for both contradiction check and trade score bonus) requires
`npp_zscore > 1.5`. But the primary flow validity gate is `npp_zscore >= 0.8`. There is
a range `[0.8, 1.5]` where flow is "valid" but never "strong" — trades in this range can
pass through even with a contrary `uwd_direction`, since the contradiction block only fires
on strong flow.

### `uwd_direction == "mixed"` never triggers a hard block
Mixed direction is treated as neutral: it earns `+5` in the trade score (partial credit)
and does not trigger `flow_contradiction`. A trade against a mixed signal always passes.
This is correct behavior, but it means `uwd_direction` data quality is important — a
stale or low-sample `uwd_direction` field that returns "mixed" is indistinguishable from
a genuinely neutral market.

### Low-level inference helpers are duplicated in `whale_engine.py`
`_coerce_float`, `_coerce_bool`, `_normalize_text` are implemented identically in both
`whale_filter.py` (lines 17–50) and `whale_engine.py` (lines 73–108). Any future
divergence between the two copies produces different parsing behavior for the same raw
API field on different code paths.

### `infer_opening_signal` is partially duplicated internally
`_opening_signal_from_native_fields` (line 75) implements steps 1–3 of the same logic
as `infer_opening_signal` (line 105). The public `infer_opening_signal` adds step 4
(volume/OI fallback). Both exist in the same file. `is_valid_flow` calls `infer_opening_signal`
(or `is_opening_flow`) — `_opening_signal_from_native_fields` is only used if
`prefer_native_opening_signals` is False and the code path diverges. As written,
`_opening_signal_from_native_fields` and `infer_opening_signal` share three of four
resolution steps.

---

## 9. Candidate Cleanup Notes

### Shared helper candidates

**`_coerce_float`, `_coerce_bool`, `_normalize_text`**
Identical implementations exist in:
- `strategy/whale_filter.py` (lines 17–50)
- `engine/whale_engine.py` (lines 73–108)

Candidate extraction: `strategy/whale_utils.py` or `utils/type_coerce.py`. Both modules
could import from there. Any other module that processes Unusual Whales raw API dicts
would benefit from the same shared utilities.

**`infer_opening_signal` is already partially shared**
`whale_engine._opening_signal_from_alert_row` calls `infer_opening_signal` from this
module for alert scoring. This is the right direction — the function already lives in one
place. The internal `_opening_signal_from_native_fields` (private, inside this file) is
a near-duplicate of the first three steps of `infer_opening_signal` and could be removed,
leaving only the public function.

**`is_opening_flow`**
This function computes `volume > OI × 1.2` and is the fallback step 4 inside
`infer_opening_signal`. It is also callable directly from tests and from `is_valid_flow`
when `prefer_native_opening_signals=False`. It is a clean, standalone function with no
policy logic mixed in — a natural candidate for a shared utility.

**`is_aggressive_flow`**
Simple string check (`side == "ask"`). Currently private to this module's logic chain.
It is called in `is_valid_flow` and conceptually belongs to the same "side inference"
family as the side-fallback logic inside `is_valid_flow`. Could be co-located with other
flow-direction utilities if a shared module is ever created.

**Filter policy vs low-level inference — the line**
In this file, policy rules are in `evaluate_whale_filter` and `is_valid_flow`. Low-level
inference (field coercion, opening signal resolution, aggressiveness, side inference) is
in the helper functions. The helpers have no policy knowledge — they do not know thresholds
or what a "pass" means. This boundary is clean and should be preserved during any future
refactor.
