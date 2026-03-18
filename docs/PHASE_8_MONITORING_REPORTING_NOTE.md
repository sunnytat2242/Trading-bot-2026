## Phase 8: Monitoring and Operator Surface

This phase separates message rendering from Telegram transport and scheduling.

What changed:

- operator-facing message composition now lives in [monitoring/reporting.py](/Users/sirichaparala/Desktop/Trading-bot-2026/monitoring/reporting.py)
- [monitoring/telegram_alerts.py](/Users/sirichaparala/Desktop/Trading-bot-2026/monitoring/telegram_alerts.py) now focuses on:
  - subscriptions
  - scheduling loops
  - rate limiting
  - delivery
- startup, shutdown, scan-summary, and position-heartbeat messages all render through reusable functions

Why this matters:

- alert formatting is now testable without Telegram or live broker dependencies
- operator surfaces are easier to reuse in reports and future dashboards
- alert-delivery failures remain isolated from core trading behavior

Safety:

- no change to alert triggers
- no change to Telegram send path
- no change to trading decisions
