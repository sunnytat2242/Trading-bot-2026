# features/ — Feature Engineering Module

**Status:** Partially implemented
**Phase:** 1 (technical features) / 2 (options + regime features)

## Purpose

Transforms normalized, adjusted bars into ML-ready feature vectors. Organized by model specialization: Model A (Trend/Momentum), Model B (Options Microstructure), Model C (Volatility/Regime), Model D (Mean Reversion). Stores results in both normalized (for IC monitoring) and JSONB (for bulk ML reads) formats.

## Files

### `technical.py` — Technical Features (Implemented)

**Import:** `from features.technical import compute_technical_features`

Computes Model A (Trend/Momentum) and Model D (Mean Reversion) features from OHLCV bars. Returns a dict of `feature_name → float` for the most recent bar. Requires 200+ bars for warmup (EMA(200)).

**Features computed (18 total):**

| Feature | Model | Description |
|---|---|---|
| `rsi_14` | A/D | Relative Strength Index (14-period) |
| `macd_line` / `macd_signal` / `macd_histogram` | A | MACD components (12/26/9) |
| `ema_9` / `ema_21` / `ema_50` / `ema_200` | A | Exponential moving averages |
| `ema_alignment` | A | EMA stack score normalized to [-1, 1] |
| `volume_surge_ratio` | A | Current volume / 20-day avg volume |
| `price_vs_ema50` / `price_vs_ema200` | A | Price distance from MAs (normalized) |
| `atr_14` / `atr_direction` | A | Average True Range and its trend |
| `bollinger_zscore` / `bollinger_width` | D | Price z-score within bands, band width |
| `rsi_extreme_oversold` / `rsi_extreme_overbought` | D | Binary flags (RSI < 30 / > 70) |
| `vwap_deviation` | D | Price vs VWAP |
| `price_vs_ma20` | D | Price distance from 20-day MA |
| `stochastic_k` / `stochastic_d` | D | Stochastic oscillator |

**Indicator implementations:** `_ema()`, `_rsi()`, `_macd()`, `_atr()`, `_bollinger_bands()`, `_stochastic()` — all pure numpy, no external TA library dependency.

**TODOs:**
- MACD signal line uses placeholder (needs full MACD series)
- Stochastic %D uses placeholder (needs rolling %K)

---

### `options_features.py` — Options Features (Stub)

**Import:** `from features.options_features import compute_options_features`

**TODO: Implement in Task 7.2** — Model B (Options Microstructure):
- IV rank (52-week percentile)
- Put/call ratio
- OI change 1-day
- Unusual flow (volume vs 20-day avg)
- Delta/gamma at strike
- Options volume vs OI ratio

---

### `regime_features.py` — Regime Features (Implemented)

**Import:** `from features.regime_features import compute_regime_features`

Model C (Volatility) features for the regime classifier. Requires 60+ bars.

**Features computed:**

| Feature | Description |
|---|---|
| `adx_14` | Trend strength (placeholder — full ADX TODO) |
| `hurst_exponent` | R/S analysis: >0.55 trending, <0.45 mean-reverting |
| `vix_percentile` | 52-week VIX percentile (0-100) |
| `vix_current` | Current VIX level |
| `realized_vol_ratio` | 5-day vs 30-day annualized realized vol |
| `spy_direction_changes_5d` | Direction reversals in last 5 days |
| `market_breadth` | % of S&P 500 above 50-day MA |

**Hurst exponent:** Computed via rescaled range (R/S) analysis with log-log regression. Uses 60-day rolling window.

---

### `pipeline.py` — Feature Pipeline Orchestrator (Implemented)

**Import:** `from features.pipeline import feature_pipeline`

Orchestrates feature generation and dual storage.

**Methods:**
- `generate(ticker, timeframe, timestamp)` — Compute features for one ticker at one time. Fetches bars via normalizer, runs `compute_technical_features`, stores to both feature tables.
- `generate_historical(ticker, timeframe, start, end)` — Sliding window over historical range, generates one vector per bar position after warmup.

**Storage:** Writes to both `feature_vectors` (JSONB, for ML bulk reads) and `features` (normalized, for IC monitoring). Uses upsert to avoid duplicates.

**TODOs:**
- Add options features (requires option_snapshots query)
- Add regime features (requires VIX + SPY bars)

## Dependencies

- `numpy` — Array operations
- `core/models`, `data/normalizer`, `db/connection`, `config/settings`

## Consumed By

`ml/` (training and inference), `strategy/` (signal evaluation).
