# Student onboarding and horror production

Browser automation runs deterministically via Python Playwright (`studio.py`) in an isolated persistent profile (`.local/chrome-profile`, plus optional `.local/chrome-profile-2` for 2x dual-account Vibes split: Scenes `1–60` on Account 1 and `61–120` on Account 2). There is no browser MCP extension, extension token, or LLM turn-by-turn browser clicking.

On `onboard`, `onboard me`, `onboarding`, `setup`, `onboarding and everything is set up`, or right after cloning when a student wants everything set up automatically:
1. Read `docs/onboarding.md`, immediately create/open `.env` in the editor pane on the right side via `setup\onboard.py open-env` (use `.\.local\runtime\hermes-agent\venv\Scripts\python.exe` if installed, else `py -3 setup\onboard.py open-env` / `python setup\onboard.py open-env` — never print secret values), and inspect the JSON `missing_keys` + `.local/config.json`:
   - If `NVIDIA_API_KEY` or `TELEGRAM_BOT_TOKEN` (or `TELEGRAM_ALLOWED_USERS` unless pairing via link) is missing, ask in **one upfront message** — linking `[.env](file:///.../.env)` and telling the student to simply paste directly into the `.env` file opened on the right side and press `Ctrl+S`:
     - **`NVIDIA_API_KEY`** (plus optional `GEMINI_API_KEY` vision fallback)
     - **Telegram access:** **`TELEGRAM_BOT_TOKEN`** (from `@BotFather`) + numeric **Allow User ID (`TELEGRAM_ALLOWED_USERS`)** (or leave blank to auto-bind via `pair`), and tap **Start** once in their Telegram bot chat.
     - **Intro video (optional):** *"Do you have a 5–6s intro video (with audio) to attach to the start of every video? Share the file path, or say `skip`."*
     - **Channel logo (optional):** *"Do you have a channel logo PNG/JPG/WebP image for the bottom-right corner? Share the file path, or say `skip`."*
   - Wait for them to save `.env` and reply (plus intro/logo choice or `skip`). Never ask `1` vs `2` Chrome windows unless they explicitly request single-Chrome mode on low-RAM — onboarding automatically opens **both** Chrome accounts (`--count 2` default).
2. Once `.env` has keys, execute all automated setup steps back-to-back yourself in native Windows PowerShell:
   - Run `./onboard.ps1` from this repository root. It installs/verifies Git, FFmpeg/FFprobe, Python 3.11–3.13, clones pinned `hermes-agent`, installs all required Python packages (`playwright`, `psutil`, `httpx`, `certifi`, `requests`, `pillow`, `pyyaml`, `pywin32`, `python-telegram-bot`) plus Playwright Chromium if Chrome is absent, creates `.local/chrome-profile` and `.local/config.json` (`--skip-intro --skip-logo` defaults), configures `.local/hermes-home` (NVIDIA model, Windows CA trust bundle, Git Bash, quiet Telegram, and syncs `TELEGRAM_ALLOWED_USERS` + `TELEGRAM_HOME_CHANNEL` from `.env`), and creates the Desktop **`Start Hermes Agent`** shortcut. If any command fails, report the exact failing output and the exact next fix step.
   - Apply the student's **intro** and **logo** choices cleanly:
     - If they gave a 5–6s intro path, run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py intro --file "<INTRO_PATH>"` (`skip_intro: false`); if they said `skip` (or omitted), apply `studio.py setup --skip-intro`.
     - If they gave a channel logo image path, run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py logo --file "<LOGO_PATH>"` (`skip_logo: false`); if they said `skip` (or omitted), apply `studio.py setup --skip-logo`.
   - **Telegram pairing & access verification:**
     - If `TELEGRAM_ALLOWED_USERS` was provided (already synced into `.local/hermes-home/.env` by `configure`), run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py check-telegram`. If it reports the user hasn't tapped **Start** yet, give them the exact `https://t.me/<bot>` link to tap **Start**.
     - If `TELEGRAM_ALLOWED_USERS` was NOT provided, run `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py pair` and hand the student the exact printed `https://t.me/<bot>?start=<code>` link to tap **Start**.
3. **Automatically open BOTH Chrome accounts for platform login (`studio.py login --detach`, which defaults to `--count 2`):**
   - Immediately launch both Chrome profiles in non-blocking detached mode:
     `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --detach`
     *(Pass `--count 1 --detach` only if the user explicitly requests single-Chrome mode.)*
   - Check the JSON result (`visible`):
     - If `visible` is `true`, both Chrome windows are open visibly on the student's desktop. Tell them: **"Both Chrome accounts are open now — please log into all platforms (Browser 1: ChatGPT, Google Flow, Vibes, and Google AI Studio or ElevenLabs; Browser 2: your 2nd Vibes/Pavo account) and confirm you tapped Start on your Telegram bot. Reply `done` once you've signed into both!"**
     - If `visible` is `false` (an isolated agent sandbox hid/terminated the Chrome windows — the command automatically cleans up hidden windows so nothing locks the profiles), tell the student clearly and print the exact **quoted full-path** single command for their own terminal:
       - Command Prompt (`cmd.exe`): `cd /d "<REPO_PATH>" && .\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --detach`
       - PowerShell: `Set-Location "<REPO_PATH>"; .\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --detach`
       Ask them to log in across both opened Chrome browsers, tap **Start** on Telegram, and reply **`done`** when finished.
4. **When the student replies `done` (logged into all accounts):**
   Run all remaining setup steps back-to-back automatically:
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py login --finish` (gracefully closes open login Chrome windows via `WM_CLOSE` so cookies flush cleanly and records `.local/config.json`, including `vibes_secondary` for Browser 2).
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe runtime\manage.py configure`
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe setup\onboard.py check-telegram` (confirms bot token + owner Telegram `/start` access are live)
   - `.\.local\runtime\hermes-agent\venv\Scripts\python.exe studio.py doctor` (verify `onboarding_blockers` is `[]`, `nvidia_key_configured` is `true`, `telegram_token_configured` is `true`, `telegram_owner_paired` is `true`, `chrome_profile_ready` is `true`, and `vibes_second_profile_ready` is `true`).
   - Do **not** launch `./start.ps1` inside a hidden/sandboxed agent shell where spawned Chrome (`2K` Flow / Vibes) would run hidden or die on shell exit. Tell the student everything is verified and ready, and to double-click **`Start Hermes Agent`** on their Desktop (or run `./start.ps1` in their own PowerShell window) and send **start automation** on Telegram.

Do not modify another Hermes installation or the user's personal Chrome profile. Never print `.env` files or keys. Do not enable an open Telegram bot.

On `start automation`, `make a horror video`, `continue`, `regenerate`, or a supplied script, read `skills/horror-studio/SKILL.md`. Only script intake/selection and the numbered Telegram scene-image gallery (`Continue` or `Regenerate N`) are creative checkpoints. All browser stages run deterministically via `python studio.py flow`, `python studio.py vibes`, `python studio.py tts`, and `python studio.py edit`.

Telegram stays quiet by default: send only required choices, brief deduplicated milestones via `runtime/notifications.py`, final video delivery, or actionable errors/login prompts.
