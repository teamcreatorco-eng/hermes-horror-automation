"""Deterministic multi-Chrome Muse.ai runner (4 fresh chat tabs per Chrome browser)."""
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from contextlib import nullcontext
from pathlib import Path
import base64
import re
import subprocess
import time
import uuid

from studio import core as c
from studio import gallery
from runtime import notifications
from runtime import operation_store as store
from runtime import ui_selectors as selectors
from runtime import vision_fallback
from runtime.browser_session import (
    _close_profile_windows,
    default_download_dir,
    default_profile_dir,
    detect_extra_profiles,
    detect_secondary_profile,
    notify_owner_login,
    open_session,
    select_page,
)
from runtime.run_lifecycle import require_active
from runtime.ui_actions import click_control, fill_control, find_first
from runtime.vibes_runner import (
    _ChatGPTRewriteBroker,
    _PROGRESS_LOCK,
    _STATE_LOCK,
    _THREAD_TICK_STATE,
    _approved_prompt_examples,
    _format_scene_range,
    _initial_scene_motion_prompt,
    _norm_text,
    _normalize_chatgpt_moderation_rewrite,
    _page_closed,
    _rewrite_motion_prompt_from_approved,
    _sanitize_vibes_handles_for_submit,
    _save_state,
    _sleep_with_page_check,
    _try_chatgpt_rewrite,
)
from runtime.visual_prompts import COMPILER_VERSION, compile_plan, diagnose_vibes_prompt

_ORIG_OPEN_SESSION = open_session
_ORIG_DETECT_SECONDARY_PROFILE = detect_secondary_profile
_MUSE_THREAD_RE = re.compile(r"^https?://[^/]+/thread/([A-Za-z0-9_-]{4,})", re.I)
_REGION_ERR_RE = re.compile(
    r"video generation isn['’]t available|not available in your country or region|"
    r"failed to generate video\s*[—-]\s*not available in your region|"
    r"lasting restriction,\s*not an outage",
    re.I,
)
_ACCOUNT_LIMIT_ERR_RE = re.compile(
    r"rate limit|too many requests|generation limit|daily limit|monthly limit|"
    r"limit reached|quota exceeded|insufficient credits|out of credits|upgrade your plan",
    re.I,
)
_GEN_ERR_RE = re.compile(
    r"failed to generate video|couldn['’]t generate(?: this| a)? video|"
    r"unable to generate(?: this| a)? video|generation failed|content policy|"
    r"something went wrong|rate limit|too many requests|try again later|"
    r"video generation (?:is )?(?:currently |temporarily )?unavailable|"
    r"generation limit|daily limit|monthly limit|limit reached|quota exceeded|"
    r"insufficient credits|out of credits|upgrade your plan",
    re.I,
)


class _MuseLoginRequired(RuntimeError):
    """Raised when a Muse.ai Chrome profile requires interactive sign-in."""


class _MuseUnavailable(RuntimeError):
    """Raised when Muse.ai blocks video generation for an account/region."""


class _MuseAccountLimited(RuntimeError):
    """Raised when a Muse.ai account hits rate/quota/credit limits."""


class _MuseVisionError(RuntimeError):
    """Raised when VLM quality review fails due to an API/service error rather than clip rejection."""


def _is_clean_thread_url(url: str) -> bool:
    """Return True when url points to a specific Muse conversation thread (not /thread/new)."""
    match = _MUSE_THREAD_RE.match((url or "").strip())
    return bool(match and match.group(1).lower() != "new")


def _extract_thread_url(url: str, fallback: str = "") -> str:
    """Normalize a Muse thread URL by stripping transient query parameters and hashes."""
    for candidate in (url, fallback):
        clean = (candidate or "").split("?")[0].split("#")[0].strip().rstrip("/")
        if _is_clean_thread_url(clean):
            return clean
    return ""


def _build_muse_prompt(motion_prompt: str) -> str:
    """Ensure the compiled motion prompt explicitly frames Muse image-to-video animation."""
    text = " ".join((motion_prompt or "").split()).strip()
    if not text:
        return "Animate this image with subtle, natural atmospheric movement and steady camera framing."
    if re.match(r"^(?:animate|create a video|turn this image|make a video)\b", text, re.I):
        return text
    return f"Animate this image into a smooth 5-second video: {text}"


def _is_login_required(page) -> bool:
    """Return True when the Muse browser page is gated on Meta/Muse sign-in."""
    try:
        current = (page.url or "").lower()
    except Exception:
        current = ""
    if "auth.muse.ai" in current or "/login" in current:
        return True
    try:
        prompt_box = find_first(page, selectors.MUSE["prompt_input"], timeout_ms=500)
        if prompt_box is not None:
            return False
    except Exception:
        pass
    for sel in selectors.MUSE["login_indicator"]:
        try:
            loc = page.locator(sel).first
            if loc.is_visible():
                return True
        except Exception:
            continue
    return False


def _is_waitlist_or_no_access(page) -> bool:
    """Return True when Muse redirects or renders the waitlist / no-access gate (e.g. /access)."""
    try:
        current = (page.url or "").lower()
    except Exception:
        current = ""
    if "/access" in current or "/waitlist" in current:
        return True
    try:
        if find_first(page, selectors.MUSE["prompt_input"], timeout_ms=250) is not None:
            return False
    except Exception:
        pass
    for sel in selectors.MUSE.get("access_gate", ()):
        try:
            loc = page.locator(sel).first
            if loc.is_visible():
                return True
        except Exception:
            continue
    try:
        body = (page.evaluate("() => (document.body ? document.body.innerText : '')") or "").lower()
        if "join the waitlist for muse" in body or "join waitlist" in body:
            return True
    except Exception:
        pass
    return False


def _wait_muse_session_settled(page, *, poll_seconds: float = 2.0) -> None:
    """Allow transient Meta SSO (?aymh_complete=1) or SPA redirects to settle before gate checks."""
    max_wait = 5.5 if float(poll_seconds) >= 0.5 else 0.05
    step = _ui_settle(0.35, poll_seconds)
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        try:
            cur = (page.url or "").lower()
        except Exception:
            cur = ""
        if "aymh_complete" in cur or cur.rstrip("/") in ("https://muse.ai", "http://muse.ai"):
            _sleep_with_page_check(page, step, "Muse browser tab closed while completing SSO redirect.")
            continue
        if "/access" in cur or "auth.muse.ai" in cur or "/login" in cur:
            return
        for sel in selectors.MUSE["prompt_input"]:
            try:
                loc = page.locator(sel).first
                if loc.is_visible():
                    return
            except Exception:
                continue
        for sel in (*selectors.MUSE["login_indicator"], *selectors.MUSE.get("access_gate", ())):
            try:
                loc = page.locator(sel).first
                if loc.is_visible():
                    return
            except Exception:
                continue
        _sleep_with_page_check(page, step, "Muse browser tab closed while waiting for Muse UI.")


def _clear_composer_state(page) -> None:
    """Remove any leftover attachment or draft text before composing a new Muse scene."""
    for _ in range(3):
        removed = False
        for sel in selectors.MUSE["attachment_remove"]:
            try:
                loc = page.locator(sel).first
                if loc.is_visible():
                    loc.click(timeout=2000)
                    page.wait_for_timeout(200)
                    removed = True
                    break
            except Exception:
                continue
        if not removed:
            break
    try:
        prompt_loc = find_first(page, selectors.MUSE["prompt_input"], timeout_ms=2000)
        tag = str(prompt_loc.evaluate("el => el.tagName")).upper()
        existing = prompt_loc.input_value() if tag in ("INPUT", "TEXTAREA") else prompt_loc.inner_text()
        if (existing or "").strip():
            prompt_loc.click(timeout=2000)
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
    except Exception:
        pass


def _ui_settle(default_seconds: float, poll_seconds: float) -> float:
    """Return UI navigation settle delay, scaled cleanly for fast mock polling."""
    if float(poll_seconds) >= 0.5:
        return default_seconds
    return max(0.005, min(default_seconds, float(poll_seconds)))


def _open_fresh_conversation(
    page,
    used_urls: set[str],
    *,
    poll_seconds: float = 2.0,
    vision_fn=vision_fallback.call_vision_json,
) -> None:
    """Guarantee a completely separate fresh Muse conversation thread before attaching an opening image."""
    settle = _ui_settle(0.8, poll_seconds)
    current = _extract_thread_url(getattr(page, "url", "") or "")
    on_new_route = "/thread/new" in (getattr(page, "url", "") or "") and not current
    if not on_new_route or current in used_urls:
        page.goto(selectors.MUSE_NEW_CHAT_URL, wait_until="domcontentloaded")
        _sleep_with_page_check(page, settle, "Muse browser tab closed while opening a fresh chat.")

    if _extract_thread_url(getattr(page, "url", "") or "") in used_urls:
        try:
            click_control(page, "Muse Chats menu", selectors.MUSE["chat_switcher"], timeout_ms=4000, vision_fn=vision_fn)
            click_control(page, "Muse New side chat", selectors.MUSE["new_side_chat"], timeout_ms=4000, vision_fn=vision_fn)
            _sleep_with_page_check(page, settle, "Muse browser tab closed while creating a new side chat.")
        except Exception:
            page.goto(selectors.MUSE_NEW_CHAT_URL, wait_until="domcontentloaded")
            _sleep_with_page_check(page, settle, "Muse browser tab closed while resetting conversation.")

    # Ensure Muse's SPA has actually left any previous thread route/wrapper before composing a new scene.
    reset_deadline = time.monotonic() + _ui_settle(4.0, poll_seconds)
    reset_step = _ui_settle(0.25, poll_seconds)
    while True:
        cur_thread = _extract_thread_url(getattr(page, "url", "") or "")
        has_prev_wrapper = False
        try:
            w_loc = page.locator(selectors.MUSE["video_wrapper"][0])
            has_prev_wrapper = w_loc.count() > 0 and w_loc.first.is_visible()
        except Exception:
            has_prev_wrapper = False
        if not cur_thread and not has_prev_wrapper:
            break
        if time.monotonic() >= reset_deadline:
            break
        _sleep_with_page_check(page, reset_step, "Muse browser tab closed while waiting for fresh chat reset.")

    _wait_muse_session_settled(page, poll_seconds=poll_seconds)
    if _is_waitlist_or_no_access(page):
        raise _MuseUnavailable(
            "Muse.ai account is gated on the /access waitlist and cannot generate videos yet."
        )
    if _is_login_required(page):
        raise _MuseLoginRequired(
            "Muse.ai account requires owner sign-in in the open automation Chrome window "
            "(or owner-run `python studio.py login --muse-only` in their own terminal)."
        )

    find_first(page, selectors.MUSE["prompt_input"], timeout_ms=20000)
    _clear_composer_state(page)


def _attach_muse_image(page, opening_file: Path, *, vision_fn=vision_fallback.call_vision_json) -> None:
    """Attach the scene's opening frame PNG and verify Muse registers the image attachment."""
    file_loc = None
    for sel in selectors.MUSE["file_input"]:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                file_loc = loc.first
                break
        except Exception:
            continue

    if file_loc is None:
        click_control(page, "Muse Attach file button", selectors.MUSE["attach_button"], timeout_ms=10000, vision_fn=vision_fn)
        _sleep_with_page_check(page, 0.4, "Muse tab closed while opening file attachment input.")
        for sel in selectors.MUSE["file_input"]:
            try:
                loc = page.locator(sel)
                if loc.count() > 0:
                    file_loc = loc.first
                    break
            except Exception:
                continue

    if file_loc is None:
        raise RuntimeError(f"Muse file input missing on {page.url}")

    file_loc.set_input_files(str(opening_file))
    deadline = time.monotonic() + 20.0
    stem = opening_file.stem.lower()
    while time.monotonic() < deadline:
        if _page_closed(page):
            raise RuntimeError("Muse browser tab closed while uploading opening image.")
        for sel in selectors.MUSE["attachment_remove"]:
            try:
                if page.locator(sel).first.is_visible():
                    return
            except Exception:
                continue
        try:
            matched_preview = page.evaluate(
                """stem => {
                    for (const img of document.querySelectorAll('img')) {
                        const r = img.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        const alt = (img.getAttribute('alt') || '').toLowerCase();
                        const src = img.getAttribute('src') || '';
                        if ((alt && alt.includes(stem)) || src.startsWith('blob:') || src.startsWith('data:')) {
                            if (r.top > window.innerHeight * 0.4) return true;
                        }
                    }
                    return false;
                }""",
                stem,
            )
            if matched_preview:
                return
        except Exception:
            pass
        _sleep_with_page_check(page, 0.3, "Muse browser tab closed while confirming attachment preview.")
    raise RuntimeError(f"Muse attachment preview did not appear for {opening_file.name}.")


def _wait_for_send_enabled(page, *, timeout_ms: int = 20000):
    """Wait until the Muse Send button is visible and enabled."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while True:
        try:
            btn = find_first(page, selectors.MUSE["send_button"], timeout_ms=1500)
            if not btn.is_disabled():
                return btn
        except Exception:
            pass
        if _page_closed(page):
            raise RuntimeError("Muse browser tab closed while waiting for Send button.")
        if time.monotonic() >= deadline:
            break
        _sleep_with_page_check(page, 0.25, "Muse browser tab closed while waiting for Send button.")
    raise RuntimeError(f"Muse Send button stayed disabled on {page.url}")


def _inspect_muse_tab_state(page, conversation_url: str = "") -> dict:
    """Inspect a Muse thread DOM for avatar-filtered generated video, wrapper card, generation state, or errors."""
    if _page_closed(page):
        return {"closed": True, "login": False, "generating": False, "region_error": "", "error": "", "video_src": "", "download_href": "", "has_download_btn": False, "has_video_wrapper": False}
    if _is_login_required(page):
        return {"closed": False, "login": True, "generating": False, "region_error": "", "error": "", "video_src": "", "download_href": "", "has_download_btn": False, "has_video_wrapper": False}
    if _is_waitlist_or_no_access(page):
        return {
            "closed": False,
            "login": False,
            "generating": False,
            "region_error": "Muse.ai account does not have web access yet (/access waitlist).",
            "error": "",
            "video_src": "",
            "download_href": "",
            "has_download_btn": False,
            "has_video_wrapper": False,
            "conversation_url": "",
        }

    dom = page.evaluate(
        """() => {
            const stopVisible = !!Array.from(
                document.querySelectorAll("button[aria-label='Stop task'], button[aria-label='Stop']")
            ).find(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            });

            // Ignore Muse's 480x480 circular .rounded-full avatar videos!
            const videos = [];
            for (const v of document.querySelectorAll('video')) {
                const r = v.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                if (v.closest('.rounded-full')) continue;
                const vw = v.videoWidth || r.width || 0;
                const vh = v.videoHeight || r.height || 0;
                const isSquareAvatar = Math.abs(vw - vh) <= 4 && vw <= 520;
                if (isSquareAvatar) continue;
                const srcEl = v.querySelector('source');
                const src = v.currentSrc || v.getAttribute('src') || (srcEl && srcEl.getAttribute('src')) || '';
                videos.push({ src, ready: v.readyState || 0, duration: v.duration || 0, w: vw, h: vh });
            }

            // Muse thread responses render completed clips as clickable video wrapper cards until opened in the lightbox.
            const hasVideoWrapper = !!Array.from(
                document.querySelectorAll("[data-hatch-video-wrapper='true'], [role='button'][aria-label*='animated video' i]")
            ).find(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            });

            let downloadHref = '';
            let hasDownloadBtn = false;
            for (const a of document.querySelectorAll('a[download], a[aria-label*="Download" i], button[aria-label*="Download" i], button')) {
                const r = a.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                const label = (a.getAttribute('aria-label') || a.innerText || '').trim().toLowerCase();
                const isDl = a.hasAttribute('download') || label === 'download' || label.includes('download');
                if (!isDl) continue;
                hasDownloadBtn = true;
                const href = a.getAttribute('href') || '';
                if (href && !downloadHref) downloadHref = href;
            }

            const mainEl = document.querySelector('main') || document.body;
            let bodyText = '';
            if (mainEl) {
                const vw = window.innerWidth || 0;
                const clone = mainEl.cloneNode(true);
                const liveEls = mainEl.querySelectorAll('*');
                const cloneEls = clone.querySelectorAll('*');
                for (let i = liveEls.length - 1; i >= 0; i--) {
                    const live = liveEls[i];
                    const copy = cloneEls[i];
                    if (!copy) continue;
                    if (live.matches("aside, [role='complementary']")) {
                        copy.remove();
                        continue;
                    }
                    if (vw >= 1000 && live.tagName === 'BUTTON') {
                        const r = live.getBoundingClientRect();
                        if (r.width > 0 && r.left >= vw * 0.7) {
                            copy.remove();
                        }
                    }
                }
                bodyText = clone.innerText || mainEl.innerText || '';
            }
            return {
                stopVisible,
                videos,
                hasVideoWrapper,
                downloadHref,
                hasDownloadBtn,
                bodyText: bodyText.slice(-6000),
            };
        }"""
    )

    body_text = str(dom.get("bodyText") or "")
    generating = bool(dom.get("stopVisible"))
    region_match = _REGION_ERR_RE.search(body_text)
    if region_match:
        return {
            "closed": False,
            "login": False,
            "generating": False,
            "region_error": f"Muse.ai unavailable: {region_match.group(0)}",
            "error": "",
            "video_src": "",
            "download_href": "",
            "has_download_btn": False,
            "has_video_wrapper": False,
        }

    video_src = ""
    for item in dom.get("videos") or []:
        src = str(item.get("src") or "").strip()
        if src:
            video_src = src
            break

    error_msg = ""
    if not video_src and not generating and not dom.get("hasVideoWrapper"):
        gen_match = _GEN_ERR_RE.search(body_text)
        if gen_match:
            error_msg = f"Muse.ai generation error: {gen_match.group(0)}"

    return {
        "closed": False,
        "login": False,
        "generating": generating,
        "region_error": "",
        "account_limit": bool(error_msg and _ACCOUNT_LIMIT_ERR_RE.search(error_msg)),
        "error": error_msg,
        "video_src": video_src,
        "download_href": str(dom.get("downloadHref") or "").strip(),
        "has_download_btn": bool(dom.get("hasDownloadBtn")),
        "has_video_wrapper": bool(dom.get("hasVideoWrapper")),
        "conversation_url": _extract_thread_url(getattr(page, "url", "") or "", conversation_url),
    }


def _submit_muse_scene(
    page,
    tab_idx: int,
    account_label: str,
    path: Path,
    plan_hash: str,
    state: dict,
    request: dict,
    used_urls: set[str],
    *,
    poll_seconds: float = 2.0,
    vision_fn=vision_fallback.call_vision_json,
) -> dict:
    """Open a fresh Muse chat on `page`, upload the start frame, send prompt, and persist thread URL."""
    scene_num = request["scene"]["scene"]
    batch_id = f"muse-{scene_num:03}-{uuid.uuid4().hex[:8]}"
    prompt_text = request["motion_prompt"]

    _open_fresh_conversation(page, used_urls, poll_seconds=poll_seconds, vision_fn=vision_fn)
    _attach_muse_image(page, request["opening_file"], vision_fn=vision_fn)
    fill_control(page, f"Muse scene {scene_num} prompt", selectors.MUSE["prompt_input"], prompt_text, timeout_ms=15000, vision_fn=vision_fn)
    send_btn = _wait_for_send_enabled(page, timeout_ms=20000)

    with _STATE_LOCK:
        scene_node = state.setdefault("muse_batches", {}).setdefault(str(scene_num), {"active_batch_id": None, "batches": {}})
        scene_node["active_batch_id"] = batch_id
        scene_node["batches"][batch_id] = {
            "scene": scene_num,
            "plan_sha256": plan_hash,
            "input_sha256": request["input_sha256"],
            "prompt": prompt_text,
            "account": account_label,
            "tab_slot": tab_idx,
            "phase": "prepared",
            "conversation_url": "",
            "video_url": "",
            "submitted_at": c.now(),
            "error": "",
        }
        _save_state(path, state)

    send_btn.click(timeout=10000)

    conv_url = ""
    poll_wait = _ui_settle(0.35, poll_seconds)
    deadline = time.monotonic() + 18.0
    while time.monotonic() < deadline:
        _sleep_with_page_check(page, poll_wait, f"Muse tab closed right after submitting scene {scene_num}.")
        cand = _extract_thread_url(getattr(page, "url", "") or "")
        if cand and cand not in used_urls:
            conv_url = cand
            used_urls.add(conv_url)
            break
        state_snap = _inspect_muse_tab_state(page, cand)
        if state_snap["region_error"] or state_snap.get("account_limit") or state_snap["error"]:
            err = state_snap["region_error"] or state_snap["error"]
            with _STATE_LOCK:
                batch = state["muse_batches"][str(scene_num)]["batches"][batch_id]
                batch["phase"] = "failed"
                batch["error"] = err
                _save_state(path, state)
            if state_snap["region_error"]:
                raise _MuseUnavailable(err)
            if state_snap.get("account_limit"):
                raise _MuseAccountLimited(err)
            raise RuntimeError(err)
        if state_snap["generating"] and cand:
            conv_url = cand
            used_urls.add(conv_url)
            break

    if not conv_url:
        conv_url = _extract_thread_url(getattr(page, "url", "") or "")
        if conv_url:
            used_urls.add(conv_url)

    with _STATE_LOCK:
        batch = state["muse_batches"][str(scene_num)]["batches"][batch_id]
        batch["phase"] = "submitted"
        batch["conversation_url"] = conv_url
        batch["submitted_at"] = c.now()
        _save_state(path, state)

    return {
        "req": request,
        "batch_id": batch_id,
        "conversation_url": conv_url,
        "submitted_mono": time.monotonic(),
    }


def _save_blob_or_url_video(page, video_src: str, destination: Path) -> bool:
    """Attempt fast in-browser fetch of a direct CDN or blob: video source into `destination`."""
    src = (video_src or "").strip()
    if not src:
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    if src.startswith("https://") or src.startswith("http://"):
        try:
            resp = page.context.request.get(src, timeout=120000)
            if resp.ok:
                raw = resp.body()
                if len(raw) >= 1024:
                    destination.write_bytes(raw)
                    return True
        except Exception:
            pass
    if src.startswith("blob:"):
        try:
            b64 = page.evaluate(
                """async url => {
                    const res = await fetch(url);
                    const buf = await res.arrayBuffer();
                    const bytes = new Uint8Array(buf);
                    let bin = '';
                    const step = 0x8000;
                    for (let i = 0; i < bytes.length; i += step) {
                        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
                    }
                    return btoa(bin);
                }""",
                src,
            )
            if isinstance(b64, str) and len(b64) > 128:
                destination.write_bytes(base64.b64decode(b64))
                return True
        except Exception:
            pass
    return False


def _validate_downloaded_video(file_path: Path) -> float:
    """Verify the saved MP4 is non-empty, starts with valid container bytes, and return its FFprobe duration."""
    if not file_path.is_file() or file_path.stat().st_size < 12:
        raise RuntimeError(f"Downloaded Muse clip {file_path.name} is empty.")
    with file_path.open("rb") as stream:
        header = stream.read(12)
    if header[4:8] != b"ftyp":
        raise RuntimeError(f"Downloaded Muse clip {file_path.name} is not a valid MP4.")
    _, v, duration = c.media(file_path, "video")
    if int(v["width"]) <= int(v["height"]) or int(v["width"]) < 640:
        raise RuntimeError(f"Muse clip {file_path.name} is {v['width']}x{v['height']}; expected landscape >= 640px wide.")
    return float(duration)


def _is_reattachable_batch(
    existing: dict | None,
    *,
    account: str | None = None,
    plan_hash: str = "",
    input_sha: str = "",
) -> bool:
    """Return True when an interrupted/failover batch belongs to `account` and owns a valid reusable Muse thread URL."""
    if not isinstance(existing, dict):
        return False
    if account and existing.get("account") != account:
        return False
    if plan_hash and existing.get("plan_sha256") != plan_hash:
        return False
    if input_sha and existing.get("input_sha256") != input_sha:
        return False
    if not _is_clean_thread_url(existing.get("conversation_url") or ""):
        return False
    phase = existing.get("phase")
    if phase in ("submitted", "generated"):
        return True
    if phase == "failed":
        err = str(existing.get("error") or "")
        return err.startswith(("Account failover from ", "Muse downloader tab closed"))
    return False


def _click_last_visible(page, candidates: list[str], *, timeout_ms: int = 4000) -> bool:
    """Click the last visible control among candidates (preferring active lightbox controls over old bubbles)."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while True:
        for sel in candidates:
            try:
                loc = page.locator(sel)
                cnt = loc.count()
            except Exception:
                cnt = 0
            for idx in range(cnt - 1, -1, -1):
                try:
                    nth = loc.nth(idx)
                    if nth.is_visible():
                        try:
                            nth.scroll_into_view_if_needed(timeout=1500)
                        except Exception:
                            pass
                        try:
                            nth.click(timeout=timeout_ms)
                        except Exception:
                            nth.click(timeout=min(2000, timeout_ms), force=True)
                        return True
                except Exception:
                    continue
        if _page_closed(page) or time.monotonic() >= deadline:
            return False
        try:
            page.wait_for_timeout(150)
        except Exception:
            return False


def _reveal_and_capture_muse_video(
    page,
    destination: Path | None,
    *,
    conversation_url: str = "",
    poll_seconds: float = 2.0,
) -> tuple[str, Path | None]:
    """Open a Muse chat video wrapper lightbox when needed and capture its blob:/direct video stream."""
    snap = _inspect_muse_tab_state(page, conversation_url)
    src = snap.get("video_src") or snap.get("download_href") or ""
    if not src and snap.get("has_video_wrapper"):
        if _click_last_visible(page, selectors.MUSE["video_wrapper"], timeout_ms=5000):
            wait_cap = 8.0 if float(poll_seconds) >= 0.5 else 1.5
            step = _ui_settle(0.35, poll_seconds)
            deadline = time.monotonic() + wait_cap
            while time.monotonic() < deadline:
                _sleep_with_page_check(page, step, "Muse tab closed while opening video player lightbox.")
                snap = _inspect_muse_tab_state(page, conversation_url)
                src = snap.get("video_src") or snap.get("download_href") or ""
                if src:
                    break
    if src and destination is not None and src.startswith("blob:"):
        if _save_blob_or_url_video(page, src, destination):
            return src, destination
    return src, None


def _click_download_on_page(page, destination: Path) -> bool:
    """Click a visible Muse Download/Save control (or lightbox More options menu) and capture the download."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    for try_menu in (False, True):
        if try_menu:
            if not _click_last_visible(page, selectors.MUSE["more_options"], timeout_ms=2500):
                continue
            try:
                page.wait_for_timeout(300)
            except Exception:
                pass
        menu_candidates = (
            [*selectors.MUSE["download_button"], *selectors.MUSE.get("save_menu_item", [])]
            if try_menu
            else selectors.MUSE["download_button"]
        )
        try:
            btn = find_first(page, menu_candidates, timeout_ms=(2500 if try_menu else 5000))
            href = (btn.get_attribute("href") or "").strip() if hasattr(btn, "get_attribute") else ""
            if href and href.startswith(("https://", "http://")) and _save_blob_or_url_video(page, href, destination):
                return True
            with page.expect_download(timeout=120000) as dl_info:
                btn.click(timeout=10000)
            dl_info.value.save_as(str(destination))
            return True
        except Exception:
            if try_menu:
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
            continue
    return False


def _download_muse_clip(
    dl_tab,
    conversation_url: str,
    video_url: str,
    destination: Path,
    *,
    poll_seconds: float = 2.0,
) -> tuple[Path, float]:
    """Download a completed Muse scene MP4 via direct CDN/button, lightbox blob capture, thread, or Video Library."""
    if video_url and not video_url.startswith("blob:") and _save_blob_or_url_video(dl_tab, video_url, destination):
        return destination, _validate_downloaded_video(destination)

    if conversation_url:
        dl_tab.goto(conversation_url, wait_until="domcontentloaded")
        _sleep_with_page_check(dl_tab, _ui_settle(1.0, poll_seconds), "Muse downloader tab closed while loading thread for download.")
        if _click_download_on_page(dl_tab, destination):
            return destination, _validate_downloaded_video(destination)
        revealed_src, saved_path = _reveal_and_capture_muse_video(
            dl_tab, destination, conversation_url=conversation_url, poll_seconds=poll_seconds
        )
        if saved_path and saved_path.is_file():
            return saved_path, _validate_downloaded_video(saved_path)
        if revealed_src and _save_blob_or_url_video(dl_tab, revealed_src, destination):
            return destination, _validate_downloaded_video(destination)
        if _click_download_on_page(dl_tab, destination):
            return destination, _validate_downloaded_video(destination)
        snap = _inspect_muse_tab_state(dl_tab, conversation_url)
        for src in (snap.get("download_href"), snap.get("video_src")):
            if src and _save_blob_or_url_video(dl_tab, src, destination):
                return destination, _validate_downloaded_video(destination)

    # 7th-tab fallback: open Muse Video Library (/library/media?view=video) and pull newest video card.
    dl_tab.goto(selectors.MUSE_LIBRARY_VIDEO_URL, wait_until="domcontentloaded")
    _sleep_with_page_check(dl_tab, _ui_settle(1.2, poll_seconds), "Muse downloader tab closed while loading Video Library.")
    if _click_download_on_page(dl_tab, destination):
        return destination, _validate_downloaded_video(destination)
    lib_snap = _inspect_muse_tab_state(dl_tab, selectors.MUSE_LIBRARY_VIDEO_URL)
    for src in (lib_snap.get("download_href"), lib_snap.get("video_src")):
        if src and _save_blob_or_url_video(dl_tab, src, destination):
            return destination, _validate_downloaded_video(destination)

    raise RuntimeError(f"Could not download completed Muse video from {conversation_url or selectors.MUSE_LIBRARY_VIDEO_URL}.")


def _sample_local_video_frames(
    video_path: Path,
    review_dir: Path,
    scene_num: int,
    *,
    duration: float | None = None,
) -> list[Path]:
    """Extract start/middle/end preview PNG frames from a downloaded MP4 for VLM verification."""
    ffmpeg = c.binary("ffmpeg")
    c.need(ffmpeg, "FFmpeg missing. Run onboarding/setup.")
    dur = float(duration) if duration and duration > 0 else c.media(video_path, "video")[2]
    review_dir.mkdir(parents=True, exist_ok=True)
    frames: list[Path] = []
    for label, frac in (("start", 0.08), ("middle", 0.50), ("end", 0.88)):
        t = max(0.0, min(max(0.05, dur - 0.05), dur * frac))
        shot = review_dir / f"muse-{scene_num:03}-{label}.png"
        subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", str(video_path), "-frames:v", "1", str(shot)],
            check=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        frames.append(shot)
    return frames


def _review_muse_contact_sheet(
    scene_spec: dict,
    sheet_path: Path,
    *,
    vision_fn=vision_fallback.call_vision_json,
    vision_max_retries: int | None = None,
) -> dict:
    """Run one single-pass VLM quality gate across the generated Muse clip contact sheet."""
    prompt = (
        "Review this generated AI video clip shown via Start / Middle / End contact frames.\n"
        f"Expected opening: {scene_spec.get('opening', '')}\n"
        f"Expected action: {scene_spec.get('action', '')}\n"
        f"Expected camera: {scene_spec.get('camera', '')}\n"
        f"Expected ending: {scene_spec.get('ending', '')}\n"
        f"Audio mode: {scene_spec.get('audio_mode', 'narration')}\n"
        "IMPORTANT: Image-to-Video starts from a locked, user-approved Start frame; NEVER reject a clip just because the Start frame's "
        "background, setting, missing secondary character, or initial framing differs from 'Expected opening'/'Expected action'/'Expected ending'/'Expected camera'. "
        "If Audio mode is 'native', natural mouth lip-sync speaking animation for the active character is expected — do NOT reject mouth motion. "
        "Judge whether motion, anatomy, and scene continuity animate cleanly from what is ACTUALLY visible in the locked Start image. "
        "Reject ONLY frozen identical stills (unless slow stillness requested), severe corruption, disappearing key subjects present in Start, or broken continuity. "
        'Return ONLY strict JSON: {"verdict":"pass|reject","start":"...","middle":"...","end":"...","motion":"...","speech":"...","continuity":"..."}.'
    )
    if vision_max_retries is not None and vision_fn is vision_fallback.call_vision_json:
        verdict = vision_fn(prompt, [sheet_path], max_retries=vision_max_retries)
    else:
        verdict = vision_fn(prompt, [sheet_path])
    # Accept both compact single-clip verdict and take-keyed response cleanly.
    row = verdict.get("takes", {}).get("1") if isinstance(verdict.get("takes"), dict) else verdict
    if not isinstance(row, dict) or row.get("verdict") not in ("pass", "reject"):
        raise ValueError("Vision review did not return a valid Muse clip verdict.")
    out = {"verdict": row["verdict"]}
    for field in ("start", "middle", "end", "motion", "speech", "continuity"):
        val = str(row.get(field, "")).strip()
        if not val:
            raise ValueError(f"Vision review missing '{field}' observation for Muse clip.")
        out[field] = val
    return out


def _finalize_muse_download(
    dl_tab,
    path: Path,
    plan: dict,
    compiled: dict,
    state: dict,
    item: dict,
    download_dir: Path,
    *,
    poll_seconds: float = 2.0,
    vision_fn=vision_fallback.call_vision_json,
    vision_max_retries: int | None = None,
) -> tuple[bool, str]:
    """Download, review, import, and select one completed Muse video on `dl_tab`."""
    req = item["req"]
    scene = req["scene"]
    n = scene["scene"]
    batch_id = item["batch_id"]
    conv_url = item["conversation_url"]
    video_url = item["video_url"]
    local_tmp = Path(download_dir) / f"muse-{path.parent.name}-scene-{n:03}-{batch_id}.mp4"

    with _STATE_LOCK:
        saved_dl_path = (
            ((state.get("muse_batches") or {}).get(str(n), {}).get("batches") or {})
            .get(batch_id, {})
            .get("downloaded_path")
        )

    pre_blob = item.get("pre_downloaded_path")
    duration = None
    for cand in (pre_blob, saved_dl_path, local_tmp):
        if cand and Path(cand).is_file():
            try:
                duration = _validate_downloaded_video(Path(cand))
                local_tmp = Path(cand)
                break
            except Exception:
                duration = None
    if duration is None:
        active_dl = dl_tab() if callable(dl_tab) else dl_tab
        _, duration = _download_muse_clip(active_dl, conv_url, video_url, local_tmp, poll_seconds=poll_seconds)

    review_dir = path.parent / "review" / f"scene-{n:03}-{batch_id}"
    sheet_path = review_dir / f"muse-{n:03}-sheet.jpg"
    if not (
        sheet_path.is_file()
        and sheet_path.stat().st_size > 0
        and sheet_path.stat().st_mtime >= local_tmp.stat().st_mtime
    ):
        frames = _sample_local_video_frames(local_tmp, review_dir, n, duration=duration)
        sheet_path = vision_fallback.build_take_contact_sheet(1, frames, sheet_path)

    with _STATE_LOCK:
        batch_node = state["muse_batches"][str(n)]["batches"][batch_id]
        batch_node["phase"] = "generated"
        batch_node["downloaded_path"] = str(local_tmp)
        batch_node["sheet_path"] = str(sheet_path)
        _save_state(path, state)

    scene_spec = {
        "opening": scene.get("opening", ""),
        "action": scene.get("action", ""),
        "camera": scene.get("camera", ""),
        "ending": scene.get("ending", ""),
        "audio_mode": scene.get("audio_mode", "narration"),
    }
    try:
        review_obs = _review_muse_contact_sheet(
            scene_spec,
            sheet_path,
            vision_fn=vision_fn,
            vision_max_retries=vision_max_retries,
        )
    except Exception as exc:
        with _STATE_LOCK:
            batch_node = state["muse_batches"][str(n)]["batches"][batch_id]
            batch_node["phase"] = "generated"
            batch_node["error"] = str(exc)
            batch_node["downloaded_path"] = str(local_tmp)
            batch_node["sheet_path"] = str(sheet_path)
            _save_state(path, state)
        raise _MuseVisionError(str(exc)) from exc

    with _STATE_LOCK:
        current_hash = c.plan_hash(plan)
        review_record = {
            **review_obs,
            "url": conv_url or selectors.MUSE_LIBRARY_VIDEO_URL,
            "plan_sha256": current_hash,
            "input_sha256": req["input_sha256"],
            "native_sync_verified": scene.get("audio_mode") == "native",
            "speech_only_verified": scene.get("audio_mode") == "native",
        }
        state.setdefault("reviews", {}).setdefault(str(n), {})[batch_id] = {"1": review_record}
        batch_node = state["muse_batches"][str(n)]["batches"][batch_id]

        if review_obs["verdict"] != "pass":
            batch_node["phase"] = "rejected"
            batch_node["error"] = review_obs.get("continuity") or review_obs.get("motion") or "Muse clip rejected."
            _save_state(path, state)
            return False, batch_node["error"]

        imported = c.import_file(path, local_tmp, "videos", f"scene-{n:03}-muse")
        canonical_url = conv_url if _is_clean_thread_url(conv_url) else selectors.MUSE_LIBRARY_VIDEO_URL
        state.setdefault("selections", {})[str(n)] = {
            **imported,
            "plan_sha256": current_hash,
            "source_url": canonical_url,
            "batch": batch_id,
            "take": 1,
            "provider": "muse",
            "review_sha256": c.plan_hash(review_record),
            "note": f"Muse ({batch_node.get('account', 'primary')}) | duration {duration:.2f}s | {review_obs['motion']}",
        }
        batch_node.pop("error", None)
        batch_node["phase"] = "selected"
        batch_node["video_url"] = video_url or canonical_url
        _save_state(path, state)
    return True, ""


def _build_muse_request(path: Path, scene: dict, compiled: dict, state: dict) -> dict:
    """Build submission request payload for one scene in Muse."""
    n = scene["scene"]
    with _STATE_LOCK:
        opening_file = c.checked_file(path, state["assets"][f"opening-{n:03}"])
        input_sha = c.input_fingerprint(path, c.read(path), state, n)
        compiled_prompt = compiled["motions"][str(n)]["prompt"]
    normalized = _sanitize_vibes_handles_for_submit(_initial_scene_motion_prompt(scene, compiled_prompt))
    return {
        "scene": scene,
        "opening_file": opening_file,
        "input_sha256": input_sha,
        "source_prompt": normalized,
        "motion_prompt": _build_muse_prompt(normalized),
    }


def _partition_muse_scenes_by_account(
    plan: dict,
    pending_scenes: list[dict],
    state: dict,
    accounts: list[str],
) -> dict[str, list[dict]]:
    """Partition pending scenes cleanly across N Chrome accounts without duplicating submitted Muse threads."""
    acct_list = list(accounts) or ["primary"]
    buckets: dict[str, list[dict]] = {a: [] for a in acct_list}
    unassigned: list[dict] = []
    plan_h = c.plan_hash(plan)

    for scene in pending_scenes:
        n = scene["scene"]
        node = state.get("muse_batches", {}).get(str(n), {})
        active_id = node.get("active_batch_id")
        existing = node.get("batches", {}).get(active_id) if active_id else None
        if existing and existing.get("phase") == "prepared" and not _is_clean_thread_url(existing.get("conversation_url") or ""):
            raise RuntimeError(
                f"Previous Muse run stopped right before completing submission for scene {n} batch {active_id}. "
                "Inspect Muse or rerun with --fresh-muse to start fresh."
            )
        if _is_reattachable_batch(existing, plan_hash=plan_h) and existing.get("account") in buckets:
            buckets[existing["account"]].append(scene)
        else:
            unassigned.append(scene)

    k = len(acct_list)
    q, r = divmod(len(unassigned), k)
    offset = 0
    for idx, acct in enumerate(acct_list):
        take = q + (1 if idx < r else 0)
        if take > 0:
            buckets[acct].extend(unassigned[offset : offset + take])
            offset += take

    seen: set[int] = set()
    for acct in acct_list:
        acct_nums = {s["scene"] for s in buckets[acct]}
        overlap = seen & acct_nums
        c.need(not overlap, f"Multi-account Muse scene partitions overlap: {sorted(overlap)}")
        seen.update(acct_nums)
    return buckets


def _partition_muse_scenes(
    plan: dict,
    pending_scenes: list[dict],
    state: dict,
    use_secondary: bool,
) -> tuple[list[dict], list[dict]]:
    """Partition pending scenes across Chrome 1 and Chrome 2 without duplicating submitted Muse threads."""
    accounts = ["primary", "secondary"] if use_secondary else ["primary"]
    buckets = _partition_muse_scenes_by_account(plan, pending_scenes, state, accounts)
    return buckets["primary"], buckets.get("secondary", [])


def _run_muse_account(
    *,
    account_label: str,
    profile_dir: Path,
    download_dir: Path,
    path: Path,
    plan: dict,
    compiled: dict,
    state: dict,
    scenes: list[dict],
    tabs_per_account: int,
    submit_gap_seconds: float,
    poll_seconds: float,
    timeout_seconds: int,
    max_attempts: int,
    progress,
    total_scenes: int,
    vision_fn,
    has_peers: bool = False,
    chatgpt_rewrite_fn=None,
    chatgpt_broker=None,
) -> dict:
    """Execute up to 4 fresh chat tabs concurrently inside one Chrome browser profile."""
    if not scenes:
        return {"account": account_label, "selected": [], "failed": {}, "vision_failed": {}, "muse_failed": {}}

    plan_hash = c.plan_hash(plan)
    queue: list[dict] = [_build_muse_request(path, s, compiled, state) for s in scenes]
    attempts_by_scene: dict[int, int] = {s["scene"]: 0 for s in scenes}
    used_urls: set[str] = set()
    selected: list[int] = []
    failed: dict[int, str] = {}
    vision_failed: dict[int, str] = {}
    dl_queue: list[dict] = []

    with _STATE_LOCK:
        for sc_node in (state.get("muse_batches") or {}).values():
            for row in (sc_node.get("batches") or {}).values():
                u = _extract_thread_url(row.get("conversation_url") or "")
                if u:
                    used_urls.add(u)

    try:
        with open_session(profile_dir=profile_dir, download_dir=download_dir) as (context, actual_dl_dir):
            lead_page = select_page(context, ("muse.ai", "auth.muse.ai"))
            if account_label == "primary" and chatgpt_broker is not None:
                chatgpt_broker.attach_primary(context, lead_page)
                _THREAD_TICK_STATE.tick_cb = chatgpt_broker.service_pending
            try:
                lead_page.goto(selectors.MUSE_NEW_CHAT_URL, wait_until="domcontentloaded")
                _sleep_with_page_check(lead_page, _ui_settle(1.0, poll_seconds), "Muse primary tab closed while checking session.")
                _wait_muse_session_settled(lead_page, poll_seconds=poll_seconds)
                if _is_login_required(lead_page):
                    if account_label == "primary":
                        notify_owner_login(
                            f"Sign into Muse.ai ({selectors.MUSE_URL}) in the automation Chrome window to continue."
                        )
                    raise _MuseLoginRequired(
                        f"Muse.ai {account_label} account ({profile_dir}) requires owner sign-in in Chrome "
                        "(automation cannot run `studio.py login`; sign in inside the open Chrome window or run `python studio.py login --muse-only` in your terminal)."
                    )
                if _is_waitlist_or_no_access(lead_page):
                    raise _MuseUnavailable(
                        f"Muse.ai {account_label} account ({profile_dir}) is gated on the /access waitlist and cannot generate videos yet."
                    )
                if open_session is _ORIG_OPEN_SESSION:
                    with _STATE_LOCK:
                        c.touch_session(
                            "muse" if account_label == "primary" else "muse_secondary",
                            url=selectors.MUSE_URL,
                            evidence=f"Verified signed-in Muse.ai ({account_label}) session in {profile_dir}",
                        )

                reattach_queue: list[tuple[dict, str, str]] = []
                remaining_queue: list[dict] = []
                for req in queue:
                    n = req["scene"]["scene"]
                    with _STATE_LOCK:
                        node = state.get("muse_batches", {}).get(str(n), {})
                        active_id = node.get("active_batch_id")
                        existing = node.get("batches", {}).get(active_id) if active_id else None
                    conv_url = _extract_thread_url(existing.get("conversation_url") or "") if existing else ""
                    if _is_reattachable_batch(existing, account=account_label, plan_hash=plan_hash, input_sha=req["input_sha256"]):
                        if existing.get("phase") == "failed":
                            with _STATE_LOCK:
                                existing["phase"] = "submitted"
                                existing["error"] = ""
                                _save_state(path, state)
                        used_urls.add(conv_url)
                        reattach_queue.append((req, active_id, conv_url))
                    else:
                        remaining_queue.append(req)
                queue = remaining_queue

                gen_count = max(1, min(int(tabs_per_account), len(reattach_queue) + len(queue)))
                gen_tabs = [lead_page] + [context.new_page() for _ in range(gen_count - 1)]
                for t_idx in range(1, gen_count):
                    if t_idx >= len(reattach_queue):
                        gen_tabs[t_idx].goto(selectors.MUSE_NEW_CHAT_URL, wait_until="domcontentloaded")
                dl_tab = None

                def _ensure_dl_tab():
                    nonlocal dl_tab
                    if dl_tab is not None and not _page_closed(dl_tab):
                        return dl_tab
                    if not any(not _page_closed(t) for t in gen_tabs):
                        raise RuntimeError(f"Muse {account_label} browser closed unexpectedly.")
                    dl_tab = context.new_page()
                    return dl_tab

                slots: list[dict | None] = [None] * gen_count
                last_submit_at = 0.0
                vlm_outage_reason: str | None = None

                def _requeue_rewritten(target_req: dict, reason_msg: str) -> None:
                    sn = target_req["scene"]["scene"]
                    raw_source = str(target_req.get("source_prompt") or target_req["motion_prompt"] or "").strip()
                    clean_failed = re.sub(r"^Animate\s+this\s+still[^:]*:\s*", "", raw_source, flags=re.I).strip() or raw_source
                    rewritten = ""
                    used_cg = False
                    with _STATE_LOCK:
                        m_node = (state.get("muse_batches") or {}).get(str(sn)) or {}
                        cg_tries = int(m_node.get("chatgpt_rewrite_count", 0))
                    if chatgpt_rewrite_fn is not None and cg_tries < 2:
                        winning_examples = _approved_prompt_examples(plan, compiled, state, sn, limit=3)
                        cg_reply = _try_chatgpt_rewrite(
                            clean_failed,
                            chatgpt_rewrite_fn,
                            winning_examples=winning_examples,
                            failure_reason=reason_msg,
                            worker_label=f"Muse {account_label}",
                        )
                        if cg_reply:
                            normalized_cg = _normalize_chatgpt_moderation_rewrite(cg_reply, scene=target_req["scene"])
                            if normalized_cg:
                                diag_cg = diagnose_vibes_prompt(
                                    normalized_cg,
                                    audio_mode=target_req["scene"].get("audio_mode", "narration"),
                                    apply_fix=True,
                                )
                                if not diag_cg["ok"] and diag_cg["fixed_prompt"]:
                                    normalized_cg = diag_cg["fixed_prompt"]
                            if normalized_cg and _norm_text(normalized_cg) != _norm_text(clean_failed):
                                rewritten = normalized_cg
                                used_cg = True
                    if not rewritten:
                        rewritten = _rewrite_motion_prompt_from_approved(
                            target_req["scene"],
                            plan,
                            compiled,
                            state,
                            clean_failed,
                            reason_msg,
                            allow_live_llm=(vision_fn is vision_fallback.call_vision_json),
                        )
                    cleaned_rewrite = _sanitize_vibes_handles_for_submit(rewritten)
                    with _STATE_LOCK:
                        m_node = state.setdefault("muse_batches", {}).setdefault(
                            str(sn), {"active_batch_id": None, "batches": {}}
                        )
                        m_node.setdefault("active_batch_id", None)
                        m_node.setdefault("batches", {})
                        if used_cg:
                            next_cg = int(m_node.get("chatgpt_rewrite_count", 0)) + 1
                            m_node["chatgpt_rewrite_count"] = next_cg
                            m_node["last_rewritten_prompt"] = cleaned_rewrite
                            print(
                                f"[Muse {account_label}] Scene {sn} failed ({reason_msg or 'rejected'}); "
                                f"asked ChatGPT thread to recreate prompt matching winning style (try #{next_cg}).",
                                flush=True,
                            )
                        elif cleaned_rewrite:
                            m_node["last_rewritten_prompt"] = cleaned_rewrite
                        _save_state(path, state)
                    queue.append(
                        {
                            **target_req,
                            "source_prompt": cleaned_rewrite,
                            "motion_prompt": _build_muse_prompt(cleaned_rewrite),
                        }
                    )

                def _handle_account_limit(err_msg: str, target_req: dict, batch_id: str | None) -> None:
                    n = target_req["scene"]["scene"]
                    low = err_msg.lower()
                    permanent_quota = any(tok in low for tok in ("daily limit", "monthly limit", "out of credits", "insufficient credits", "upgrade your plan"))
                    if has_peers or permanent_quota:
                        raise _MuseUnavailable(f"{account_label}: {err_msg}")
                    if attempts_by_scene[n] < max_attempts:
                        cooldown = 45.0 if float(poll_seconds) >= 0.5 else 0.05
                        sleep_pg = next((t for t in gen_tabs if not _page_closed(t)), None)
                        if sleep_pg is not None:
                            _sleep_with_page_check(sleep_pg, cooldown, f"Muse {account_label} browser closed during rate-limit cooldown.")
                        _requeue_rewritten(target_req, err_msg)
                    else:
                        failed[n] = err_msg

                def _fill_idle_slots() -> None:
                    nonlocal last_submit_at
                    for idx, slot in enumerate(slots):
                        if slot is not None:
                            continue
                        if reattach_queue:
                            r_req, r_bid, r_url = reattach_queue.pop(0)
                            r_n = r_req["scene"]["scene"]
                            gen_tabs[idx].goto(r_url, wait_until="domcontentloaded")
                            slots[idx] = {
                                "req": r_req,
                                "batch_id": r_bid,
                                "conversation_url": r_url,
                                "submitted_mono": time.monotonic(),
                            }
                            attempts_by_scene[r_n] = max(1, attempts_by_scene[r_n])
                            continue
                        if not queue:
                            continue
                        if last_submit_at and (time.monotonic() - last_submit_at) < max(0.0, float(submit_gap_seconds)):
                            break
                        req = queue.pop(0)
                        n = req["scene"]["scene"]
                        attempts_by_scene[n] += 1
                        try:
                            submitted = _submit_muse_scene(
                                gen_tabs[idx],
                                idx,
                                account_label,
                                path,
                                plan_hash,
                                state,
                                req,
                                used_urls,
                                poll_seconds=poll_seconds,
                                vision_fn=vision_fn,
                            )
                            slots[idx] = submitted
                            last_submit_at = time.monotonic()
                        except _MuseUnavailable:
                            raise
                        except _MuseLoginRequired:
                            raise
                        except _MuseAccountLimited as lim_exc:
                            _handle_account_limit(str(lim_exc), req, None)
                        except Exception as exc:
                            if attempts_by_scene[n] < max_attempts:
                                _requeue_rewritten(req, str(exc))
                            else:
                                failed[n] = str(exc)

                _fill_idle_slots()

                while queue or reattach_queue or any(s is not None for s in slots) or dl_queue:
                    require_active(path)
                    if account_label == "primary" and chatgpt_broker is not None:
                        chatgpt_broker.service_pending()

                    # 1. Process ready downloads (reusing captured blob/MP4 directly; opening download tab lazily only if needed).
                    while dl_queue:
                        item = dl_queue.pop(0)
                        n = item["req"]["scene"]["scene"]
                        try:
                            ok, reason = _finalize_muse_download(
                                _ensure_dl_tab,
                                path,
                                plan,
                                compiled,
                                state,
                                item,
                                actual_dl_dir,
                                poll_seconds=poll_seconds,
                                vision_fn=vision_fn,
                                vision_max_retries=(0 if vlm_outage_reason else None),
                            )
                        except _MuseVisionError as exc:
                            err_text = str(exc)
                            low = err_text.lower()
                            if vision_fn is vision_fallback.call_vision_json and any(
                                tok in low for tok in ("http 503", "http 401", "http 403", "no nvidia_api_key")
                            ):
                                vlm_outage_reason = err_text
                            # Preserve generated clip, MP4 path, and contact sheet; do NOT rewrite or regenerate on VLM error.
                            vision_failed[n] = err_text
                            failed[n] = err_text
                            continue
                        except Exception as exc:
                            ok, reason = False, str(exc)

                        if ok:
                            selected.append(n)
                            with _STATE_LOCK:
                                done_count = sum(
                                    1
                                    for sc in plan["scenes"]
                                    if (state.get("selections") or {}).get(str(sc["scene"]), {}).get("plan_sha256") == plan_hash
                                )
                            with _PROGRESS_LOCK:
                                progress.update(f"Muse.ai scene {n} ready ({done_count}/{total_scenes} clips selected)")
                        elif attempts_by_scene[n] < max_attempts:
                            _requeue_rewritten(item["req"], reason)
                        else:
                            failed[n] = reason

                    # 2. Fill idle generator tabs (reattach existing threads first, else launch at most one per submit_gap_seconds cadence).
                    _fill_idle_slots()

                    # 3. Poll all busy generator tabs cleanly; queue finished jobs for `dl_tab` and free the slot.
                    for idx, slot in enumerate(slots):
                        if slot is None:
                            continue
                        req = slot["req"]
                        n = req["scene"]["scene"]
                        snap = _inspect_muse_tab_state(gen_tabs[idx], slot["conversation_url"])
                        if snap["closed"]:
                            raise RuntimeError(f"Muse {account_label} generator tab {idx + 1} was closed.")
                        if snap["login"]:
                            raise _MuseLoginRequired(f"Muse.ai {account_label} session signed out while generating scene {n}.")
                        if snap["region_error"]:
                            with _STATE_LOCK:
                                node = state["muse_batches"][str(n)]["batches"][slot["batch_id"]]
                                node["phase"] = "failed"
                                node["error"] = snap["region_error"]
                                _save_state(path, state)
                            raise _MuseUnavailable(f"{account_label}: {snap['region_error']}")

                        conv_url = snap.get("conversation_url") or slot["conversation_url"]
                        slot["conversation_url"] = conv_url
                        elapsed = time.monotonic() - slot["submitted_mono"]

                        if snap["video_src"] or (not snap["generating"] and (snap["has_download_btn"] or snap.get("has_video_wrapper"))):
                            pre_blob_path = None
                            candidate_tmp = Path(actual_dl_dir) / f"muse-{path.parent.name}-scene-{n:03}-{slot['batch_id']}-blob.mp4"
                            captured_src = snap["video_src"]
                            if not captured_src and snap.get("has_video_wrapper"):
                                revealed_src, saved_pre = _reveal_and_capture_muse_video(
                                    gen_tabs[idx],
                                    candidate_tmp,
                                    conversation_url=conv_url,
                                    poll_seconds=poll_seconds,
                                )
                                if revealed_src:
                                    captured_src = revealed_src
                                if saved_pre and saved_pre.is_file():
                                    pre_blob_path = saved_pre
                            elif captured_src:
                                if _save_blob_or_url_video(gen_tabs[idx], captured_src, candidate_tmp):
                                    pre_blob_path = candidate_tmp
                            with _STATE_LOCK:
                                node = state["muse_batches"][str(n)]["batches"][slot["batch_id"]]
                                node["phase"] = "generated"
                                node["conversation_url"] = conv_url
                                node["video_url"] = captured_src or snap["download_href"] or conv_url
                                _save_state(path, state)
                            dl_queue.append(
                                {
                                    "req": req,
                                    "batch_id": slot["batch_id"],
                                    "conversation_url": conv_url,
                                    "video_url": snap["download_href"] or captured_src,
                                    "pre_downloaded_path": pre_blob_path,
                                }
                            )
                            slots[idx] = None
                        elif snap["error"] or elapsed > float(timeout_seconds):
                            err = snap["error"] or f"Muse timed out after {int(elapsed)}s on scene {n}."
                            with _STATE_LOCK:
                                node = state["muse_batches"][str(n)]["batches"][slot["batch_id"]]
                                node["phase"] = "failed"
                                node["error"] = err
                                _save_state(path, state)
                            slots[idx] = None
                            if snap.get("account_limit"):
                                _handle_account_limit(err, req, slot["batch_id"])
                            elif attempts_by_scene[n] < max_attempts:
                                _requeue_rewritten(req, err)
                            else:
                                failed[n] = err

                    if any(s is not None for s in slots) or queue or reattach_queue:
                        sleep_tab = next((t for t in gen_tabs if not _page_closed(t)), None)
                        if sleep_tab is None:
                            raise RuntimeError(f"Muse {account_label} browser closed unexpectedly.")
                        _sleep_with_page_check(sleep_tab, max(0.005, float(poll_seconds)), "Muse browser tab closed unexpectedly.")
            finally:
                if account_label == "primary":
                    _THREAD_TICK_STATE.tick_cb = None
                    if chatgpt_broker is not None:
                        chatgpt_broker.drain_and_detach_before_close()
    finally:
        if account_label == "primary" and chatgpt_broker is not None:
            chatgpt_broker.mark_primary_closed()

    muse_failed = {k: v for k, v in failed.items() if k not in vision_failed}
    return {
        "account": account_label,
        "selected": sorted(selected),
        "failed": failed,
        "vision_failed": vision_failed,
        "muse_failed": muse_failed,
    }


def reset_muse_state(
    project: str | Path,
    *,
    clear_selections: bool = False,
    close_browsers: bool = True,
    profile_dir: Path | str | None = None,
    secondary_profile_dir: Path | str | None | bool = None,
) -> dict:
    """Clear active Muse batch state (and optionally selections) while keeping Flow images & storyboard."""
    path, plan, state = c.project(project)
    require_active(path)
    with store.lock(path.parent):
        c.approved(plan, state)
        if clear_selections:
            state["muse_batches"] = {}
            state["selections"] = {}
            state["reviews"] = {}
        else:
            current_hash = c.plan_hash(plan)
            selections = state.get("selections") or {}
            batches = state.get("muse_batches") or {}
            for sc in plan.get("scenes", []):
                sk = str(sc["scene"])
                if (selections.get(sk) or {}).get("plan_sha256") != current_hash:
                    batches.pop(sk, None)
        _save_state(path, state)

    closed_profiles: list[str] = []
    if close_browsers and open_session is _ORIG_OPEN_SESSION:
        p1 = Path(profile_dir or default_profile_dir()).expanduser().resolve()
        p2 = (
            None
            if secondary_profile_dir is False
            else (
                Path(secondary_profile_dir).expanduser().resolve()
                if isinstance(secondary_profile_dir, (str, Path))
                else detect_secondary_profile(p1)
            )
        )
        for prof in (p1, p2):
            if prof is not None and _close_profile_windows(prof, timeout=6.0):
                closed_profiles.append(str(prof))
    return {"project": str(path), "cleared_all_scenes": bool(clear_selections), "closed_profiles": closed_profiles}


def _pending_muse_scenes(
    plan: dict,
    state: dict,
    target_scenes: set[int] | None,
) -> list[dict]:
    """Return approved scenes needing Muse video generation (optionally scoped to `target_scenes`)."""
    current_hash = c.plan_hash(plan)
    pending: list[dict] = []
    for scene in plan.get("scenes") or []:
        n = scene["scene"]
        if target_scenes is not None and n not in target_scenes:
            continue
        choice = (state.get("selections") or {}).get(str(n), {})
        if choice.get("plan_sha256") == current_hash:
            continue
        pending.append(scene)
    return pending


def _discover_muse_profiles(primary: Path, secondary_profile_dir: Path | str | None | bool | list[Path | str] | tuple[Path | str, ...]) -> list[tuple[str, Path]]:
    """Return ordered list of (account_label, profile_path) pairs starting with primary Chrome."""
    accounts: list[tuple[str, Path]] = [("primary", primary)]
    seen: set[Path] = {primary}
    extra: list[Path] = []
    if secondary_profile_dir is False:
        extra = []
    elif isinstance(secondary_profile_dir, (str, Path)):
        cand = Path(secondary_profile_dir).expanduser().resolve()
        if cand != primary and cand.exists():
            extra = [cand]
    elif isinstance(secondary_profile_dir, (list, tuple)):
        for raw in secondary_profile_dir:
            cand = Path(raw).expanduser().resolve()
            if cand not in seen and cand.exists():
                extra.append(cand)
    else:
        if detect_secondary_profile is not _ORIG_DETECT_SECONDARY_PROFILE:
            sec = detect_secondary_profile(primary)
            extra = [sec] if sec else []
        else:
            extra = detect_extra_profiles(primary)
    for idx, prof in enumerate(extra):
        resolved = Path(prof).expanduser().resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        label = "secondary" if idx == 0 else f"account-{idx + 2}"
        accounts.append((label, resolved))
    return accounts


def run_muse(
    project: str | Path,
    *,
    profile_dir: Path | str | None = None,
    secondary_profile_dir: Path | str | None | bool | list[Path | str] | tuple[Path | str, ...] = None,
    download_dir: Path | str | None = None,
    vision_fn=vision_fallback.call_vision_json,
    tabs_per_account: int = 4,
    submit_gap_seconds: float = 2.0,
    poll_seconds: float = 2.0,
    timeout_seconds: int = 360,
    max_attempts: int = 2,
    fresh_muse: bool = False,
    clear_selections: bool = False,
    target_scenes: list[int] | set[int] | None = None,
    lock_held: bool = False,
    chatgpt_rewrite_fn=None,
) -> dict:
    """Animate pending scenes on Muse.ai using all initialized Chromes x (4 completely fresh chat tabs per browser)."""
    if fresh_muse or clear_selections:
        reset_muse_state(
            project,
            clear_selections=clear_selections,
            close_browsers=True,
            profile_dir=profile_dir,
            secondary_profile_dir=secondary_profile_dir if not isinstance(secondary_profile_dir, (list, tuple)) else None,
        )

    path, plan, state = c.project(project)
    require_active(path)
    lock_ctx = nullcontext() if lock_held else store.lock(path.parent)
    with lock_ctx:
        c.approved(plan, state)
        gallery.require_continue(path, plan, state)
        compiled_file = path.parent / "visual-prompts.json"
        compiled_data = c.read(compiled_file) if compiled_file.exists() else {}
        if (
            not compiled_file.exists()
            or compiled_data.get("plan_sha256") != c.plan_hash(plan)
            or compiled_data.get("compiler_version") != COMPILER_VERSION
        ):
            compiled_data = compile_plan(plan)
            store.save(compiled_file, compiled_data)

    target_set = {int(n) for n in target_scenes} if target_scenes is not None else None
    pending_scenes = _pending_muse_scenes(plan, state, target_set)
    if not pending_scenes:
        return {"project": str(path), "provider": "muse", "selected": [], "skipped": True}

    p1 = Path(profile_dir or default_profile_dir()).expanduser().resolve()
    account_profiles = _discover_muse_profiles(p1, secondary_profile_dir)
    dl_base = Path(download_dir).expanduser().resolve() if download_dir else default_download_dir()
    tabs_n = max(1, min(4, int(tabs_per_account)))
    total_scenes = len(plan["scenes"])
    progress = notifications.LiveProgress(path, "muse", enabled=True)

    buckets = _partition_muse_scenes_by_account(plan, pending_scenes, state, [lbl for lbl, _ in account_profiles])
    jobs: list[tuple[str, Path, Path, list[dict]]] = []
    for idx, (label, prof) in enumerate(account_profiles):
        sc_list = buckets.get(label) or []
        if sc_list:
            dl_sub = dl_base if idx == 0 else (dl_base / f"account-{idx + 1}")
            jobs.append((label, prof, dl_sub, sc_list))

    summary_parts = [
        f"{_format_scene_range(sc_list)} on Chrome {idx + 1}"
        for idx, (_lbl, _prof, _dl, sc_list) in enumerate(jobs)
    ]
    progress.update(f"Starting Muse.ai generation ({'; '.join(summary_parts)}, {tabs_n} fresh tabs/browser)...")

    account_errors: dict[str, Exception] = {}
    res_by_label: dict[str, dict] = {}
    selected_all: list[int] = []
    failed_all: dict[int, str] = {}
    chatgpt_broker = (
        _ChatGPTRewriteBroker(
            path,
            account_profiles[0][1],
            timeout_seconds=max(90, min(240, int(timeout_seconds))),
            poll_seconds=poll_seconds,
        )
        if chatgpt_rewrite_fn is None and open_session is _ORIG_OPEN_SESSION
        else None
    )
    effective_cg_fn = (
        chatgpt_rewrite_fn
        if chatgpt_rewrite_fn is not None
        else (chatgpt_broker.rewrite if chatgpt_broker is not None else None)
    )

    def _execute_jobs(batch_jobs: list[tuple[str, Path, Path, list[dict]]]) -> None:
        peers = len(batch_jobs) > 1 or len(account_profiles) > 1
        if len(batch_jobs) == 1:
            label, prof, dl, sc_list = batch_jobs[0]
            try:
                res = _run_muse_account(
                    account_label=label,
                    profile_dir=prof,
                    download_dir=dl,
                    path=path,
                    plan=plan,
                    compiled=compiled_data,
                    state=state,
                    scenes=sc_list,
                    tabs_per_account=tabs_n,
                    submit_gap_seconds=submit_gap_seconds,
                    poll_seconds=poll_seconds,
                    timeout_seconds=timeout_seconds,
                    max_attempts=max_attempts,
                    progress=progress,
                    total_scenes=total_scenes,
                    vision_fn=vision_fn,
                    has_peers=peers,
                    chatgpt_rewrite_fn=effective_cg_fn,
                    chatgpt_broker=chatgpt_broker,
                )
                res_by_label[label] = res
                selected_all.extend(res["selected"])
                for ok_n in res["selected"]:
                    failed_all.pop(ok_n, None)
                failed_all.update(res["failed"])
            except Exception as exc:
                account_errors[label] = exc
            return

        with ThreadPoolExecutor(max_workers=len(batch_jobs)) as pool:
            fut_map = {
                pool.submit(
                    _run_muse_account,
                    account_label=label,
                    profile_dir=prof,
                    download_dir=dl,
                    path=path,
                    plan=plan,
                    compiled=compiled_data,
                    state=state,
                    scenes=sc_list,
                    tabs_per_account=tabs_n,
                    submit_gap_seconds=submit_gap_seconds,
                    poll_seconds=poll_seconds,
                    timeout_seconds=timeout_seconds,
                    max_attempts=max_attempts,
                    progress=progress,
                    total_scenes=total_scenes,
                    vision_fn=vision_fn,
                    has_peers=True,
                    chatgpt_rewrite_fn=effective_cg_fn,
                    chatgpt_broker=chatgpt_broker,
                ): label
                for label, prof, dl, sc_list in batch_jobs
            }
            done, _ = wait_futures(fut_map.keys())
            for fut in done:
                label = fut_map[fut]
                try:
                    res = fut.result()
                    res_by_label[label] = res
                    selected_all.extend(res["selected"])
                    for ok_n in res["selected"]:
                        failed_all.pop(ok_n, None)
                    failed_all.update(res["failed"])
                except Exception as exc:
                    account_errors[label] = exc

    _execute_jobs(jobs)

    # Fail over pending scenes cleanly across all remaining healthy Chrome browsers.
    bad_accounts: set[str] = set(account_errors.keys())
    while len(account_profiles) > 1 and account_errors:
        healthy = [
            (idx, label, prof)
            for idx, (label, prof) in enumerate(account_profiles)
            if label not in bad_accounts
            and (
                label not in res_by_label
                or bool(res_by_label[label].get("selected"))
                or not res_by_label[label].get("muse_failed", res_by_label[label].get("failed"))
            )
        ]
        handled_vision_only: set[int] = set()
        for lbl, acct_res in res_by_label.items():
            if lbl not in bad_accounts:
                handled_vision_only.update((acct_res.get("vision_failed") or {}).keys())
        leftover = [sc for sc in _pending_muse_scenes(plan, state, target_set) if sc["scene"] not in handled_vision_only]
        if not healthy or not leftover:
            break

        with _STATE_LOCK:
            for sc in leftover:
                node = (state.get("muse_batches") or {}).get(str(sc["scene"]), {})
                active_id = node.get("active_batch_id")
                row = (node.get("batches") or {}).get(active_id) if active_id else None
                if row and row.get("account") in bad_accounts and row.get("phase") in ("prepared", "submitted"):
                    row["phase"] = "failed"
                    row["error"] = f"Account failover from {', '.join(sorted(bad_accounts))}"
            _save_state(path, state)

        fail_buckets = _partition_muse_scenes_by_account(plan, leftover, state, [lbl for _, lbl, _ in healthy])
        next_jobs: list[tuple[str, Path, Path, list[dict]]] = []
        for idx, label, prof in healthy:
            sc_list = fail_buckets.get(label) or []
            if sc_list:
                dl_sub = dl_base if idx == 0 else (dl_base / f"account-{idx + 1}")
                next_jobs.append((label, prof, dl_sub, sc_list))
        if not next_jobs:
            break

        progress.update(
            f"Muse.ai failover: moving {len(leftover)} remaining scene(s) to {', '.join(lbl for lbl, *_ in next_jobs)}..."
        )
        prior_errors = dict(account_errors)
        account_errors.clear()
        _execute_jobs(next_jobs)
        if not account_errors:
            break
        bad_accounts.update(account_errors.keys())
        if len(bad_accounts) >= len(account_profiles):
            account_errors.update(prior_errors)
            break

    still_pending = _pending_muse_scenes(plan, state, target_set)
    if still_pending or account_errors:
        details = []
        if account_errors:
            details.extend(f"{k}: {v}" for k, v in account_errors.items())
        if failed_all:
            details.extend(f"scene {k}: {v}" for k, v in sorted(failed_all.items()))
        if not details and still_pending:
            details.append(f"unselected scenes: {[s['scene'] for s in still_pending]}")
        raise RuntimeError("Muse.ai generation incomplete — " + "; ".join(details))

    return {
        "project": str(path),
        "provider": "muse",
        "selected": sorted(set(selected_all)),
        "accounts": len(jobs),
        "tabs_per_account": tabs_n,
    }


def run_muse_fallback_for_scenes(
    project: str | Path,
    scenes: list[int],
    *,
    profile_dir: Path | str | None = None,
    secondary_profile_dir: Path | str | None | bool | list[Path | str] | tuple[Path | str, ...] = None,
    download_dir: Path | str | None = None,
    vision_fn=vision_fallback.call_vision_json,
    tabs_per_account: int = 4,
    submit_gap_seconds: float = 2.0,
    poll_seconds: float = 2.0,
    timeout_seconds: int = 360,
    lock_held: bool = False,
) -> dict:
    """Fallback ONLY repeatedly failing Vibes scene(s) onto Muse.ai without modifying other scenes."""
    clean_scenes = sorted({int(n) for n in scenes})
    if not clean_scenes:
        return {"project": str(project), "fallback_provider": "muse", "selected": [], "skipped": True}
    result = run_muse(
        project,
        profile_dir=profile_dir,
        secondary_profile_dir=secondary_profile_dir,
        download_dir=download_dir,
        vision_fn=vision_fn,
        tabs_per_account=tabs_per_account,
        submit_gap_seconds=submit_gap_seconds,
        poll_seconds=poll_seconds,
        timeout_seconds=timeout_seconds,
        target_scenes=clean_scenes,
        lock_held=lock_held,
    )
    return {**result, "fallback_provider": "muse", "fallback_scenes": clean_scenes}
