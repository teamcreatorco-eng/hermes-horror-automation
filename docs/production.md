# Production operator instructions

Image-stage rule: no agent review/zoom of every generated image. Generate characters, backgrounds and composed scene openings; keep only technical download/job/reference/file checks. Show ONLY the final numbered scene images in Telegram and wait for Continue or Regenerate scene numbers. Follow the current skill policy over historical inspection language. Video-take review is unchanged.

Read the installed horror-studio skill first. Run commands from the repository using its runtime Python. `python studio.py` below means that Python. Do not send secrets or dump whole histories into the prompt. Checkpoint compact state.

## Intake and planning

Ask existing script versus scratch. Supplied script: `python studio.py new --title "TITLE" --source supplied`; keep exact speech, no duration question/estimate/word gate. Scratch: ask duration once, create with `--source scratch --duration SECONDS`; read `prompts/writer.md` and offer two full scripts. Wait for selection before image generation. Store both complete options and the chosen exact speech rows. Split a supplied long line at natural phrase boundaries without changing words; no empty rows. More scenes are fine; there is no fixed scene quota.

Read `prompts/references.md` and `prompts/shots.md`. Fill `plan.json` in the created project folder using [the format](plan-format.md). Every shot starts BEFORE its action. A key pickup starts with the key on the table, not already in the hand. Validate cast coverage, prop custody, door geometry, speaking mode and consecutive endings/openings. Repair internally. Run `validate`, then `accept-script --source supplied|option-a|option-b` to record the student's existing choice. Do not ask another plan approval. Only the chosen script may become speech; no omissions or reordered lines.

## References, openings, and gallery

Read `docs/batch-submission.md`. Submit independent jobs about five seconds apart after acceptance, then collect/inspect results in batches rather than waiting for each image individually. Preserve the dependency order for character/background conditioning. Select actual saved character tags/reference attachments for each scene; logical IDs alone are insufficient. Respect the lower of the three-job window and the current provider's supported capacity. Use the image submission ledger to avoid duplicate work on resume.

Open a NEW Flow project for this title. Save its URL in `checkpoint.json` before generation. Use the actual UI's image mode/reference controls, not guessed selector names. Generate reusable character sheets and empty rooms in that order, download/register each with technical evidence using `asset --id ID --file PATH --source-url URL`. Do not visually grade or zoom into each result. IDs do not replace real attached reference images.

Create every COMPLETE scene opening using the matching background and visible opening cast attachments. Prompts preserve pre-action props, camera orientation and lighting. Save/register as `opening-001`, etc., without individual visual-quality review. Do not generate an ending image by default. Reuse character/room assets across shots. Keep characters appearing later in `characters` even when absent from `opening_characters`.

Run `gallery-send` after all openings are registered. Telegram receives only numbered scene images, not background plates or character sheets. Wait for the bound owner's actual reply. `gallery-decision --text "Regenerate 2, 5" --chat-id ACTUAL_OWNER_CHAT_ID` removes only those opening selections; regenerate those openings and send the refreshed gallery. `gallery-decision --text "Continue" --chat-id ACTUAL_OWNER_CHAT_ID` unlocks animation. Never auto-Continue. Invalid scene numbers do not alter state.

## Animation and internal review

Create one NEW Vibes project for this video and save its actual URL. Set Advanced 720p, Start Frame = downloaded complete opening, End Frame empty unless explicitly planned/available. Read `motion-prompt --scene N`. Configure four alternatives where supported, choose an actual suitable available model, and use the UI's supported durations. No fabricated provider IDs, job statuses or unsupported model names. Preserve the scene's style and exact physical action.

Record provider job IDs immediately after submission, and pending/completed state before another action. On resume, inspect saved jobs before submitting anything new. Fully play all four candidates in the browser without downloading them all. Observe start/middle/end, movement, speech and continuity. Record each via `review-take --scene N --batch ID --take 1..4 --url URL --verdict pass|reject --reviewed-by agent --observations FILE --full-playback`. Observation JSON has nonempty `start, middle, end, motion, speech, continuity` fields. They must describe actual playback. A thumbnail is insufficient. Each take needs its own actual URL.

Choose the clearest valid concept/action, allowing slight cosmetic flicker or tiny non-disruptive artifacts. Reject wrong movement/hand, major face/limb corruption, disappearing/duplicated decisive props, a different scene, or an unintended still. Download only the chosen passing take, then `select --scene N --batch ID --take K --file PATH`. Native dialogue additionally requires actual synced speech and the two review flags for sync and speech-only audio. Prefer narration/offscreen with a silent animation model.

No per-shot approvals. When all four fail, reserve `replacement-batch --scene N --batch NEW_ID` BEFORE submitting a replacement. Default budget is one extra batch per scene; local `MAX_REPLACEMENT_BATCHES` allows 0–5. Keep original script/action intact. If budget exhausted or provider credit/login blocked, save the failed scene and specific reason and stop honestly. Do not ask permission for each shot or spin forever. Quality review is internal and stays enabled; word-count review does not exist.

## Voice and editing

Reuse onboarding's audio provider/voice choices and current account inventory. Choose each project speaker with `choose-voice --speaker NARRATOR --provider google-ai-studio|elevenlabs --voice-id ID`. For new character speakers use stored casting preferences, otherwise choose a fitting available voice consistently; do not add a checkpoint per scene. Generate exact locked speech in the signed-in provider UI, download, listen, then register `audio --scene N --file PATH --text-file EXACT_TEXT_FILE --provider PROVIDER --voice-id ID --verified-by agent --evidence DESCRIPTION`. Do not send a key as a voice ID. If audio is wrong, retry that stage within the provider's normal limits rather than accepting silence or fake evidence.

Run `ready`, then `edit`. Editor adds saved intro, chosen moving clips in order, untouched `1.0x` voiceover, and the automated 3-layer Openverse-powered + CC0 soundtrack (`skills/openverse-audio/SKILL.md` / `studio.py openverse-search`) with intensity-matched BGM arcs and situational SFX mixed at `-8 dB` (`--sfx-gain-db`, sidechain-ducked beneath narration; configurable via `studio.py bgm` and `--no-music`/`--no-sfx`). Never adds captions/titles. Refuses to stretch/hold/repeat source video to hide timing failure. Inspect output playback/audio and the saved render/frame check results. If narration doesn't fit, plan shorter action units using the same exact script or choose suitable longer moving takes; never cut spoken words. Actual duration may differ from scratch's creative target; no expected-word check.

Deliver the output file to the bound Telegram owner through the configured platform's media tool when within its limits, otherwise give its usable local path and explain the transfer limit. Do not falsely claim an upload. Save delivery/checkpoint status and do not resubmit a completed production on resume.

`--project PATH`, `--plan PATH`, a created project directory/slug, or the saved current project are supported for all project commands. `status` shows the next technical step; its internal approval wording means recorded script selection, never a new per-shot user permission.
