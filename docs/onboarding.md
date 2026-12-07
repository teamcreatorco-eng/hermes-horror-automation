# Onboarding checklist

This release is native Windows. Keep credentials in `.env` and browser logins in `.local/chrome-profile` (plus optional `.local/chrome-profile-2` for dual-account 2x Vibes speed). Never echo secret values or commit `.env` or `.local/`.

## Fast Codex / Student setup

After cloning the repo, open Codex (or Antigravity / Claude Code) in the repository folder and send **`onboard`**. The coding agent handles all setup automatically and gives you only the exact browser/Telegram login steps needed:

1. **One upfront prompt:** Provide:
   - **`NVIDIA_API_KEY`** (plus optional `GEMINI_API_KEY` vision fallback)
   - **Telegram access:** `TELEGRAM_BOT_TOKEN` (from `@BotFather`) + your numeric **Allow User ID (`TELEGRAM_ALLOWED_USERS`)** — or leave the ID blank to auto-bind via `setup/onboard.py pair` — plus tapping **Start** once in your bot chat (`Telegram access`)
   - Your optional **5–6 second intro video (with audio)** path to prepend before Scene 1, or reply **`skip`** to render without an intro.
   - Your optional **channel logo PNG/JPG/WebP** path for the bottom-right corner, or reply **`skip`** to render without a logo watermark.
   - How many Chrome browsers (`1` on low-RAM PCs, or `2` on 8 GB+ RAM for 2x parallel Vibes/Pavo speed).
2. **Automatic installation (`./onboard.ps1`):** Your agent writes `NVIDIA_API_KEY`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_ALLOWED_USERS` (if given) into `.env` silently and runs `./onboard.ps1`. This ensures Git, FFmpeg/FFprobe, and Python 3.11–3.13 are installed, clones the pinned Hermes runtime into `.local/runtime/hermes-agent`, installs Python dependencies (`playwright`, `psutil`, `httpx`, `certifi`, `requests`, `pillow`, `pyyaml`, `pywin32`, `python-telegram-bot`, plus Playwright Chromium if Chrome is missing), configures `.local/hermes-home` (NVIDIA model + TLS trust + Git Bash + quiet Telegram + synced `TELEGRAM_ALLOWED_USERS` / `TELEGRAM_HOME_CHANNEL`), initializes `.local/config.json`, creates `.local/chrome-profile`, and adds **`Start Hermes Agent`** to your Desktop.
3. **Optional 5–6s intro & channel logo (both skippable):** If you provided file paths in step 1, your agent runs:
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py intro --file "PATH_TO_INTRO.mp4"`
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py logo --file "PATH_TO_LOGO.png"`
   (Any skipped option keeps `--skip-intro` / `--skip-logo`; you can add, change, or skip either anytime later.)
4. **Telegram owner binding & access check:**
   - If you already gave your Allow User ID (`TELEGRAM_ALLOWED_USERS`), open your bot in Telegram, tap **Start** once, and run (or let your agent run):
     `cd /d "<REPO_PATH>" && .\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py check-telegram`
   - If you don't know your numeric user ID, run:
     `cd /d "<REPO_PATH>" && .\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py pair`
     and tap **Start** on the printed `https://t.me/...` link.
5. **Log into all platforms (`1` or `2` Chrome browsers):**
   Your agent opens Chrome via:
   `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count 2 --detach`
   (Use `--count 1 --detach` for a single Chrome browser; or if an agent sandbox hides browser windows, paste `cd /d "<REPO_PATH>" && .\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count 2 --detach` in Command Prompt / `Set-Location "<REPO_PATH>"; ...` in PowerShell.)
   Sign into **ChatGPT** (`https://chatgpt.com/`), **Google Flow** (`https://flow.google.com/`), **Vibes** (`https://vibes.ai/`), and **Google AI Studio** (`https://aistudio.google.com/generate-speech`) or **ElevenLabs** (`https://elevenlabs.io/app/`) — plus **Pavo AI** (`https://app.pavo-ai.work/chat`) if using Pavo — in Browser 1, and your 2nd Vibes/Pavo account in Browser 2.
6. **Reply `done` to finish everything:**
   Reply **`done`** once you've logged into all accounts. Codex runs:
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --finish --count 2` (gracefully closes open login Chrome windows so cookies save cleanly and records `.local/config.json`)
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe runtime\manage.py configure`
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py check-telegram`
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py doctor`
7. **Start Hermes visibly:**
   Double-click **`Start Hermes Agent`** on your Desktop (or run `./start.ps1` in your own PowerShell window — never inside a hidden agent shell so Chrome opens visibly on screen during `flow` `2K` downloads, `vibes`, and `tts`). Message your Telegram bot **`start automation`**.
