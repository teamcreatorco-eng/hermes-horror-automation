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


def send_start_card(request_id: str) -> dict | None:
    """Send the single owner-bound startup card with Duration and Own Script buttons."""
    creds = _runtime_creds()
    bot_token = creds.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = creds.get("TELEGRAM_ALLOWED_USERS", "").strip()
    if not bot_token or ":" not in bot_token or not owner.isdigit():
        return None
    ctrl_file = c.LOCAL / "run-control.json"
    intake_token = secrets.token_hex(6)
    text = (
        "Started a new video session.\n"
        "Tap a button below (no need to type):\n"
        "• Pick a duration -> I will show Story Option 1 & Option 2\n"
        "• Or tap \"I have my own script\" to paste your script"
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


def _build_followup_prompt(request_id: str, kind: str, arg: str, project_path: str | None = None) -> tuple[str, str]:
    if kind == "d":
        target_sec = int(arg)
        mins = target_sec // 60
        min_scenes, rec_scenes, min_words = _duration_scene_guidance(target_sec)
        label = f"Duration selected: {mins} min ({arg}s). Writing Story Option 1 & Option 2..."
        prompt = (
            f"[Fresh generation request {request_id}]\n"
            f"Owner clicked button: NEW STORY, target duration = {arg} seconds.\n"
            "Do NOT read prompt markdown files first.\n"
            f"1. Run: python studio.py new --title \"Hindi Folk Horror\" --source scratch --duration {arg} --request-id {request_id}\n"
            f"2. Run: python studio.py draft-options --project PROJECT/plan.json (chosen story will expand to {min_scenes}-{rec_scenes} scenes and >= {min_words} words).\n"
            "3. Send clickable buttons directly from plan.json by running:\n"
            "   python runtime/notifications.py options --project PROJECT/plan.json\n"
            "4. Stop immediately after sending those buttons and wait for the owner's click. Do NOT send a duplicate chat message or ask extra questions."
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
    label = f"Selected Option {num}. Generating a storyboard..."
    prompt = (
        f"[Story option button clicked: {choice}]\n"
        f"{proj_note}"
        f"The owner picked Option {num} ({choice}). Do NOT read reference markdown files first.\n"
        "1. Immediately announce storyboard start once: python runtime/notifications.py stage --project PROJECT/plan.json --name storyboard\n"
        f"2. Run: python studio.py build-storyboard --project PROJECT/plan.json --source {choice} "
        f"(builds full {min_scenes}-{rec_scenes} scenes & >= {min_words} Hindi words in parallel, validates, accepts, and compiles visual-prompts.json automatically).\n"
        "3. Immediately run: python studio.py flow --project PROJECT/plan.json"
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
        c.need(kind in ("d", "s", "o"), "Unknown intake button")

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
                        ctrl["followup_dispatched"] = True
                        ctrl["intake_mode"] = f"duration:{arg}"
                        request_id = ctrl["id"]
                        save(ctrl_file, ctrl)
                        ack_text = f"{int(arg) // 60} min selected"
                        edit_text, dispatch_text = _build_followup_prompt(request_id, "d", arg)
                    else:
                        ctrl["intake_mode"] = "awaiting_script"
                        if matches_options_own:
                            ctrl["status"] = "awaiting_intake"
                            ctrl["followup_dispatched"] = False
                            ctrl["options_picked"] = "supplied"
                        save(ctrl_file, ctrl)
                        ack_text = "Send your Hindi script next"
                        edit_text = (
                            "Own script mode selected.\n"
                            "Paste or send your Hindi script now (I will keep every line verbatim)."
                        )
                        dispatch_text = ""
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
            await query.edit_message_text(text=edit_text, reply_markup=None)
        except Exception:
            try:
                await query.edit_message_reply_markup(reply_markup=None)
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
