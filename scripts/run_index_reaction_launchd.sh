#!/bin/bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LOG_DIR="$PROJECT_DIR/logs"
BOOT_LOG="$LOG_DIR/index_reaction.launchd.log"

mkdir -p "$LOG_DIR"
cd "$PROJECT_DIR"

{
  printf '[%s] launchd wrapper start pid=%s cwd=%s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$$" "$PROJECT_DIR"
  printf '[%s] env PATH=%s PYTHONPATH=%s HOME=%s XPC_SERVICE_NAME=%s\n' \
    "$(date '+%Y-%m-%d %H:%M:%S')" \
    "${PATH:-}" \
    "${PYTHONPATH:-}" \
    "${HOME:-}" \
    "${XPC_SERVICE_NAME:-}"
} >> "$BOOT_LOG"

"$PROJECT_DIR/.venv/bin/python3" "$PROJECT_DIR/scripts/run_index_reaction.py"
STATUS=$?

printf '[%s] index reaction exited status=%s\n' \
  "$(date '+%Y-%m-%d %H:%M:%S')" \
  "$STATUS" >> "$BOOT_LOG"

exit "$STATUS"
