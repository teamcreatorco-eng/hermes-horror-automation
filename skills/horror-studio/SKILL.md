---
name: horror-studio
description: Use for onboarding, ChatGPT-driven prompt authoring, Google Flow Agent Mode ZIP generation, scene-image Continue or Regenerate replies, and the Vibes / Muse + Google AI Studio TTS/edit pipeline in Hermes Horror Automation.
---

# Hermes Horror Automation

You orchestrate the story plan, deterministic Playwright CLI stages, and Telegram checkpoints. Browser clicking and media downloading are owned by Python Playwright (`studio.py`) using the persistent `.local/chrome-profile` — never micromanage browser refs or invent browser steps.

All commands use the runtime Python (`.local/runtime/hermes-agent/venv/Scripts/python.exe` on Windows or `.local/runtime/hermes-agent/venv/bin/python` on macOS) from the repository root (`references/workspace.json`). Never print `.env` or API keys, never patch or modify `runtime/*.py`, `studio/*.py`, `prompts/*`, or `plan.json` directly during a run, never emit `[[SILENT]]` combined with user text (`[[SILENT]]` must be the entire message when suppressing a reply), never run inline `python -c` with unbundled packages (like `numpy`), and never pass short `60s` shell timeouts to stage CLIs (allow `>= 600s` for `studio.py chatgpt-build`/`flow`/`flow-agent`/`video`/`vibes`/`muse` and `>= 300s` for `studio.py tts`/`edit`).

## 1. ChatGPT intake, prompt authoring & approval

1. If the startup intake buttons handled duration + video generator (`vibes` default or `muse` when selected/requested), follow that instruction directly without repeating extra questions and output ONLY `[[SILENT]]` whenever a CLI tool/card already updated Telegram:
   - **New Story (ChatGPT + Flow Agent Mode, default):**
     1) Run `python studio.py new --title "Hindi Folk Horror" --source scratch --duration SECONDS --video-provider vibes|muse --workflow chatgpt --request-id ID`.
     2) Run `python studio.py chatgpt-ideas --project PROJECT/plan.json` (auto-rotates a proven/fresh folk-horror category via Method A, opens `chatgpt.com` in `.local/chrome-profile`, sends `1-idea-generation.txt` for 3 ideas, and sends clickable `Pick Idea 1 / 2 / 3` Telegram buttons automatically).
     3) Output ONLY `[[SILENT]]` and wait for the owner's Idea pick!
   - **Supplied script (legacy verbatim fallback):**
     Run `python studio.py new --title "TITLE" --source supplied --video-provider vibes|muse`, save the exact text in `script_options`, run `python runtime/notifications.py stage --project PROJECT/plan.json --name storyboard`, then `python studio.py build-storyboard --project PROJECT/plan.json --source supplied`.
   - **Resume (`continue` / `resume`):** NEVER call `studio.py new` when continuing an existing run — always inspect `python studio.py status --project PROJECT/plan.json` and resume the incomplete stage CLI directly.
2. When the owner picks Idea 1 / 2 / 3 (`idea-1`, `idea-2`, `idea-3`):
   - The Telegram card already shows `"Generating your storyboard..."`; do NOT send an extra duplicate message.
   - Run `python studio.py chatgpt-build --project PROJECT/plan.json --idea idea-N` (uses `3-story.txt` in `Hinglish` with `Word Count = Duration × 150`, `4-character-image-prompts.txt` for `@CHAR-XX-NAME` sheets, `5-background-image-prompts.txt` for empty `#BGD-XX-NAME` background plates, runs `6-animation-prompts.txt` verbatim citing `#BGD` + `@CHAR` tags in the SAME ChatGPT conversation thread, simplifies every scene prompt cleanly in a fresh ChatGPT chat, and compiles `visual-prompts.json`).
   - Immediately run `python studio.py flow-agent --project PROJECT/plan.json` and output ONLY `[[SILENT]]`.

## 2. Deterministic browser & edit stages

Run each stage sequentially without asking per-shot permissions:

1. **Google Flow Agent Mode + Download Project ZIP (`studio.py flow-agent` or `studio.py flow`):**
   `python studio.py flow-agent --project PROJECT/plan.json`
   - Opens `.local/chrome-profile` on `flow.google.com`. Under the new Google Flow UI, `flow.google.com/` lands on `Quick flows`, so automation automatically switches to the **Projects** tab -> clicks **New project** to enter `/project/<id>` (never flagging `"sign in"` while signed in on `Quick flows`), opens **Flow agent** (`Use side panel`) and locks **Agent settings -> Image defaults** to `16:9` + `x1`.
   - Updates Telegram in-place (`"Generating your images..."`), generates & tags all `@CHAR-XX-NAME` character sheets (Go #1a), generates & tags all empty `#BGD-XX-NAME` background plates (Go #1b), generates scenes in 6-scene tagged batches (`background: #BGD-... | characters: @CHAR-...`), clicks top-right `More options` -> **Download project** ZIP (and transparently falls back to direct high-res grid + Flow Agent chat-matched tile downloads if Google Flow's `Download project` stalls or omits any asset), runs VLM visual consistency audit & targeted repair if any scene drifts, and sends numbered scene images to Telegram with `Continue` / `Regenerate` buttons.
   - Standard fallback (`studio.py flow`) automatically ensures Flow Agent toggle is switched off before using the standard bottom composer, and handles the new Flow UI cleanly as well (`Projects` tab -> `New project`, `Settings trigger` -> `Aspect ratio` dropdown `16:9` + `x1`, two-step `Add ingredients` -> `Asset list` option + `Add to prompt` confirmation, and `/edit/<id>` `<canvas>` + `History` image check + `Original size (1K)`/`2K` download). NEVER ask the student to manually open Flow Agent or manually send prompts in Chrome, and NEVER re-run standard `studio.py flow` once Flow Agent already generated images unless images genuinely failed.
2. **Video Animation (`studio.py video` — Vibes.ai default or Muse.ai option):**
   `python studio.py video --project PROJECT/plan.json` (routes to `vibes` or `muse` per `plan.json` `video_provider`; to honor an owner request to use Muse AI instead of Vibes.ai on any existing project, run `python studio.py muse --project PROJECT/plan.json` or `python studio.py video --project PROJECT/plan.json --provider muse`).
   - **Vibes.ai (`studio.py vibes`):** Launches `.local/chrome-profile` and optional `.local/chrome-profile-2` concurrently at `t=0`, submits their first prompts simultaneously, pre-stages next scenes during cooldown, reviews 3 ready takes per batch (`pick_best=True`), on any prompt/generation failure immediately asks ChatGPT (`rewrite_prompt_in_thread`) using ideal winning prompt examples to recreate the failed prompt (0s wait) and waits 2 minutes (`120s`) before recreating/retrying if it fails a second time, switches rate-limited single scenes to the peer Chrome, and transfers all remaining queued scenes if a Chrome account hits its generation limit.
   - **Muse.ai (`studio.py muse`):** Launches each initialized Chrome browser (`4` completely fresh conversation tabs per Chrome generating `4` scenes at once, one scene per chat), uploads each scene's opening frame cleanly in its own new thread (`muse.ai/thread/new`), captures completed videos cleanly via lightbox/direct stream, fails over any rate-limited or waitlisted Chrome to healthy peer Chrome browsers, preserves generated clips across transient VLM errors, and automatically normalizes resolution/FPS when assembling clips in `studio.py edit`.
   - Pastes ChatGPT's simplified `ANIMATION + AUDIO PROMPT` for each scene alongside that scene's opening image; keeps native dialogue / lip-sync when a character `@CHAR-*` speaks (`audio_mode="native"`).
3. **Narrator Voiceover (`studio.py tts-provider` -> `studio.py tts`):**
   - First run `python studio.py tts-provider --project PROJECT/plan.json`:
     - **ONLY if `.env` contains `ELEVENLABS_API_KEY`**: sends two clickable Telegram buttons (`Google AI Studio` vs `ElevenLabs API`), returns `{"asked": true}` — output ONLY `[[SILENT]]` and wait for the user's button tap.
     - **If `.env` does NOT contain `ELEVENLABS_API_KEY`**: returns `{"asked": false}` without showing ElevenLabs in Telegram; proceed directly to `python studio.py tts --project PROJECT/plan.json` (never mention ElevenLabs).
   - `python studio.py tts --project PROJECT/plan.json` (or `--provider elevenlabs` for direct `ELEVENLABS_API_KEY` REST synthesis without Chrome) generates crisp **one-scene-at-a-time (`--chunk-mode scene`, default)** narration paced to fit each selected video clip cleanly at `1.0x` natural velocity. Skips real `"native"` character-dialogue clips and `"ambient"` beats. Word counts (such as 23+ words) and speech lengths NEVER block voiceover or editing.
4. **Final Edit & Delivery (`studio.py edit`):**
   - `python studio.py ready --project PROJECT/plan.json`
   - `python studio.py edit --project PROJECT/plan.json` (optional `--sfx-gain-db -8`, default `-8.0 dB`)
   - Automatically composes a dynamic 3-layer soundtrack around untouched `1.0x` voiceover using the Openverse Audio skill (`skills/openverse-audio/SKILL.md` / `studio.py openverse-search`) and the local CC0 fallback pack (never cuts narration or speed-shifts clips; trims ONLY silent video tails so dead space stays `<= 1.0s`, verifies decoded frames & duration, composites optional intro & bottom-right logo): **dynamic intensity-arc BGM (`studio.py bgm --list/--mood/--file/--auto/--skip/--sfx-gain-db`, rising cleanly on intense/climax scenes)** + **Openverse situation-matched scene ambient beds** + **Openverse situation-accurate & suspense SFX** at **`-8 dB`**, sidechain-ducked cleanly under narration (`--no-music` / `--no-sfx` disable either layer).
   - **Automatic Full-Quality Delivery & PC Open:** `studio.py edit` automatically uploads the uncompressed original MP4 directly to Telegram (`sendDocument`) AND opens File Explorer / Finder on the saved MP4 on the user's PC! Output strictly `[[SILENT]]` afterward (do NOT reply with a plain-text `"Delivered:"` summary).

## 3. Onboarding, login & blockers

- On `onboard` / `onboarding`, follow `AGENTS.md` and `docs/onboarding.md`: run `setup/onboard.py open-env` so `.env` opens on the right side (`NVIDIA_API_KEY`, `TELEGRAM_BOT_TOKEN`, numeric Allow User ID `TELEGRAM_ALLOWED_USERS` or `pair`, and tapping Start in Telegram), apply optional 5–6s intro (`studio.py intro --file <path>`) + optional channel logo (`studio.py logo --file <path>`) or `--skip-intro`/`--skip-logo`, pair/verify Telegram (`setup/onboard.py pair` / `check-telegram`), and automatically open both Chrome accounts via `studio.py login --detach` (defaulting to `--count 2`); on `done` run `studio.py login --finish`, `runtime/manage.py configure`, `setup/onboard.py check-telegram`, and `studio.py doctor`.

- ChatGPT (`https://chatgpt.com/`) must be signed in inside `.local/chrome-profile`. To open visible stock Chrome to log into ChatGPT, Flow, Vibes, and Google AI Studio together (or `--chatgpt-only`), instruct the user to run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login` in PowerShell (Windows) or `./.local/runtime/hermes-agent/venv/bin/python studio.py login` in Terminal (macOS).
- Never bypass login/CAPTCHAs or patch `state.json` manually; report real blockers concisely as a single-line command (`python runtime/notifications.py error --project PROJECT/plan.json --message "CONCISE_SINGLE_LINE_ERROR"` without shell operators or newlines).
