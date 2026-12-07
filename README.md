# Hermes Horror Automation

A Windows-native toolkit and Hermes orchestrator for producing Hindi folk-horror videos through a deterministic Playwright automation profile (`.local/chrome-profile`), controlled from Telegram. NVIDIA (`NVIDIA_API_KEY`, with optional `GEMINI_API_KEY` vision fallback) drives Hermes planning, 4-take video review, and broken-selector self-healing; Google Flow generates characters, empty backgrounds, and composed scene openings; Vibes animates 720p start frames; Google AI Studio or ElevenLabs produces Hindi narration; FFmpeg assembles the source-copied clips and optional intro.

## Quick start

1. Clone the repository, open it in Codex / Antigravity / Claude Code, and say **`onboard`** (the agent asks once for your `NVIDIA_API_KEY`, Telegram token + Allow User ID / `pair`, optional 5–6s intro + optional channel logo or `skip`, and `1` or `2` Chrome browsers, installs everything, verifies Telegram access, and opens Chrome for sign-in). *(Or manually copy `.env.example` to `.env`, fill `NVIDIA_API_KEY`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_ALLOWED_USERS`, and run `./onboard.ps1`.)*
2. `./onboard.ps1` installs/verifies dependencies (`git`, `ffmpeg`, Python 3.11–3.13, pinned Hermes runtime, Python Playwright) and configures `.local/hermes-home`, `.local/config.json`, `.local/chrome-profile`, and the Desktop **`Start Hermes Agent`** shortcut.
3. Verify Telegram owner & bot access (or bind via one-click link if `TELEGRAM_ALLOWED_USERS` was left blank):
   `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py pair`
   `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py check-telegram`
4. Sign in once across the opened Chrome browser(s) (**ChatGPT**, **Google Flow**, **Vibes**, and **Google AI Studio / ElevenLabs** — plus **Pavo AI** and/or 2nd account in Browser 2 if using `2`):
   `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count 2 --detach`
5. Reply **`done`** (or run `studio.py login --finish`, `runtime/manage.py configure`, `setup/onboard.py check-telegram`, and `studio.py doctor`), then launch **`Start Hermes Agent`** (or `./start.ps1`) and message your bot **start automation**.

## Architecture

- **Hermes + Telegram:** Handles script intake (supplied script verbatim or 2 complete scratch options), `plan.json` + `semantic-review.json` validation, and the numbered scene-image Telegram gallery (`Continue` / `Regenerate N`).
- **Deterministic Playwright (`runtime/flow_runner.py`, `runtime/vibes_runner.py`, `runtime/tts_runner.py`):** Uses visible `chromium.launch_persistent_context` in `.local/chrome-profile` (plus optional `.local/chrome-profile-2` splitting Vibes Scenes `1–60` and `61–120` across two Chrome accounts without overlap), centralized `runtime/ui_selectors.py`, `img[data-media-id]` / `FLOW-GRID-TILE-CONTAINER` baseline diffing, atomic `prepared` -> `submitted` -> `complete` resume markers, dual-tab Flow Wave 3 pipelining (Tab 1 generating prompts while Tab 2 downloads finished `2K Upscaled` / `1K` fallback PNGs in parallel) + `runtime/download_delivery.py` reconciliation, fast `2x2` JPEG grid Telegram gallery previews over pooled connections, Hinglish conversational storyboards + silence-tail trimming, AI Studio `RIFF WAVE` validation + `narrator-voice.json` lock, optional 5–6s prepended intro (`studio.py intro`), Desktop **`Start Hermes Agent`** launcher, and zero VLM calls during normal clicking.
- **Vision fallback (`runtime/vision_fallback.py`):** Uses `NVIDIA_API_KEY` (`integrate.api.nvidia.com/v1` with HTTP `429` exponential backoff, plus optional `GEMINI_API_KEY` fallback) *only* for single-pass Vibes 4-take contact-sheet review and self-healing if a UI selector breaks.
- **FFmpeg editor (`studio/editor.py`):** Source-copies selected H.264 clips, cleans narration dead air conservatively (`loudnorm=I=-14`), and prepends the optional intro without unauthorized captions, music, or speedups.

## Commands

- `./onboard.ps1` (`-CheckOnly`, `-Login`)
- `./start.ps1` / `./stop.ps1`
- `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login`
- `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py flow|vibes|tts|edit --project PROJECT/plan.json`
