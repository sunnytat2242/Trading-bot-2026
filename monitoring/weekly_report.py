"""
Weekly report — sends a Telegram summary of the past 7 days.

Phase 1 scope: data collection stats, connection reliability, errors.
Phase 2+: adds trade analytics, win rate, Sharpe, attribution.

Usage:
    # Run manually:
    python monitoring/weekly_report.py

    # Or call from code:
    from monitoring.weekly_report import send_weekly_report
    await send_weekly_report()
"""

import asyncio
import sys
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

import nest_asyncio
nest_asyncio.apply()

sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import settings
from db.connection import db
from core.clock import market_clock
from monitoring.db_queries import monitoring_queries
from monitoring.telegram_alerts import telegram_alerter

ET = ZoneInfo("US/Eastern")

# ── Formatting helpers (for terminal output) ──────────────────

GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"


def section(title: str):
    print(f"\n{CYAN}{BOLD}{'─' * 50}{RESET}")
    print(f"{CYAN}{BOLD}  {title}{RESET}")
    print(f"{CYAN}{BOLD}{'─' * 50}{RESET}")


def metric(label: str, value: str, color: str = ""):
    color_code = {"green": GREEN, "red": RED, "yellow": YELLOW}.get(color, "")
    reset = RESET if color_code else ""
    print(f"  {label:<30} {color_code}{value}{reset}")


async def send_weekly_report():
    """Fetch weekly stats and send via Telegram + print to terminal."""

    await db.init()

    stats = await monitoring_queries.get_weekly_stats()

    now_et = datetime.now(ET)

    if "error" in stats:
        print(f"{RED}Failed to fetch weekly stats: {stats['error']}{RESET}")
        await db.close()
        return

    # ── Terminal output ───────────────────────────────────────
    print(f"\n{BOLD}{'=' * 50}{RESET}")
    print(f"{BOLD}  WEEKLY REPORT{RESET}")
    print(f"{BOLD}  {now_et.strftime('%Y-%m-%d %H:%M ET')}{RESET}")
    print(f"{BOLD}{'=' * 50}{RESET}")

    section("DATA COLLECTION")
    metric("Bars collected", f"{stats['bars_week']:,}")
    metric("Option snapshots", f"{stats['snaps_week']:,}")
    metric("Features computed", f"{stats['features_week']:,}")
    metric("Days with data", f"{stats['days_with_data']}/5")

    section("CONNECTION HEALTH")
    drops = stats["conn_drops"]
    restores = stats["conn_restores"]
    color = "green" if drops == 0 else ("yellow" if drops <= 3 else "red")
    metric("Connection drops", str(drops), color)
    metric("Successful reconnects", str(restores), "green" if restores >= drops else "yellow")

    uptime_pct = (
        ((5 - drops) / 5 * 100) if drops <= 5 else 0
    )
    metric("Estimated uptime", f"{uptime_pct:.0f}%", "green" if uptime_pct >= 95 else "yellow")

    section("ERRORS")
    errors = stats["errors_week"]
    color = "green" if errors < 10 else ("yellow" if errors < 50 else "red")
    metric("Errors + critical", str(errors), color)

    section("TRADING (Phase 1)")
    metric("Trades this week", str(stats["trades_week"]))
    print(f"  {DIM}Phase 1: data collection only — no live trades yet{RESET}")

    # ── Telegram message ──────────────────────────────────────
    tg_msg = (
        f"<b>Weekly Report</b>\n"
        f"Week ending {now_et.strftime('%Y-%m-%d')}\n"
        f"\n"
        f"<b>Data Collection:</b>\n"
        f"  Bars: {stats['bars_week']:,}\n"
        f"  Snapshots: {stats['snaps_week']:,}\n"
        f"  Features: {stats['features_week']:,}\n"
        f"  Days with data: {stats['days_with_data']}/5\n"
        f"\n"
        f"<b>Connection:</b>\n"
        f"  Drops: {drops} | Reconnects: {restores}\n"
        f"  Est. uptime: {uptime_pct:.0f}%\n"
        f"\n"
        f"<b>Errors:</b> {errors}\n"
        f"<b>Trades:</b> {stats['trades_week']} (Phase 1 — collection only)\n"
    )

    # Action items
    actions = []
    if stats["bars_week"] == 0:
        actions.append("No bars collected all week — check IBKR subscription")
    if drops > 3:
        actions.append(f"High disconnect rate ({drops}) — check network/TWS stability")
    if errors > 50:
        actions.append(f"High error count ({errors}) — review logs")
    if stats["days_with_data"] < 3:
        actions.append(f"Only {stats['days_with_data']} days with data — check bot uptime")

    if actions:
        tg_msg += f"\n<b>Action needed:</b>\n"
        for a in actions:
            tg_msg += f"  - {a}\n"
    else:
        tg_msg += f"\nNo issues this week."

    # Send via Telegram
    started = await telegram_alerter.start()
    if started:
        sent = await telegram_alerter.send_message(tg_msg, "weekly_report")
        if sent:
            print(f"\n{GREEN}Weekly report sent to Telegram{RESET}")
        else:
            print(f"\n{YELLOW}Failed to send to Telegram (check credentials){RESET}")
        await telegram_alerter.stop()
    else:
        print(f"\n{YELLOW}Telegram not configured — terminal output only{RESET}")

    await db.close()


if __name__ == "__main__":
    asyncio.run(send_weekly_report())
