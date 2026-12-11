#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

CHECK_ONLY=0
RUN_LOGIN=0
for arg in "$@"; do
  case "$arg" in
    --check-only|-CheckOnly) CHECK_ONLY=1 ;;
    --login|-Login) RUN_LOGIN=1 ;;
    *)
      echo "Unknown option: $arg (expected --check-only or --login)" >&2
      exit 2
      ;;
  esac
done

for brew_bin in /opt/homebrew/bin /usr/local/bin; do
  if [ -d "$brew_bin" ] && [[ ":$PATH:" != *":$brew_bin:"* ]]; then
    export PATH="$brew_bin:$PATH"
  fi
done

ensure_tool() {
  local cmd="$1"
  local brew_pkg="$2"
  if command -v "$cmd" >/dev/null 2>&1; then
    return 0
  fi
  if [ "$CHECK_ONLY" -eq 1 ]; then
    echo "Missing $cmd. Run ./onboard.sh without --check-only to install it." >&2
    exit 1
  fi
  if [ "$(uname -s)" = "Darwin" ] && command -v brew >/dev/null 2>&1; then
    brew install "$brew_pkg"
  else
    echo "Install $cmd (e.g. 'brew install $brew_pkg' on macOS), then rerun ./onboard.sh." >&2
    exit 1
  fi
  command -v "$cmd" >/dev/null 2>&1 || {
    echo "The $cmd installer did not finish cleanly on PATH. Complete installation, then rerun ./onboard.sh." >&2
    exit 1
  }
}

ensure_tool git git
ensure_tool ffmpeg ffmpeg
ensure_tool ffprobe ffmpeg

find_supported_python() {
  local candidates=(
    python3.12 python3.11 python3.13 python3
    /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 /opt/homebrew/bin/python3.13
    /usr/local/bin/python3.12 /usr/local/bin/python3.11 /usr/local/bin/python3.13
    /Library/Frameworks/Python.framework/Versions/3.12/bin/python3
    /Library/Frameworks/Python.framework/Versions/3.11/bin/python3
    /Library/Frameworks/Python.framework/Versions/3.13/bin/python3
  )
  local cand exe
  for cand in "${candidates[@]}"; do
    if command -v "$cand" >/dev/null 2>&1; then
      exe="$(command -v "$cand")"
    elif [ -x "$cand" ]; then
      exe="$cand"
    else
      continue
    fi
    if "$exe" -c 'import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)' >/dev/null 2>&1; then
      echo "$exe"
      return 0
    fi
  done
  return 1
}

PYTHON_PATH=""
if PYTHON_PATH="$(find_supported_python)"; then
  :
else
  if [ "$CHECK_ONLY" -eq 1 ]; then
    echo "Python 3.11-3.13 is required." >&2
    exit 1
  fi
  if [ "$(uname -s)" = "Darwin" ] && command -v brew >/dev/null 2>&1; then
    brew install python@3.12
    for py_dir in /opt/homebrew/opt/python@3.12/bin /usr/local/opt/python@3.12/bin /opt/homebrew/bin /usr/local/bin; do
      if [ -d "$py_dir" ] && [[ ":$PATH:" != *":$py_dir:"* ]]; then
        export PATH="$py_dir:$PATH"
      fi
    done
    PYTHON_PATH="$(find_supported_python)" || true
  fi
  if [ -z "$PYTHON_PATH" ]; then
    echo "Install Python 3.11-3.13 (e.g. 'brew install python@3.12' on macOS), then rerun ./onboard.sh." >&2
    exit 1
  fi
fi

if [ ! -f .env ] && [ -f .env.example ]; then
  cp .env.example .env
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
  "$PYTHON_PATH" "$SCRIPT_DIR/setup/onboard.py" check
else
  "$PYTHON_PATH" "$SCRIPT_DIR/setup/onboard.py" install
  if [ "$RUN_LOGIN" -eq 1 ]; then
    VENV_PYTHON="$SCRIPT_DIR/.local/runtime/hermes-agent/venv/bin/python"
    "$VENV_PYTHON" "$SCRIPT_DIR/studio.py" login
  fi
fi
