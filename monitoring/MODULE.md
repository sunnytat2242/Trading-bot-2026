# monitoring/ — Monitoring & Alerting Module

**Status:** Stubs only (Phase 4-5)
**Phase:** 4 (Telegram alerts) / 5 (dashboard, attribution, weekly report)

## Purpose

Observability layer — Telegram notifications for real-time alerts, Streamlit dashboard for visual monitoring, attribution analysis for performance review, and automated weekly reports.

## Files

### `telegram_alerts.py` — Telegram Notifications (Stub)

**Import:** `from monitoring.telegram_alerts import telegram`

**TODO: Implement in Phase 4**

Alert types:
- Fill notifications (entry/exit with price and P&L)
- Risk breaches (kill switch trigger, PDT limit reached)
- Daily P&L summary
- Regime transitions
- Model weight drops / PSI drift
- Connection lost/restored

---

### `dashboard.py` — Streamlit Dashboard (Stub)

**Import:** `streamlit run monitoring/dashboard.py`

**TODO: Implement in Phase 5**

Displays:
- Current regime state
- Model weights and confidence distributions
- IC decay charts per feature
- Slippage tracker (expected vs actual)
- Portfolio beta gauge
- P&L attribution tables (4 views)
- Open positions with real-time Greeks

---

### `attribution.py` — Performance Attribution (Stub)

**Import:** `from monitoring.attribution import compute_weekly_attribution`

**TODO: Implement in Phase 5** — 4 attribution tables (Two Sigma/AQR inspired):

| Table | DB Table | Measures |
|---|---|---|
| Model attribution | `attribution_model` | P&L, win rate, avg confidence per model |
| Regime attribution | `attribution_regime` | P&L, win rate, avg position size per regime |
| Slippage attribution | `attribution_slippage` | Expected vs actual fill, spread at signal vs fill |
| Construction attribution | `attribution_construction` | Raw signal vs portfolio construction decision, hypothetical P&L for blocked trades |

---

### `weekly_report.py` — Automated Weekly Report (Stub)

**Import:** `from monitoring.weekly_report import generate_weekly_report`

**TODO: Implement in Phase 5** — Runs Friday at close:
- Win rate, avg win, avg loss, expectancy
- Sharpe ratio (trailing 30 trades)
- Feature IC table (top/bottom 5 features)
- Slippage report
- PSI status per feature
- Model weight trends
- 2-week win rate check (halve size if < 45%)

## Dependencies

- `python-telegram-bot` (Telegram API)
- `streamlit` (dashboard)
- `db/connection` (attribution data)
- `core/events` (subscribe to alerts)

## Consumed By

End users (Telegram + dashboard). Weekly report consumed by review process.
