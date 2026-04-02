# High-Momentum Lane Validation

This report is a research-only validation set for the `high_momentum_continuation` lane. It adds event-level MFE/MAE, ATR-normalized features, session-extension features, and best-effort option-bar outcomes.

Important caveats:
- Underlying path metrics use Alpaca stock bars and the representative near-miss timestamp.
- Option outcomes are approximate. Contract selection is replayed using current policy windows plus historical bar availability, not a full historical chain snapshot.
- This report is meant for validation and failure-mode analysis, not direct production tuning.

- Events analyzed: `5`
- HM mode mix: `{'same_bar_extreme_flow': 2, 'unclassified_hm': 2, 'recent_impulse_memory': 1}`

| HM Mode | Events | 30m Close Avg | 30m MFE Avg | 30m MAE Avg | Avg Dist to Dir Extreme | Option Coverage | 30m Option Avg | 30m Option Positive |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| recent_impulse_memory | 1 | 1.50% | 1.75% | -0.80% | 0.11% | 1 | 37.27% | 100.00% |
| same_bar_extreme_flow | 2 | -0.38% | 0.30% | -0.90% | 0.80% | 2 | 3.62% | 100.00% |
| unclassified_hm | 2 | -0.31% | 0.40% | -0.45% | 0.74% | 2 | -13.27% | 0.00% |

## Event Detail

| Symbol | Side | HM Mode | Time | RV | Break | Intraday | Dist to Dir Extreme | 30m Close | 30m MFE | 30m MAE | Option 30m | Option Symbol |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| MSTR | PUT | same_bar_extreme_flow | 11:41 | 39.7 | 1.27% | -0.12% | 1.24% | 0.19% | 0.29% | -0.83% | 5.43% | MSTR260402P00119000 |
| MSTR | PUT | unclassified_hm | 10:01 | 0.4 | 3.43% | -7.14% | 1.04% | -0.70% | 0.68% | -0.79% | -26.53% | MSTR260402P00123000 |
| SOXS | PUT | recent_impulse_memory | 10:01 | 67.2 | -2.75% | -0.79% | 0.11% | 1.50% | 1.75% | -0.80% | 37.27% | SOXS260402P00036000 |
| SOXS | PUT | same_bar_extreme_flow | 12:03 | 50.4 | 0.81% | 0.07% | 0.36% | -0.94% | 0.31% | -0.97% | 1.82% | SOXS260402P00035000 |
| PFE | CALL | unclassified_hm | 12:24 | 0.6 | 1.82% | 2.54% | 0.44% | 0.09% | 0.12% | -0.11% | 0.00% | PFE260402C00028500 |
