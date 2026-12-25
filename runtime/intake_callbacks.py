"""Owner-bound Telegram startup & story-choice inline buttons."""
import asyncio
import json
import secrets
from pathlib import Path

from runtime import settings as _settings
from runtime.operation_store import lock, save
from runtime.telegram_api import Telegram
from studio import core as c

_ORIG_CREDENTIALS = _settings.credentials
_intake_lock = asyncio.Lock()

_DURATION_OPTIONS = (
    (60, "1 min (60s)"),
    (120, "2 min (120s)"),
    (300, "5 min (300s)"),
    (600, "10 min (600s)"),
)


def _runtime_creds() -> dict[str, str]:
    if (_settings.credentials is not _ORIG_CREDENTIALS) or (
        Path(c.ROOT).resolve() == Path(_settings.ROOT).resolve()
        and Path(c.LOCAL).resolve() == Path(_settings.LOCAL).resolve()
    ):
        return _settings.credentials()
    values = _settings.read_env(c.ROOT / ".env")
    values.update(_settings.read_env(c.LOCAL / "hermes-home/.env"))
    return values


def _make_markup(keyboard: dict | None):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    if not keyboard:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(**btn) for btn in row] for row in keyboard["inline_keyboard"]]
    )


def start_keyboard(token: str) -> dict:
    prefix = f"hi:{token}:"
    return {
        "inline_keyboard": [
            [
                {"text": "1 min (60s)", "callback_data": prefix + "d:60"},
                {"text": "2 min (120s)", "callback_data": prefix + "d:120"},
            ],
            [
                {"text": "5 min (300s)", "callback_data": prefix + "d:300"},
                {"text": "10 min (600s)", "callback_data": prefix + "d:600"},
            ],
            [
                {"text": "I have my own script", "callback_data": prefix + "s:supplied"},
            ],
        ]
    }


def options_keyboard(token: str) -> dict:
    prefix = f"hi:{token}:"
    return {
        "inline_keyboard": [
            [
                {"text": "Pick Option 1", "callback_data": prefix + "o:a"},
                {"text": "Pick Option 2", "callback_data": prefix + "o:b"},
            ],
            [
                {"text": "Use my own script", "callback_data": prefix + "s:supplied"},
            ],
        ]
    }


def ideas_keyboard(token: str, count: int = 3) -> dict:
    prefix = f"hi:{token}:"
    buttons = [{"text": f"Pick Idea {i}", "callback_data": prefix + f"i:{i}"} for i in range(1, max(2, count) + 1)]
    return {"inline_keyboard": [buttons[:3], *([buttons[3:]] if len(buttons) > 3 else [])]}


def vibes_reset_keyboard(token: str) -> dict:
    prefix = f"hi:{token}:"
    return {
        "inline_keyboard": [
            [
                {"text": "🆕 New Vibes in Both (All Scenes)", "callback_data": prefix + "f:all"},
            ],
            [
                {"text": "▶️ New Vibes in Both (Remaining)", "callback_data": prefix + "f:rem"},
            ],
        ]
    }


def video_provider_keyboard(token: str) -> dict:
    prefix = f"hi:{token}:"
    return {
        "inline_keyboard": [
            [
                {"text": "🎥 Vibes.ai", "callback_data": prefix + "v:vibes"},
                {"text": "🎬 Muse.ai", "callback_data": prefix + "v:muse"},
            ]
        ]
    }


def send_provider_selection_card(request_id: str, headline: str = "Script received.") -> dict | None:
    """Send clickable Muse.ai vs Vibes.ai buttons after script text intake."""
    creds = _runtime_creds()
    bot_token = creds.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = creds.get("TELEGRAM_ALLOWED_USERS", "").strip()
    if not bot_token or ":" not in bot_token or not owner.isdigit():
        return None
    ctrl_file = c.LOCAL / "run-control.json"
    with lock(c.LOCAL / "run-control-lock"):
        ctrl = c.read(ctrl_file) if ctrl_file.exists() else {}
        token = ctrl.get("intake_token") or secrets.token_hex(6)
        ctrl["intake_token"] = token
        save(ctrl_file, ctrl)
    resp = Telegram(bot_token).call(
        "sendMessage",
        {
            "chat_id": owner,
            "text": f"{headline}\nWhich video generator do you want to use?",
            "reply_markup": json.dumps(video_provider_keyboard(token)),
        },
    )
    with lock(c.LOCAL / "run-control-lock"):
        ctrl = c.read(ctrl_file) if ctrl_file.exists() else {}
        if ctrl.get("id") == request_id:
            ctrl["provider_message_id"] = resp.get("message_id")
            ctrl["intake_token"] = token
            save(ctrl_file, ctrl)
    return resp


def has_elevenlabs_api_key() -> bool:
    """Return True only when a non-empty ELEVENLABS_API_KEY is configured in local .env files."""
    return bool((_runtime_creds().get("ELEVENLABS_API_KEY") or "").strip())


def tts_provider_keyboard(token: str) -> dict:
    prefix = f"hi:{token}:"
    return {
        "inline_keyboard": [
            [
                {"text": "🎙 Google AI Studio", "callback_data": prefix + "a:ai"},
                {"text": "⚡ ElevenLabs API", "callback_data": prefix + "a:el"},
            ]
        ]
    }


def send_start_card(request_id: str, *, video_provider: str | None = None) -> dict | None:
    """Send the single owner-bound startup card with Duration and Own Script buttons."""
    creds = _runtime_creds()
    bot_token = creds.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = creds.get("TELEGRAM_ALLOWED_USERS", "").strip()
    if not bot_token or ":" not in bot_token or not owner.isdigit():
        return None
    ctrl_file = c.LOCAL / "run-control.json"
    intake_token = secrets.token_hex(6)
    preset = video_provider if video_provider in ("muse", "vibes") else None
    text = (
        f'Pick a video duration ({ "Muse.ai" if preset == "muse" else "Vibes.ai" } selected — or tap "I have my own script"):'
        if preset
        else 'Pick a video duration (or tap "I have my own script"):'
    )
    resp = Telegram(bot_token).call(
        "sendMessage",
        {
            "chat_id": owner,
            "text": text,
            "reply_markup": json.dumps(start_keyboard(intake_token)),
        },
    )
    with lock(c.LOCAL / "run-control-lock"):
        ctrl = c.read(ctrl_file) if ctrl_file.exists() else {}
        if ctrl.get("id") == request_id:
            ctrl.update(
                intake_token=intake_token,
                intake_message_id=resp.get("message_id"),
                intake_owner=owner,
                intake_mode="awaiting_choice",
                intake_card_sent=True,
                followup_dispatched=False,
            )
            if preset:
                ctrl["video_provider"] = preset
            save(ctrl_file, ctrl)
    return {"message_id": resp.get("message_id"), "token": intake_token}


def send_story_options_card(
    project: str | Path,
    option1_title: str,
    option1_text: str,
    option2_title: str,
    option2_text: str,
) -> dict:
    """Send one clean message presenting Story Option 1 and Option 2 with clickable Pick buttons."""
    path, _, _ = c.project(project)
    creds = _runtime_creds()
    bot_token = creds.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = creds.get("TELEGRAM_ALLOWED_USERS", "").strip()
    c.need(bot_token and ":" in bot_token and owner.isdigit(), "Telegram owner/bot token required")

    ctrl_file = c.LOCAL / "run-control.json"
    options_token = secrets.token_hex(6)
    t1 = " ".join((option1_title or "Option 1").split())[:120]
    s1 = " ".join((option1_text or "").split())[:900]
    t2 = " ".join((option2_title or "Option 2").split())[:120]
    s2 = " ".join((option2_text or "").split())[:900]
    body = (
        "Pick your story option:\n\n"
        f"Question 1 (Option 1) — {t1}\n{s1}\n\n"
        f"Question 2 (Option 2) — {t2}\n{s2}"
    )[:3900]

    resp = Telegram(bot_token).call(
        "sendMessage",
        {
            "chat_id": owner,
            "text": body,
            "reply_markup": json.dumps(options_keyboard(options_token)),
        },
    )
    with lock(c.LOCAL / "run-control-lock"):
        ctrl = c.read(ctrl_file) if ctrl_file.exists() else {}
        ctrl.update(
            options_token=options_token,
            options_message_id=resp.get("message_id"),
            options_owner=owner,
            options_project=str(path),
            options_picked=None,
        )
        save(ctrl_file, ctrl)
    return {"sent": True, "message_id": resp.get("message_id")}


def send_story_ideas_card(
    project: str | Path,
    ideas: list[dict],
    *,
    category: str = "",
) -> dict:
    """Send 3–4 ChatGPT story ideas with clickable Pick Idea 1/2/3 buttons to the Telegram owner."""
    path, _, _ = c.project(project)
    creds = _runtime_creds()
    bot_token = creds.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = creds.get("TELEGRAM_ALLOWED_USERS", "").strip()
    c.need(bot_token and ":" in bot_token and owner.isdigit(), "Telegram owner/bot token required")

    ctrl_file = c.LOCAL / "run-control.json"
    options_token = secrets.token_hex(6)
    blocks = []
    for idx, row in enumerate(ideas[:4], 1):
        title = " ".join(str(row.get("title") or f"Idea {idx}").split())[:140]
        hook = " ".join(str(row.get("hook") or "").split())[:220]
        brief = " ".join(str(row.get("brief") or row.get("summary") or "").split())[:420]
        monster = " ".join(str(row.get("monster") or "").split())[:100]
        parts = [f"Idea {idx} — {title}"]
        if hook:
            parts.append(f"Hook: {hook}")
        if monster:
            parts.append(f"Entity: {monster}")
        if brief:
            parts.append(brief)
        blocks.append("\n".join(parts))

    header = f"Category: {category}\n\n" if category else ""
    body = ("Which idea do you like?\n\n" + header + "\n\n".join(blocks))[:3900]
    resp = Telegram(bot_token).call(
        "sendMessage",
        {
            "chat_id": owner,
            "text": body,
            "reply_markup": json.dumps(ideas_keyboard(options_token, count=len(ideas[:4]))),
        },
    )
    with lock(c.LOCAL / "run-control-lock"):
        ctrl = c.read(ctrl_file) if ctrl_file.exists() else {}
        ctrl.update(
            options_token=options_token,
            options_message_id=resp.get("message_id"),
            options_owner=owner,
            options_project=str(path),
            options_picked=None,
            ideas_count=len(ideas[:4]),
        )
        save(ctrl_file, ctrl)
    return {"sent": True, "message_id": resp.get("message_id"), "ideas": len(ideas[:4])}


def send_vibes_reset_card(project: str | Path, *, reason: str = "") -> dict | None:
    """Send clickable Telegram buttons to open brand-new Vibes projects in both Chromes keeping Flow images."""
    path, plan, state = c.project(project)
    creds = _runtime_creds()
    bot_token = creds.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = creds.get("TELEGRAM_ALLOWED_USERS", "").strip()
    if not bot_token or ":" not in bot_token or not owner.isdigit():
        return None
    ctrl_file = c.LOCAL / "run-control.json"
    token = secrets.token_hex(6)
    done_count = sum(
        1
        for s in plan.get("scenes", [])
        if state.get("selections", {}).get(str(s["scene"]), {}).get("plan_sha256") == c.plan_hash(plan)
    )
    total_count = len(plan.get("scenes", []))
    header = (f"{reason.strip()}\n\n" if reason.strip() else "")
    body = (
        f"{header}"
        f"Project: {plan.get('title', path.parent.name)} ({path.parent.name})\n"
        f"Flow images locked ({total_count} scenes), videos saved: {done_count}/{total_count}.\n"
        "Tap below to keep ONLY this project's images and create brand-new Vibes.ai projects in both Chrome accounts:"
    )[:3900]
    resp = Telegram(bot_token).call(
        "sendMessage",
        {
            "chat_id": owner,
            "text": body,
            "reply_markup": json.dumps(vibes_reset_keyboard(token)),
        },
    )
    with lock(c.LOCAL / "run-control-lock"):
        ctrl = c.read(ctrl_file) if ctrl_file.exists() else {}
        ctrl.update(
            vibes_reset_token=token,
            vibes_reset_message_id=resp.get("message_id"),
            vibes_reset_owner=owner,
            vibes_reset_project=str(path),
            vibes_reset_picked=None,
        )
        save(ctrl_file, ctrl)
    return {"sent": True, "message_id": resp.get("message_id"), "project": str(path)}


def send_tts_provider_card(project: str | Path) -> dict:
    """Show Google AI Studio vs ElevenLabs API choice in Telegram ONLY when ELEVENLABS_API_KEY exists in .env."""
    if not has_elevenlabs_api_key():
        return {"asked": False, "provider": "google-ai-studio", "reason": "no_elevenlabs_api_key"}
    path, plan, _ = c.project(project)
    creds = _runtime_creds()
    bot_token = creds.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = creds.get("TELEGRAM_ALLOWED_USERS", "").strip()
    if not bot_token or ":" not in bot_token or not owner.isdigit():
        return {"asked": False, "provider": "google-ai-studio", "reason": "no_telegram_credentials"}
    ctrl_file = c.LOCAL / "run-control.json"
    token = secrets.token_hex(6)
    body = (
        f"Project: {plan.get('title', path.parent.name)}\n"
        "Choose which voiceover provider to use:\n"
        "• Google AI Studio (Riko — Chrome browser)\n"
        "• ElevenLabs API (using ELEVENLABS_API_KEY from your .env)"
    )[:3900]
    resp = Telegram(bot_token).call(
        "sendMessage",
        {
            "chat_id": owner,
            "text": body,
            "reply_markup": json.dumps(tts_provider_keyboard(token)),
        },
    )
    with lock(c.LOCAL / "run-control-lock"):
        ctrl = c.read(ctrl_file) if ctrl_file.exists() else {}
        ctrl.update(
            tts_provider_token=token,
            tts_provider_message_id=resp.get("message_id"),
            tts_provider_owner=owner,
            tts_provider_project=str(path),
            tts_provider_picked=None,
        )
        save(ctrl_file, ctrl)
    return {"asked": True, "sent": True, "message_id": resp.get("message_id"), "project": str(path)}


def clear_pending_markup(message_id) -> None:
    """Best-effort removal of stale inline buttons if the owner replies by text instead of tapping."""
    if not message_id:
        return
    creds = _runtime_creds()
    bot_token = creds.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = creds.get("TELEGRAM_ALLOWED_USERS", "").strip()
    if not bot_token or ":" not in bot_token or not owner.isdigit():
        return
    try:
        Telegram(bot_token).call(
            "editMessageReplyMarkup",
            {"chat_id": owner, "message_id": int(message_id), "reply_markup": json.dumps({"inline_keyboard": []})},
        )
    except Exception:
        pass


def _duration_scene_guidance(target_seconds: int | None) -> tuple[int, int, int]:
    """Return (min_scenes, recommended_scenes, min_words) for scratch storyboards."""
    if not isinstance(target_seconds, int) or target_seconds < 45:
        return 4, 4, 20
    min_scenes = max(4, round(target_seconds / 5.5))
    rec_scenes = max(min_scenes, round(target_seconds / 5.0))
    min_words = max(20, round(min_scenes * 5.0))
    return min_scenes, rec_scenes, min_words


def _build_followup_prompt(
    request_id: str,
    kind: str,
    arg: str,
    project_path: str | None = None,
    *,
    video_provider: str = "vibes",
) -> tuple[str, str]:
    provider = video_provider if video_provider in ("vibes", "muse") else "vibes"
    provider_label = "Muse.ai" if provider == "muse" else "Vibes.ai"
    if kind == "d":
        target_sec = int(arg)
        mins = target_sec // 60
        label = f"Duration selected: {mins} min ({arg}s) via {provider_label}."
        prompt = (
            f"[Fresh generation request {request_id}]\n"
            f"Owner clicked button: NEW STORY, target duration = {arg} seconds ({provider_label}).\n"
            "Use the ChatGPT + Google Flow Agent pipeline.\n"
            f"1. Run: python studio.py new --title \"Hindi Folk Horror\" --source scratch --duration {arg} --video-provider {provider} --workflow chatgpt --request-id {request_id}\n"
            "2. Run: python studio.py chatgpt-ideas --project PROJECT/plan.json "
            "(picks a fresh folk-horror category, sends 1-IDEA-GENERATION with 3 ideas to ChatGPT, and sends clickable Idea buttons to Telegram automatically).\n"
            "3. Stop immediately after sending those buttons and output ONLY [[SILENT]] so no extra Telegram message is sent."
        )
        return label, prompt
    if kind == "i":
        idx_num = str(arg).strip()
        proj_note = f"Project: {project_path}\n" if project_path else ""
        label = "Generating your storyboard..."
        prompt = (
            f"[Story idea button clicked: idea-{idx_num}]\n"
            f"{proj_note}"
            f"The owner picked Idea {idx_num} (idea-{idx_num}). The Telegram card already says \"Generating your storyboard...\"; do NOT send another storyboard message.\n"
            f"1. Run: python studio.py chatgpt-build --project PROJECT/plan.json --idea idea-{idx_num} "
            "(runs 3-STORY in Hinglish -> 4-CHARACTER IMAGE PROMPTS -> 5-BACKGROUND IMAGE PROMPTS -> 6-ANIMATION PROMPTS verbatim in the saved ChatGPT thread, then compiles visual-prompts.json).\n"
            "2. Immediately run: python studio.py flow-agent --project PROJECT/plan.json "
            "(updates Telegram in-place with \"Generating your images...\" and sends all scene images + Continue buttons).\n"
            "3. Output ONLY [[SILENT]] once flow-agent finishes and wait for the owner's Telegram gallery Continue before running `studio.py video`, `studio.py tts-provider` / `studio.py tts`, and `studio.py edit`."
        )
        return label, prompt
    if kind == "s":
        label = f"Generating your storyboard via {provider_label}..."
        prompt = (
            f"[Fresh generation request {request_id}]\n"
            f"Owner pasted their OWN SCRIPT below ({provider_label}). "
            f"Preserve every line verbatim with studio.py new --source supplied --video-provider {provider} --request-id {request_id}.\n"
            "Do NOT read prompt markdown files first.\n"
            f"1. Run: python studio.py new --title \"Hindi Folk Horror\" --source supplied --video-provider {provider} --request-id {request_id}\n"
            "2. Save the owner's exact script into plan.json script_options, "
            "run `python studio.py build-storyboard --project PROJECT/plan.json --source supplied` and `python studio.py flow --project PROJECT/plan.json`.\n"
            "3. Output ONLY [[SILENT]] once images finish.\n"
            f"Original owner script:\n{arg}"
        )
        return label, prompt
    if kind == "f":
        mode_flag = " --fresh-vibes --all-scenes" if arg == "all" else " --fresh-vibes"
        scope_desc = "all scenes cleanly (keeping Flow images)" if arg == "all" else "remaining scenes (keeping Flow images and completed clips)"
        label = f"Creating fresh Vibes.ai projects in both Chrome profiles ({scope_desc})..."
        prompt = (
            f"[Fresh Vibes projects button clicked: {arg}]\n"
            f"Project: {project_path}\n"
            "Do NOT create a new project with studio.py new and do NOT regenerate Flow images.\n"
            f"1. Run: python studio.py vibes --project {project_path}{mode_flag}\n"
            f"2. After all scenes succeed, run `python studio.py tts-provider --project {project_path}`: if it returns {{\"asked\": true}}, stop with [[SILENT]] and wait for the owner's tap; otherwise run `python studio.py tts --project {project_path}` then `python studio.py edit --project {project_path}`.\n"
            "3. Output ONLY [[SILENT]] after delivery."
        )
        return label, prompt
    if kind == "a":
        chosen = "elevenlabs" if arg == "el" else "google-ai-studio"
        chosen_label = "ElevenLabs API" if arg == "el" else "Google AI Studio (Riko)"
        label = f"Voiceover provider selected: {chosen_label}. Generating voiceover..."
        prompt = (
            f"[Voiceover provider button clicked: {chosen}]\n"
            f"Project: {project_path}\n"
            f"1. Run: python studio.py tts --project {project_path} --provider {chosen}\n"
            f"2. Run: python studio.py edit --project {project_path}\n"
            "3. Output ONLY [[SILENT]] after delivery (studio.py edit sends the video to Telegram and opens it on PC automatically)."
        )
        return label, prompt
    choice = "option-a" if arg == "a" else "option-b"
    num = "1" if arg == "a" else "2"
    proj_note = f"Project: {project_path}\n" if project_path else ""
    target_sec = None
    if project_path and Path(project_path).is_file():
        try:
            plan_doc = json.loads(Path(project_path).read_text(encoding="utf-8"))
            target_sec = plan_doc.get("target_seconds")
        except Exception:
            target_sec = None
    min_scenes, rec_scenes, min_words = _duration_scene_guidance(target_sec)
    label = "Generating your storyboard..."
    prompt = (
        f"[Story option button clicked: {choice}]\n"
        f"{proj_note}"
        f"The owner picked Option {num} ({choice}). The Telegram card already says \"Generating your storyboard...\"; do NOT send another storyboard message or read reference markdown files first.\n"
        f"1. Run: python studio.py build-storyboard --project PROJECT/plan.json --source {choice} "
        f"(builds full {min_scenes}-{rec_scenes} scenes & >= {min_words} Hindi words in parallel, validates, accepts, and compiles visual-prompts.json automatically).\n"
        "2. Immediately run: python studio.py flow --project PROJECT/plan.json\n"
        "3. Output ONLY [[SILENT]] once images finish."
    )
    return label, prompt


async def handle(adapter, update) -> None:
    """Validate and route hi:<token>:<kind>:<arg> intake callbacks through Hermes adapter."""
    query = update.callback_query
    message = getattr(query, "message", None)
    user = getattr(query, "from_user", None)
    chat_id = getattr(message, "chat_id", None)
    chat_type = str(getattr(getattr(message, "chat", None), "type", ""))
    user_id = str(getattr(user, "id", ""))
    thread = getattr(message, "message_thread_id", None)
    try:
        creds = _runtime_creds()
        owner = creds.get("TELEGRAM_ALLOWED_USERS", "").strip()
        c.need(
            owner.isdigit() and user_id == str(chat_id) == owner and chat_type == "private",
            "Only the bound owner in their private chat can use these controls",
        )
        c.need(
            adapter._is_callback_user_authorized(
                user_id,
                chat_id=chat_id,
                chat_type=chat_type,
                thread_id=str(thread) if thread is not None else None,
                user_name=getattr(user, "first_name", None),
            ),
            "Telegram owner is not authorized",
        )
        c.need(thread is None, "Use the private-chat session card")

        parts = str(getattr(query, "data", "")).split(":")
        c.need(len(parts) == 4 and parts[0] == "hi", "Invalid intake button")
        _, token, kind, arg = parts
        c.need(kind in ("d", "s", "v", "o", "i", "f", "a"), "Unknown intake button")

        edit_markup = None
        ctrl_file = c.LOCAL / "run-control.json"
        async with _intake_lock:
            with lock(c.LOCAL / "run-control-lock"):
                ctrl = c.read(ctrl_file) if ctrl_file.exists() else {}
                msg_id = str(getattr(message, "message_id", ""))
                if kind in ("d", "s"):
                    matches_start = (
                        ctrl.get("status") == "awaiting_intake"
                        and ctrl.get("intake_token") == token
                        and str(ctrl.get("intake_message_id")) == msg_id
                        and not ctrl.get("followup_dispatched")
                    )
                    matches_options_own = (
                        kind == "s"
                        and ctrl.get("options_token") == token
                        and str(ctrl.get("options_message_id")) == msg_id
                        and not ctrl.get("options_picked")
                    )
                    c.need(matches_start or matches_options_own, "This button has expired; send /new to start fresh")
                    if kind == "d":
                        c.need(arg in {"60", "120", "300", "600"}, "Unsupported duration button")
                        preset_vp = ctrl.get("video_provider") if ctrl.get("video_provider") in ("muse", "vibes") else None
                        if preset_vp:
                            ctrl["followup_dispatched"] = True
                            ctrl["pending_intake_kind"] = "duration"
                            ctrl["pending_duration"] = arg
                            ctrl["intake_mode"] = f"duration:{arg}:{preset_vp}"
                            save(ctrl_file, ctrl)
                            ack_text = f"{int(arg) // 60} min ({'Muse.ai' if preset_vp == 'muse' else 'Vibes.ai'}) selected"
                            edit_text, dispatch_text = _build_followup_prompt(ctrl["id"], "d", arg, video_provider=preset_vp)
                        else:
                            ctrl["intake_mode"] = "awaiting_provider"
                            ctrl["pending_intake_kind"] = "duration"
                            ctrl["pending_duration"] = arg
                            ctrl["followup_dispatched"] = False
                            save(ctrl_file, ctrl)
                            ack_text = f"{int(arg) // 60} min selected"
                            edit_text = (
                                f"Duration selected: {int(arg) // 60} min ({arg}s).\n"
                                "Which video generator do you want to use?"
                            )
                            edit_markup = video_provider_keyboard(token)
                            dispatch_text = ""
                    else:
                        ctrl["intake_mode"] = "awaiting_script"
                        if matches_options_own:
                            ctrl["status"] = "awaiting_intake"
                            ctrl["followup_dispatched"] = False
                            ctrl["options_picked"] = "supplied"
                            ctrl["intake_token"] = token
                        save(ctrl_file, ctrl)
                        ack_text = "Send your Hindi script next"
                        edit_text = "Send or paste your Hindi script now:"
                        dispatch_text = ""
                elif kind == "v":
                    c.need(arg in ("muse", "vibes"), "Invalid video generator choice")
                    valid_msgs = {
                        str(ctrl.get("intake_message_id") or ""),
                        str(ctrl.get("provider_message_id") or ""),
                    }
                    c.need(
                        ctrl.get("status") == "awaiting_intake"
                        and ctrl.get("intake_token") == token
                        and msg_id in valid_msgs
                        and not ctrl.get("followup_dispatched")
                        and ctrl.get("pending_intake_kind") in ("duration", "script"),
                        "This button has expired; send /new to start fresh",
                    )
                    ctrl["followup_dispatched"] = True
                    ctrl["video_provider"] = arg
                    request_id = ctrl["id"]
                    pending_kind = ctrl.get("pending_intake_kind")
                    if pending_kind == "duration":
                        dur = str(ctrl.get("pending_duration") or "120")
                        ctrl["intake_mode"] = f"duration:{dur}:{arg}"
                        save(ctrl_file, ctrl)
                        edit_text, dispatch_text = _build_followup_prompt(request_id, "d", dur, video_provider=arg)
                    else:
                        script_text = str(ctrl.get("pending_supplied_script") or "")
                        ctrl["intake_mode"] = f"script:{arg}"
                        save(ctrl_file, ctrl)
                        edit_text, dispatch_text = _build_followup_prompt(request_id, "s", script_text, video_provider=arg)
                    ack_text = f"{'Muse.ai' if arg == 'muse' else 'Vibes.ai'} selected"
                elif kind == "f":
                    c.need(arg in ("all", "rem"), "Invalid Vibes reset option")
                    c.need(
                        ctrl.get("vibes_reset_token") == token
                        and str(ctrl.get("vibes_reset_message_id")) == msg_id
                        and not ctrl.get("vibes_reset_picked"),
                        "This Vibes reset button has expired",
                    )
                    project_path = ctrl.get("vibes_reset_project") or ctrl.get("active_project")
                    c.need(project_path and Path(project_path).is_file(), "Target project not found")
                    ctrl["vibes_reset_picked"] = arg
                    ctrl["status"] = "active"
                    ctrl["active_project"] = str(Path(project_path).resolve())
                    save(ctrl_file, ctrl)
                    cfg = c.config()
                    try:
                        cfg["current_project"] = Path(project_path).resolve().relative_to(c.ROOT.resolve()).as_posix()
                        c.save(c.LOCAL / "config.json", cfg)
                    except Exception:
                        pass
                    ack_text = "Starting fresh Vibes projects in both Chromes"
                    edit_text, dispatch_text = _build_followup_prompt(ctrl.get("id", ""), "f", arg, project_path)
                elif kind == "a":
                    c.need(arg in ("ai", "el"), "Invalid voiceover provider button")
                    c.need(
                        ctrl.get("tts_provider_token") == token
                        and str(ctrl.get("tts_provider_message_id")) == msg_id
                        and not ctrl.get("tts_provider_picked"),
                        "This voiceover provider button has expired",
                    )
                    project_path = ctrl.get("tts_provider_project") or ctrl.get("active_project")
                    c.need(project_path and Path(project_path).is_file(), "Target project not found")
                    chosen = "elevenlabs" if arg == "el" else "google-ai-studio"
                    ctrl["tts_provider_picked"] = chosen
                    ctrl["status"] = "active"
                    ctrl["active_project"] = str(Path(project_path).resolve())
                    save(ctrl_file, ctrl)
                    try:
                        with lock(Path(project_path).parent):
                            p_file, _, p_state = c.project(project_path)
                            p_state["tts_provider_choice"] = chosen
                            c.update(p_file, p_state)
                    except Exception:
                        pass
                    ack_text = "ElevenLabs API selected" if arg == "el" else "Google AI Studio selected"
                    edit_text, dispatch_text = _build_followup_prompt(ctrl.get("id", ""), "a", arg, project_path)
                elif kind == "i":
                    c.need(arg in ("1", "2", "3", "4"), "Invalid story idea")
                    c.need(
                        ctrl.get("options_token") == token
                        and str(ctrl.get("options_message_id")) == msg_id
                        and not ctrl.get("options_picked"),
                        "This story idea button has expired",
                    )
                    ctrl["options_picked"] = f"idea-{arg}"
                    project_path = ctrl.get("options_project") or ctrl.get("active_project")
                    request_id = ctrl.get("id", "")
                    save(ctrl_file, ctrl)
                    ack_text = f"Idea {arg} picked"
                    edit_text, dispatch_text = _build_followup_prompt(request_id, "i", arg, project_path)
                else:
                    c.need(arg in ("a", "b"), "Invalid story option")
                    c.need(
                        ctrl.get("options_token") == token
                        and str(ctrl.get("options_message_id")) == msg_id
                        and not ctrl.get("options_picked"),
                        "This story option button has expired",
                    )
                    ctrl["options_picked"] = "option-a" if arg == "a" else "option-b"
                    project_path = ctrl.get("options_project") or ctrl.get("active_project")
                    request_id = ctrl.get("id", "")
                    save(ctrl_file, ctrl)
                    ack_text = f"Option {'1' if arg == 'a' else '2'} picked"
                    edit_text, dispatch_text = _build_followup_prompt(request_id, "o", arg, project_path)

        try:
            await query.answer(text=ack_text)
        except Exception:
            pass
        try:
            await query.edit_message_text(text=edit_text, reply_markup=_make_markup(edit_markup))
        except Exception:
            try:
                await query.edit_message_reply_markup(reply_markup=_make_markup(edit_markup))
            except Exception:
                pass

        if dispatch_text:
            from gateway.platforms.base import MessageEvent

            source = adapter.build_source(
                chat_id=owner,
                chat_type="dm",
                user_id=user_id,
                user_name=getattr(user, "full_name", None),
                message_id=str(message.message_id),
            )
            event = MessageEvent(
                text=dispatch_text,
                source=source,
                raw_message=update,
                message_id=str(getattr(message, "message_id", "0")),
                platform_update_id=getattr(update, "update_id", None),
                reply_to_message_id=str(getattr(message, "message_id", "0")),
            )
            await adapter.handle_message(event)
    except ValueError:
        await query.answer(text="Button expired or unavailable. Type your reply or send /new.", show_alert=True)
