#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

CHECK_ONLY=0
RUN_LOGIN=0
OPEN_ENV=0
for arg in "$@"; do
  case "$arg" in
    --check-only|-CheckOnly) CHECK_ONLY=1 ;;
    --login|-Login) RUN_LOGIN=1 ;;
    --open-env|-OpenEnv) OPEN_ENV=1 ;;
    *)
      echo "Unknown option: $arg (expected --check-only, --login, or --open-env)" >&2
      exit 2
      ;;
  esac
done

refresh_brew_path() {
  for brew_bin in /opt/homebrew/opt/python@3.12/bin /usr/local/opt/python@3.12/bin /opt/homebrew/bin /usr/local/bin; do
    if [ -d "$brew_bin" ] && [[ ":$PATH:" != *":$brew_bin:"* ]]; then
      export PATH="$brew_bin:$PATH"
    fi
  done
}

refresh_brew_path

ensure_homebrew() {
  refresh_brew_path
  if command -v brew >/dev/null 2>&1; then
    return 0
  fi
  if [ "$CHECK_ONLY" -eq 1 ]; then
    return 1
  fi
  if [ "$(uname -s)" != "Darwin" ]; then
    return 1
  fi
  if ! command -v curl >/dev/null 2>&1; then
    echo "curl is required to bootstrap Homebrew on macOS." >&2
    return 1
  fi
  echo "Installing Homebrew automatically so missing dependencies (git, ffmpeg, Python) can be downloaded..."
  NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" || \
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  refresh_brew_path
  command -v brew >/dev/null 2>&1
}

is_tool_ready() {
  local cmd="$1"
  local exe
  exe="$(command -v "$cmd" 2>/dev/null || true)"
  if [ -z "$exe" ]; then
    return 1
  fi
  if [ "$cmd" = "git" ]; then
    if [ "$(uname -s)" = "Darwin" ] && [ "$exe" = "/usr/bin/git" ] && ! xcode-select -p >/dev/null 2>&1; then
      return 1
    fi
    "$exe" --version </dev/null >/dev/null 2>&1
    return $?
  fi
  if [ "$cmd" = "ffmpeg" ] || [ "$cmd" = "ffprobe" ]; then
    "$exe" -version </dev/null >/dev/null 2>&1
    return $?
  fi
  return 0
}

ensure_tool() {
  local cmd="$1"
  local brew_pkg="$2"
  refresh_brew_path
  if is_tool_ready "$cmd"; then
    return 0
  fi
  if [ "$CHECK_ONLY" -eq 1 ]; then
    echo "Missing $cmd. Run ./onboard.sh without --check-only to install it." >&2
    exit 1
  fi
  if [ "$(uname -s)" = "Darwin" ]; then
    if ensure_homebrew; then
      brew install "$brew_pkg"
      refresh_brew_path
    else
      echo "Install $cmd (e.g. 'brew install $brew_pkg' on macOS), then rerun ./onboard.sh." >&2
      exit 1
    fi
  else
    echo "Install $cmd using your OS package manager, then rerun ./onboard.sh." >&2
    exit 1
  fi
  is_tool_ready "$cmd" || {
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
    /opt/homebrew/opt/python@3.12/bin/python3.12
    /usr/local/opt/python@3.12/bin/python3.12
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
    if "$exe" -c 'import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)' </dev/null >/dev/null 2>&1; then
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
  if [ "$(uname -s)" = "Darwin" ] && ensure_homebrew; then
    brew install python@3.12
    refresh_brew_path
    PYTHON_PATH="$(find_supported_python)" || true
  fi
  if [ -z "$PYTHON_PATH" ]; then
    echo "Install Python 3.11-3.13 (e.g. 'brew install python@3.12' on macOS), then rerun ./onboard.sh." >&2
    exit 1
  fi
fi

ensure_chrome_darwin() {
  if [ "$CHECK_ONLY" -eq 1 ] || [ "$(uname -s)" != "Darwin" ]; then
    return 0
  fi
  if [ -f "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" ] || \
     [ -f "$HOME/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" ] || \
     [ -f "/Applications/Chromium.app/Contents/MacOS/Chromium" ]; then
    return 0
  fi
  if command -v brew >/dev/null 2>&1; then
    brew install --cask google-chrome || true
  fi
}

ensure_chrome_darwin

if [ ! -f .env ] && [ -f .env.example ]; then
  cp .env.example .env
fi

export HERMES_ONBOARD_WRAPPED=1
export GIT_TERMINAL_PROMPT=0
if [ "$OPEN_ENV" -eq 1 ] && [ "$CHECK_ONLY" -eq 0 ]; then
  "$PYTHON_PATH" "$SCRIPT_DIR/setup/onboard.py" open-env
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
