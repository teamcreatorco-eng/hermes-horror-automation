# Hermes Horror Automation

Read and follow `AGENTS.md` in this repository root. It is the shared authority for onboarding and production; do not create a separate Claude-specific workflow.

On `onboard`, `onboarding`, or equivalent setup intent, read `docs/onboarding.md` and `AGENTS.md`, immediately run `setup\onboard.py open-env` to open `.env` on the right side so the student can paste `NVIDIA_API_KEY`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_ALLOWED_USERS` (plus optional 5–6s intro + optional channel logo or `skip`), run `./onboard.ps1`, intro/logo or `--skip-intro`/`--skip-logo`, Telegram `pair`/`check-telegram`, and automatically open **both** Chrome accounts via `studio.py login --detach` (defaulting to `--count 2`); on `done`, run `studio.py login --finish`, `runtime/manage.py configure`, `setup/onboard.py check-telegram`, and `studio.py doctor`.

On `start automation`, a supplied script, `continue`, or regeneration, follow `skills/horror-studio/SKILL.md`. Keep credentials in ignored local env files and never print secrets.
