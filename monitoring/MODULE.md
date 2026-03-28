# monitoring/ — Monitoring & Alerting Module

**Status:** Active operator-surface package

## Purpose

Provides the operator-facing observability layer: Telegram alerts, service-health snapshots, monitoring query helpers, reporting formatters, and the Streamlit dashboard.

Most of this package is live. A few files, such as deeper attribution work, are still more research-oriented or partial.

## Main Files

### `telegram_alerts.py`

Primary alert engine used by the runtime. Sends startup, shutdown, fill, risk, connection, scan-summary, and end-of-day messages to Telegram.

### `service_health.py`

Maintains durable service heartbeat state and builds operator snapshots for monitoring surfaces.

### `db_queries.py`

Shared async query helpers used by alerts, reports, dashboard support, and service-health logic.

### `reporting.py`

Formats human-readable monitoring messages such as startup/shutdown notifications, scan summaries, and position heartbeat blocks.

### `dashboard.py`

Streamlit dashboard for operator visibility into health, trades, and position state.

### `dashboard_position_truth.py`

Builds broker-vs-DB open-position views used by the dashboard.

### `weekly_report.py`

Generates a weekly summary for operators using monitoring query data.

### `telegram_text.py`

Text-sanitization helpers used before sending Telegram content.

### `attribution.py`

Still partial relative to the rest of the package. Treat it as a narrower research/placeholder surface rather than a complete current monitoring contract.

## Primary Consumers

- `scripts/run_paper.py`
- operator workflows via Telegram and Streamlit
- review/reporting utilities

## Notes

- Older “stub only” wording in this file was stale.
- If monitoring behavior matters operationally, trust the code in this package and the root `README.md`.
