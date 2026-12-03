# Student onboarding and horror production

Browser automation runs deterministically via Python Playwright (`studio.py`) in an isolated persistent profile (`.local/chrome-profile`, plus optional `.local/chrome-profile-2` for 2x dual-account Vibes split: Scenes `1–60` on Account 1 and `61–120` on Account 2). There is no browser MCP extension, extension token, or LLM turn-by-turn browser clicking.

On `onboarding`, `setup`, `onboarding and everything is set up`, or right after cloning when a student wants everything ready automatically:
1. Read `docs/onboarding.md` and inspect `.env` and `.local/config.json` (never print secret values). If `.env` lacks keys or intro choice hasn't been provided yet, ask in **one upfront message**:
   - `NVIDIA_API_KEY` and `TELEGRAM_BOT_TOKEN` (from `@BotFather`), plus optional `GEMINI_API_KEY` vision fallback (or ask the student to place them in `.env`).
   - **"Where is your intro video that you want attached to the start of every video? Share the file path to a 5–6s video with audio, or say `skip` to start videos without an intro."**
2. Once answered, write `.env` silently (copying `.env.example` first if missing; never echo keys) and execute all automated setup steps back-to-back in native Windows PowerShell:
   - Run `./onboard.ps1` from this repository root. It installs/verifies Git, FFmpeg/FFprobe, Python 3.11–3.13, clones pinned `hermes-agent`, installs all required Python packages (`playwright`, `psutil`, `httpx`, `certifi`, `requests`, `pillow`, `pyyaml`, `pywin32`, `python-telegram-bot`) plus Playwright Chromium if Chrome is absent, creates `.local/chrome-profile` and `.local/config.json` (`--skip-intro` default), configures `.local/hermes-home` (NVIDIA model, Windows CA trust bundle, Git Bash, quiet Telegram), and creates the Desktop **`Start Hermes Agent`** shortcut. If any command fails, report the exact failing output and the exact next fix step.
   - If the student provided a 5–6s intro path, run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py intro --file "<INTRO_PATH>"` so every rendered video automatically prepends that intro before Scene 1 (`skip_intro: false`).
   - Run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py pair` and hand the student the exact printed `https://t.me/<bot>?start=<code>` link to tap **Start**.
3. **Ask how many Chrome browsers to open (at the end of automated setup, unless already answered):**
   - Ask: **"How many Chrome browsers do you want to open? Reply `1` (single account — best on 4 GB / low-RAM laptops) or `2` (two Chrome browsers — recommended on 8 GB+ RAM, where Browser 1 handles Flow + Vibes 1–60 + AI Studio and Browser 2 adds a 2nd Vibes account for Scenes 61–120 in parallel)."**
   - Remember `N` (`1` or `2`) for the final step, then launch Chrome immediately in non-blocking detached mode:
     `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count <N> --detach`
   - Check the JSON result (`visible`):
     - If `visible` is `true`, both Chrome windows (or Chrome 1) are open visibly on the student's desktop! Tell them: **"Chrome is open now — log into all accounts (Browser 1: Google Flow, Vibes, and Google AI Studio or ElevenLabs; plus Browser 2: your 2nd Vibes account if `2`) and tap Start on your Telegram link above. Reply `done` when you've finished logging into all of them and I'll set up everything!"**
     - If `visible` is `false` (an isolated agent sandbox hid/terminated the Chrome window — the command automatically cleans up hidden windows so nothing locks the profile), tell the student clearly and print the exact **quoted full-path** single command for their own terminal:
       - Command Prompt (`cmd.exe`): `cd /d "<REPO_PATH>" && .\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count <N> --detach`
       - PowerShell: `Set-Location "<REPO_PATH>"; .\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count <N> --detach`
       Ask them to log in across the opened Chrome browser(s) and reply **`done`** when finished.
4. **When the student replies `done` (logged into all accounts):**
   Run all remaining setup steps back-to-back automatically:
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --finish --count <N>` (gracefully closes any open login Chrome windows via `WM_CLOSE` so cookies flush cleanly and records `.local/config.json`, including `vibes_secondary` when `N == 2` or `.local/chrome-profile-2` is initialized).
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe runtime\manage.py configure`
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py doctor` (verify `onboarding_blockers` is `[]`, `chrome_profile_ready` is `true`, and if `2` was chosen `vibes_second_profile_ready` is `true`).
   - Do **not** launch `./start.ps1` inside a hidden/sandboxed agent shell where spawned Chrome (`2K` Flow / Vibes) would run hidden or die on shell exit. Tell the student everything is verified and ready, and to double-click **`Start Hermes Agent`** on their Desktop (or run `./start.ps1` in their own PowerShell window) and send **start automation** on Telegram.

Do not modify another Hermes installation or the user's personal Chrome profile. Never print `.env` files or keys. Do not enable an open Telegram bot.

On `start automation`, `make a horror video`, `continue`, `regenerate`, or a supplied script, read `skills/horror-studio/SKILL.md`. Only script intake/selection and the numbered Telegram scene-image gallery (`Continue` or `Regenerate N`) are creative checkpoints. All browser stages run deterministically via `python studio.py flow`, `python studio.py vibes`, `python studio.py tts`, and `python studio.py edit`.

Telegram stays quiet by default: send only required choices, brief deduplicated milestones via `runtime/notifications.py`, final video delivery, or actionable errors/login prompts.
