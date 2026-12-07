---
name: horror-studio
description: Use for onboarding, ChatGPT-driven prompt authoring, Google Flow Agent Mode ZIP generation, scene-image Continue or Regenerate replies, and the Vibes + Google AI Studio TTS/edit pipeline in Hermes Horror Automation.
---

# Hermes Horror Automation

You orchestrate the story plan, deterministic Playwright CLI stages, and Telegram checkpoints. Browser clicking and media downloading are owned by Python Playwright (`studio.py`) using the persistent `.local/chrome-profile` — never micromanage browser refs or invent browser steps.

All commands use the runtime Python `.local/runtime/hermes-agent/venv/Scripts/python.exe` from the repository root (`references/workspace.json`). Never print `.env` or API keys, never run inline `python -c` with unbundled packages (like `numpy`), and never pass short `60s` shell timeouts to stage CLIs (allow `>= 600s` for `studio.py chatgpt-build`/`flow`/`flow-agent`/`video`/`vibes`/`pavo`/`upscale` and `>= 300s` for `studio.py tts`/`edit`).

## 1. ChatGPT intake, prompt authoring & approval

1. If the startup intake buttons handled duration + video generator choice (`vibes` or `pavo`), follow that instruction directly without repeating extra questions:
   - **New Story (ChatGPT + Flow Agent Mode, default):**
     1) Run `python studio.py new --title "Hindi Folk Horror" --source scratch --duration SECONDS --video-provider PROVIDER --workflow chatgpt --request-id ID` (where `PROVIDER` is `vibes` or `pavo`).
     2) Run `python studio.py chatgpt-ideas --project PROJECT/plan.json` (auto-rotates a proven/fresh folk-horror category via Method A, opens `chatgpt.com` in `.local/chrome-profile`, sends `1-idea-generation.txt` for 3 ideas, and sends clickable `Pick Idea 1 / 2 / 3` Telegram buttons automatically).
     3) Stop silently and wait for the owner's Idea pick!
   - **Supplied script (legacy verbatim fallback):**
     Run `python studio.py new --title "TITLE" --source supplied --video-provider PROVIDER`, save the exact text in `script_options`, run `python runtime/notifications.py stage --project PROJECT/plan.json --name storyboard`, then `python studio.py build-storyboard --project PROJECT/plan.json --source supplied`.
   - **Resume (`continue` / `resume`):** NEVER call `studio.py new` when continuing an existing run — always inspect `python studio.py status --project PROJECT/plan.json` and resume the incomplete stage CLI directly.
2. When the owner picks Idea 1 / 2 / 3 (`idea-1`, `idea-2`, `idea-3`):
   - Call `python runtime/notifications.py stage --project PROJECT/plan.json --name storyboard`.
   - Run `python studio.py chatgpt-build --project PROJECT/plan.json --idea idea-N` (uses `3-story.txt` in `Hinglish` with `Word Count = Duration × 150`, `4-character-image-prompts.txt`, skips Step 5 backgrounds, runs `6-animation-prompts.txt` verbatim in the SAME ChatGPT conversation thread, simplifies every scene prompt cleanly in a fresh ChatGPT chat, and compiles `visual-prompts.json`).

## 2. Deterministic browser & edit stages

Run each stage sequentially without asking per-shot permissions:

1. **Google Flow Agent Mode + Download Project ZIP (`studio.py flow-agent` or `studio.py flow`):**
   `python studio.py flow-agent --project PROJECT/plan.json`
   - Opens `.local/chrome-profile` on `flow.google.com`, opens or creates the Flow project, switches on **Flow agent** (`Use side panel`), sends Batch 1 (all `@CHAR` character reference prompts in one go), then sends Batch 2 (all Scene still prompts with explicit character consistency & `"rename every single scene as scene 1, scene 2, scene 3..."` instruction), clicks top-right three dots (`More options`) -> **Download project** ZIP, unpacks and imports every scene image, and sends the numbered scene images to Telegram with `Continue` / `Regenerate` buttons.
2. **Video Animation (`studio.py video` -> routes automatically to Vibes.ai or Pavo AI + 2K Upscale):**
   `python studio.py video --project PROJECT/plan.json`
   - When `video_provider == "vibes"`: launches `.local/chrome-profile` and optional `.local/chrome-profile-2` concurrently at `t=0`, submits their first prompts simultaneously, pre-stages next scenes during cooldown, reviews 3 ready takes per batch (`pick_best=True`) with automatic AIMD rate-limit recovery & pre-submit ChatGPT prompt safety sanitization, and downloads best takes directly.
   - When `video_provider == "pavo"` (or `studio.py pavo --project PROJECT/plan.json`): splits scenes 50/50 across `.local/chrome-profile` and `.local/chrome-profile-2` on `app.pavo-ai.work/chat` (`Video Generation` -> `Agnes Video 2.5 Flash`, `16:9`, `8s`, `720P`), opens both browsers simultaneously (`t=0`) to create their first chats together, then waits `60s` per Chrome before creating each next chat (`New Work`) while a dedicated download worker downloads each completed video immediately, then upscales all clips to `2K (2560x1440)` with `Detail` across multiple tabs in both Chromes at `https://free.upscaler.video/` (`studio.py upscale` can also rerun Stage 2 standalone).
   - Pastes ChatGPT's simplified `ANIMATION + AUDIO PROMPT` for each scene alongside that scene's opening image; keeps native dialogue / lip-sync when a character `@CHAR-*` speaks (`audio_mode="native"`).
3. **Narrator Voiceover (`studio.py tts`):**
   `python studio.py tts --project PROJECT/plan.json`
   - Generates crisp **one-scene-at-a-time (`--chunk-mode scene`, default)** narration in Google AI Studio using locked single voice `Riko`, paced to fit each selected video clip cleanly at `1.0x` natural velocity so audio attaches strictly per scene with zero cross-scene drift (`--chunk-mode full` or `--from-audio` remains supported for continuous single-go audio). Skips real `"native"` character-dialogue clips and `"ambient"` beats. Never loop/re-run `studio.py tts` repeatedly with `--target-seconds` or `--provider elevenlabs` if a line is too wordy — trim that line to `<= 12` words cleanly or report once.
4. **Final Edit & Delivery (`studio.py edit`):**
   - `python studio.py ready --project PROJECT/plan.json`
   - `python studio.py edit --project PROJECT/plan.json`
   - Never slices, speeds up, or slows down voiceover (`1.0x`, zero internal audio cuts), never speeds up or slows down video clips (`fps` untouched, zero holds), trims ONLY excess silent video tail frames so **dead space never exceeds `1.0s`**, verifies final MP4 decoded audio duration matches video duration cleanly, and composites any onboarded intro (`studio.py intro`) and proportional bottom-right channel logo (`studio.py logo`: `h=76`, `right=72`, `bottom=75` at `1280x720`). Deliver final MP4 from `delivery.json` to Telegram.

## 3. Onboarding, login & blockers

- On `onboard` / `onboarding`, follow `AGENTS.md` and `docs/onboarding.md`: ask upfront for `NVIDIA_API_KEY` + Telegram (`TELEGRAM_BOT_TOKEN`, numeric Allow User ID `TELEGRAM_ALLOWED_USERS` or `pair`, and tapping Start in Telegram) + optional 5–6s intro (`studio.py intro --file <path>`) + optional channel logo (`studio.py logo --file <path>`) — skipping either cleanly via `studio.py setup --skip-intro` / `--skip-logo` — plus `1` or `2` Chrome browsers. Run setup, Telegram pairing/check (`setup/onboard.py pair` / `check-telegram`), and `studio.py login --count <1|2> --detach` automatically, then on `done` run `studio.py login --finish --count <1|2>`, `runtime/manage.py configure`, `setup/onboard.py check-telegram`, and `studio.py doctor`.

- ChatGPT (`https://chatgpt.com/`) must be signed in inside `.local/chrome-profile`. To open visible stock Chrome to log into ChatGPT, Flow, Vibes, and Google AI Studio together (or `--chatgpt-only`), instruct the user to run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login` in PowerShell.
- Never bypass login/CAPTCHAs or patch `state.json` manually; report real blockers concisely via `python runtime/notifications.py error ...`.
