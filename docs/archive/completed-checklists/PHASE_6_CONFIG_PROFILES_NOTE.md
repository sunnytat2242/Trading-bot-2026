# Phase 6 Note

Phase 6 moved runtime configuration from a single large day-to-day YAML file to a profile-composed model.

What changed:

- `config/settings.py` now supports both:
  - legacy flat `settings.yaml`
  - profile-composed `settings.yaml` manifests
- shared defaults live in [config/settings.base.yaml](/Users/sirichaparala/Desktop/Trading-bot-2026/config/settings.base.yaml)
- runtime selection now comes from named profiles such as:
  - `paper`
  - `live`
  - `alpaca-options`
  - `alpaca-stocks`
  - `test-overrides`

Why this helps:

- test-only escape hatches are no longer part of normal day-to-day config
- paper and live intent are easier to reason about
- local overrides are explicit instead of silently drifting in the main file

Compatibility:

- existing code that imports `from config.settings import settings` is unchanged
- the loader still supports a legacy flat config file for rollback safety
