#!/usr/bin/env bash
# ============================================================
# Trading Bot Service Manager
# Usage: ./manage.sh {start|stop|restart|status|logs|errors|spend|scheduler-*}
# ============================================================

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$PROJECT_DIR/.venv/bin/python3"
BOT_SCRIPT="$PROJECT_DIR/scripts/telegram_bot.py"
LOG_DIR="$PROJECT_DIR/logs"
ARCHIVE_DIR="$LOG_DIR/archive"
LOG_FILE="$LOG_DIR/telegram_bot.log"
PID_FILE="$LOG_DIR/telegram_bot.pid"

# Ensure logs directory exists
mkdir -p "$LOG_DIR"
mkdir -p "$ARCHIVE_DIR"

# ---- Colors ----
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

usage() {
    echo -e "${CYAN}Trading Bot Service Manager${NC}"
    echo ""
    echo "Usage: ./manage.sh <command>"
    echo ""
    echo "Commands:"
    echo "  start     Start the Telegram bot (background, logs to file)"
    echo "  stop      Stop the Telegram bot"
    echo "  restart   Stop + start"
    echo "  status    Show if bot is running + process info"
    echo "  logs      Tail live logs (Ctrl+C to exit)"
    echo "  errors    Show recent errors from logs"
    echo "  spend     Show today's AI token spend from DB"
    echo "  health    Full health check (DB, bot, API key)"
    echo ""
    echo "Trading Bot:"
    echo "  trade-start    Start the paper trading bot (background)"
    echo "  trade-stop     Stop the paper trading bot"
    echo "  trade-restart  Restart the paper trading bot"
    echo "  trade-status   Show trading bot status + IBKR + market"
    echo "  trade-logs     Tail live trading logs"
    echo "  trade-errors   Show recent trading errors"
    echo ""
    echo "Scheduler:"
    echo "  scheduler-install    Install launchd scheduler (auto-start trading daily)"
    echo "  scheduler-uninstall  Remove launchd scheduler"
    echo "  scheduler-status     Show scheduler status"
    echo "  scheduler-logs       Tail scheduler logs"
    echo "  scheduler-run        Manually trigger scheduler (for testing)"
    echo ""
}

get_pid() {
    # Try PID file first, then grep
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid=$(cat "$PID_FILE")
        if kill -0 "$pid" 2>/dev/null; then
            echo "$pid"
            return
        fi
        rm -f "$PID_FILE"
    fi
    pgrep -f "telegram_bot.py" 2>/dev/null | head -1 || true
}

rotate_log() {
    local log_path="$1"
    local base_name
    local timestamp
    local archive_path

    if [[ ! -f "$log_path" || ! -s "$log_path" ]]; then
        : > "$log_path"
        return 0
    fi

    base_name=$(basename "$log_path" .log)
    timestamp=$(date +"%Y%m%d_%H%M%S")
    archive_path="$ARCHIVE_DIR/${base_name}_${timestamp}.log"

    mv "$log_path" "$archive_path"
    : > "$log_path"
    echo -e "${CYAN}Archived log:${NC} $archive_path"
}

cmd_start() {
    local pid
    pid=$(get_pid)
    if [[ -n "$pid" ]]; then
        echo -e "${YELLOW}Bot is already running (PID: $pid)${NC}"
        return 0
    fi

    echo -e "${CYAN}Starting Telegram bot...${NC}"
    rotate_log "$LOG_FILE"
    nohup "$VENV" "$BOT_SCRIPT" > "$LOG_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$PID_FILE"
    sleep 2

    if kill -0 "$new_pid" 2>/dev/null; then
        echo -e "${GREEN}Bot started (PID: $new_pid)${NC}"
        echo -e "Logs: $LOG_FILE"
    else
        echo -e "${RED}Bot failed to start. Check logs:${NC}"
        tail -20 "$LOG_FILE"
        return 1
    fi
}

cmd_stop() {
    local pid
    pid=$(get_pid)
    if [[ -z "$pid" ]]; then
        echo -e "${YELLOW}Bot is not running${NC}"
        rm -f "$PID_FILE"
        return 0
    fi

    echo -e "${CYAN}Stopping bot (PID: $pid)...${NC}"
    kill "$pid" 2>/dev/null || true

    # Wait up to 5 seconds for graceful shutdown
    for i in {1..5}; do
        if ! kill -0 "$pid" 2>/dev/null; then
            break
        fi
        sleep 1
    done

    # Force kill if still running
    if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null || true
    fi

    rm -f "$PID_FILE"
    echo -e "${GREEN}Bot stopped${NC}"
}

cmd_restart() {
    cmd_stop
    sleep 1
    cmd_start
}

cmd_status() {
    local pid
    pid=$(get_pid)
    if [[ -n "$pid" ]]; then
        echo -e "${GREEN}Bot is RUNNING${NC}"
        echo ""
        ps -p "$pid" -o pid,ppid,%cpu,%mem,etime,command 2>/dev/null || true
        echo ""
        # Show last log line
        if [[ -f "$LOG_FILE" ]]; then
            echo -e "${CYAN}Last log entry:${NC}"
            tail -1 "$LOG_FILE"
        fi
    else
        echo -e "${RED}Bot is NOT running${NC}"
        rm -f "$PID_FILE"
        if [[ -f "$LOG_FILE" ]]; then
            echo ""
            echo -e "${CYAN}Last 5 log lines:${NC}"
            tail -5 "$LOG_FILE"
        fi
    fi
}

cmd_logs() {
    if [[ ! -f "$LOG_FILE" ]]; then
        echo -e "${YELLOW}No log file yet. Start the bot first.${NC}"
        return 0
    fi
    echo -e "${CYAN}Tailing $LOG_FILE (Ctrl+C to stop)${NC}"
    echo "---"
    tail -f "$LOG_FILE"
}

cmd_errors() {
    if [[ ! -f "$LOG_FILE" ]]; then
        echo -e "${YELLOW}No log file yet.${NC}"
        return 0
    fi
    echo -e "${CYAN}Recent errors:${NC}"
    echo "---"
    grep -E "ERROR|Exception|Traceback|BadRequest|failed" "$LOG_FILE" | tail -30 || echo -e "${GREEN}No errors found${NC}"
}

cmd_spend() {
    "$VENV" -c "
import asyncio, sys
sys.path.insert(0, '$PROJECT_DIR')
from db.connection import db

async def report():
    await db.init()

    # Today's total
    total = await db.fetchval(
        'SELECT COALESCE(SUM(cost_usd), 0) FROM token_usage_log WHERE date = CURRENT_DATE'
    )
    limit_row = 5.0  # default

    print(f'Today: \${float(total):.4f} / \${limit_row:.2f}')
    print()

    # Breakdown
    rows = await db.fetch('''
        SELECT command, COUNT(*) as calls,
               SUM(input_tokens) as inp, SUM(output_tokens) as outp,
               SUM(cost_usd) as cost
        FROM token_usage_log WHERE date = CURRENT_DATE
        GROUP BY command ORDER BY cost DESC
    ''')
    if rows:
        print(f'{\"Command\":<12} {\"Calls\":>6} {\"Input\":>10} {\"Output\":>10} {\"Cost\":>10}')
        print('-' * 52)
        for r in rows:
            print(f'{r[\"command\"]:<12} {r[\"calls\"]:>6} {int(r[\"inp\"]):>10,} {int(r[\"outp\"]):>10,} \${float(r[\"cost\"]):>9.4f}')
    else:
        print('No AI calls today.')

    # Last 7 days
    history = await db.fetch('''
        SELECT date, COUNT(*) as calls, SUM(cost_usd) as cost
        FROM token_usage_log
        GROUP BY date ORDER BY date DESC LIMIT 7
    ''')
    if history:
        print()
        print('Last 7 days:')
        for r in history:
            print(f'  {r[\"date\"]}  {r[\"calls\"]:>4} calls  \${float(r[\"cost\"]):.4f}')

    await db.close()

asyncio.run(report())
"
}

cmd_health() {
    echo -e "${CYAN}=== Health Check ===${NC}"
    echo ""

    # 1. Bot process
    local pid
    pid=$(get_pid)
    if [[ -n "$pid" ]]; then
        echo -e "  Bot process:    ${GREEN}RUNNING (PID: $pid)${NC}"
    else
        echo -e "  Bot process:    ${RED}STOPPED${NC}"
    fi

    # 2. Database
    "$VENV" -c "
import asyncio, sys
sys.path.insert(0, '$PROJECT_DIR')
from db.connection import db

async def check():
    try:
        await db.init()
        count = await db.fetchval('SELECT COUNT(*) FROM instruments')
        bars = await db.fetchval('SELECT COUNT(*) FROM bars')
        print(f'  Database:       \033[0;32mOK ({count} instruments, {bars:,} bars)\033[0m')
        await db.close()
    except Exception as e:
        print(f'  Database:       \033[0;31mERROR: {e}\033[0m')

asyncio.run(check())
" 2>/dev/null || echo -e "  Database:       ${RED}UNREACHABLE${NC}"

    # 3. API keys
    if grep -q "ANTHROPIC_API_KEY=sk-" "$PROJECT_DIR/config/secrets.env" 2>/dev/null; then
        echo -e "  Anthropic key:  ${GREEN}SET${NC}"
    else
        echo -e "  Anthropic key:  ${YELLOW}NOT SET${NC}"
    fi

    if grep -q "POLYGON_API_KEY=" "$PROJECT_DIR/config/secrets.env" 2>/dev/null; then
        echo -e "  Polygon key:    ${GREEN}SET${NC}"
    else
        echo -e "  Polygon key:    ${YELLOW}NOT SET${NC}"
    fi

    if grep -q "TELEGRAM_BOT_TOKEN=" "$PROJECT_DIR/config/secrets.env" 2>/dev/null; then
        echo -e "  Telegram token: ${GREEN}SET${NC}"
    else
        echo -e "  Telegram token: ${RED}NOT SET${NC}"
    fi

    # 4. Log file size
    if [[ -f "$LOG_FILE" ]]; then
        local size
        size=$(du -sh "$LOG_FILE" | cut -f1)
        echo -e "  Log file:       ${CYAN}$size${NC} ($LOG_FILE)"
    else
        echo -e "  Log file:       ${YELLOW}No logs yet${NC}"
    fi

    echo ""
}

# ---- Trading bot commands ----

PAPER_LOG="$LOG_DIR/run_paper.log"
PAPER_ERR_LOG="$LOG_DIR/run_paper.err.log"
PAPER_PID="$LOG_DIR/run_paper.pid"
PAPER_LOCK="$LOG_DIR/run_paper.lock"
PAPER_STATE="$LOG_DIR/run_paper.state"
PAPER_LAUNCHER="$PROJECT_DIR/scripts/launch_run_paper_detached.py"

is_live_trade_pid() {
    local pid="${1:-}"
    [[ -n "$pid" ]] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    ps -p "$pid" -o command= 2>/dev/null | grep -q "scripts/run_paper.py"
}

get_trade_pid() {
    local pid=""

    if [[ -f "$PAPER_PID" ]]; then
        pid=$(tr -d '[:space:]' < "$PAPER_PID")
        if is_live_trade_pid "$pid"; then
            echo "$pid"
            return 0
        fi
        rm -f "$PAPER_PID"
    fi

    if [[ -f "$PAPER_LOCK" ]]; then
        pid=$(tr -d '[:space:]' < "$PAPER_LOCK")
        if is_live_trade_pid "$pid"; then
            echo "$pid" > "$PAPER_PID"
            echo "$pid"
            return 0
        fi
    fi

    pid=$(pgrep -f "/scripts/run_paper.py" 2>/dev/null | head -1 || true)
    if is_live_trade_pid "$pid"; then
        echo "$pid" > "$PAPER_PID"
        echo "$pid"
        return 0
    fi

    return 1
}

get_trade_state_status() {
    if [[ ! -f "$PAPER_STATE" ]]; then
        return 1
    fi
    "$VENV" - <<PY 2>/dev/null
import json
from pathlib import Path
path = Path("$PAPER_STATE")
try:
    data = json.loads(path.read_text())
    print(data.get("status", "unknown"))
except Exception:
    pass
PY
}

cmd_trade_start() {
    local pid=""

    # Check if already running
    if pid=$(get_trade_pid); then
        echo -e "${YELLOW}Trading bot already running (PID: $pid)${NC}"
        return 0
    fi

    # Check IBKR TWS
    if ! nc -z 127.0.0.1 7497 2>/dev/null; then
        echo -e "${RED}IBKR TWS not reachable on port 7497. Start TWS first.${NC}"
        return 1
    fi

    echo -e "${CYAN}Starting trading bot (paper mode)...${NC}"
    rotate_log "$PAPER_LOG"
    : > "$PAPER_ERR_LOG"
    rm -f "$PAPER_STATE"
    if [[ ! -f "$PAPER_LAUNCHER" ]]; then
        echo -e "${RED}Detached launcher not found: $PAPER_LAUNCHER${NC}"
        return 1
    fi
    local launcher_pid
    launcher_pid=$("$VENV" "$PAPER_LAUNCHER" "$VENV" "$PROJECT_DIR/scripts/run_paper.py" "$PAPER_LOG" "$PAPER_ERR_LOG")
    if [[ -n "$launcher_pid" ]]; then
        echo "$launcher_pid" > "$PAPER_PID"
    fi

    local started_pid=""
    local state_status=""
    for _ in {1..60}; do
        sleep 1
        if started_pid=$(get_trade_pid); then
            state_status=$(get_trade_state_status || true)
            if [[ "$state_status" == "ready" ]]; then
                break
            fi
        fi
    done

    if [[ -z "$started_pid" ]]; then
        started_pid=$(get_trade_pid || true)
    fi
    if [[ -z "$state_status" ]]; then
        state_status=$(get_trade_state_status || true)
    fi

    if [[ -n "$started_pid" && "$state_status" == "ready" ]]; then
        echo -e "${GREEN}Trading bot started (PID: $started_pid)${NC}"
        echo -e "Logs: $PAPER_LOG"
        echo ""
        echo -e "${CYAN}Monitor with:${NC}"
        echo "  ./manage.sh trade-logs    # live log tail"
        echo "  ./manage.sh trade-status  # process status"
        echo "  ./manage.sh trade-stop    # stop trading"
    elif [[ -n "$started_pid" ]]; then
        echo "$started_pid" > "$PAPER_PID"
        echo -e "${YELLOW}Trading bot is running (PID: $started_pid), but readiness is still '${state_status:-unknown}'.${NC}"
        echo -e "Logs: $PAPER_LOG"
        echo ""
        echo -e "${CYAN}Monitor with:${NC}"
        echo "  ./manage.sh trade-logs    # live log tail"
        echo "  ./manage.sh trade-status  # process status"
        echo "  ./manage.sh trade-stop    # stop trading"
    else
        rm -f "$PAPER_PID"
        echo -e "${RED}Trading bot failed to start. Check logs:${NC}"
        if [[ -f "$PAPER_STATE" ]]; then
            echo -e "${CYAN}Runtime state:${NC}"
            cat "$PAPER_STATE"
        fi
        if [[ -s "$PAPER_ERR_LOG" ]]; then
            echo -e "${CYAN}stderr:${NC}"
            tail -20 "$PAPER_ERR_LOG"
        fi
        tail -20 "$PAPER_LOG"
        return 1
    fi
}

cmd_trade_stop() {
    local pid=""
    if ! pid=$(get_trade_pid); then
        echo -e "${YELLOW}Trading bot is not running${NC}"
        return 0
    fi

    echo -e "${CYAN}Stopping trading bot (PID: $pid)...${NC}"
    kill "$pid" 2>/dev/null || true

    for i in {1..10}; do
        if ! kill -0 "$pid" 2>/dev/null; then
            break
        fi
        sleep 1
    done

    if kill -0 "$pid" 2>/dev/null; then
        echo -e "${YELLOW}Force killing...${NC}"
        kill -9 "$pid" 2>/dev/null || true
    fi

    rm -f "$PAPER_PID"
    rm -f "$PAPER_STATE"
    echo -e "${GREEN}Trading bot stopped${NC}"
}

cmd_trade_restart() {
    cmd_trade_stop
    sleep 2
    cmd_trade_start
}

cmd_trade_status() {
    local pid=""
    pid=$(get_trade_pid || true)

    echo -e "${CYAN}=== Trading Bot Status ===${NC}"
    echo ""

    if [[ -n "$pid" ]]; then
        echo -e "  Process:   ${GREEN}RUNNING (PID: $pid)${NC}"
        ps -p "$pid" -o pid,%cpu,%mem,etime 2>/dev/null | tail -1 | sed 's/^/  /'
    else
        echo -e "  Process:   ${RED}STOPPED${NC}"
    fi

    # IBKR connection
    if nc -z 127.0.0.1 7497 2>/dev/null; then
        echo -e "  IBKR TWS:  ${GREEN}REACHABLE${NC}"
    else
        echo -e "  IBKR TWS:  ${RED}UNREACHABLE${NC}"
    fi

    # Market status
    "$VENV" -c "
import sys; sys.path.insert(0, '$PROJECT_DIR')
from core.clock import market_clock
print(f'  Market:    {\"OPEN\" if market_clock.is_market_open() else \"CLOSED\"} (next: {market_clock.next_market_open().strftime(\"%H:%M ET\")})')
print(f'  Tradeable: {\"YES\" if market_clock.is_tradeable() else \"NO\"}')
" 2>/dev/null || true

    local state_status=""
    state_status=$(get_trade_state_status || true)
    if [[ -n "$state_status" ]]; then
        echo -e "  State:     ${state_status}"
    fi

    # Last log lines
    if [[ -f "$PAPER_LOG" ]]; then
        echo ""
        echo -e "${CYAN}Last 5 log lines:${NC}"
        tail -5 "$PAPER_LOG" | sed 's/^/  /'
    fi
    echo ""
}

cmd_trade_logs() {
    if [[ ! -f "$PAPER_LOG" ]]; then
        echo -e "${YELLOW}No trading log file yet. Start with: ./manage.sh trade-start${NC}"
        return 0
    fi
    echo -e "${CYAN}Tailing $PAPER_LOG (Ctrl+C to stop)${NC}"
    echo "---"
    tail -f "$PAPER_LOG"
}

cmd_trade_errors() {
    if [[ ! -f "$PAPER_LOG" ]]; then
        echo -e "${YELLOW}No trading log file yet.${NC}"
        return 0
    fi
    echo -e "${CYAN}Recent trading errors:${NC}"
    echo "---"
    grep -E "ERROR|Exception|Traceback|CRITICAL|failed" "$PAPER_LOG" | tail -30 || echo -e "${GREEN}No errors found${NC}"
}

# ---- Scheduler commands ----

SCHEDULER_INSTALL="$PROJECT_DIR/scripts/install_scheduler.sh"
SCHEDULER_LOG="$LOG_DIR/scheduler.log"

cmd_scheduler_install()   { bash "$SCHEDULER_INSTALL" install; }
cmd_scheduler_uninstall() { bash "$SCHEDULER_INSTALL" uninstall; }
cmd_scheduler_status()    { bash "$SCHEDULER_INSTALL" status; }

cmd_scheduler_logs() {
    if [[ ! -f "$SCHEDULER_LOG" ]]; then
        echo -e "${YELLOW}No scheduler log file yet.${NC}"
        return 0
    fi
    echo -e "${CYAN}Tailing $SCHEDULER_LOG (Ctrl+C to stop)${NC}"
    echo "---"
    tail -f "$SCHEDULER_LOG"
}

cmd_scheduler_run() { bash "$SCHEDULER_INSTALL" run-now; }

# ---- Main ----
case "${1:-}" in
    start)               cmd_start   ;;
    stop)                cmd_stop    ;;
    restart)             cmd_restart ;;
    status)              cmd_status  ;;
    logs)                cmd_logs    ;;
    errors)              cmd_errors  ;;
    spend)               cmd_spend   ;;
    health)              cmd_health  ;;
    trade-start)         cmd_trade_start   ;;
    trade-stop)          cmd_trade_stop    ;;
    trade-restart)       cmd_trade_restart ;;
    trade-status)        cmd_trade_status  ;;
    trade-logs)          cmd_trade_logs    ;;
    trade-errors)        cmd_trade_errors  ;;
    scheduler-install)   cmd_scheduler_install   ;;
    scheduler-uninstall) cmd_scheduler_uninstall ;;
    scheduler-status)    cmd_scheduler_status    ;;
    scheduler-logs)      cmd_scheduler_logs      ;;
    scheduler-run)       cmd_scheduler_run       ;;
    *)                   usage       ;;
esac
