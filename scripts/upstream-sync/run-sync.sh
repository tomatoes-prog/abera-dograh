#!/usr/bin/env bash
# Entrypoint for the Windows scheduled task (via wsl.exe). Keep stdout going to
# the state log as well as the console so Task Scheduler history is readable.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"

STATE_DIR="${SYNC_STATE_DIR:-$HOME/.local/state/abera-dograh-sync}"
mkdir -p "$STATE_DIR/logs"
LOG_FILE="$STATE_DIR/logs/run-$(date +%Y%m%d-%H%M%S).log"

cd "$REPO_ROOT" || exit 3
echo "[run-sync] inicio $(date -Is) repo=$REPO_ROOT" | tee -a "$LOG_FILE"
"$REPO_ROOT/venv/bin/python" "$SCRIPT_DIR/sync_upstream.py" "$@" 2>&1 | tee -a "$LOG_FILE"
code=${PIPESTATUS[0]}
echo "[run-sync] fin $(date -Is) exit=$code" | tee -a "$LOG_FILE"
exit "$code"
