#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for brew_bin in /opt/homebrew/bin /usr/local/bin; do
  if [ -d "$brew_bin" ] && [[ ":$PATH:" != *":$brew_bin:"* ]]; then
    export PATH="$brew_bin:$PATH"
  fi
done

PYTHON="$SCRIPT_DIR/.local/runtime/hermes-agent/venv/bin/python"
if [ ! -x "$PYTHON" ]; then
  echo "Say onboarding in your coding agent or run ./onboard.sh first." >&2
  exit 1
fi
exec "$PYTHON" "$SCRIPT_DIR/runtime/manage.py" start
