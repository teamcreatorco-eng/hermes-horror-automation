# Onboarding checklist

This release is native Windows. Keep credentials in `.env` and browser logins in `.local/chrome-profile` (plus optional `.local/chrome-profile-2` for dual-account 2x Vibes speed). Never echo secret values or commit `.env` or `.local/`.

## Fast Codex / Student setup

After cloning the repo, open Codex (or Antigravity / Claude Code) in the repository folder and send **`onboarding`**. Codex handles automated setup end-to-end and gives you only the exact human login/pairing steps needed:

1. **One upfront prompt:** Provide your `NVIDIA_API_KEY` and `TELEGRAM_BOT_TOKEN` (from `@BotFather`, plus optional `GEMINI_API_KEY`) — or put them in `.env` yourself — and tell Codex either the file path to your **5–6 second intro video (with audio)** to attach at the start of every video, or **`skip`** to start videos without an intro.
2. **Automatic installation (`./onboard.ps1`):** Codex copies `.env.example` -> `.env` silently and runs `./onboard.ps1`. This ensures Git, FFmpeg/FFprobe, and Python 3.11–3.13 are installed, clones the pinned Hermes runtime into `.local/runtime/hermes-agent`, installs Python dependencies (`playwright`, `psutil`, `httpx`, `certifi`, `requests`, `pillow`, `pyyaml`, `pywin32`, `python-telegram-bot`, plus Playwright Chromium if Chrome is missing), configures `.local/hermes-home` (NVIDIA model + TLS trust + Git Bash + quiet Telegram), initializes `.local/config.json`, creates `.local/chrome-profile`, and adds **`Start Hermes Agent`** to your Desktop.
3. **Optional 5–6s intro (attached before Scene 1 on every video):** If you gave Codex a file path in step 1, it runs:
   `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py intro --file "PATH_TO_INTRO.mp4"`
   (Otherwise intro is skipped by default; you can change or add an intro anytime later with that same command.)
4. **Telegram owner pairing:** Run (or let Codex run and hand you the link):
   `cd /d "<REPO_PATH>" && .\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py pair`
   Open the printed `https://t.me/...` link in your Telegram account and tap **Start**.
5. **Choose `1` or `2` Chrome browsers & log in:**
   At the end of setup, Codex asks how many Chrome browsers you want (`1` for a single Chrome account — best for 4 GB / low-RAM PCs — or `2` on 8 GB+ RAM to open **both** Chrome windows at once so Browser 2 adds a 2nd Vibes account splitting Vibes Scenes `1–60` / `61–120` for 2x parallel speed):
   `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count 2 --detach`
   (Use `--count 1 --detach` for a single Chrome browser; or if your agent IDE hides browser windows, paste `cd /d "<REPO_PATH>" && .\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count 2 --detach` in Command Prompt / `Set-Location "<REPO_PATH>"; ...` in PowerShell.)
   Sign into **Google Flow** (`https://flow.google.com/`), **Vibes** (`https://vibes.ai/`), and **Google AI Studio** (`https://aistudio.google.com/generate-speech`) or **ElevenLabs** (`https://elevenlabs.io/app/`) in Browser 1, and your 2nd Vibes account in Browser 2.
6. **Reply `done` to finish everything:**
   Reply **`done`** once you've logged into all accounts. Codex runs:
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --finish --count 2` (gracefully closes open login Chrome windows so cookies save cleanly and records `.local/config.json`)
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe runtime\manage.py configure`
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py doctor`
7. **Start Hermes visibly:**
   Double-click **`Start Hermes Agent`** on your Desktop (or run `./start.ps1` in your own PowerShell window — never inside a hidden agent shell so Chrome opens visibly on screen during `flow` `2K` downloads, `vibes`, and `tts`). Message your Telegram bot **`start automation`**.
