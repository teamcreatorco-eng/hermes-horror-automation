# Hermes Horror Automation

Read and follow `AGENTS.md` in this repository root. It is the shared authority for onboarding and production; do not create a separate Claude-specific workflow.

On `onboarding` or equivalent setup intent, read `docs/onboarding.md` and `AGENTS.md`, run `./onboard.ps1`, ask for optional 5–6s intro + Telegram pairing + `1` or `2` Chrome browsers (`studio.py login --count 1|2 --detach`), and on `done` run `studio.py login --finish`, `runtime/manage.py configure`, and `studio.py doctor`.

On `start automation`, a supplied script, `continue`, or regeneration, follow `skills/horror-studio/SKILL.md`. Keep credentials in ignored local env files and never print secrets.
