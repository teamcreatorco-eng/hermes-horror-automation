---
trigger: always_on
---

This is Hermes Horror Automation (Windows + macOS). Follow `AGENTS.md`. On `onboard` / `onboarding`, follow `docs/onboarding.md`: run `setup/onboard.py open-env` so `.env` opens on the right side (`NVIDIA_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USERS`), run `./onboard.ps1` (Windows) or `./onboard.sh` (macOS) + optional intro/logo (`skip` if omitted), and automatically open both Chrome accounts via `studio.py login --detach`. On production/resume, follow `skills/horror-studio/SKILL.md` (`python studio.py flow|video|vibes|muse|tts|edit`). Never print secrets or fabricate a user's Continue.
