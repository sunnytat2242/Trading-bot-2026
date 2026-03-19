"""
End-of-Day Report — run after market close for daily summary.

Usage:
    python scripts/eod_report.py

Reports:
    1. Daily P&L summary (realized + unrealized)
    2. Trades executed today
    3. Data collection stats (bars, snapshots collected)
    4. Risk events (kill switch, PDT, drawdown)
    5. IBKR connection health (disconnects, reconnects)
    6. System errors and warnings
    7. Feature pipeline status
    8. Tomorrow's preparation checklist
"""

import asyncio
import sys
from pathlib import Path
from datetime import datetime, timezone, timedelta

import nest_asyncio
nest_asyncio.apply()

sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import settings
from db.connection import db
from core.clock import market_clock
from execution.position_truth import (
    load_resolved_live_positions_view,
    summarize_latest_broker_positions,
)
from risk.pdt_counter import pdt_counter

# ── Formatting helpers ──────────────────────────────────────────────

GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"

LOG_FILE = Path(__file__).parent.parent / "logs" / "run_paper.log"


def section(title: str):
    print(f"\n{CYAN}{BOLD}{'─' * 60}{RESET}")
    print(f"{CYAN}{BOLD}  {title}{RESET}")
    print(f"{CYAN}{BOLD}{'─' * 60}{RESET}")


def metric(label: str, value: str, color: str = ""):
    color_code = {"green": GREEN, "red": RED, "yellow": YELLOW}.get(color, "")
    reset = RESET if color_code else ""
    print(f"  {label:<35} {color_code}{value}{reset}")


def format_cli_open_position_line(position: dict) -> str:
    opt = f" {position.get('option_type', '').upper()[:1]}" if position.get("option_type") else ""
    strike_value = position.get("strike")
    strike = f"${strike_value:.0f}" if strike_value else ""
    direction = str(position.get("direction", "")).upper()[:1]
    contracts = position.get("contracts", "?")
    entry_price = float(position.get("entry_price") or 0)
    text = (
        f"{position.get('ticker', '')}{opt} {strike} "
        f"{direction} {contracts}x @ ${entry_price:.2f}"
    ).strip()

    status = str(position.get("resolution_status", "")).strip()
    if status:
        text += f" [{status}]"

    broker_qty = position.get("broker_qty")
    db_qty = position.get("db_qty")
    if status == "quantity_mismatch" and broker_qty is not None and db_qty is not None:
        text += f" broker={abs(int(broker_qty))} db={abs(int(db_qty))}"

    return text


# ── Report 1: Daily P&L ────────────────────────────────────────────

async def report_pnl():
    section("1. DAILY P&L SUMMARY")

    state = await db.fetchrow("SELECT * FROM daily_state WHERE state_date = CURRENT_DATE")
    broker_summary = await summarize_latest_broker_positions("run_paper")

    if state:
        realized = state["realized_pnl"] or 0
        unrealized = (
            broker_summary["unrealized_pnl"]
            if broker_summary["available"]
            else (state["unrealized_pnl"] or 0)
        )
        kill_switch_pnl = state["kill_switch_pnl"] or 0
        total = realized + unrealized

        color = "green" if total >= 0 else "red"
        metric("Realized P&L", f"${realized:+,.2f}", color if realized != 0 else "")
        metric("Unrealized P&L", f"${unrealized:+,.2f}", "")
        if broker_summary["available"]:
            metric(
                "Unrealized Source",
                f"broker-truth ({broker_summary['position_count']} position(s))",
                "yellow",
            )
        elif broker_summary["reason"]:
            metric(
                "Unrealized Source",
                f"daily_state fallback (broker snapshots: {broker_summary['reason']})",
                "yellow",
            )
        metric("Total P&L", f"${total:+,.2f}", color)
        metric("Kill Switch P&L", f"${kill_switch_pnl:+,.2f}", "red" if kill_switch_pnl < 0 else "")

        # Daily cap check
        # We'd need account value to compute %, show raw for now
        cap = settings.risk.daily_loss_cap_pct * 100
        metric("Daily Loss Cap", f"{cap}% of account", "")

        streak = state["streak_count"] or 0
        streak_label = f"{streak} {'wins' if streak > 0 else 'losses'}" if streak != 0 else "neutral"
        metric("Win/Loss Streak", streak_label, "green" if streak > 0 else ("red" if streak < 0 else ""))

        if state["protect_mode"]:
            metric("Protect Mode", "ACTIVE — no new entries", "yellow")
        if state["swing_only_mode"]:
            metric("Swing-Only Mode", "ACTIVE — PDT limit reached", "yellow")
    else:
        print(f"  {DIM}No daily state recorded (no trades today){RESET}")


# ── Report 2: Trades ───────────────────────────────────────────────

async def report_trades():
    section("2. TRADES EXECUTED TODAY")

    trades = await db.fetch("""
        SELECT t.trade_id, i.ticker, t.option_type, t.direction, t.strike, t.expiry,
               t.entry_price, t.exit_price, t.contracts, t.actual_pnl, t.status,
               t.entry_time, t.exit_time, t.regime, t.ml_confidence
        FROM trades t
        JOIN instruments i ON t.instrument_id = i.instrument_id
        WHERE t.entry_time >= CURRENT_DATE
        ORDER BY t.entry_time DESC
    """)

    if trades:
        print(f"  Total trades today: {len(trades)}")
        print()
        for t in trades:
            status_color = GREEN if t["status"] == "closed" and (t["actual_pnl"] or 0) > 0 else RED if (t["actual_pnl"] or 0) < 0 else ""
            pnl_str = f"${t['actual_pnl']:+,.2f}" if t["actual_pnl"] else "open"
            print(f"  #{t['trade_id']}  {t['ticker']:<6} {t['direction']:<5} {t['option_type'] or '':<4} "
                  f"${t['strike'] or 0:.0f} {t['expiry'] or ''} "
                  f"→ {status_color}{pnl_str}{RESET}  "
                  f"({t['contracts']}x @ ${t['entry_price']:.2f})")
    else:
        print(f"  {DIM}No trades executed today (Phase 1: data collection only){RESET}")

    # Trade legs
    legs = await db.fetch("""
        SELECT tl.*, i.ticker
        FROM trade_legs tl
        JOIN trades t ON tl.trade_id = t.trade_id
        JOIN instruments i ON t.instrument_id = i.instrument_id
        WHERE tl.fill_time >= CURRENT_DATE
        ORDER BY tl.fill_time
    """)
    if legs:
        print(f"\n  Fill details: {len(legs)} legs")
        for l in legs:
            print(f"    {l['ticker']:<6} {l['leg_type']:<10} {l['contracts']}x @ ${l['fill_price']:.2f} ({l['order_type']})")

    resolved_view = await load_resolved_live_positions_view("run_paper")
    positions = resolved_view["positions"]
    print()
    print(f"  {BOLD}Resolved Open Positions:{RESET}")
    if positions:
        if not resolved_view["available"]:
            print(
                f"    {YELLOW}broker-truth unavailable "
                f"({resolved_view['reason']}) — showing DB fallback rows{RESET}"
            )
        for position in positions:
            print(f"    {format_cli_open_position_line(position)}")
    else:
        print(f"    {DIM}none{RESET}")


# ── Report 3: Data Collection ──────────────────────────────────────

async def report_data():
    section("3. DATA COLLECTION STATS")

    # Bars collected today
    bars_today = await db.fetchval("""
        SELECT count(*) FROM bars WHERE bar_time >= CURRENT_DATE
    """)
    metric("Bars collected today", f"{bars_today:,}")

    # By timeframe
    by_tf = await db.fetch("""
        SELECT timeframe, count(*) as cnt
        FROM bars WHERE bar_time >= CURRENT_DATE
        GROUP BY timeframe ORDER BY timeframe
    """)
    for row in by_tf:
        metric(f"  {row['timeframe']} bars", f"{row['cnt']:,}")

    # Option snapshots today
    snaps_today = await db.fetchval("""
        SELECT count(*) FROM option_snapshots WHERE snapshot_time >= CURRENT_DATE
    """)
    metric("Option snapshots today", f"{snaps_today:,}")

    # Total database size
    total_bars = await db.fetchval("SELECT count(*) FROM bars")
    total_snaps = await db.fetchval("SELECT count(*) FROM option_snapshots")
    total_features = await db.fetchval("SELECT count(*) FROM features")
    total_vectors = await db.fetchval("SELECT count(*) FROM feature_vectors")

    print()
    metric("Total bars (all time)", f"{total_bars:,}")
    metric("Total option snapshots", f"{total_snaps:,}")
    metric("Total features (normalized)", f"{total_features:,}")
    metric("Total feature vectors (JSONB)", f"{total_vectors:,}")

    # Tickers with data today
    tickers_today = await db.fetchval("""
        SELECT count(DISTINCT instrument_id) FROM bars WHERE bar_time >= CURRENT_DATE
    """)
    metric("Tickers with data today", f"{tickers_today}")

    latest_cycle = await db.fetchrow("""
        SELECT scanner_count, priced_count, gate_pass_count, ai_approved_count, trades_executed_count
        FROM scan_cycles
        ORDER BY started_at DESC
        LIMIT 1
    """)
    if latest_cycle:
        print()
        metric("Latest cycle scanner", f"{latest_cycle['scanner_count']}")
        metric("Latest cycle priced", f"{latest_cycle['priced_count']}")
        metric("Latest cycle gate pass", f"{latest_cycle['gate_pass_count']}")
        metric("Latest cycle AI approved", f"{latest_cycle['ai_approved_count']}")
        metric("Latest cycle executed", f"{latest_cycle['trades_executed_count']}")


# ── Report 4: Risk Events ─────────────────────────────────────────

async def report_risk():
    section("4. RISK EVENTS")

    # PDT status
    await pdt_counter.load_state()
    day_trades = pdt_counter.day_trade_count
    pdt_limit = settings.risk.pdt_limit
    color = "red" if day_trades >= pdt_limit else ("yellow" if day_trades >= pdt_limit - 1 else "green")
    metric("Day trades (5-day window)", f"{day_trades}/{pdt_limit}", color)

    # Check system_log for risk events
    risk_events = await db.fetch("""
        SELECT log_time, level, event_type, message
        FROM system_log
        WHERE log_time >= CURRENT_DATE
        AND event_type IN ('KILL_SWITCH_TRIGGERED', 'PDT_LIMIT_REACHED',
                           'PROTECT_MODE_ENTERED', 'DRAWDOWN_ALERT', 'CONNECTION_LOST')
        ORDER BY log_time
    """)

    if risk_events:
        print()
        for evt in risk_events:
            color = RED if evt["level"] == "CRITICAL" else YELLOW
            print(f"  {color}{evt['log_time'].strftime('%H:%M:%S')} [{evt['event_type']}] {evt['message']}{RESET}")
    else:
        print(f"  {GREEN}No risk events triggered today{RESET}")


# ── Report 5: Connection Health ────────────────────────────────────

async def report_connection():
    section("5. IBKR CONNECTION HEALTH")

    # Parse log file for connection events
    disconnects = 0
    reconnects = 0
    errors = 0

    if LOG_FILE.exists():
        today_str = datetime.now().strftime("%Y-%m-%d")
        with open(LOG_FILE, "r") as f:
            for line in f:
                if today_str not in line:
                    continue
                if "connection lost" in line.lower() or "disconnected" in line.lower():
                    disconnects += 1
                if "reconnected successfully" in line.lower() or "CONNECTION_RESTORED" in line:
                    reconnects += 1
                if "[ERROR]" in line:
                    errors += 1

    color = "green" if disconnects == 0 else ("yellow" if disconnects <= 2 else "red")
    metric("Disconnects today", str(disconnects), color)
    metric("Successful reconnects", str(reconnects), "green" if reconnects == disconnects else "yellow")
    metric("Error log entries", str(errors), "green" if errors < 5 else ("yellow" if errors < 20 else "red"))


# ── Report 6: System Errors ───────────────────────────────────────

async def report_errors():
    section("6. SYSTEM ERRORS & WARNINGS")

    if not LOG_FILE.exists():
        print(f"  {DIM}No log file found{RESET}")
        return

    today_str = datetime.now().strftime("%Y-%m-%d")
    errors = []
    warnings = []

    with open(LOG_FILE, "r") as f:
        for line in f:
            if today_str not in line:
                continue
            if "[ERROR]" in line:
                errors.append(line.strip())
            elif "[WARNING]" in line or "[CRITICAL]" in line:
                warnings.append(line.strip())

    if errors:
        print(f"  {RED}Errors ({len(errors)}):{RESET}")
        for e in errors[-10:]:  # Show last 10
            # Truncate long lines
            display = e[:120] + "..." if len(e) > 120 else e
            print(f"    {RED}{display}{RESET}")
        if len(errors) > 10:
            print(f"    ... and {len(errors) - 10} more")
    else:
        print(f"  {GREEN}No errors today{RESET}")

    if warnings:
        print(f"\n  {YELLOW}Warnings ({len(warnings)}):{RESET}")
        for w in warnings[-5:]:
            display = w[:120] + "..." if len(w) > 120 else w
            print(f"    {YELLOW}{display}{RESET}")
    else:
        print(f"  {GREEN}No warnings today{RESET}")


# ── Report 7: Feature Pipeline ─────────────────────────────────────

async def report_features():
    section("7. FEATURE PIPELINE STATUS")

    # Features computed today
    features_today = await db.fetchval("""
        SELECT count(*) FROM features WHERE created_at >= CURRENT_DATE
    """)
    vectors_today = await db.fetchval("""
        SELECT count(*) FROM feature_vectors WHERE feature_time >= CURRENT_DATE
    """)

    metric("Features computed today", f"{features_today:,}")
    metric("Feature vectors today", f"{vectors_today:,}")

    # Check for stale features (tickers in watchlist with no recent features)
    stale = await db.fetchval("""
        SELECT count(*) FROM instruments i
        WHERE i.in_watchlist = true
        AND i.instrument_id NOT IN (
            SELECT DISTINCT instrument_id FROM features
            WHERE created_at >= CURRENT_DATE - interval '3 days'
        )
    """)
    if stale and stale > 0:
        metric("Tickers with stale features", f"{stale}", "yellow")
    else:
        metric("Feature freshness", "All watchlist tickers up to date", "green")

    # Corporate actions
    corp_actions = await db.fetchval("""
        SELECT count(*) FROM corporate_actions WHERE action_date >= CURRENT_DATE - interval '7 days'
    """)
    metric("Corporate actions (7 days)", f"{corp_actions}")


# ── Report 8: Tomorrow Prep ────────────────────────────────────────

async def report_tomorrow():
    section("8. TOMORROW'S PREPARATION")

    # Check if tomorrow is a trading day
    tomorrow = datetime.now().date() + timedelta(days=1)
    # Simple weekend check
    if tomorrow.weekday() >= 5:
        print(f"  {YELLOW}Tomorrow is {tomorrow.strftime('%A')} — market closed{RESET}")
        next_day = tomorrow
        while next_day.weekday() >= 5:
            next_day += timedelta(days=1)
        print(f"  Next trading day: {next_day.strftime('%A %Y-%m-%d')}")
    else:
        print(f"  {GREEN}Tomorrow is a trading day: {tomorrow.strftime('%A %Y-%m-%d')}{RESET}")

    print()
    print(f"  {BOLD}Checklist:{RESET}")
    print(f"  [ ] IBKR TWS/Gateway running and logged in")
    print(f"  [ ] Docker PostgreSQL running (docker-compose ps)")
    print(f"  [ ] Bot process running (ps aux | grep run_paper)")
    print(f"  [ ] Check any overnight IBKR notifications")
    print(f"  [ ] Review today's errors/warnings above")


# ── Main ────────────────────────────────────────────────────────────

async def generate_report():
    print(f"\n{BOLD}{'=' * 60}{RESET}")
    print(f"{BOLD}  END-OF-DAY REPORT{RESET}")
    print(f"{BOLD}  {datetime.now().strftime('%A %Y-%m-%d %H:%M:%S')}{RESET}")
    print(f"{BOLD}  Mode: {settings.mode}{RESET}")
    print(f"{BOLD}{'=' * 60}{RESET}")

    await db.init()

    await report_pnl()
    await report_trades()
    await report_data()
    await report_risk()
    await report_connection()
    await report_errors()
    await report_features()
    await report_tomorrow()

    # Final summary line
    section("END OF REPORT")
    print()

    await db.close()


if __name__ == "__main__":
    asyncio.run(generate_report())
