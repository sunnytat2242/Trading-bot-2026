#!/bin/bash
# install_scheduler.sh — Install/uninstall the trading bot scheduler as a macOS LaunchAgent
set -e

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PLIST_NAME="com.tradingbot.scheduler"
PLIST_SRC="$PROJECT_DIR/$PLIST_NAME.plist"
PLIST_DEST="$HOME/Library/LaunchAgents/$PLIST_NAME.plist"
LOG_DIR="$PROJECT_DIR/logs"

GREEN='\033[0;32m'
RED='\033[0;31m'
CYAN='\033[0;36m'
NC='\033[0m'

usage() {
    echo "Usage: $0 {install|uninstall|status|run-now}"
    echo ""
    echo "  install    — Copy plist to LaunchAgents and load it"
    echo "  uninstall  — Unload and remove the plist"
    echo "  status     — Show scheduler status"
    echo "  run-now    — Manually trigger the scheduler (for testing)"
    exit 1
}

install() {
    echo -e "${CYAN}Installing trading bot scheduler...${NC}"

    # Ensure logs directory exists
    mkdir -p "$LOG_DIR"

    # Check plist source exists
    if [ ! -f "$PLIST_SRC" ]; then
        echo -e "${RED}Error: $PLIST_SRC not found${NC}"
        exit 1
    fi

    # Unload if already loaded
    launchctl list | grep -q "$PLIST_NAME" && launchctl unload "$PLIST_DEST" 2>/dev/null || true

    # Copy plist
    cp "$PLIST_SRC" "$PLIST_DEST"
    echo "  Copied plist to $PLIST_DEST"

    # Load
    launchctl load "$PLIST_DEST"
    echo "  Loaded into launchd"

    # Verify
    if launchctl list | grep -q "$PLIST_NAME"; then
        echo -e "${GREEN}Scheduler installed and loaded successfully${NC}"
        echo ""
        echo "Schedule: Weekdays at 7:45 AM local time"
        echo "Logs:     $LOG_DIR/scheduler.log"
        echo ""
        echo "Test with: $0 run-now"
    else
        echo -e "${RED}Failed to load scheduler${NC}"
        exit 1
    fi
}

uninstall() {
    echo -e "${CYAN}Uninstalling trading bot scheduler...${NC}"

    if launchctl list | grep -q "$PLIST_NAME"; then
        launchctl unload "$PLIST_DEST"
        echo "  Unloaded from launchd"
    fi

    if [ -f "$PLIST_DEST" ]; then
        rm "$PLIST_DEST"
        echo "  Removed $PLIST_DEST"
    fi

    echo -e "${GREEN}Scheduler uninstalled${NC}"
}

status() {
    echo -e "${CYAN}Scheduler Status:${NC}"
    echo ""

    if launchctl list | grep -q "$PLIST_NAME"; then
        echo -e "  Loaded: ${GREEN}YES${NC}"
        launchctl list "$PLIST_NAME" 2>/dev/null || true
    else
        echo -e "  Loaded: ${RED}NO${NC}"
    fi

    echo ""

    # Check if scheduler process is running
    if pgrep -f "scripts/scheduler.py" > /dev/null 2>&1; then
        PID=$(pgrep -f "scripts/scheduler.py")
        echo -e "  Running: ${GREEN}YES (PID: $PID)${NC}"
    else
        echo -e "  Running: ${RED}NO${NC}"
    fi

    echo ""

    # Show last log lines
    if [ -f "$LOG_DIR/scheduler.log" ]; then
        echo "  Last 5 log lines:"
        tail -5 "$LOG_DIR/scheduler.log" | sed 's/^/    /'
    fi
}

run_now() {
    echo -e "${CYAN}Manually triggering scheduler...${NC}"
    mkdir -p "$LOG_DIR"

    if pgrep -f "scripts/scheduler.py" > /dev/null 2>&1; then
        echo -e "${RED}Scheduler is already running${NC}"
        exit 1
    fi

    echo "Running: python scripts/scheduler.py"
    echo "Logs: $LOG_DIR/scheduler.log"
    echo ""
    cd "$PROJECT_DIR"
    .venv/bin/python scripts/scheduler.py
}

case "${1:-}" in
    install)    install ;;
    uninstall)  uninstall ;;
    status)     status ;;
    run-now)    run_now ;;
    *)          usage ;;
esac
