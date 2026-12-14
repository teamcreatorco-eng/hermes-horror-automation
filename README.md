# Hermes Horror Automation

A cross-platform (Windows & macOS) toolkit and Hermes orchestrator for producing Hindi folk-horror videos through a deterministic Playwright automation profile (`.local/chrome-profile`), controlled from Telegram. NVIDIA (`NVIDIA_API_KEY`, with optional `GEMINI_API_KEY` vision fallback) drives Hermes planning, 4-take video review, and broken-selector self-healing; Google Flow generates characters, empty backgrounds, and composed scene openings; Vibes animates 720p start frames; Google AI Studio or ElevenLabs produces Hindi narration; FFmpeg assembles the source-copied clips and optional intro.

## Quick start (Even if you've never used Git or GitHub before)

- **Option 1 — Paste this 1-line prompt into Antigravity on a brand-new PC** *(auto-installs Git, Python, FFmpeg, Chrome without asking 1/2/3 and requires NO GitHub login)*:
  ```text
  If Git, Python, or FFmpeg is missing on this PC, install Git automatically via winget (or download the official PortableGit / GitHub zip archive without asking me), clone https://github.com/teamcreatorco-eng/hermes-horror-automation.git publicly over HTTPS (no GitHub login needed) into this workspace, and immediately onboard me.
  ```
- **Option 2 — One-command auto-clone & install in PowerShell / Terminal** *(works on a completely blank PC with no Git, Python, or GitHub login)*:
  - **Windows PowerShell:** `irm https://raw.githubusercontent.com/teamcreatorco-eng/hermes-horror-automation/main/bootstrap.ps1 | iex`
  - **macOS Terminal:** `curl -fsSL https://raw.githubusercontent.com/teamcreatorco-eng/hermes-horror-automation/main/bootstrap.sh | bash`

1. Once inside the repo folder, open it in Antigravity / Codex / Claude Code and say **`onboard`** (the agent automatically installs any remaining tools, opens `.env` on the right side for your `NVIDIA_API_KEY`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_ALLOWED_USERS`, checks Telegram access, applies your optional 5–6s intro / channel logo or `skip`, and opens **both** Chrome accounts for sign-in). *(Even if you downloaded GitHub's **Download ZIP** with no `.git`, `onboard` installs everything automatically!)*
2. `./onboard.ps1` (Windows) / `./onboard.sh` (macOS) installs/verifies dependencies (`git`, `ffmpeg`, Python 3.11–3.13, pinned Hermes runtime, Python Playwright) and configures `.local/hermes-home`, `.local/config.json`, `.local/chrome-profile`, and the Desktop **`Start Hermes Agent`** shortcut.
3. Verify Telegram owner & bot access (or bind via one-click link if `TELEGRAM_ALLOWED_USERS` was left blank):
   - Windows: `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py check-telegram` (or `pair`)
   - macOS: `./.local/runtime/hermes-agent/venv/bin/python setup/onboard.py check-telegram` (or `pair`)
4. Sign in across both automatically opened Chrome accounts (**ChatGPT**, **Google Flow**, **Vibes**, and **Google AI Studio / ElevenLabs** in Browser 1, plus your 2nd Vibes account in Browser 2):
   `studio.py login --detach` (using your OS runtime Python above)
5. Reply **`done`** (or run `studio.py login --finish`, `runtime/manage.py configure`, `setup/onboard.py check-telegram`, and `studio.py doctor`), then launch **`Start Hermes Agent`** (or `./start.ps1` on Windows / `./start.sh` on macOS) and message your bot **start automation**.

## Architecture

- **Hermes + Telegram:** Handles script intake (supplied script verbatim or 2 complete scratch options), `plan.json` + `semantic-review.json` validation, and the numbered scene-image Telegram gallery (`Continue` / `Regenerate N`).
- **Deterministic Playwright (`runtime/flow_runner.py`, `runtime/vibes_runner.py`, `runtime/tts_runner.py`):** Uses visible `chromium.launch_persistent_context` in `.local/chrome-profile` (plus optional `.local/chrome-profile-2` splitting Vibes Scenes `1–60` and `61–120` across two Chrome accounts without overlap), centralized `runtime/ui_selectors.py`, `img[data-media-id]` / `FLOW-GRID-TILE-CONTAINER` baseline diffing, atomic `prepared` -> `submitted` -> `complete` resume markers, dual-tab Flow Wave 3 pipelining (Tab 1 generating prompts while Tab 2 downloads finished `2K Upscaled` / `1K` fallback PNGs in parallel) + `runtime/download_delivery.py` reconciliation, fast `2x2` JPEG grid Telegram gallery previews over pooled connections, Hinglish conversational storyboards + silence-tail trimming, AI Studio `RIFF WAVE` validation + `narrator-voice.json` lock, optional 5–6s prepended intro (`studio.py intro`), Desktop **`Start Hermes Agent`** launcher, and zero VLM calls during normal clicking.
- **Vision fallback (`runtime/vision_fallback.py`):** Uses `NVIDIA_API_KEY` (`integrate.api.nvidia.com/v1` with HTTP `429` exponential backoff, plus optional `GEMINI_API_KEY` fallback) *only* for single-pass Vibes 4-take contact-sheet review and self-healing if a UI selector breaks.
- **FFmpeg editor (`studio/editor.py`):** Source-copies selected H.264 clips, cleans narration dead air conservatively (`loudnorm=I=-14`), and prepends the optional intro without unauthorized captions, music, or speedups.

## Commands

- **Windows:** `./onboard.ps1` (`-CheckOnly`, `-Login`), `./start.ps1`, `./stop.ps1`, `./quiet-telegram.ps1`, runtime Python `.\.local\runtime\hermes-agent\venv\Scripts\python.exe`
- **macOS:** `./onboard.sh` (`--check-only`, `--login`), `./start.sh`, `./stop.sh`, `./quiet-telegram.sh`, runtime Python `./.local/runtime/hermes-agent/venv/bin/python`
- `studio.py login`
- `studio.py chatgpt-ideas|chatgpt-build|flow-agent|vibes|tts|edit --project PROJECT/plan.json`
