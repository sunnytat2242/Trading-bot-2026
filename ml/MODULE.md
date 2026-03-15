# ml/ — Machine Learning Module

**Status:** Stubs only (Phase 2/2b)
**Phase:** 2 (single model) / 2b (ensemble)

## Purpose

ML pipeline: training, inference, calibration, feature monitoring, and ensemble management. Phase 2 starts with a single XGBoost classifier; Phase 2b adds 4 specialist models with a meta-allocator after 150+ paper trades prove the system works.

## Files

### `trainer.py` — Model Training Pipeline (Stub)

**Import:** `from ml.trainer import train_model`

**TODO: Implement in Phase 2**
- Train XGBoost classifier on feature vectors from `feature_vectors` table
- Weekly retrain (Saturday) + emergency retrain on PSI trigger
- Walk-forward validation (no look-ahead bias)
- Save model artifacts with version tracking

---

### `predictor.py` — Live Inference (Stub)

**Import:** `from ml.predictor import predictor`

**TODO: Implement in Phase 2**
- Load trained model
- Generate predictions from live `FeatureVector` inputs
- Return calibrated confidence scores

---

### `calibrator.py` — Probability Calibration (Stub)

**Import:** `from ml.calibrator import calibrate_model`

**TODO: Implement in Phase 2**
- Platt scaling for well-calibrated probability outputs
- Reliability curve validation
- Ensures 60% confidence actually means 60% win rate

---

### `feature_monitor.py` — Feature Health Monitoring (Stub)

**Import:** `from ml.feature_monitor import feature_monitor`

**TODO: Implement in Phase 2** — Tracks feature drift and decay:

| Metric | Threshold | Action |
|---|---|---|
| IC (Information Coefficient) | < 0.01 for 60 days | Retire feature + retrain |
| PSI (Population Stability Index) | > 10% | Reduce size 25% |
| PSI | > 25% | Halt trading + retrain |
| PSI | > 40% | Full stop |

---

### `ensemble.py` — Ensemble Architecture (Stub)

**Import:** `from ml.ensemble import ensemble`

**TODO: Implement in Phase 2b** (after 150+ paper trades with single model):

| Model | Specialization | Feature Source |
|---|---|---|
| Model A | Trend / Momentum | `features.technical` |
| Model B | Options Microstructure | `features.options_features` |
| Model C | Volatility Regime | `features.regime_features` |
| Model D | Mean Reversion | `features.technical` (BB, RSI extremes) |
| Meta-Allocator | Weighted combiner | All model outputs |

Minimum 2 of 4 specialists must agree for signal generation (`ensemble_min_models_agree = 2`).

## Dependencies

- `scikit-learn`, `xgboost` — ML frameworks
- `features/` (feature vectors as input)
- `db/connection` (read training data, store predictions)

## Consumed By

`strategy/signal_gate.py` (ML confidence scores), `monitoring/` (model attribution).
