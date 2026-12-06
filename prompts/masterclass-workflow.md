# 2D Hindi Folk-Horror Masterclass Reference

Distilled from your proven Google Doc (`1- IDEA GENERATION`, `3- STORY`, `4- CHARACTER`, `5- IMAGE`, `6- ANIMATION`, `7- UPLOADING`) and step-by-step Google Flow workflow, adapted to this stack (**Google Flow** for images, **Vibes.ai** for animation, **Google AI Studio / ElevenLabs** for narration, **FFmpeg** for assembly).

## 1. Story Strategy & 6-Act Structure (`1- IDEA` & `3- STORY`)

Proven North Indian folk-horror categories & hooks:
- Chudail / Dayaan (`FEAR + SHOCK`), Pret-Aatma / Possession (`FEAR + DREAD`), Tantrik / Kala Jadu (`DREAD + CURIOSITY`), Shamshan / Graveyard (`SHOCK + TABOO`), Cursed Object (`CURIOSITY + DREAD`), Real Haunted Location (`CURIOSITY + FEAR` — follow Golden Rule: real place names/facts stay accurate, fictional supernatural plot never presented as news), Village Peepal / Folk Horror (`DREAD + TABOO`), Revenge Spirit (`REVENGE + OUTRAGE`), Cursed Love (`SADNESS + DREAD`), Black-Magic Family Curse (`DREAD + BETRAYAL`), Jinn / Sifli (`FEAR + CURIOSITY`).

Structure new (`scratch`) stories across all 6 acts scaled to requested duration (~150 spoken words/minute, crisp ~4.5–5s beats of `~7–10` spoken Hindi words matching 5s Vibes clips):
- **Act 1 — HOOK:** Authenticity anchor, ordinary protagonist, ONE concrete wrongness signal, isolation, open question.
- **Act 2 — RUPTURE:** First unmistakable supernatural event; isolation locks in.
- **Act 3 — ESCALATION:** Worse encounters; entity's "rule" revealed by physical consequence.
- **Act 4 — TRUTH / BACKSTORY:** Curse, wronged spirit, tantrik's deal, or past injustice via prop/reveal.
- **Act 5 — CLIMAX:** Confrontation survived by wit/ritual, not superhero power.
- **Act 6 — RESOLUTION / TWIST:** Grievance named + chilling dark final twist.

Pacing guide for `scratch` stories: roughly `max(6, round(target_seconds / 5))` ordered shots (`~10–12` scenes for 60s; `~18–24` scenes for 120s, keeping spoken lines crisp at `~7–10` words per 5s shot). Never compress a 2-minute story into 5 rushed shots. *(Supplied user scripts remain untouched with no duration/word-count gate.)*

## 2. Language Boundary (Mandatory)

- **ONLY `script[].text` (and titles)** use simple everyday conversational **Hinglish** (casual spoken Hindi in Devanagari mixed naturally with everyday English words like `room`, `door`, `mirror`, `phone`, `light`, `check`, `lock`; NO pure/bookish Sanskritized Hindi).
- **100% of visual & direction fields** (`reference_prompt`, `empty_prompt`, `opening`, `action`, `camera`, `ending`, `continuity_from_previous`, `image_prompt`, `motion_prompt`) **MUST be written in crisp ENGLISH**. Never send Hindi scene/style descriptions to Flow, because Hindi prompts trigger photorealism and break the neutral grey character sheet.

## 3. Step-by-Step Google Flow Image Pipeline (`4- CHARACTER` → `5- IMAGE` → `6- ANIMATION`)

1. **Wave 1 — Character Reference Sheets (`@CHAR-XX-NAME`):**
   - Generate each human, entity, or isolated body-part reference individually (`16:9`, `x1`).
   - English prompt covers: age, adult build, skin tone, exact face (jawline, eyes, nose, brows), hair colour/style, facial hair, distinguishing marks (bindi, glasses, scar, jewellery, tilak), exact Indian clothing, full-body neutral 3/4 standing pose on a **solid neutral grey studio background** (never put beds, charpais, rooms, courtyards, or rain in a character sheet!).
   - For ghosts/chudails/entities include: `pale or greenish-grey skin, long messy black hair, glowing white or red eyes, tattered saree, eerie under-glow`.
   - Flow renames each completed tile to `@CHAR-XX-NAME` before moving on.
2. **Wave 2 — Empty Background Plates (`#BGD-XX-NAME`):**
   - Generate every distinct location individually (`16:9`, `x1`), with **2–3 angle variations** (e.g., `BG-01-VERANDA-WIDE`, `BG-02-VERANDA-CLOSE`) for recurring rooms.
   - Completely EMPTY set: **no people, no characters, no ghosts, no silhouettes, no disembodied hands**.
   - Flow renames each completed plate to `#BGD-XX-NAME` before moving on.
3. **Wave 3 — Ordered Scene Opening Stills (`opening-001`..):**
   - Never generate a scene cold without saved references. Flow attaches **`#BGD` FIRST, then each visible `@CHAR` one by one** as verified `Ingredient` chips.
   - Every character visible in `opening` or `camera` MUST be in `opening_characters` (and omit characters absent from close-ups/inserts). Every garment/prop mentioned MUST match the character sheet.
   - Stage shots dynamically like `prompts/original/approved-planning-examples.json` (wide, medium, close-up, hand/prop insert, over-the-shoulder) with rich pre-action `opening` positioning/gaze/hand placement, concrete visible `action`, 2D environmental `effects` (rain streaks, lamp flicker, drifting mist, fabric/hair wind), and smooth `camera` trajectory (`<static angle>, <smooth continuous move>`) — never repeat `"stands still"` shots or write `"mouth hidden"` / `"body tense"` crutches.
   - For silent narration or `offscreen` voiceover shots, frame naturally (over-the-shoulder, rear 3/4 view, silhouette, or close prop/hand insert; closed relaxed mouths when facing camera) and compile `motion_prompt` cleanly into structured manual-grade animation sections (`SYSTEM & ENVIRONMENT` / `STYLE ANCHOR` / `IDENTITY LOCK`, `VISUAL ACTION & CAMERA` with `PHYSICS & EFFECTS`, and `CONSTRAINTS & NEGATIVE RESTRICTIONS`) without speech leaks or `--ar` flags.
   - Each opening image composes ONLY the pre-action starting instant in clean English (`2D semi-realistic cartoon illustration...`, `#BGD-XX-NAME` architecture/lighting summary, `@CHAR-XX-NAME` locked look + starting pose/expression, static camera framing, `flat 2D vector art, no text, no watermark, --ar 16:9`).

## 4. Animation (`Vibes.ai`) + Voice (`Google AI Studio / ElevenLabs`)

- After owner approves the Telegram scene gallery (`Continue`), `studio.py vibes` animates each approved scene still at **720p** in `Vibes.ai` (`Start frame` = complete opening PNG, `End frame` empty unless planned). Keep characters' mouths closed during `narration` beats.
- `studio.py tts` generates locked Hindi narrator audio via Google AI Studio or ElevenLabs, then `studio.py edit` assembles the final MP4 with FFmpeg.

## 5. YouTube Publishing Package (`7- UPLOADING`, Optional After Final MP4)

After `delivery.json` confirms the final MP4, you may save `publishing-package.md` inside the project folder following the Masterclass format:
1. **10 Video Titles** (`<100` chars, mixing Hindi transliteration + hook formulas).
2. **SEO Description** (`350+` words with hook, bullet points, CTA, chapter timestamps, and `"This is a fictional horror story created for entertainment."`).
3. **12–15 Hashtags** (`#HindiHorrorStory`, `#HorrorStory`, `#AnimatedStories`, `#BhootKiKahani`, `#ScaryStories`, plus story tags).
4. **Comma-separated Tags** (`<= 500` chars).
5. **10 Thumbnail Prompts** (`--ar 16:9`, rotating through the niche layouts — Victim + Entity Behind, Single Entity Close-up, Ghost Grabs Victim, Tantrik Ritual Trio, Screaming Victim, Coffin Procession, Emotional Split, Group Dread, Skull + Grave, Lantern Lone Figure — paired with non-repeating text styles and `"2D semi-realistic cartoon horror thumbnail, cinematic poster composition, bold outlines, dramatic rim lighting, high saturation, dark vignette, no watermark. --ar 16:9"`).
