# Index Reaction Gamma Snapshot Format

The standalone index reaction engine supports a file-backed gamma provider through:

- `index_reaction.gamma_provider: file`
- `index_reaction.gamma_snapshot_path`

If `gamma_snapshot_path` is empty, the runtime looks in:

`index_reaction.snapshot_directory/gamma_snapshot_YYYYMMDD.json`

## Supported JSON Shapes

### Preferred shape

```json
{
  "generated_at": "2026-03-31T13:25:00Z",
  "snapshots": {
    "SPY": {
      "as_of": "2026-03-31T13:25:00Z",
      "flip_level": 509.0,
      "gex_sign": "negative",
      "gex_magnitude": 4.6,
      "nearest_wall": 520.0
    },
    "QQQ": {
      "as_of": "2026-03-31T13:25:00Z",
      "flip_level": 438.5,
      "gex_sign": "positive",
      "gex_magnitude": 3.1,
      "nearest_wall": 441.0
    }
  }
}
```

### Accepted alternate shapes

- top-level symbol keys
- a single-symbol object with `symbol`
- a list of per-symbol objects

## Required fields per symbol

- `flip_level`
- `gex_sign`

## Optional fields per symbol

- `as_of`
- `gex_magnitude`
- `nearest_wall`
- `wall`
- `call_wall`

## Notes

- `gex_sign` must be `positive` or `negative`
- `nearest_wall` is used to classify `pin` behavior in positive gamma
- if the file is missing or a symbol is missing, gamma is treated as unavailable
- by default the runtime blocks trading when gamma is unavailable unless `allow_trading_without_gamma` is enabled
