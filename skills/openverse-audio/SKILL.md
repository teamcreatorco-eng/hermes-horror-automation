---
name: openverse-audio
description: "Search, download, normalize, and license-track situational SFX and intense horror soundtracks from WordPress Openverse (https://api.openverse.org/v1/audio/) for studio.py edit."
version: 1.0.0
author: Hermes Horror Studio
license: MIT
platforms: [windows, linux, macos]
metadata:
  hermes:
    tags: [Openverse, Audio, SFX, Music, CC0, Freesound, Horror]
    upstream: https://github.com/wordpress/openverse
---

# Openverse Audio & SFX Skill (`wordpress/openverse`)

Fetches situation-matched sound effects (`sound_effect` / Freesound) and dynamic mood soundtracks (`music` / Freesound & Jamendo) directly from the public **WordPress Openverse Audio API** (`https://api.openverse.org/v1/audio/`) with zero extra API keys required.

## Core Rules

1. **Always search by the exact physical situation:**
   - Burning / fire -> `"fire burning crackling flames"`, `"fire whoosh"`
   - Rain / storm -> `"heavy rain thunderstorm"`, `"rain window loop"`
   - Stone well / cave -> `"water dripping echo cave"`, `"wind howling hollow"`
   - Footsteps -> `"footsteps wood slow"`, `"footsteps dirt gravel"`
   - Doors / gates -> `"wooden door creak"`, `"door knock wood"`, `"heavy door slam"`
   - Ghosts / dread -> `"ghost whisper eerie"`, `"heartbeat pounding"`, `"horror tension riser"`, `"horror sting impact"`
   - Intense horror BGM -> `"intense dark horror chase drums"`, `"scary suspense dark thriller music"`
   - **Never invent props not in the scene** (for example, do not force swing or bell SFX onto a scene without swings or bells).

2. **Openverse Query Quirks (`api.openverse.org/v1/audio/`):**
   - **Do NOT pass `category=sound_effect`** for Freesound SFX — Freesound items in Openverse carry `category: null`, so filtering `category=sound_effect` hides nearly all real Foley clips. Instead filter `source=freesound`, enforce duration bounds (`0.6s..18s` for spot SFX, `8s..300s` for ambient beds, `12s..360s` for BGM), and prefer `license=cc0,pdm` (widening to `cc0,pdm,by` if needed and storing attribution).
   - Reject spoken-word, podcast, or classical-music false hits (`bach`, `clavier`, `prelude`, `podcast`, `interview`, `speech`) during SFX searches.

3. **Mastering & Mix Volume (`-8 dB` SFX Default):**
   - Trim silent lead-in with FFmpeg `silencedetect`, resample to `48000 Hz` stereo, normalize spot hits to `-14 LUFS` and ambient beds to `-19 LUFS`, and mix situational SFX at **`-8 dB`** (`--sfx-gain-db -8`, sidechain-ducked safely so Hindi narration stays clear).
   - Intensity curves switch BGM dynamically between calm/eerie setup (`low`), creeping tension (`mid`), and **intense horror/chase climax (`high`)**.

## CLI Usage

```powershell
# Test situational search and cache preparation directly
.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py openverse-search --q "fire burning flames" --kind bed --download

# Re-edit project with Openverse situational SFX at -8 dB and dynamic intense BGM
.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py edit --project PROJECT/plan.json --sfx-gain-db -8
```
