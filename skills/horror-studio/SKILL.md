---
name: horror-studio
description: Use for onboarding, starting or resuming a Hindi horror video, supplied scripts, scene-image Continue or Regenerate replies, and the deterministic Flow to Vibes to TTS/edit pipeline in Hermes Horror Automation.
---

# Hermes Horror Automation

You orchestrate the story plan, deterministic Playwright CLI stages, and Telegram checkpoints. Browser clicking and media downloading are owned by Python Playwright (`studio.py`) using the persistent `.local/chrome-profile` — never micromanage browser refs or invent browser steps.

All commands use the runtime Python `.local/runtime/hermes-agent/venv/Scripts/python.exe` from the repository root (`references/workspace.json`). Never print `.env` or API keys, never run inline `python -c` with unbundled packages (like `numpy`), and never pass short `60s` shell timeouts to stage CLIs (allow `>= 600s` for `studio.py flow`/`vibes` and `>= 300s` for `studio.py tts`/`edit`).

## 1. Script intake, planning & validation

1. If the startup intake buttons handled duration/own-script, follow that instruction directly without repeating extra questions. Otherwise ask ONLY for **supplied script** vs **new story + duration**:
   - **Supplied script:** Run `python studio.py new --title "TITLE" --source supplied`, save the exact text in `script_options` (`id`/`title`/`text`), immediately run `python runtime/notifications.py stage --project PROJECT/plan.json --name storyboard`, and build cleanly via `python studio.py build-storyboard --project PROJECT/plan.json --source supplied` (preserves wording verbatim without word/duration gates).
   - **New story:** Run `python studio.py new --title "TITLE" --source scratch --duration SECONDS`, run `python studio.py draft-options --project PROJECT/plan.json`, and send them with **clickable Option 1 / Option 2 buttons** directly from `plan.json` via:
     `python runtime/notifications.py options --project PROJECT/plan.json`
     Wait silently for the owner's tap (or reply) — do NOT send a second duplicate text message or ask extra questions.
   - Fresh run (`"start a new video"`, `/new`): if the intake prompt includes `[Fresh generation request ID]`, pass `--request-id ID` to `studio.py new`; otherwise omit `--request-id`. Never reuse old scripts/URLs. `/stop` pauses without deleting saved files/receipts.
   - Resume (`continue` / `resume`): NEVER call `studio.py new` when continuing an existing run — always inspect `python studio.py status --project PROJECT/plan.json` and resume the incomplete stage CLI directly (including `studio.py flow` after `Regenerate N`).
2. When the owner picks Option 1 / Option 2 (or provides a supplied script), immediately call `python runtime/notifications.py stage --project PROJECT/plan.json --name storyboard` so the owner sees `"Generating a storyboard..."`, then run:
   `python studio.py build-storyboard --project PROJECT/plan.json --source supplied|option-a|option-b`
   - `build-storyboard` runs parallel fast non-thinking NVIDIA generation matching full duration (`1m` ~12 / min `11`, `2m` ~24 / min `22`, `5m` ~60 / min `55`, `10m` ~120 / min `109`), enforces all Masterclass visual/cast/continuity guards (`3- STORY` → `6- ANIMATION`), writes `plan.json` + `semantic-review.json`, verifies `runtime.plan_checks`, accepts the script, and compiles `visual-prompts.json` automatically in one deterministic step.
   - *(Manual fallback only if specifically revising individual unapproved scenes: read `prompts/writer.md` + `prompts/shots.md`, edit/use `studio.py append-scenes`, then run `validate` → `plan_checks` → `accept-script` → `visual_prompts.py`.)*

## 2. Run deterministic stage CLIs

Run each stage sequentially without asking per-shot permissions:

1. **Flow Images + Telegram Scene Gallery:**
   `python studio.py flow --project PROJECT/plan.json`
   - Opens `.local/chrome-profile` once, runs Wave 1 Characters → Wave 2 Empty Backgrounds → Wave 3 Scene Openings with attached Ingredient chips (`~6s` spacing), names `@CHAR-*` / `#BGD-*` in Flow without downloading reference PNGs, downloads **2K** originals (`1K` fallback only if `2K` is unavailable) for Wave 3 scene openings, and sends compressed numbered previews (1:1 for `<=20` scenes, `2x2` labeled contact grids for large stories) + Continue/Regenerate controls to the bound Telegram owner.
2. **Vibes Animation + First-Ready-Take Review:**
   `python studio.py vibes --project PROJECT/plan.json`
   - Uploads each scene opening as Start Frame (720p, End Frame empty), defaults to safe `60s` spacing per account (`--gap`) and `--in-flight 2`, splits scenes into strict non-overlapping halves (`1..60` on `.local/chrome-profile` and `61..120` on `.local/chrome-profile-2` when signed in) so neither browser ever duplicates a scene, inspects the first finished take out of 4 immediately (falling back to remaining takes before requesting any replacement), and cools down cleanly on Vibes rate/generation limits while downloading winning takes.
   - Optionally notify via `python runtime/notifications.py milestone --project PROJECT/plan.json --stage videos`.
3. **Speech Narration:**
   `python studio.py tts --project PROJECT/plan.json`
   - Uses the locked speaker voice (`Riko` in `.local/config.json` / `narrator-voice.json`, no voice cloning) on Google AI Studio and verifies `RIFF WAVE` / MP3 output.
   - If AI Studio emits `"Hey, when I open Google AI Studio, just click on the Run button so I can proceed."` or rejects automated `Run` (`401`/`403` permission error), send the owner the Style instruction (`Tense, brisk, everyday conversational North Indian Hinglish horror storyteller, steady fluent pace, zero dead pauses`) and exact numbered script lines so they can generate/download them manually in Chrome with voice `Riko` into `PROJECT/narration/narration-0001.wav..` (starting at `0001` for each non-native scene), then rerun `python studio.py tts --project PROJECT/plan.json` once they confirm.
   - If `studio.py ready` or `studio.py edit` reports truncated audio (`< 0.25s`) or narration requiring `> 1.2x` speedup, rerun `python studio.py tts --project PROJECT/plan.json` (or pass `--direction "Fast, crisp North Indian Hindi horror storyteller, rapid steady delivery, no pauses"`); `studio.py tts` archives stale WAVs safely in `narration/_backups/` and regenerates matching audio automatically—never delete files manually or run `write_file` on approved scenes.
4. **Final Edit & Delivery:**
   - `python studio.py ready --project PROJECT/plan.json`
   - `python studio.py edit --project PROJECT/plan.json` (assembles intro + selected clips + speech; no captions, music, or speedups).
   - Verify `delivery.json` `video_path` exists and deliver the MP4 to the bound Telegram owner with a short caption (optionally include the Step 4 YouTube titles/SEO/thumbnail prompts from `prompts/masterclass-workflow.md` afterwards if requested).

## 3. Telegram & blocker rules

- `runtime/run_lifecycle.py` + `runtime/intake_callbacks.py` handle the session-start notification and initial Duration / Own Script buttons; `studio.py flow`, `studio.py vibes`, `studio.py tts`, `studio.py edit`, and `studio/gallery.py` send their own live updating progress counters and image completion/approval buttons. Never duplicate those updates with chatty messages.
- Send ONLY clickable story options (`runtime/notifications.py options`), storyboard stage start (`runtime/notifications.py stage --name storyboard`), final MP4 delivery, or a concise real blocker (`python runtime/notifications.py error ...`) when login/verification/credits require the owner.
- If the owner needs a visible interactive Chrome window on Windows to log into Flow/Vibes/AI Studio, instruct them to run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login` (or `studio.py login --profile-dir .local/chrome-profile-2` to add a second Vibes Chrome account) in PowerShell (stopping any running automation browser first).
- Never patch `state.json`, `submission-queue.json`, or runtime code, and never re-submit an item whose queue status is already `submitting` (`phase='prepared'`).
