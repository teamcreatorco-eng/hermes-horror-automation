# Onboarding checklist

This release supports native Windows and macOS. Keep credentials in `.env` and browser logins in `.local/chrome-profile` (plus optional `.local/chrome-profile-2` for dual-account 2x Vibes speed). Never echo secret values or commit `.env` or `.local/`.

Runtime Python path (`<VENV_PY>` below):
- **Windows:** `.\.local\runtime\hermes-agent\venv\Scripts\python.exe`
- **macOS:** `./.local/runtime/hermes-agent/venv/bin/python`

## Brand-new PC? (Never used Git or GitHub before)

You do **not** need a GitHub account or pre-installed `git` / `python` to start:
- **In Antigravity on an empty PC**, paste this instead of a bare repo URL so it never pauses asking `1/2/3`:
  `If Git, Python, or FFmpeg is missing on this PC, install Git automatically via winget (or download the GitHub zip / PortableGit without asking me), clone https://github.com/teamcreatorco-eng/hermes-horror-automation.git publicly via HTTPS, and immediately onboard me.`
- **Or run 1 command** in Windows PowerShell: `irm https://raw.githubusercontent.com/teamcreatorco-eng/hermes-horror-automation/main/bootstrap.ps1 | iex`
  (or macOS Terminal: `curl -fsSL https://raw.githubusercontent.com/teamcreatorco-eng/hermes-horror-automation/main/bootstrap.sh | bash`).
- **Or click Code -> Download ZIP** on GitHub, unzip the folder, open it in Antigravity, and say **`onboard`** (`onboard.ps1 -OpenEnv` / `onboard.sh --open-env` installs Git, FFmpeg, Python, Chrome, Hermes, Playwright, and opens `.env` automatically).

## Fast Codex / Student setup

After cloning (or extracting the ZIP), open Antigravity (or Codex / Claude Code) in the repository folder and send **`onboard`**. The coding agent handles all setup automatically and gives you only the exact browser/Telegram login steps needed:

1. **Automatic tool install & `.env` open on the right side:** Your agent ensures Git, Python 3.12, FFmpeg/FFprobe, and `.env` are ready first (`onboard.ps1 -OpenEnv` / `onboard.sh --open-env` on a PC without Python yet, or `setup/onboard.py open-env` when Python is already installed). Just paste at the top of `.env` and save (`Ctrl+S` on Windows / `Cmd+S` on macOS):
   - **`NVIDIA_API_KEY`** (plus optional `GEMINI_API_KEY` vision fallback)
   - **`TELEGRAM_BOT_TOKEN`** (from `@BotFather`) + your numeric **Allow User ID (`TELEGRAM_ALLOWED_USERS`)** — or leave blank to auto-bind via `setup/onboard.py pair` — and tap **Start** once in your bot chat (`Telegram access`).
   - Also reply with your optional **5–6 second intro video (with audio)** path and/or **channel logo PNG/JPG/WebP** path, or say **`skip`** for either/both.
2. **Automatic installation (`./onboard.ps1` on Windows or `./onboard.sh` on macOS):** Your agent runs `powershell -NoProfile -ExecutionPolicy Bypass -File .\onboard.ps1` (Windows) or `./onboard.sh` (macOS). It automatically downloads and installs every required prerequisite if missing — Git (with MSYS Bash on Windows; Homebrew + Git on macOS), FFmpeg & FFprobe (including automatic portable downloads into `.local/tools/` if WinGet is absent), Python 3.11–3.13 (prefers 3.12), Google Chrome (best-effort) + Playwright Chromium fallback, pinned Hermes runtime in `.local/runtime/hermes-agent`, and Python dependencies (`playwright`, `psutil`, `httpx`, `certifi`, `requests`, `pillow`, `pyyaml`, `python-telegram-bot`, plus `pywin32` on Windows) — configures `.local/hermes-home` (NVIDIA model + OS TLS trust + Git Bash on Windows + quiet Telegram + synced `TELEGRAM_ALLOWED_USERS` / `TELEGRAM_HOME_CHANNEL`), initializes `.local/config.json`, creates `.local/chrome-profile`, and adds **`Start Hermes Agent`** to your Desktop (`Start Hermes Agent.lnk` on Windows / `Start Hermes Agent.command` on macOS).
3. **Optional 5–6s intro & channel logo (both skippable):** If you provided file paths in step 1, your agent runs:
   - `<VENV_PY> studio.py intro --file "PATH_TO_INTRO.mp4"`
   - `<VENV_PY> studio.py logo --file "PATH_TO_LOGO.png"`
   (Any skipped option keeps `--skip-intro` / `--skip-logo`; you can add, change, or skip either anytime later.)
4. **Telegram owner binding & access check:**
   - If you already gave your Allow User ID (`TELEGRAM_ALLOWED_USERS`), open your bot in Telegram, tap **Start** once, and run (or let your agent run):
     - Windows: `cd /d "<REPO_PATH>" && .\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py check-telegram`
     - macOS: `cd "<REPO_PATH>" && ./.local/runtime/hermes-agent/venv/bin/python setup/onboard.py check-telegram`
   - If you don't know your numeric user ID, run `<VENV_PY> setup/onboard.py pair` and tap **Start** on the printed `https://t.me/...` link.
5. **Automatically opens BOTH Chrome accounts for login:**
   Your agent opens both Chrome profiles side-by-side automatically via:
   `<VENV_PY> studio.py login --detach`
   *(Defaults to `--count 2`; pass `--count 1 --detach` only on low-RAM laptops, or if an agent sandbox hides browser windows, run that same command inside your own Windows or macOS Terminal.)*
   Sign into **ChatGPT** (`https://chatgpt.com/`), **Google Flow** (`https://flow.google.com/`), **Vibes** (`https://vibes.ai/`), and **Google AI Studio** (`https://aistudio.google.com/generate-speech`) or **ElevenLabs** (`https://elevenlabs.io/app/`) in Browser 1, and your 2nd Vibes account in Browser 2.
6. **Reply `done` to finish everything:**
   Reply **`done`** once you've logged into both accounts. Your agent runs:
   - `<VENV_PY> studio.py login --finish` (gracefully closes open login Chrome windows so cookies save cleanly and records `.local/config.json`)
   - `<VENV_PY> runtime/manage.py configure`
   - `<VENV_PY> setup/onboard.py check-telegram`
   - `<VENV_PY> studio.py doctor`
7. **Start Hermes visibly:**
   Double-click **`Start Hermes Agent`** on your Desktop (or run `./start.ps1` in PowerShell on Windows / `./start.sh` in Terminal on macOS — never inside a hidden agent shell so Chrome opens visibly on screen during `flow`, `vibes`, and `tts`). Message your Telegram bot **`start automation`**.
