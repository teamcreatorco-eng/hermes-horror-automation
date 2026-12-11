#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$SCRIPT_DIR/.local/runtime/hermes-agent/venv/bin/python"
if [ ! -x "$PYTHON" ]; then
  echo "Finish onboarding first. Quiet Telegram settings are automatic for new installs." >&2
  exit 1
fi
exec "$PYTHON" "$SCRIPT_DIR/runtime/quiet_telegram.py"
