# Hermes Horror Automation

A Windows-native toolkit and Hermes orchestrator for producing Hindi folk-horror videos through a deterministic Playwright automation profile (`.local/chrome-profile`), controlled from Telegram. NVIDIA (`NVIDIA_API_KEY`, with optional `GEMINI_API_KEY` vision fallback) drives Hermes planning, 4-take video review, and broken-selector self-healing; Google Flow generates characters, empty backgrounds, and composed scene openings; Vibes animates 720p start frames; Google AI Studio or ElevenLabs produces Hindi narration; FFmpeg assembles the source-copied clips and optional intro.

## Quick start

1. Copy `.env.example` to `.env` and fill `NVIDIA_API_KEY` and `TELEGRAM_BOT_TOKEN` (plus optional `GEMINI_API_KEY`). Never commit `.env`. (Or clone in Codex and give it those keys to write `.env` and run onboarding for you.)
2. Run `./onboard.ps1` in PowerShell from the repository root to install dependencies (`git`, `ffmpeg`, Python 3.11–3.13, Hermes, Python Playwright) and configure `.local/hermes-home`, `.local/config.json`, and `.local/chrome-profile`.
3. Pair your private Telegram owner account once:
   `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py pair`
4. Sign in once to Google Flow, Vibes, and Google AI Studio / ElevenLabs inside `.local/chrome-profile`:
   `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login`
5. Verify setup (`.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py doctor`), then start the Telegram gateway: `./start.ps1`. Message your bot **start automation**.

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
