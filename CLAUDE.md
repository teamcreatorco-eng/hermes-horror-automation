# Hermes Horror Automation

Read and follow `AGENTS.md` in this repository root. It is the shared authority for onboarding and production; do not create a separate Claude-specific workflow.

On `onboard`, `onboarding`, or equivalent setup intent, read `docs/onboarding.md` and `AGENTS.md`, ask upfront for `NVIDIA_API_KEY` + Telegram (`TELEGRAM_BOT_TOKEN`, numeric Allow User ID `TELEGRAM_ALLOWED_USERS` or `pair`, and tapping Start in Telegram) + optional 5–6s intro + optional channel logo (either can be skipped) + `1` or `2` Chrome browsers, run everything automatically (`./onboard.ps1`, intro/logo or `--skip-intro`/`--skip-logo`, Telegram `pair`/`check-telegram`, `studio.py login --count 1|2 --detach`), and on `done` run `studio.py login --finish`, `runtime/manage.py configure`, `setup/onboard.py check-telegram`, and `studio.py doctor`.

On `start automation`, a supplied script, `continue`, or regeneration, follow `skills/horror-studio/SKILL.md`. Keep credentials in ignored local env files and never print secrets.
