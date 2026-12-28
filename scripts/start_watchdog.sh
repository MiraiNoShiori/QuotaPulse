#!/usr/bin/env bash
set -euo pipefail

INTERVAL="${1:-120}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WATCHDOG="${SCRIPT_DIR}/quota_watchdog.py"

if [[ "${1:-}" == "--once" ]]; then
  exec python3 -X utf8 "${WATCHDOG}" --once --verbose
fi

echo "[QuotaPulse] Starting standalone watchdog daemon (interval=${INTERVAL}s). Press Ctrl+C to stop."
exec python3 -X utf8 "${WATCHDOG}" --daemon --interval "${INTERVAL}" --verbose
