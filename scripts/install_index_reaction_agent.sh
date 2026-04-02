#!/bin/bash
# install_index_reaction_agent.sh — Install/uninstall the standalone index reaction runtime as a macOS LaunchAgent
set -e

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PLIST_NAME="com.tradingbot.indexreaction"
PLIST_SRC="$PROJECT_DIR/$PLIST_NAME.plist"
PLIST_DEST="$HOME/Library/LaunchAgents/$PLIST_NAME.plist"
LOG_DIR="$PROJECT_DIR/logs"
WRAPPER_SRC="$PROJECT_DIR/scripts/run_index_reaction_launchd.sh"

GREEN='\033[0;32m'
RED='\033[0;31m'
CYAN='\033[0;36m'
NC='\033[0m'

usage() {
    echo "Usage: $0 {install|uninstall|status|run-now}"
    exit 1
}

install() {
    echo -e "${CYAN}Installing index reaction launch agent...${NC}"
    mkdir -p "$LOG_DIR"

    if [ ! -f "$PLIST_SRC" ]; then
        echo -e "${RED}Error: $PLIST_SRC not found${NC}"
        exit 1
    fi
    if [ ! -f "$WRAPPER_SRC" ]; then
        echo -e "${RED}Error: $WRAPPER_SRC not found${NC}"
        exit 1
    fi
    chmod +x "$WRAPPER_SRC"

    cp "$PLIST_SRC" "$PLIST_DEST"
    launchctl bootout "gui/$(id -u)" "$PLIST_DEST" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST_DEST"
    launchctl enable "gui/$(id -u)/$PLIST_NAME"
    launchctl kickstart -k "gui/$(id -u)/$PLIST_NAME"

    if launchctl list | grep -Fq "$PLIST_NAME"; then
        echo -e "${GREEN}Index reaction agent installed${NC}"
        echo "Logs: $LOG_DIR/index_reaction.log"
    else
        echo -e "${RED}Failed to load $PLIST_NAME${NC}"
        exit 1
    fi
}

uninstall() {
    echo -e "${CYAN}Uninstalling index reaction launch agent...${NC}"
    if launchctl list | grep -Fq "$PLIST_NAME"; then
        launchctl bootout "gui/$(id -u)" "$PLIST_DEST" 2>/dev/null || true
    fi
    [ -f "$PLIST_DEST" ] && rm "$PLIST_DEST"
    echo -e "${GREEN}Index reaction agent uninstalled${NC}"
}

status() {
    echo -e "${CYAN}Index Reaction Agent Status:${NC}"
    if launchctl list | grep -Fq "$PLIST_NAME"; then
        echo -e "  Loaded: ${GREEN}YES${NC}"
        launchctl list "$PLIST_NAME" 2>/dev/null || true
    else
        echo -e "  Loaded: ${RED}NO${NC}"
    fi
    if pgrep -f "scripts/run_index_reaction.py" > /dev/null 2>&1; then
        PID=$(pgrep -f "scripts/run_index_reaction.py")
        echo -e "  Running: ${GREEN}YES (PID: $PID)${NC}"
    else
        echo -e "  Running: ${RED}NO${NC}"
    fi
}

run_now() {
    echo -e "${CYAN}Running index reaction runtime once...${NC}"
    mkdir -p "$LOG_DIR"
    cd "$PROJECT_DIR"
    .venv/bin/python scripts/run_index_reaction.py --once --dry-run
}

case "${1:-}" in
    install)    install ;;
    uninstall)  uninstall ;;
    status)     status ;;
    run-now)    run_now ;;
    *)          usage ;;
esac
