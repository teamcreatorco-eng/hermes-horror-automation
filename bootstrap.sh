#!/usr/bin/env bash
set -euo pipefail

REPO_URL="https://github.com/teamcreatorco-eng/hermes-horror-automation.git"
ZIP_URL="https://github.com/teamcreatorco-eng/hermes-horror-automation/archive/refs/heads/main.zip"
REPO_NAME="hermes-horror-automation"

refresh_brew_path() {
  for brew_bin in /opt/homebrew/bin /usr/local/bin; do
    if [ -d "$brew_bin" ] && [[ ":$PATH:" != *":$brew_bin:"* ]]; then
      export PATH="$brew_bin:$PATH"
    fi
  done
}

is_git_ready() {
  local exe
  exe="$(command -v git 2>/dev/null || true)"
  if [ -z "$exe" ]; then
    return 1
  fi
  if [ "$(uname -s)" = "Darwin" ] && [ "$exe" = "/usr/bin/git" ] && ! xcode-select -p >/dev/null 2>&1; then
    return 1
  fi
  "$exe" --version </dev/null >/dev/null 2>&1
}

ensure_git_bootstrap() {
  refresh_brew_path
  if is_git_ready; then
    return 0
  fi
  if [ "$(uname -s)" = "Darwin" ]; then
    if ! command -v brew >/dev/null 2>&1; then
      echo "Installing Homebrew so Git, FFmpeg, and Python install automatically..."
      NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" || true
      refresh_brew_path
    fi
    if command -v brew >/dev/null 2>&1; then
      brew install git || true
      refresh_brew_path
    fi
  fi
  is_git_ready
}

download_zip_fallback() {
  local target_dir="$1"
  echo "Downloading public GitHub archive fallback (no GitHub login required)..."
  local tmp_root
  tmp_root="$(mktemp -d)"
  trap 'rm -rf "$tmp_root"' RETURN
  curl -fsSL "$ZIP_URL" -o "$tmp_root/repo.zip"
  unzip -q "$tmp_root/repo.zip" -d "$tmp_root/extracted"
  local inner
  inner="$(find "$tmp_root/extracted" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  [ -n "$inner" ] || { echo "Downloaded archive was empty." >&2; exit 1; }
  mkdir -p "$target_dir"
  cp -a "$inner"/. "$target_dir"/
}

BASE_DIR="$(pwd)"
if [ -f "$BASE_DIR/onboard.sh" ] && [ -f "$BASE_DIR/studio.py" ]; then
  TARGET_DIR="$BASE_DIR"
elif [ -z "$(ls -A "$BASE_DIR" 2>/dev/null | grep -Ev '^(\.vscode|\.gemini|\.antigravity|\.DS_Store)$' || true)" ]; then
  TARGET_DIR="$BASE_DIR"
else
  TARGET_DIR="$BASE_DIR/$REPO_NAME"
fi

if [ ! -f "$TARGET_DIR/onboard.sh" ] || [ ! -f "$TARGET_DIR/studio.py" ]; then
  if ensure_git_bootstrap; then
    export GIT_TERMINAL_PROMPT=0
    if [ "$TARGET_DIR" = "$BASE_DIR" ]; then
      TMP_CLONE="$(mktemp -d)"
      if git -c credential.interactive=never clone "$REPO_URL" "$TMP_CLONE" && [ -f "$TMP_CLONE/onboard.sh" ]; then
        cp -a "$TMP_CLONE"/. "$TARGET_DIR"/
        rm -rf "$TMP_CLONE"
      else
        rm -rf "$TMP_CLONE"
        download_zip_fallback "$TARGET_DIR"
      fi
    else
      if ! git -c credential.interactive=never clone "$REPO_URL" "$TARGET_DIR"; then
        download_zip_fallback "$TARGET_DIR"
      fi
    fi
  else
    download_zip_fallback "$TARGET_DIR"
  fi
fi

cd "$TARGET_DIR"
chmod +x onboard.sh start.sh stop.sh quiet-telegram.sh bootstrap.sh 2>/dev/null || true
exec ./onboard.sh --open-env
