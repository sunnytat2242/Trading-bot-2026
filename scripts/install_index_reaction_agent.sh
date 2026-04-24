#!/bin/bash
# install_index_reaction_agent.sh — Migrate index reaction supervision to the scheduler LaunchAgent
set -e

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LEGACY_PLIST_NAMES=(
  "com.tradingbot.indexreaction"
  "com.tradingbot.indexreaction.runtime"
)
SCHEDULER_PLIST_NAME="com.tradingbot.scheduler"
SCHEDULER_PLIST_DEST="$HOME/Library/LaunchAgents/$SCHEDULER_PLIST_NAME.plist"
LOG_DIR="$PROJECT_DIR/logs"
SCHEDULER_INSTALL="$PROJECT_DIR/scripts/install_scheduler.sh"

GREEN='\033[0;32m'
RED='\033[0;31m'
CYAN='\033[0;36m'
YELLOW='\033[1;33m'
NC='\033[0m'

usage() {
    echo "Usage: $0 {install|uninstall|status|run-now}"
    exit 1
}

unload_legacy_agents() {
    local uid
    uid="$(id -u)"
    for name in "${LEGACY_PLIST_NAMES[@]}"; do
        local dest="$HOME/Library/LaunchAgents/$name.plist"
        launchctl bootout "gui/$uid" "$dest" 2>/dev/null || true
        launchctl disable "gui/$uid/$name" 2>/dev/null || true
        rm -f "$dest"
    done
}

install() {
    echo -e "${CYAN}Configuring index reaction supervision via scheduler launch agent...${NC}"
    mkdir -p "$LOG_DIR"
    unload_legacy_agents
    bash "$SCHEDULER_INSTALL" install
    launchctl kickstart -k "gui/$(id -u)/$SCHEDULER_PLIST_NAME"
    echo -e "${GREEN}Index reaction will now be supervised by the scheduler launch agent${NC}"
    echo "Scheduler plist: $SCHEDULER_PLIST_DEST"
    echo "Logs:           $LOG_DIR/index_reaction.log"
}

uninstall() {
    echo -e "${CYAN}Removing legacy index reaction launch agents...${NC}"
    unload_legacy_agents
    echo -e "${GREEN}Legacy index reaction launch agents removed${NC}"
}

status() {
    echo -e "${CYAN}Index Reaction Supervision Status:${NC}"
    if launchctl list | grep -Fq "$SCHEDULER_PLIST_NAME"; then
        echo -e "  Scheduler agent loaded: ${GREEN}YES${NC}"
    else
        echo -e "  Scheduler agent loaded: ${RED}NO${NC}"
    fi
    if pgrep -f "scripts/run_index_reaction.py" > /dev/null 2>&1; then
        PID=$(pgrep -f "scripts/run_index_reaction.py")
        echo -e "  Index reaction running: ${GREEN}YES (PID: $PID)${NC}"
    else
        echo -e "  Index reaction running: ${RED}NO${NC}"
    fi
    for name in "${LEGACY_PLIST_NAMES[@]}"; do
        if launchctl list | grep -Fq "$name"; then
            echo -e "  Legacy agent $name: ${YELLOW}STILL LOADED${NC}"
        fi
    done
}

run_now() {
    echo -e "${CYAN}Running index reaction runtime once via scheduler-compatible command...${NC}"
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
