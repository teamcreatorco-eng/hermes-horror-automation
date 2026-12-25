"""Playwright automation driving ChatGPT Steps 1, 3, 4, and 6 in one persistent Chrome thread."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import threading
import time

from studio import core as c
from runtime import chatgpt_prompts as cp
from runtime import notifications
from runtime import operation_store as store
from runtime import ui_selectors as selectors
from runtime.browser_session import default_download_dir, notify_owner_login, open_session, select_page
from runtime.run_lifecycle import require_active
from runtime.ui_actions import click_control, find_first
from runtime import visual_prompts

_ORIG_OPEN_SESSION = open_session
_CHATGPT_PROFILE_LOCK = threading.RLock()
_CHATGPT_THREAD_RE = re.compile(r"https?://(?:chat\.openai\.com|chatgpt\.com)/c/[A-Za-z0-9_-]+")
_HUMAN_GATE_RE = re.compile(r"verify you are human|just a moment|checking your browser|cloudflare|turnstile|captcha", re.I)
_CONTEXT_FULL_RE = re.compile(
    r"context\s+window\s+full|start\s+a\s+new\s+chat\s+with\s+an\s+automatic\s+summary|"
    r"reached\s+(?:the|your)\s+(?:maximum|context|conversation)\s+length|"
    r"this\s+conversation\s+(?:is\s+too\s+long|has\s+reached)|"
    r"maximum\s+length\s+for\s+this\s+conversation",
    re.I,
)


class _ChatGPTContextFullError(RuntimeError):
    """Raised when an existing ChatGPT thread has hit its context window limit."""


def _page_closed(page) -> bool:
    try:
        return page.is_closed() is True
    except Exception:
        return True


def _is_human_gate(page) -> bool:
    """Detect Cloudflare/anti-bot verification without ever interacting with or bypassing it."""
    try:
        body = page.evaluate("() => ((document.title || '') + '\\n' + (document.body ? document.body.innerText : '')).slice(0, 1200)")
        return isinstance(body, str) and bool(_HUMAN_GATE_RE.search(body))
    except Exception:
        return False


def _is_context_window_full(page) -> bool:
    """Return True when ChatGPT displays its 'Context window full' banner disabling the thread."""
    try:
        tail = page.evaluate("() => ((document.body && document.body.innerText) || '').slice(-2500)")
        return isinstance(tail, str) and bool(_CONTEXT_FULL_RE.search(tail))
    except Exception:
        return False


def _is_login_required(page) -> bool:
    """Return True when ChatGPT explicitly shows Log in while lacking an authenticated session."""
    try:
        has_signed_in_input = (
            page.locator(
                "[role='textbox'][aria-label='Ask ChatGPT'], div[contenteditable='true'][aria-label='Ask ChatGPT'], "
                "#prompt-textarea, div.ProseMirror[contenteditable='true']"
            ).count()
            > 0
        )
        has_profile = (
            page.locator(
                "[data-testid='profile-button'], [data-testid='accounts-profile-button'], "
                "button[aria-label*='Open profile' i], img[alt='User']"
            ).count()
            > 0
        )
        if has_signed_in_input and has_profile:
            return False
        if has_signed_in_input:
            login_btn = page.locator("button[data-testid='login-button'], button:has-text('Log in')").first
            if login_btn.count() > 0 and login_btn.is_visible():
                return True
            return False
        login_btn = page.locator(", ".join(selectors.CHATGPT["login_button"])).first
        return login_btn.count() > 0 and login_btn.is_visible()
    except Exception:
        return False


def _ensure_chatgpt_ready(
    page,
    target_url: str = selectors.CHATGPT_URL,
    *,
    timeout_ms: int = 300000,
    allow_guest: bool = False,
) -> None:
    """Navigate to ChatGPT (or saved thread) and wait until ready; never bypass auth or CAPTCHAs."""
    dest = target_url or selectors.CHATGPT_URL
    if not (page.url or "").startswith("https://chatgpt.com") or (_CHATGPT_THREAD_RE.match(dest) and dest not in (page.url or "")):
        page.goto(dest, wait_until="domcontentloaded")
    try:
        page.bring_to_front()
    except Exception:
        pass

    started = time.monotonic()
    deadline = started + max(1.0, timeout_ms / 1000.0)
    notified_login = False
    while time.monotonic() < deadline:
        if _page_closed(page):
            raise RuntimeError("Automation browser closed while loading ChatGPT.")
        if _is_human_gate(page):
            notify_owner_login(
                "ChatGPT paused on a human-verification check in .local/chrome-profile (https://chatgpt.com/). Please complete it there and resume."
            )
            raise RuntimeError(
                "ChatGPT presented an anti-bot/CAPTCHA challenge in .local/chrome-profile; cannot bypass automatically."
            )
        if not allow_guest and _is_login_required(page):
            if not notified_login:
                notified_login = True
                notify_owner_login(
                    "Sign into ChatGPT (https://chatgpt.com/) inside the automation Chrome window (.local/chrome-profile), or run `studio.py login`."
                )
            # In fast test environments (<10s timeout) fail promptly instead of blocking tests
            if timeout_ms < 20000:
                raise RuntimeError("ChatGPT requires login at https://chatgpt.com/ in .local/chrome-profile.")
            page.wait_for_timeout(1000)
            continue
        box = page.locator(", ".join(selectors.CHATGPT["prompt_input"])).first
        try:
            if box.count() > 0 and box.is_visible():
                if timeout_ms >= 20000:
                    page.wait_for_timeout(350)
                    box = page.locator(", ".join(selectors.CHATGPT["prompt_input"])).first
                    if box.count() > 0 and box.is_visible():
                        return
                else:
                    return
        except Exception:
            pass
        page.wait_for_timeout(400)

    raise RuntimeError(
        "ChatGPT prompt box did not become ready at https://chatgpt.com/. Verify sign-in in .local/chrome-profile."
    )


def _fill_chatgpt_prompt(page, text: str) -> None:
    """Fill multiline prompt text reliably into ChatGPT's ProseMirror or textarea composer."""
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            box = find_first(page, selectors.CHATGPT["prompt_input"], timeout_ms=15000)
            box.click(timeout=5000)
            tag = str(box.evaluate("el => el.tagName") or "").upper()
            if tag in ("TEXTAREA", "INPUT"):
                box.fill(text, timeout=15000)
                return
            # ProseMirror / contenteditable: clear cleanly, paste via ClipboardEvent for fast multi-KB fidelity,
            # then fall back to locator.fill / insert_text if needed.
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.press("Backspace")
            page.wait_for_timeout(80)
            pasted = box.evaluate(
                """(el, txt) => {
                    try {
                        el.focus();
                        const dt = new DataTransfer();
                        dt.setData('text/plain', txt);
                        const ev = new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true});
                        el.dispatchEvent(ev);
                        return (el.innerText || '').trim().length;
                    } catch (_err) {
                        return -1;
                    }
                }""",
                text,
            )
            if isinstance(pasted, (int, float)) and pasted >= min(len(text.strip()), max(16, int(len(text.strip()) * 0.7))):
                return
            try:
                box.fill(text, timeout=15000)
            except Exception:
                page.keyboard.press("ControlOrMeta+A")
                page.keyboard.press("Backspace")
                page.keyboard.insert_text(text)
            return
        except Exception as exc:
            last_exc = exc
            if _page_closed(page) or attempt >= 2:
                raise
            page.wait_for_timeout(500)
    if last_exc is not None:
        raise last_exc


def _assistant_entries(page) -> list[dict]:
    """Read mounted assistant turns (key, final flag, text) across legacy & DIL ChatGPT DOMs."""
    try:
        items = page.evaluate(
            """() => {
                const collectText = (root, sel) => {
                    const nodes = Array.from(root.querySelectorAll(sel));
                    if (!nodes.length) return '';
                    return nodes.map(n => (n.innerText || '').trim()).filter(Boolean).join('\\n\\n');
                };
                const legacy = Array.from(document.querySelectorAll("[data-message-author-role='assistant']"));
                if (legacy.length > 0) {
                    return legacy.map(el => {
                        const mdText = collectText(el, '.markdown, .prose');
                        const fullText = (el.innerText || '').trim();
                        return {
                            key: el.getAttribute('data-message-id') || el.getAttribute('data-testid') || '',
                            final: true,
                            text: (mdText.length >= fullText.length * 0.5 ? mdText : fullText).trim(),
                        };
                    });
                }
                const resp = Array.from(document.querySelectorAll("[data-chatgpt-assistant-response]"));
                if (resp.length > 0) {
                    return resp.map(el => {
                        const mdText = collectText(el, "[data-markdown-text-style='assistant-message']");
                        const fullText = (el.innerText || '').replace(/^ChatGPT said:\\s*/i, '').trim();
                        const key = el.getAttribute('data-content-search-unit-key')
                            || el.getAttribute('data-chatgpt-search-message-ids')
                            || '';
                        const chosen = mdText && mdText.length >= fullText.length * 0.5 ? mdText : fullText;
                        return {
                            key,
                            final: el.hasAttribute('data-final-response'),
                            text: chosen.trim(),
                        };
                    });
                }
                const modern = Array.from(document.querySelectorAll("[data-markdown-text-style='assistant-message']"));
                if (modern.length > 0) {
                    const grouped = [];
                    const byBox = new Map();
                    for (const el of modern) {
                        const box = el.closest("[data-content-search-unit-key], [data-chatgpt-search-message-ids], [data-turn-key]");
                        const key = box
                            ? (box.getAttribute('data-content-search-unit-key') || box.getAttribute('data-chatgpt-search-message-ids') || box.getAttribute('data-turn-key') || '')
                            : '';
                        const txt = (el.innerText || '').trim();
                        if (box && byBox.has(box)) {
                            const prev = byBox.get(box);
                            if (txt) prev.text = prev.text ? (prev.text + '\\n\\n' + txt) : txt;
                        } else {
                            const row = {
                                key,
                                final: box ? box.hasAttribute('data-final-response') : false,
                                text: txt,
                            };
                            grouped.push(row);
                            if (box) byBox.set(box, row);
                        }
                    }
                    return grouped;
                }
                const dil = Array.from(document.querySelectorAll("[data-dil-response]"));
                return dil.map(el => ({key: '', final: false, text: (el.innerText || '').trim()}));
            }"""
        )
        out: list[dict] = []
        for item in items or []:
            if isinstance(item, dict):
                out.append(
                    {
                        "key": str(item.get("key") or ""),
                        "final": bool(item.get("final")),
                        "text": str(item.get("text") or ""),
                    }
                )
            else:
                out.append({"key": "", "final": False, "text": str(item or "")})
        return out
    except Exception:
        return []


def _assistant_texts(page) -> list[str]:
    """Read all assistant turn texts rendered in either legacy or DIL modern ChatGPT DOM."""
    return [entry["text"] for entry in _assistant_entries(page)]


def _is_streaming(page) -> bool:
    stop_loc = page.locator(", ".join(selectors.CHATGPT["stop_button"])).first
    try:
        return stop_loc.count() > 0 and stop_loc.is_visible()
    except Exception:
        return False


def _hydrate_existing_thread(page, *, timeout_seconds: int, poll_seconds: float) -> list[dict]:
    """Scroll to thread bottom and wait briefly so virtualized ChatGPT replies populate text before baseline."""
    baseline_entries = _assistant_entries(page)
    is_live = timeout_seconds >= 20 and poll_seconds >= 0.3
    is_thread = bool(_CHATGPT_THREAD_RE.search(str(getattr(page, "url", "") or "")))
    if not is_live or not (is_thread or any(not e["text"].strip() for e in baseline_entries)):
        return baseline_entries
    try:
        page.evaluate(
            """() => {
                for (const s of document.querySelectorAll('main, [class*="overflow-y-auto"], .thread-scroll-container')) {
                    if (s.scrollHeight > s.clientHeight) s.scrollTop = s.scrollHeight;
                }
                window.scrollTo(0, document.body ? document.body.scrollHeight : 0);
            }"""
        )
    except Exception:
        pass
    hydrate_deadline = time.monotonic() + 3.5
    while time.monotonic() < hydrate_deadline:
        page.wait_for_timeout(300)
        baseline_entries = _assistant_entries(page)
        if baseline_entries and baseline_entries[-1]["text"].strip():
            break
    return baseline_entries


def _send_and_wait_reply(
    page,
    prompt_text: str,
    *,
    timeout_seconds: int = 240,
    poll_seconds: float = 0.8,
    ready_pred=None,
) -> tuple[str, str]:
    """Submit prompt_text to ChatGPT, handle 'Continue generating', and return (reply_text, thread_url)."""
    if _is_context_window_full(page):
        raise _ChatGPTContextFullError("ChatGPT conversation reached its context window limit.")
    baseline_entries = _hydrate_existing_thread(page, timeout_seconds=timeout_seconds, poll_seconds=poll_seconds)
    baseline_count = len(baseline_entries)
    baseline_keys = {e["key"] for e in baseline_entries if e["key"]}
    baseline_last_key = baseline_entries[-1]["key"] if baseline_entries else ""
    baseline_last_text = baseline_entries[-1]["text"].strip() if baseline_entries else ""

    _fill_chatgpt_prompt(page, prompt_text)
    page.wait_for_timeout(200)
    if _is_context_window_full(page):
        raise _ChatGPTContextFullError("ChatGPT conversation reached its context window limit.")
    send_loc = page.locator(", ".join(selectors.CHATGPT["send_button"])).first
    if send_loc.count() > 0 and send_loc.is_visible() and send_loc.is_enabled():
        click_control(page, "ChatGPT Send", selectors.CHATGPT["send_button"], timeout_ms=10000)
    else:
        page.keyboard.press("Enter")

    deadline = time.monotonic() + max(10.0, float(timeout_seconds))
    last_text = ""
    last_change_mono = time.monotonic()
    submitted_at = last_change_mono
    resend_attempts = 0
    continue_clicks = 0
    saw_response = False

    while time.monotonic() < deadline:
        if _page_closed(page):
            raise RuntimeError("Automation browser closed while waiting for ChatGPT response.")
        if _is_human_gate(page):
            raise RuntimeError("ChatGPT presented an anti-bot/CAPTCHA check mid-conversation.")
        if _is_context_window_full(page):
            raise _ChatGPTContextFullError("ChatGPT conversation reached its context window limit.")

        # On cold browser startup, React/ProseMirror occasionally drops the first Send click leaving text sitting in composer.
        if (
            timeout_seconds >= 20
            and poll_seconds >= 0.3
            and not saw_response
            and not _is_streaming(page)
            and resend_attempts < 2
            and (time.monotonic() - submitted_at) >= (8.0 + resend_attempts * 10.0)
        ):
            try:
                box = page.locator(", ".join(selectors.CHATGPT["prompt_input"])).first
                unsubmitted_len = 0
                if box.count() > 0 and box.is_visible():
                    unsubmitted_len = int(box.evaluate("el => ((el.value !== undefined ? el.value : el.innerText) || '').trim().length") or 0)
                if unsubmitted_len >= 12:
                    resend_attempts += 1
                    submitted_at = time.monotonic()
                    s_btn = page.locator(", ".join(selectors.CHATGPT["send_button"])).first
                    if s_btn.count() > 0 and s_btn.is_visible() and s_btn.is_enabled():
                        s_btn.click(timeout=5000)
                    else:
                        box.click(timeout=3000)
                        page.keyboard.press("Enter")
            except Exception:
                pass

        entries = _assistant_entries(page)
        streaming = _is_streaming(page)

        cont_btn = page.locator(", ".join(selectors.CHATGPT["continue_generating"])).first
        try:
            if cont_btn.count() > 0 and cont_btn.is_visible() and cont_btn.is_enabled() and continue_clicks < 10:
                continue_clicks += 1
                cont_btn.click(timeout=5000)
                last_change_mono = time.monotonic()
                page.wait_for_timeout(int(max(200, poll_seconds * 1000)))
                continue
        except Exception:
            pass

        cur_entry: dict | None = None
        if len(entries) > baseline_count:
            cur_entry = entries[-1]
        else:
            unseen = [e for e in entries if e["key"] and e["key"] not in baseline_keys]
            if unseen:
                cur_entry = unseen[-1]
            elif entries:
                tail = entries[-1]
                tail_text = tail["text"].strip()
                # Ignore pre-existing keyed placeholders that merely hydrated from "" -> old turn text.
                was_unhydrated_same_key = bool(tail["key"] and tail["key"] == baseline_last_key and not baseline_last_text)
                if tail_text and not was_unhydrated_same_key and (
                    (bool(baseline_last_text) and tail_text != baseline_last_text)
                    or (tail["key"] and baseline_last_key and tail["key"] != baseline_last_key)
                ):
                    cur_entry = tail

        if cur_entry is not None:
            saw_response = True
            cur_text = cur_entry["text"].strip()
            if cur_text != last_text:
                last_text = cur_text
                last_change_mono = time.monotonic()
            # Settled once Stop button is absent and output stabilized cleanly.
            # When ChatGPT is still mid-turn (not final or short/incomplete stub), wait longer before settling.
            base_settle = max(0.3, min(2.0, poll_seconds * 2.5))
            is_live_wait = timeout_seconds >= 20 and poll_seconds >= 0.3
            is_incomplete_turn = is_live_wait and (
                not bool(cur_entry.get("final", True))
                or len(cur_text) <= 25
                or (ready_pred is not None and not ready_pred(cur_text))
            )
            settle_wait = max(base_settle, 12.0) if is_incomplete_turn else base_settle
            if cur_text and not streaming and (time.monotonic() - last_change_mono) >= settle_wait:
                thread_match = _CHATGPT_THREAD_RE.search(page.url or "")
                return cur_text, (thread_match.group(0) if thread_match else str(page.url or selectors.CHATGPT_URL))
        elif saw_response and last_text and not streaming:
            thread_match = _CHATGPT_THREAD_RE.search(page.url or "")
            return last_text, (thread_match.group(0) if thread_match else str(page.url or selectors.CHATGPT_URL))

        page.wait_for_timeout(int(max(50, poll_seconds * 1000)))

    if last_text:
        thread_match = _CHATGPT_THREAD_RE.search(page.url or "")
        return last_text, (thread_match.group(0) if thread_match else str(page.url or selectors.CHATGPT_URL))
    if _is_login_required(page):
        raise RuntimeError("ChatGPT requires login at https://chatgpt.com/ in .local/chrome-profile.")
    raise TimeoutError(f"ChatGPT did not respond within {timeout_seconds}s (signed in; transient UI stall, safe to retry).")


def _send_with_transient_reload(
    page,
    target_url: str,
    prompt_text: str,
    *,
    timeout_seconds: int,
    poll_seconds: float,
    ready_pred=None,
) -> tuple[str, str]:
    """Send a ChatGPT turn and retry once after reloading if a signed-in tab stalls with no reply."""
    try:
        return _send_and_wait_reply(
            page,
            prompt_text,
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
            ready_pred=ready_pred,
        )
    except TimeoutError:
        if timeout_seconds < 20 or _is_human_gate(page) or _is_login_required(page):
            raise
        page.goto(target_url or selectors.CHATGPT_URL, wait_until="domcontentloaded")
        _ensure_chatgpt_ready(page, target_url or selectors.CHATGPT_URL, timeout_ms=max(5000, timeout_seconds * 1000))
        return _send_and_wait_reply(
            page,
            prompt_text,
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
            ready_pred=ready_pred,
        )


def _build_context_rollover_prompt(
    idea: dict,
    story_raw: str,
    characters: list[dict],
    next_prompt: str,
    backgrounds: list[dict] | None = None,
) -> str:
    """Build a self-contained handoff prompt when opening a fresh ChatGPT chat after context exhaustion."""
    parts = [f"STORY IDEA: {idea.get('title', 'Hindi Horror')} — {idea.get('hook') or idea.get('brief') or ''}"]
    if story_raw:
        trimmed_story = story_raw.strip()
        if len(trimmed_story) > 5500:
            trimmed_story = f"{trimmed_story[:2500]}\n...\n{trimmed_story[-2800:]}"
        parts.append(f"FULL STORY SO FAR:\n{trimmed_story}")
    if characters:
        char_summary = "\n".join(
            f"- {ch.get('tag') or '@' + ch['id']} ({ch.get('name', '')}): {ch.get('look_summary', '')}"
            for ch in characters
            if isinstance(ch, dict) and ch.get("id")
        )
        if char_summary:
            parts.append(f"LOCKED CHARACTER TAGS:\n{char_summary}")
    if backgrounds:
        bg_summary = "\n".join(
            f"- {bg.get('tag') or '#BGD-' + str(bg['id']).removeprefix('BG-')} ({bg.get('name', '')}): {bg.get('look_summary', '')}"
            for bg in backgrounds
            if isinstance(bg, dict) and bg.get("id")
        )
        if bg_summary:
            parts.append(f"LOCKED BACKGROUND TAGS:\n{bg_summary}")
    parts.append(f"CONTINUE IN THIS NEW THREAD NOW:\n{next_prompt}")
    return "\n\n".join(parts)


def _send_with_context_rollover(
    page,
    target_url: str,
    prompt_text: str,
    *,
    timeout_seconds: int,
    poll_seconds: float,
    ready_pred=None,
    rollover_builder=None,
) -> tuple[str, str]:
    """Run a ChatGPT turn and seamlessly open a fresh thread on context-window exhaustion."""
    try:
        return _send_with_transient_reload(
            page,
            target_url,
            prompt_text,
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
            ready_pred=ready_pred,
        )
    except _ChatGPTContextFullError:
        fresh_prompt = rollover_builder(prompt_text) if callable(rollover_builder) else prompt_text
        _ensure_chatgpt_ready(
            page,
            selectors.CHATGPT_URL,
            timeout_ms=max(5000, timeout_seconds * 1000),
        )
        return _send_with_transient_reload(
            page,
            selectors.CHATGPT_URL,
            fresh_prompt,
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
            ready_pred=ready_pred,
        )


def _resolve_thread_url(proj_dir: Path) -> str:
    """Return saved ChatGPT conversation URL for this project, preferring active rewrite/simplify threads."""
    candidates = (
        ("browser-context.json", ("chatgpt_rewrite_thread_url", "chatgpt_simplify_thread_url", "chatgpt_thread_url")),
        ("chatgpt-steps.json", ("rewrite_thread_url", "simplify_thread_url", "thread_url")),
    )
    for fname, keys in candidates:
        fpath = proj_dir / fname
        if not fpath.exists():
            continue
        try:
            data = c.read(fpath)
        except Exception:
            continue
        for key in keys:
            raw = str((data or {}).get(key) or "").strip()
            match = _CHATGPT_THREAD_RE.search(raw)
            if match:
                return match.group(0)
    return ""


_SUGGESTION_FOOTER_RE = re.compile(
    r"\n+\s*(?:if you(?:'d| would)?\s+(?:like|want),\s*i can\s*:|i can also\s*:|would you like me to\b|want me to\b)[\s\S]*$",
    re.I,
)
_CANVAS_HEADER_RE = re.compile(r"^(?:writing|editing|creating|canvas|document|latest response)\s*:?$", re.I)
_CHATGPT_CHIP_RE = re.compile(
    r"^(?:specify the exact clip duration|clarify the camera framing|add stronger motion limits|"
    r"add more detail|make it shorter|make it longer|simplify further|adjust tone|"
    r"chatgpt can make mistakes.*)$",
    re.I,
)
_SCENE_NUM_RE = re.compile(r"(?im)(?:^|ACTION:\s*)(?:#{1,4}\s*)?(?:\*\*)?SCENE\s+0*(\d+)\b")
_LEGACY_VERBOSE_ANIM_RE = re.compile(
    r"SYSTEM\s*&\s*ENVIRONMENT|STYLE\s+ANCHOR|NEGATIVE\s+RESTRICTIONS|AUDIO\s+PROTOCOL|LINGUISTIC\s+CONSTRAINT",
    re.I,
)


def _extract_scene_number(text: str) -> int | None:
    m = _SCENE_NUM_RE.search(text or "")
    return int(m.group(1)) if m else None


def _extract_rewritten_prompt(reply_text: str) -> str:
    """Extract clean rewritten/simplified prompt text from a ChatGPT reply without Canvas/UI/conversational filler."""
    raw = (reply_text or "").strip()
    if not raw:
        return ""
    fenced = re.findall(r"```(?:[a-zA-Z0-9_-]+)?\s*\n([\s\S]+?)```", raw)
    if fenced:
        best = max((blk.strip() for blk in fenced), key=len, default="")
        if len(best) >= 20:
            raw = best
    raw = _SUGGESTION_FOOTER_RE.sub("", raw).strip()
    lines = [ln.rstrip() for ln in raw.splitlines()]
    intro_re = re.compile(
        r"^(?:sure[!.,:]?|certainly[!.,:]?|of course[!.,:]?|got it[!.,:]?|"
        r"(?:here(?:'s| is)|below is)\s+(?:a\s+|the\s+)?(?:rewritten|updated|revised|safer|simplified|simple|clean(?:er)?)\b.*:|"
        r"(?:rewritten|simplified)\s+prompt\s*:)\s*$",
        re.I,
    )
    outro_re = re.compile(
        r"^(?:let me know\b|if you(?:'d| would) like\b|would you like\b|feel free to\b|hope this helps\b).*$",
        re.I,
    )
    while lines and (not lines[0].strip() or intro_re.match(lines[0].strip()) or _CANVAS_HEADER_RE.match(lines[0].strip())):
        lines.pop(0)
    while lines and (not lines[-1].strip() or outro_re.match(lines[-1].strip()) or _CHATGPT_CHIP_RE.match(lines[-1].strip())):
        lines.pop()
    cleaned = "\n".join(lines).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    return cleaned or raw


def _format_winning_example(text: str, max_chars: int = 900) -> str:
    """Normalize line endings while preserving multiline prompt format and section boundaries."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in raw.splitlines()]
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    cut = collapsed[:max_chars].rsplit("\n", 1)[0].strip()
    if len(cut) >= 120:
        return cut
    return collapsed[:max_chars].rsplit(" ", 1)[0].strip()


def _build_rewrite_thread_message(
    prompt_text: str,
    *,
    winning_examples: list[str] | tuple[str, ...] | None = None,
    failure_reason: str = "",
) -> str:
    """Format failing prompt + winning examples preserving exact multiline style and recreation instructions."""
    cleaned = _format_winning_example(prompt_text, max_chars=1400)
    clean_examples = [
        _format_winning_example(str(ex or ""), max_chars=900)
        for ex in (winning_examples or ())
        if str(ex or "").strip()
    ][:3]
    examples_block = ""
    if clean_examples:
        numbered = "\n\n".join(f"Example {idx}:\n{ex}" for idx, ex in enumerate(clean_examples, 1))
        examples_block = (
            "\n\nWINNING PROMPTS THAT ALREADY SUCCEEDED IN THIS VIDEO "
            "(our ideal successful prompt style and format that generates cleanly — "
            "recreate the failed scene prompt matching this EXACT format, section order, length, calm visual simplicity, and tone):\n"
            f"{numbered}"
        )
    reason_raw = (failure_reason or "").strip()
    reason_note = f" ({reason_raw})" if reason_raw else ""
    is_moderation_err = bool(
        not reason_raw
        or re.search(r"moderation|policy|safety|content could not be generated|rejected|nsfw|violat|harmful", reason_raw, re.I)
    )
    lead = (
        f"The AI video generator rejected that prompt under content moderation{reason_note}."
        if is_moderation_err
        else (
            f"The AI video generator failed to generate this scene{reason_note}."
        )
    )
    guidance = (
        f"{lead} "
        "Any failed generation wastes video generation limits, so do NOT keep or lightly tweak the failed phrasing — "
        "recreate this new scene prompt matching the EXACT style, multiline format, structure, length, and calm simplicity "
        "of the ideal winning prompt(s) above (while keeping this scene's story moment and @CHAR tags). "
        "Keep it strictly under 500 characters (aim for 240-380 chars matching the winning examples) using 1 calm, observable physical micro-motion "
        "(subtle gaze shift, gentle lamp raise, slow head tilt) and 1 atmospheric detail "
        "(warm lamp flicker, drifting ground mist, swaying leaves, loose hair strands in breeze) plus smooth CAMERA MOVEMENT. "
        "Keep it content moderation safe: remove ALL triggers such as tears/crying, saree pallu/dupatta/torn-blouse/clothing sway, 'exposed' roots or skin, "
        "skeletal/bony fingers or wrist-grabbing/choking, dead/buried/curse words, tear/demon nouns in SCENE titles (e.g. Aansu/Chudail/Pishach), "
        "fear/distress/grief words (frozen, stiff, nervous, worried, frightened, sorrowful), bed/sleeping/sitting-motionless poses, "
        "emerging-from-darkness verbs, tight \"'s face\" grief crops in CAMERA MOVEMENT (target the character or prop calmly instead), and 'No dialogue / No lip movement' lines; "
        "use 'All characters keep relaxed closed mouths in quiet silence.' unless native Hindi dialogue is required. "
        "Preserve all @CHAR tags and return ONLY the recreated prompt.\n\n"
        "Rewrite this prompt."
    )
    if not cleaned:
        return f"{examples_block.lstrip()}\n\n{guidance}".strip() if examples_block else "Rewrite this prompt."
    return f"FAILED PROMPT TO RECREATE:\n{cleaned}{examples_block}\n\n{guidance}"


_SIMPLIFY_FIRST_LINE = (
    "Make it as simple as possible. Just regenerate the prompt, but make it very, very, very simple."
)
_SIMPLIFY_NEXT_LINE = "In that exact same format, just like before, I want you to do that for this one as well."


def _format_scene_prompt_block(row: dict) -> str:
    """Reconstruct a complete SCENE header + full animation prompt chunk for simplification."""
    num = int(row.get("scene") or 1)
    title = str(row.get("title") or f"Scene {num}").strip()
    raw = str(row.get("full_animation_prompt") or row.get("animation_audio_prompt") or row.get("motion_prompt") or "").strip()
    if not raw or re.match(r"^(?:#{1,4}\s*)?(?:\*\*)?SCENE\s+\d+\b", raw, re.I):
        return raw
    return f"## SCENE {num:02d} — {title}\n\n{raw}"


def _build_simplify_prompt_message(row: dict, *, is_first: bool) -> str:
    """Format one scene prompt using the owner's two-step simplification pattern."""
    block = _format_scene_prompt_block(row)
    if is_first:
        return (
            f"{block}\n\n{_SIMPLIFY_FIRST_LINE} "
            "Return only the simplified prompt under 450 characters (keep SCENE title, CLIP LENGTH, calm SCENE ACTION "
            "with @CHAR tags and no tears/crying, saree pallu/clothing sway, exposed roots, fear/frozen/bed/emergence words, "
            "quiet closed-mouth rule unless native Hindi dialogue, and smooth CAMERA MOVEMENT)."
        )
    return f"{_SIMPLIFY_NEXT_LINE}\n\n{block}"


_BARE_SCENE_STUB_RE = re.compile(r"^(?:#{1,4}\s*)?(?:\*\*)?SCENE(?:\s+\d+(?:\s*[—:\-–].*)?)?$", re.I)


def _is_valid_simplified_prompt(text: str) -> bool:
    """Return True only when a simplified scene prompt has real action/camera prose rather than a 'SCENE' stub."""
    raw = (text or "").strip()
    compact = " ".join(raw.split()).strip()
    if len(compact) < 60 or _BARE_SCENE_STUB_RE.match(raw):
        return False
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) == 1 and _BARE_SCENE_STUB_RE.match(lines[0]):
        return False
    return bool(re.search(r"SCENE\s+ACTION|CAMERA\s+MOVEMENT|CLIP\s+LENGTH", compact, re.I) or len(compact) >= 120)


def _is_concise_simplified_prompt(text: str) -> bool:
    """True when Step 6 already produced a direct simplified prompt without legacy boilerplate bloat."""
    return _is_valid_simplified_prompt(text) and not _LEGACY_VERBOSE_ANIM_RE.search(text or "")


def _simplify_reply_ready(text: str) -> bool:
    """True when ChatGPT finished either a full simplified scene prompt or an explicit regenerate clarification."""
    if _is_valid_simplified_prompt(_extract_rewritten_prompt(text)):
        return True
    return bool(
        re.search(r"do you want me to|shall i regenerate|would you like me to", text or "", re.I)
        and len((text or "").strip()) >= 20
    )


def _simplify_all_scenes_in_chat(
    context,
    source_page,
    path: Path,
    parsed_scenes: list[dict],
    simplified_map: dict[str, str],
    *,
    simplify_url: str,
    timeout_seconds: int,
    poll_seconds: float,
) -> tuple[str, dict[str, str]]:
    """Open a fresh ChatGPT chat and simplify every scene's full animation prompt sequentially."""
    missing = [row for row in parsed_scenes if not _is_valid_simplified_prompt(str(simplified_map.get(str(row["scene"])) or ""))]
    if not missing:
        return simplify_url, simplified_map

    dest = simplify_url if _CHATGPT_THREAD_RE.match(simplify_url or "") else selectors.CHATGPT_URL
    new_page_fn = getattr(context, "new_page", None)
    simplify_page = new_page_fn() if callable(new_page_fn) else source_page
    owns_page = simplify_page is not source_page
    cur_url = dest
    thread_started = bool(_CHATGPT_THREAD_RE.match(dest) and any(_is_valid_simplified_prompt(v) for v in simplified_map.values()))
    turns_in_thread = 0

    def _roll_simplify_thread() -> None:
        nonlocal cur_url, thread_started, turns_in_thread
        _ensure_chatgpt_ready(simplify_page, selectors.CHATGPT_URL, timeout_ms=max(5000, timeout_seconds * 1000))
        if timeout_seconds >= 20:
            simplify_page.wait_for_timeout(400)
        cur_url = selectors.CHATGPT_URL
        thread_started = False
        turns_in_thread = 0

    try:
        _ensure_chatgpt_ready(simplify_page, dest, timeout_ms=max(5000, timeout_seconds * 1000))
        if timeout_seconds >= 20:
            simplify_page.wait_for_timeout(500)
        for row in parsed_scenes:
            skey = str(row["scene"])
            if _is_valid_simplified_prompt(str(simplified_map.get(skey) or "")):
                continue
            if turns_in_thread >= 25:
                _roll_simplify_thread()

            def _send_simplify_turn(prompt_msg: str, is_retry: bool = False) -> tuple[str, str]:
                nonlocal turns_in_thread
                try:
                    return _send_and_wait_reply(
                        simplify_page,
                        prompt_msg,
                        timeout_seconds=timeout_seconds,
                        poll_seconds=poll_seconds,
                        ready_pred=_simplify_reply_ready,
                    )
                except _ChatGPTContextFullError:
                    _roll_simplify_thread()
                    fresh_msg = _build_simplify_prompt_message(row, is_first=True)
                    if is_retry:
                        fresh_msg = (
                            f"{fresh_msg}\n\n"
                            "Return the COMPLETE simplified prompt (SCENE title, CLIP LENGTH, SCENE ACTION, and CAMERA MOVEMENT) — "
                            "do not stop after the SCENE header."
                        )
                    return _send_and_wait_reply(
                        simplify_page,
                        fresh_msg,
                        timeout_seconds=timeout_seconds,
                        poll_seconds=poll_seconds,
                        ready_pred=_simplify_reply_ready,
                    )

            msg = _build_simplify_prompt_message(row, is_first=not thread_started)
            raw_reply, cur_url = _send_simplify_turn(msg)
            turns_in_thread += 1
            if (
                not thread_started
                and re.search(r"do you want me to|shall i regenerate|would you like me to", raw_reply, re.I)
                and not re.search(r"SCENE\s+ACTION|CAMERA\s+MOVEMENT", raw_reply, re.I)
            ):
                raw_reply, cur_url = _send_simplify_turn(_SIMPLIFY_FIRST_LINE)
                turns_in_thread += 1
            simplified = _extract_rewritten_prompt(raw_reply)
            if not _is_valid_simplified_prompt(simplified) and timeout_seconds >= 20:
                for _ in range(3):
                    simplify_page.wait_for_timeout(2000)
                    latest_entries = _assistant_entries(simplify_page)
                    if latest_entries:
                        cand = _extract_rewritten_prompt(latest_entries[-1]["text"])
                        if _is_valid_simplified_prompt(cand):
                            simplified = cand
                            break
            if not _is_valid_simplified_prompt(simplified):
                retry_msg = (
                    f"{_build_simplify_prompt_message(row, is_first=not thread_started)}\n\n"
                    "Return the COMPLETE simplified prompt (SCENE title, CLIP LENGTH, SCENE ACTION, and CAMERA MOVEMENT) — "
                    "do not stop after the SCENE header."
                )
                raw_reply, cur_url = _send_simplify_turn(retry_msg, is_retry=True)
                turns_in_thread += 1
                simplified = _extract_rewritten_prompt(raw_reply)
            if not _is_valid_simplified_prompt(simplified):
                raise ValueError(
                    f"Scene {row['scene']}: ChatGPT simplification returned incomplete output ({simplified[:60]!r})."
                )
            thread_started = True
            simplified_map[skey] = simplified
            if cur_url and _CHATGPT_THREAD_RE.search(cur_url):
                _save_context(path, {"chatgpt_simplify_thread_url": cur_url})
            _save_chatgpt_steps(
                path,
                {
                    "simplify_thread_url": cur_url,
                    "simplified_prompts": dict(simplified_map),
                },
            )
    finally:
        if owns_page:
            try:
                simplify_page.close()
            except Exception:
                pass
        if owns_page and source_page is not None:
            try:
                source_page.bring_to_front()
            except Exception:
                pass
    return cur_url, simplified_map


def _apply_simplified_prompts(parsed_scenes: list[dict], simplified_map: dict[str, str]) -> None:
    """Attach simplified animation prompts onto parsed scenes while keeping visual action/camera valid ASCII/English."""
    for row in parsed_scenes:
        skey = str(row["scene"])
        simplified = str(simplified_map.get(skey) or "").strip()
        if not _is_valid_simplified_prompt(simplified):
            continue
        if not row.get("full_animation_prompt"):
            row["full_animation_prompt"] = row.get("animation_audio_prompt") or row.get("motion_prompt") or ""
        row["motion_prompt"] = simplified
        row["animation_audio_prompt"] = simplified
        act_m = re.search(r"(?is)SCENE\s+ACTION\s*:?\s*\n?(.+?)(?=\n\s*CAMERA\s+MOVEMENT|\Z)", simplified)
        if act_m:
            act_eng = " ".join(cp._DEVANAGARI_RE.sub("", cp._CJK_RE.sub("", act_m.group(1))).split()).strip()
            if act_eng:
                row["action"] = act_eng
        cam_m = re.search(r"(?is)CAMERA\s+MOVEMENT\s*:?\s*\n?(.+?)\Z", simplified)
        if cam_m:
            cam_eng = " ".join(cp._DEVANAGARI_RE.sub("", cp._CJK_RE.sub("", cam_m.group(1))).split()).strip()
            if cam_eng:
                row["camera"] = cam_eng


def _build_fresh_rewrite_message(
    prompt_text: str,
    *,
    winning_examples: list[str] | tuple[str, ...] | None = None,
    failure_reason: str = "",
) -> str:
    """Build a self-contained prompt when opening a fresh ChatGPT thread after context exhaustion."""
    cleaned = (prompt_text or "").strip()
    return (
        "Recreate this image-to-video animation prompt for AI video generation so it is clear, calm, and policy-safe. "
        "Match the exact style, multiline format, structure, length, and calm simplicity of the winning prompt reference(s) below "
        "(keeping SCENE header, CLIP LENGTH, SCENE ACTION with all @CHAR tags, quiet closed-mouth rule, and CAMERA MOVEMENT where used). "
        "Return ONLY the recreated prompt without extra commentary:\n\n"
        f"{_build_rewrite_thread_message(cleaned, winning_examples=winning_examples, failure_reason=failure_reason)}"
    )


def rewrite_prompt_in_thread(
    project: str | Path,
    prompt_text: str,
    *,
    context=None,
    page=None,
    profile_dir: Path | str | None = None,
    timeout_seconds: int = 180,
    poll_seconds: float = 0.8,
    winning_examples: list[str] | tuple[str, ...] | None = None,
    failure_reason: str = "",
) -> str:
    """Open this project's ChatGPT thread (or a fresh one if context-full), ask 'Rewrite this prompt.', and verify scene match."""
    proj_path = Path(project)
    proj_dir = proj_path.parent if proj_path.name.endswith(".json") else proj_path
    thread_url = _resolve_thread_url(proj_dir)
    if not thread_url:
        return ""
    message = _build_rewrite_thread_message(
        prompt_text,
        winning_examples=winning_examples,
        failure_reason=failure_reason,
    )
    expected_scene = _extract_scene_number(prompt_text)

    def _matches_expected_scene(cleaned: str) -> bool:
        got_scene = _extract_scene_number(cleaned)
        if expected_scene is not None and got_scene is not None and got_scene != expected_scene:
            return False
        return bool(cleaned and not _CONTEXT_FULL_RE.search(cleaned))

    def _run_on_page(chat_page) -> str:
        _ensure_chatgpt_ready(chat_page, thread_url, timeout_ms=max(10000, min(120000, timeout_seconds * 1000)))
        if timeout_seconds >= 20:
            chat_page.wait_for_timeout(600)

        need_fresh = _is_context_window_full(chat_page)
        cleaned = ""
        new_url = thread_url
        if not need_fresh:
            try:
                reply, new_url = _send_and_wait_reply(
                    chat_page,
                    message,
                    timeout_seconds=timeout_seconds,
                    poll_seconds=poll_seconds,
                )
                cleaned = _extract_rewritten_prompt(reply)
                if not _matches_expected_scene(cleaned):
                    need_fresh = True
            except _ChatGPTContextFullError:
                need_fresh = True

        if need_fresh:
            _ensure_chatgpt_ready(
                chat_page,
                selectors.CHATGPT_URL,
                timeout_ms=max(10000, min(120000, timeout_seconds * 1000)),
            )
            if timeout_seconds >= 20:
                chat_page.wait_for_timeout(500)
            fresh_reply, fresh_url = _send_and_wait_reply(
                chat_page,
                _build_fresh_rewrite_message(
                    prompt_text,
                    winning_examples=winning_examples,
                    failure_reason=failure_reason,
                ),
                timeout_seconds=timeout_seconds,
                poll_seconds=poll_seconds,
            )
            fresh_cleaned = _extract_rewritten_prompt(fresh_reply)
            if not _matches_expected_scene(fresh_cleaned):
                return ""
            if fresh_url and _CHATGPT_THREAD_RE.search(fresh_url) and (proj_dir / "plan.json").exists():
                try:
                    _save_context(proj_dir / "plan.json", {"chatgpt_rewrite_thread_url": fresh_url})
                    _save_chatgpt_steps(proj_dir / "plan.json", {"rewrite_thread_url": fresh_url})
                except Exception:
                    pass
            return fresh_cleaned

        if new_url and _CHATGPT_THREAD_RE.search(new_url) and (proj_dir / "plan.json").exists():
            try:
                _save_context(proj_dir / "plan.json", {"chatgpt_thread_url": new_url})
            except Exception:
                pass
        return cleaned

    if context is not None:
        chat_page = context.new_page()
        try:
            return _run_on_page(chat_page)
        finally:
            try:
                chat_page.close()
            except Exception:
                pass
            if page is not None:
                try:
                    page.bring_to_front()
                except Exception:
                    pass

    def _run_with_profile_session() -> str:
        with _CHATGPT_PROFILE_LOCK:
            with open_session(profile_dir, headless=False) as (owned_ctx, _):
                chat_page = select_page(owned_ctx, ("chatgpt.com", "chat.openai.com"))
                return _run_on_page(chat_page)

    try:
        asyncio.get_running_loop()
        in_running_loop = True
    except RuntimeError:
        in_running_loop = False

    if in_running_loop:
        # Playwright sync_playwright() forbids nested calls inside an active worker's loop.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="cgpt-rewrite-thread") as pool:
            return pool.submit(_run_with_profile_session).result()
    return _run_with_profile_session()


def _save_context(path: Path, updates: dict) -> dict:
    ctx_file = path.parent / "browser-context.json"
    ctx = c.read(ctx_file) if ctx_file.exists() else {}
    ctx.update(updates)
    store.save(ctx_file, ctx)
    return ctx


def _save_chatgpt_steps(path: Path, updates: dict) -> dict:
    steps_file = path.parent / "chatgpt-steps.json"
    doc = c.read(steps_file) if steps_file.exists() else {}
    doc.update(updates)
    store.save(steps_file, doc)
    return doc


def generate_ideas(
    project: str | Path,
    *,
    category: str = "",
    idea_count: int = 3,
    profile_dir: Path | str | None = None,
    download_dir: Path | str | None = None,
    send_telegram: bool = True,
    timeout_seconds: int = 240,
    poll_seconds: float = 0.8,
) -> dict:
    """Open ChatGPT (fresh thread), run Step 1 Idea Generation (3 ideas), and send clickable choices to Telegram."""
    path, plan, _ = c.project(project)
    require_active(path)
    with store.lock(path.parent):
        chosen_cat = cp.pick_category(category)
        prompt = cp.render_idea_prompt(chosen_cat, idea_count=idea_count)
        dl_dir = Path(download_dir or default_download_dir()).resolve()

        with open_session(profile_dir, headless=False, download_dir=dl_dir) as (context, _):
            page = select_page(context, ("chatgpt.com",))
            _ensure_chatgpt_ready(page, selectors.CHATGPT_URL, timeout_ms=max(5000, timeout_seconds * 1000))
            raw_reply, thread_url = _send_with_transient_reload(
                page,
                selectors.CHATGPT_URL,
                prompt,
                timeout_seconds=timeout_seconds,
                poll_seconds=poll_seconds,
            )

        ideas = cp.parse_chatgpt_ideas(raw_reply)[: max(2, int(idea_count))]
        for idx, row in enumerate(ideas, 1):
            row["id"] = f"idea-{idx}"
            row["index"] = idx
            row["summary"] = row.get("brief") or row.get("hook") or row["title"]
            row["text"] = row["summary"]

        plan["workflow_mode"] = "chatgpt"
        plan["category"] = chosen_cat
        plan["script_options"] = ideas
        c.save(path, plan)
        _save_context(path, {"chatgpt_thread_url": thread_url, "chatgpt_category": chosen_cat})
        _save_chatgpt_steps(
            path,
            {
                "category": chosen_cat,
                "thread_url": thread_url,
                "idea_prompt": prompt,
                "ideas_raw": raw_reply,
                "ideas": ideas,
            },
        )

    c.touch_session("chatgpt", url=selectors.CHATGPT_URL)
    out = {
        "project": str(path),
        "category": chosen_cat,
        "thread_url": thread_url,
        "ideas": [{"id": r["id"], "title": r["title"], "hook": r["hook"], "monster": r["monster"]} for r in ideas],
        "telegram_sent": False,
    }
    if send_telegram:
        try:
            from runtime import intake_callbacks

            res = intake_callbacks.send_story_ideas_card(path, ideas, category=chosen_cat)
            out["telegram_sent"] = bool(res)
        except Exception:
            out["telegram_sent"] = False
    return out


def build_from_chatgpt(
    project: str | Path,
    *,
    idea_choice: str = "idea-1",
    language: str = "Hinglish",
    profile_dir: Path | str | None = None,
    download_dir: Path | str | None = None,
    timeout_seconds: int = 420,
    poll_seconds: float = 0.8,
    simplify_prompts: bool | None = None,
) -> dict:
    """Resume the ChatGPT thread for Steps 3 (Story), 4 (Characters), 5 (Backgrounds), and 6 (Animation Prompts)."""
    path, plan, state = c.project(project)
    require_active(path)
    with store.lock(path.parent):
        target_sec = int(plan.get("target_seconds") or 60)
        ideas = list(plan.get("script_options") or [])
        c.need(ideas, "Run chatgpt-ideas first to generate story ideas.")

        picked = None
        norm_choice = str(idea_choice or "idea-1").strip().casefold()
        for idx, row in enumerate(ideas, 1):
            if norm_choice in (str(idx), f"idea-{idx}", f"option-{chr(96 + idx)}", str(row.get("id") or "").casefold()):
                picked = row
                break
        if picked is None:
            picked = ideas[0]

        ctx_file = path.parent / "browser-context.json"
        ctx = c.read(ctx_file) if ctx_file.exists() else {}
        thread_url = ctx.get("chatgpt_thread_url") or selectors.CHATGPT_URL

        story_prompt = cp.render_story_prompt(picked, duration_seconds=target_sec, language=language)
        char_prompt = cp.render_character_prompt()
        bg_prompt = cp.render_background_prompt()
        anim_prompt = cp.render_animation_prompt(duration_seconds=target_sec)

        steps_file = path.parent / "chatgpt-steps.json"
        prev_steps = c.read(steps_file) if steps_file.exists() else {}
        can_reuse = (
            isinstance(prev_steps.get("picked_idea"), dict)
            and prev_steps["picked_idea"].get("id") == picked.get("id")
            and (prev_steps.get("language") or language) == language
            and int(prev_steps.get("target_seconds") or target_sec) == target_sec
        )

        story_raw = str(prev_steps.get("story_raw") or "").strip() if can_reuse else ""
        chars_raw = str(prev_steps.get("characters_raw") or "").strip() if can_reuse else ""
        bgs_raw = str(prev_steps.get("backgrounds_raw") or "").strip() if can_reuse else ""
        anim_raw = str(prev_steps.get("animation_raw") or "").strip() if can_reuse else ""
        characters: list[dict] = []
        if chars_raw:
            try:
                characters = cp.parse_character_prompts(chars_raw)
            except Exception:
                chars_raw = ""
                characters = []
        backgrounds: list[dict] = []
        if bgs_raw:
            try:
                backgrounds = cp.parse_background_prompts(bgs_raw)
            except Exception:
                bgs_raw = ""
                backgrounds = []
        parsed_anim: dict | None = None
        if anim_raw and story_raw and characters:
            try:
                parsed_anim = cp.parse_animation_prompts(
                    anim_raw, characters=characters, backgrounds=backgrounds, story_text=story_raw
                )
            except Exception:
                anim_raw = ""
                parsed_anim = None

        do_simplify = bool(simplify_prompts) if simplify_prompts is not None else (open_session is _ORIG_OPEN_SESSION)
        simplified_map: dict[str, str] = dict(prev_steps.get("simplified_prompts") or {}) if can_reuse else {}
        if do_simplify and parsed_anim is not None:
            for row in parsed_anim["scenes"]:
                skey = str(row["scene"])
                if not _is_valid_simplified_prompt(str(simplified_map.get(skey) or "")) and _is_concise_simplified_prompt(
                    str(row.get("motion_prompt") or "")
                ):
                    simplified_map[skey] = str(row["motion_prompt"]).strip()
        simplify_url = str(ctx.get("chatgpt_simplify_thread_url") or (prev_steps.get("simplify_thread_url") if can_reuse else "") or selectors.CHATGPT_URL)
        needs_simplify = bool(
            do_simplify
            and (
                parsed_anim is None
                or any(
                    not _is_valid_simplified_prompt(str(simplified_map.get(str(row["scene"])) or ""))
                    and not _is_concise_simplified_prompt(str(row.get("motion_prompt") or ""))
                    for row in parsed_anim["scenes"]
                )
            )
        )
        need_browser = (
            not (
                story_raw
                and chars_raw
                and characters
                and parsed_anim is not None
                and bool(prev_steps.get("animation_complete"))
            )
            or needs_simplify
        )
        dl_dir = Path(download_dir or default_download_dir()).resolve()
        if need_browser:
            with open_session(profile_dir, headless=False, download_dir=dl_dir) as (context, _):
                page = select_page(context, ("chatgpt.com",))
                need_main_steps = not (
                    story_raw
                    and chars_raw
                    and characters
                    and parsed_anim is not None
                    and bool(prev_steps.get("animation_complete"))
                )
                if need_main_steps:
                    _ensure_chatgpt_ready(page, thread_url, timeout_ms=max(5000, timeout_seconds * 1000))

                from runtime.plan_checks import duration_requirements

                dur_req = duration_requirements({"target_seconds": target_sec})
                mins = max(1, round(target_sec / 60.0))
                min_expected = dur_req[0] if dur_req else max(6, mins * 7)
                target_scenes = max(min_expected, round(max(15, target_sec) / 5.0))
                wave_size = 20
                use_batched_step6 = target_scenes > 25

                # Step 3: Hinglish story generation
                if not story_raw:
                    story_raw, thread_url = _send_with_context_rollover(
                        page,
                        thread_url,
                        story_prompt,
                        timeout_seconds=timeout_seconds,
                        poll_seconds=poll_seconds,
                        rollover_builder=lambda p: _build_context_rollover_prompt(picked, "", [], p),
                    )
                    _save_context(path, {"chatgpt_thread_url": thread_url})
                    _save_chatgpt_steps(
                        path,
                        {
                            "picked_idea": picked,
                            "language": language,
                            "target_seconds": target_sec,
                            "thread_url": thread_url,
                            "story_prompt": story_prompt,
                            "story_raw": story_raw,
                        },
                    )

                # Step 4: Character reference sheet prompts
                if not chars_raw or not characters:
                    chars_raw, thread_url = _send_with_context_rollover(
                        page,
                        thread_url,
                        char_prompt,
                        timeout_seconds=timeout_seconds,
                        poll_seconds=poll_seconds,
                        rollover_builder=lambda p: _build_context_rollover_prompt(picked, story_raw, [], p),
                    )
                    characters = cp.parse_character_prompts(chars_raw)
                    _save_context(path, {"chatgpt_thread_url": thread_url})
                    _save_chatgpt_steps(
                        path,
                        {
                            "picked_idea": picked,
                            "language": language,
                            "target_seconds": target_sec,
                            "thread_url": thread_url,
                            "character_prompt": char_prompt,
                            "characters_raw": chars_raw,
                            "characters": characters,
                        },
                    )

                # Step 5: Empty background-plate reference prompts (#BGD-XX-NAME)
                if not bgs_raw or not backgrounds:
                    bgs_raw, thread_url = _send_with_context_rollover(
                        page,
                        thread_url,
                        bg_prompt,
                        timeout_seconds=timeout_seconds,
                        poll_seconds=poll_seconds,
                        rollover_builder=lambda p: _build_context_rollover_prompt(picked, story_raw, characters, p),
                    )
                    if not re.search(r"#?BGD?-[A-Z0-9]+", bgs_raw, re.I):
                        confirm_bg_msg = (
                            "Yes — proceed immediately right now without asking questions and output ALL #BGD-XX-NAME empty background-plate prompts and the BACKGROUND TAG TABLE."
                        )
                        bgs_raw, thread_url = _send_with_context_rollover(
                            page,
                            thread_url,
                            confirm_bg_msg,
                            timeout_seconds=timeout_seconds,
                            poll_seconds=poll_seconds,
                            rollover_builder=lambda p: _build_context_rollover_prompt(picked, story_raw, characters, f"{bg_prompt}\n\n{p}"),
                        )
                    backgrounds = cp.parse_background_prompts(bgs_raw)
                    _save_context(path, {"chatgpt_thread_url": thread_url})
                    _save_chatgpt_steps(
                        path,
                        {
                            "picked_idea": picked,
                            "language": language,
                            "target_seconds": target_sec,
                            "thread_url": thread_url,
                            "background_prompt": bg_prompt,
                            "backgrounds_raw": bgs_raw,
                            "backgrounds": backgrounds,
                        },
                    )

                # Step 6: Scene stills + animation + audio prompts referencing #BGD + @CHAR
                if parsed_anim is None:
                    first_step6_prompt = (
                        cp.render_animation_batch_prompt(
                            duration_seconds=target_sec,
                            start_scene=1,
                            end_scene=min(wave_size, target_scenes),
                            target_scenes=target_scenes,
                            characters=characters,
                            backgrounds=backgrounds,
                            story_text=story_raw,
                            fresh_thread=False,
                        )
                        if use_batched_step6
                        else anim_prompt
                    )
                    anim_raw, thread_url = _send_with_context_rollover(
                        page,
                        thread_url,
                        first_step6_prompt,
                        timeout_seconds=timeout_seconds,
                        poll_seconds=poll_seconds,
                        rollover_builder=lambda _p: (
                            cp.render_animation_batch_prompt(
                                duration_seconds=target_sec,
                                start_scene=1,
                                end_scene=min(wave_size, target_scenes),
                                target_scenes=target_scenes,
                                characters=characters,
                                backgrounds=backgrounds,
                                story_text=story_raw,
                                fresh_thread=True,
                            )
                            if use_batched_step6
                            else _build_context_rollover_prompt(picked, story_raw, characters, anim_prompt, backgrounds)
                        ),
                    )
                    if not re.search(r"(?im)^(?:#{1,4}\s*)?(?:\*\*)?SCENE\s+\d+\b", anim_raw):
                        confirm_msg = (
                            "Yes — proceed immediately right now without asking questions. Use BOTH the locked #BGD background tags and @CHAR character tags from the previous steps on ASSETS and STILL IMAGE PROMPT, and output ALL complete scenes start-to-finish starting strictly from SCENE 1."
                        )
                        anim_raw, thread_url = _send_with_context_rollover(
                            page,
                            thread_url,
                            confirm_msg,
                            timeout_seconds=timeout_seconds,
                            poll_seconds=poll_seconds,
                            rollover_builder=lambda p: _build_context_rollover_prompt(picked, story_raw, characters, f"{anim_prompt}\n\n{p}", backgrounds),
                        )
                    parsed_anim = cp.parse_animation_prompts(
                        anim_raw, characters=characters, backgrounds=backgrounds, story_text=story_raw
                    )
                    _save_context(path, {"chatgpt_thread_url": thread_url})
                    _save_chatgpt_steps(
                        path,
                        {
                            "thread_url": thread_url,
                            "animation_prompt": first_step6_prompt,
                            "animation_raw": anim_raw,
                            "parsed_scenes": parsed_anim["scenes"],
                        },
                    )

                max_cont_waves = 12 if use_batched_step6 else 4
                stalled_waves = 0
                for _cont in range(max_cont_waves):
                    if not need_main_steps:
                        break
                    got = len(parsed_anim["scenes"])
                    ends_midway = bool(
                        re.search(
                            r"would you like me to continue|shall i continue|let me know if you want the remaining|more scenes",
                            anim_raw[-400:],
                            re.I,
                        )
                    )
                    required_floor = max(min_expected, int(target_scenes * 0.92)) if use_batched_step6 else max(4, int(min_expected * 0.6))
                    too_short_for_duration = got < required_floor
                    if not ends_midway and not too_short_for_duration:
                        break
                    next_scene = got + 1
                    wave_end = min(next_scene + wave_size - 1, target_scenes)
                    cont_msg = (
                        cp.render_animation_batch_prompt(
                            duration_seconds=target_sec,
                            start_scene=next_scene,
                            end_scene=wave_end,
                            target_scenes=target_scenes,
                            characters=characters,
                            backgrounds=backgrounds,
                            story_text=story_raw,
                            fresh_thread=False,
                        )
                        if use_batched_step6
                        else f"Continue generating the remaining scenes cleanly in the EXACT same format starting strictly from SCENE {next_scene} up to the final scene of the story."
                    )
                    more_raw, thread_url = _send_with_context_rollover(
                        page,
                        thread_url,
                        cont_msg,
                        timeout_seconds=timeout_seconds,
                        poll_seconds=poll_seconds,
                        rollover_builder=lambda _p, ns=next_scene, we=wave_end: cp.render_animation_batch_prompt(
                            duration_seconds=target_sec,
                            start_scene=ns,
                            end_scene=we,
                            target_scenes=target_scenes,
                            characters=characters,
                            backgrounds=backgrounds,
                            story_text=story_raw,
                            fresh_thread=True,
                        ),
                    )
                    if not re.search(rf"SCENE\s+0*{next_scene}\b", more_raw, re.I):
                        stalled_waves += 1
                        if stalled_waves >= 2 or not use_batched_step6:
                            break
                        continue
                    anim_raw = anim_raw + "\n\n" + more_raw
                    parsed_anim = cp.parse_animation_prompts(
                        anim_raw, characters=characters, backgrounds=backgrounds, story_text=story_raw
                    )
                    if len(parsed_anim["scenes"]) <= got:
                        stalled_waves += 1
                        if stalled_waves >= 2:
                            break
                    else:
                        stalled_waves = 0
                    _save_context(path, {"chatgpt_thread_url": thread_url})
                    _save_chatgpt_steps(
                        path,
                        {
                            "thread_url": thread_url,
                            "animation_raw": anim_raw,
                            "parsed_scenes": parsed_anim["scenes"],
                        },
                    )
                if need_main_steps:
                    _save_chatgpt_steps(path, {"animation_complete": True})

                if do_simplify and parsed_anim is not None:
                    for row in parsed_anim["scenes"]:
                        skey = str(row["scene"])
                        if not _is_valid_simplified_prompt(str(simplified_map.get(skey) or "")) and _is_concise_simplified_prompt(
                            str(row.get("motion_prompt") or "")
                        ):
                            simplified_map[skey] = str(row["motion_prompt"]).strip()
                    still_needs_simplify = any(
                        not _is_valid_simplified_prompt(str(simplified_map.get(str(row["scene"])) or ""))
                        for row in parsed_anim["scenes"]
                    )
                    if still_needs_simplify:
                        simplify_url, simplified_map = _simplify_all_scenes_in_chat(
                            context,
                            page,
                            path,
                            parsed_anim["scenes"],
                            simplified_map,
                            simplify_url=simplify_url,
                            timeout_seconds=timeout_seconds,
                            poll_seconds=poll_seconds,
                        )
                    elif simplified_map:
                        _save_chatgpt_steps(path, {"simplified_prompts": dict(simplified_map)})

        if do_simplify and parsed_anim is not None and simplified_map:
            _apply_simplified_prompts(parsed_anim["scenes"], simplified_map)

        if parsed_anim is not None and parsed_anim.get("scenes"):
            cp.tighten_oversized_scenes(parsed_anim["scenes"], max_words=12, trigger_words=13, allow_llm=True)

        plan, review_rows, _ = cp.build_chatgpt_plan_from_outputs(
            plan,
            idea=picked,
            story_text=story_raw,
            characters=characters,
            backgrounds=backgrounds,
            parsed_scenes=parsed_anim,
            category=plan.get("category") or ctx.get("chatgpt_category", ""),
        )
        c.save(path, plan)
        plan_sha = c.plan_hash(plan)
        c.save(
            path.parent / "semantic-review.json",
            {
                "format": "hermes.semantic-review.v1",
                "plan_sha256": plan_sha,
                "source": "chatgpt-masterclass",
                "scenes": review_rows,
            },
        )
        accept_source = picked.get("id") or "idea-1"
        c.accept_plan(plan, state, accept_source)
        c.update(path, state)
        compiled = visual_prompts.compile_plan(path)
        _save_context(path, {"chatgpt_thread_url": thread_url})
        _save_chatgpt_steps(
            path,
            {
                "picked_idea": picked,
                "thread_url": thread_url,
                "story_prompt": story_prompt,
                "story_raw": story_raw,
                "character_prompt": char_prompt,
                "characters_raw": chars_raw,
                "characters": characters,
                "background_prompt": bg_prompt,
                "backgrounds_raw": bgs_raw,
                "backgrounds": backgrounds,
                "animation_prompt": anim_prompt,
                "animation_raw": anim_raw,
                "parsed_scenes": parsed_anim["scenes"],
            },
        )

    c.touch_session("chatgpt", url=selectors.CHATGPT_URL)
    return {
        "project": str(path),
        "workflow_mode": "chatgpt",
        "title": plan["title"],
        "characters": len(plan["characters"]),
        "backgrounds": len(plan["backgrounds"]),
        "scenes": len(plan["scenes"]),
        "compiled": compiled,
        "ready_for_flow": True,
    }
