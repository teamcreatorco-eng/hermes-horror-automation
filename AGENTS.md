# Student onboarding and horror production

Browser automation runs deterministically via Python Playwright (`studio.py`) in an isolated persistent profile (`.local/chrome-profile`, plus optional `.local/chrome-profile-2` for 2x dual-account Vibes split: Scenes `1–60` on Account 1 and `61–120` on Account 2). There is no browser MCP extension, extension token, or LLM turn-by-turn browser clicking.

On `onboard`, `onboard me`, `onboarding`, `setup`, `onboarding and everything is set up`, or right after cloning when a student wants everything set up automatically:
1. Read `docs/onboarding.md` and inspect `.env` and `.local/config.json` (never print secret values). If `.env` lacks keys or intro/logo choices haven't been provided yet, ask in **one upfront message** — the student only replies with their inputs and does ZERO manual setup commands:
   - **NVIDIA API key (`NVIDIA_API_KEY`)** (plus optional `GEMINI_API_KEY` vision fallback)
   - **Telegram bot token (`TELEGRAM_BOT_TOKEN`) + Allow User ID (`TELEGRAM_ALLOWED_USERS`)**: ask for both from `@BotFather` + their numeric Telegram user ID (or let them leave Allow User ID blank and say `pair` to auto-bind via one-click link), and tell them to tap **Start** in their bot chat so Telegram access works.
   - **Intro video (optional):** *"Do you have a 5–6s intro video (with audio) to attach to the start of every video? Share the file path, or say `skip` to start videos without an intro."*
   - **Channel logo (optional):** *"Do you have a channel logo PNG/JPG/WebP image to overlay in the bottom-right corner of every video? Share the file path, or say `skip` to render without a logo watermark."*
   - **Chrome browsers (`1` or `2`):** *"How many Chrome browsers do you want to open? Reply `1` (single account — best on 4 GB / low-RAM laptops) or `2` (recommended on 8 GB+ RAM — opens both Chromes together for 2x parallel Vibes/Pavo speed)."*
2. Once answered, write `NVIDIA_API_KEY`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_ALLOWED_USERS` (if provided) into `.env` silently (copying `.env.example` first if missing; never echo keys) and execute all automated setup steps back-to-back yourself in native Windows PowerShell:
   - Run `./onboard.ps1` from this repository root. It installs/verifies Git, FFmpeg/FFprobe, Python 3.11–3.13, clones pinned `hermes-agent`, installs all required Python packages (`playwright`, `psutil`, `httpx`, `certifi`, `requests`, `pillow`, `pyyaml`, `pywin32`, `python-telegram-bot`) plus Playwright Chromium if Chrome is absent, creates `.local/chrome-profile` and `.local/config.json` (`--skip-intro --skip-logo` defaults), configures `.local/hermes-home` (NVIDIA model, Windows CA trust bundle, Git Bash, quiet Telegram, and syncs `TELEGRAM_ALLOWED_USERS` + `TELEGRAM_HOME_CHANNEL` from `.env`), and creates the Desktop **`Start Hermes Agent`** shortcut. If any command fails, report the exact failing output and the exact next fix step.
   - Apply the student's **intro** and **logo** choices cleanly:
     - If they gave a 5–6s intro path, run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py intro --file "<INTRO_PATH>"` (`skip_intro: false`); if they said `skip`, keep/apply `--skip-intro` (`studio.py setup --skip-intro`).
     - If they gave a channel logo image path, run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py logo --file "<LOGO_PATH>"` (`skip_logo: false`); if they said `skip`, keep/apply `--skip-logo` (`studio.py setup --skip-logo`).
   - **Telegram pairing & access verification:**
     - If `TELEGRAM_ALLOWED_USERS` was provided (already synced into `.local/hermes-home/.env` by `configure`), run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py check-telegram`. If it reports the user hasn't tapped **Start** yet, give them the exact `https://t.me/<bot>` link to tap **Start**.
     - If `TELEGRAM_ALLOWED_USERS` was NOT provided, run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py pair` and hand the student the exact printed `https://t.me/<bot>?start=<code>` link to tap **Start**.
3. **Open Chrome browser(s) for platform login (`N` = `1` or `2`; ask `1` vs `2` only if not already answered in step 1):**
   - Launch Chrome immediately in non-blocking detached mode:
     `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count <N> --detach`
   - Check the JSON result (`visible`):
     - If `visible` is `true`, the Chrome window(s) are open visibly on the student's desktop. Tell them: **"Chrome is open now — please ensure you tapped Start on your Telegram bot link above and log into all opened platforms (Browser 1: ChatGPT, Google Flow, Vibes, and Google AI Studio or ElevenLabs — plus Pavo AI if using Pavo; and Browser 2: your 2nd Vibes/Pavo account if `2`). Reply `done` once you've signed into all of them and I'll finish everything!"**
     - If `visible` is `false` (an isolated agent sandbox hid/terminated the Chrome window — the command automatically cleans up hidden windows so nothing locks the profile), tell the student clearly and print the exact **quoted full-path** single command for their own terminal:
       - Command Prompt (`cmd.exe`): `cd /d "<REPO_PATH>" && .\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count <N> --detach`
       - PowerShell: `Set-Location "<REPO_PATH>"; .\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --count <N> --detach`
       Ask them to log in across the opened Chrome browser(s), tap **Start** on Telegram, and reply **`done`** when finished.
4. **When the student replies `done` (logged into all accounts):**
   Run all remaining setup steps back-to-back automatically:
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --finish --count <N>` (gracefully closes any open login Chrome windows via `WM_CLOSE` so cookies flush cleanly and records `.local/config.json`, including `vibes_secondary` when `N == 2` or `.local/chrome-profile-2` is initialized).
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe runtime\manage.py configure`
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py check-telegram` (confirms bot token + owner Telegram `/start` access are live)
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py doctor` (verify `onboarding_blockers` is `[]`, `nvidia_key_configured` is `true`, `telegram_token_configured` is `true`, `telegram_owner_paired` is `true`, `chrome_profile_ready` is `true`, and if `2` was chosen `vibes_second_profile_ready` is `true`).
   - Do **not** launch `./start.ps1` inside a hidden/sandboxed agent shell where spawned Chrome (`2K` Flow / Vibes) would run hidden or die on shell exit. Tell the student everything is verified and ready, and to double-click **`Start Hermes Agent`** on their Desktop (or run `./start.ps1` in their own PowerShell window) and send **start automation** on Telegram.

Do not modify another Hermes installation or the user's personal Chrome profile. Never print `.env` files or keys. Do not enable an open Telegram bot.

On `start automation`, `make a horror video`, `continue`, `regenerate`, or a supplied script, read `skills/horror-studio/SKILL.md`. Only script intake/selection and the numbered Telegram scene-image gallery (`Continue` or `Regenerate N`) are creative checkpoints. All browser stages run deterministically via `python studio.py flow`, `python studio.py vibes`, `python studio.py tts`, and `python studio.py edit`.

Telegram stays quiet by default: send only required choices, brief deduplicated milestones via `runtime/notifications.py`, final video delivery, or actionable errors/login prompts.
