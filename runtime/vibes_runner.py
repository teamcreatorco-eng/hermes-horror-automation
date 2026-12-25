"""Deterministic pipelined Vibes animation runner with non-blocking review/download and 5-minute partial-batch tolerance."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait as wait_futures
from copy import deepcopy
from datetime import datetime, timezone
import inspect
from pathlib import Path
import re
import shutil
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse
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
    detect_secondary_profile,
    notify_owner_login,
    open_session,
    select_page,
)
from runtime.run_lifecycle import require_active
from runtime.settings import credentials
from runtime.ui_actions import click_control, fill_control, find_first
from runtime.visual_prompts import (
    COMPILER_VERSION,
    _SHARED_POLICY_REWRITES,
    _sanitize_vibes_motion_text,
    build_motion_prompt,
    compile_plan,
    diagnose_vibes_prompt,
    sanitize_chatgpt_vibes_motion,
)

_ORIG_OPEN_SESSION = open_session
_STATE_LOCK = threading.RLock()
_CONTEXT_LOCK = threading.RLock()
_PROGRESS_LOCK = threading.RLock()
_LAST_SUBMIT_MONO_BY_BATCH: dict[int, float] = {}


def _save_state(path: Path, state: dict) -> None:
    """Persist state.json under the shared runner lock so concurrent account workers never collide."""
    with _STATE_LOCK:
        c.update(path, state)

VIBES_PROJECT_RE = re.compile(r"/projects?/([A-Za-z0-9_-]+)")


def _extract_vibes_project_id(url: str) -> str | None:
    match = VIBES_PROJECT_RE.search(url or "")
    return match.group(1) if match else None


def _vibes_project_base(url: str, fallback: str = "") -> str:
    """Return canonical https://.../projects/<id> URL without trailing /content/... or query string."""
    for candidate in (url, fallback):
        raw = (candidate or "").strip()
        if not raw:
            continue
        match = re.match(r"^(https?://[^/?#]+/projects?/[A-Za-z0-9_-]+)", raw)
        if match:
            return match.group(1)
        if "/project" in raw:
            return raw.split("/content/")[0].split("?")[0].rstrip("/")
    return ""


def _on_vibes_project_root(url: str, project_base: str) -> bool:
    """Return True only when url is on the project composer root (not a /content/<id> sub-page)."""
    clean = (url or "").split("?")[0].split("#")[0].rstrip("/")
    return bool(project_base and clean == project_base.rstrip("/") and "/content/" not in clean)


def _elapsed_since_iso(iso_ts: str | None) -> float:
    """Return seconds elapsed since an ISO-8601 timestamp, or 0.0 when missing/invalid."""
    raw = (iso_ts or "").strip()
    if not raw:
        return 0.0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    except ValueError:
        return 0.0


def _norm_text(value: str) -> str:
    return " ".join((value or "").split()).casefold()


def _prompt_matches(candidate: str, expected: str) -> bool:
    """Match a Vibes batch prompt cleanly by full text, action body, or non-truncated match."""
    cand = _norm_text(candidate)
    exp = _norm_text(expected)
    if not cand or not exp:
        return False
    if cand == exp:
        return True
    if len(exp) >= 16 and exp in cand:
        return True
    for marker in ("scene action:", "action after opening:", "action:", "clip length:"):
        if marker in exp:
            tail = exp.split(marker, 1)[1][:140].strip()
            if len(tail) >= 20 and tail in cand:
                return True
    if len(cand) >= 420 and cand in exp:
        return True
    return False


_TRANSIENT_NAV_ERR_RE = re.compile(
    r"err_invalid_auth_credentials|err_aborted|err_network_changed|err_connection_|"
    r"err_name_not_resolved|err_proxy_|err_timed_out|err_http_response_code_failure|timeout",
    re.I,
)


def _goto_vibes_resilient(page, dest_url: str, *, base_origin: str = "", timeout_ms: int = 60000) -> None:
    """Navigate to dest_url with generous timeout and cold-startup proxy/SSO error retries."""
    expected_pid = _extract_vibes_project_id(dest_url)
    last_exc: Exception | None = None
    for attempt in range(4):
        try:
            try:
                page.goto(dest_url, wait_until="domcontentloaded", timeout=timeout_ms)
            except TypeError:
                page.goto(dest_url, wait_until="domcontentloaded")
            return
        except Exception as exc:
            last_exc = exc
            if _page_closed(page) or attempt >= 3 or not _TRANSIENT_NAV_ERR_RE.search(str(exc)):
                raise
            try:
                page.wait_for_timeout(2500)
            except Exception:
                time.sleep(2.5)
            cur_url = str(getattr(page, "url", "") or "")
            if expected_pid and _extract_vibes_project_id(cur_url) == expected_pid:
                return
            if not expected_pid and base_origin and cur_url.startswith(base_origin):
                return
    if last_exc is not None:
        raise last_exc


_AUTH_URL_HINTS = ("accounts.google.", "servicelogin", "/signin", "/login", "auth.", "login.")


def _vibes_login_state(page, base_origin: str = "") -> str:
    """Classify Vibes page as 'ready' (signed in/workspace), 'signed_out' (login gate), or 'loading'."""
    cur_url = str(getattr(page, "url", "") or "").lower()
    if any(tok in cur_url for tok in _AUTH_URL_HINTS):
        return "signed_out"

    prompt_loc = page.locator(", ".join(selectors.VIBES["prompt_input"])).first
    advanced_loc = page.locator(", ".join(selectors.VIBES["advanced"])).first
    create_loc = page.locator(", ".join(selectors.VIBES["create_new"])).first
    login_loc = page.locator(", ".join(selectors.VIBES["log_in"])).first

    try:
        if prompt_loc.count() > 0 and prompt_loc.is_visible():
            if advanced_loc.count() > 0 and advanced_loc.is_visible():
                return "ready"
            if not (login_loc.count() > 0 and login_loc.is_visible()):
                return "ready"
    except Exception:
        pass

    try:
        if create_loc.count() > 0 and create_loc.is_visible() and create_loc.is_enabled():
            return "ready"
    except Exception:
        pass

    try:
        if _extract_vibes_project_id(cur_url):
            if login_loc.count() == 0 or not login_loc.is_visible():
                return "ready"
    except Exception:
        pass

    try:
        if login_loc.count() > 0 and login_loc.is_visible():
            return "signed_out"
    except Exception:
        pass

    if base_origin and cur_url and not cur_url.startswith(base_origin.lower()):
        return "signed_out"
    return "loading"


def _ensure_vibes_project(
    page,
    path: Path,
    context_data: dict,
    *,
    url_key: str = "vibes_project_url",
    id_key: str = "vibes_project_id",
    profile_label: str = ".local/chrome-profile",
    timeout_ms: int = 600000,
    login_notify_delay_seconds: float = 30.0,
) -> dict:
    """Open saved Vibes project, auto-SSO if session cookie exists, or click Create new and save URL."""
    try:
        page.bring_to_front()
    except Exception:
        pass
    target_url = context_data.get(url_key) or selectors.VIBES_URL
    expected_pid = _extract_vibes_project_id(target_url)
    base_origin = "/".join(target_url.split("/")[:3])
    nav_timeout = min(60000, max(15000, int(timeout_ms)))
    if expected_pid:
        if _extract_vibes_project_id(page.url) != expected_pid:
            try:
                _goto_vibes_resilient(page, target_url, base_origin=base_origin, timeout_ms=nav_timeout)
            except Exception as exc:
                raise RuntimeError(f"[{profile_label}] Failed to open {target_url}: {exc}") from exc
    elif not page.url.startswith(base_origin):
        try:
            _goto_vibes_resilient(page, target_url, base_origin=base_origin, timeout_ms=nav_timeout)
        except Exception as exc:
            raise RuntimeError(f"[{profile_label}] Failed to open {target_url}: {exc}") from exc
    started = time.monotonic()
    deadline = started + (timeout_ms / 1000.0)
    notified = False
    last_login_click = 0.0
    while time.monotonic() < deadline:
        current_pid = _extract_vibes_project_id(page.url)
        if expected_pid:
            if current_pid == expected_pid:
                break
        elif current_pid:
            break
        create_btn = page.locator(", ".join(selectors.VIBES["create_new"])).first
        prompt_box = page.locator(", ".join(selectors.VIBES["prompt_input"])).first
        login_btn = page.locator(", ".join(selectors.VIBES["log_in"])).first
        try:
            if not expected_pid and prompt_box.is_visible():
                break
            if not expected_pid and create_btn.is_visible() and create_btn.is_enabled():
                click_control(page, "Create new", selectors.VIBES["create_new"], timeout_ms=10000)
                page.wait_for_url(re.compile(r".*/projects?/[A-Za-z0-9_-]+"), timeout=30000)
                break
            if (
                page.url.startswith(base_origin)
                and login_btn.count() > 0
                and login_btn.is_visible()
                and (time.monotonic() - last_login_click) >= 10.0
            ):
                last_login_click = time.monotonic()
                login_btn.click(timeout=5000)
                page.wait_for_timeout(3000)
                if context_data.get(url_key) and not _extract_vibes_project_id(page.url):
                    if page.url.startswith(base_origin) and login_btn.count() == 0:
                        _goto_vibes_resilient(page, context_data[url_key], base_origin=base_origin, timeout_ms=nav_timeout)
                        page.wait_for_timeout(2000)
                continue
        except Exception:
            pass
        if not notified and (time.monotonic() - started) >= max(0.0, float(login_notify_delay_seconds)):
            state_now = _vibes_login_state(page, base_origin=base_origin)
            if state_now == "ready":
                if not expected_pid or _extract_vibes_project_id(page.url) == expected_pid:
                    break
            else:
                notified = True
                print(f"Waiting for Vibes ready ({profile_label}; sign in inside Chrome if prompted)...", flush=True)
                notify_owner_login(f"Vibes needs sign-in in the open automation Chrome window ({profile_label}). Waiting for login...")
        page.wait_for_timeout(500)

    pid = _extract_vibes_project_id(page.url)
    if not pid:
        raise RuntimeError(f"Could not open or create a Vibes project. Verify login in {profile_label}.")
    project_url = _vibes_project_base(page.url, context_data.get(url_key, ""))
    with _CONTEXT_LOCK:
        ctx_file = path.parent / "browser-context.json"
        latest = c.read(ctx_file) if ctx_file.exists() else {}
        merged = dict(latest)
        for k, v in context_data.items():
            merged.setdefault(k, v)
        merged[id_key] = pid
        merged[url_key] = project_url
        context_data.clear()
        context_data.update(merged)
        store.save(ctx_file, context_data)
    _wait_for_vibes_composer(
        page,
        project_base=context_data[url_key],
        timeout_ms=min(90000, max(5000, timeout_ms)),
        profile_label=profile_label,
        login_notify_delay_seconds=login_notify_delay_seconds,
    )
    return context_data


_ORIG_ENSURE_VIBES_PROJECT = _ensure_vibes_project


def _page_closed(page) -> bool:
    """Return True only when a Playwright page explicitly reports itself closed."""
    try:
        return page.is_closed() is True
    except Exception:
        return True


_THREAD_TICK_STATE = threading.local()


def _run_thread_tick() -> None:
    """Invoke any registered per-thread idle callback (e.g. servicing peer ChatGPT rewrites)."""
    tick_cb = getattr(_THREAD_TICK_STATE, "tick_cb", None)
    if tick_cb is not None:
        try:
            tick_cb()
        except Exception:
            pass


def _sleep_with_page_check(page, seconds: float, reason: str, *, poll_step: float = 0.5) -> None:
    """Sleep up to `seconds` while detecting closed tabs cleanly without raising TargetClosedError."""
    wait_end = time.monotonic() + max(0.0, float(seconds))
    while True:
        _run_thread_tick()
        if _page_closed(page):
            raise RuntimeError(reason)
        remaining = wait_end - time.monotonic()
        if remaining <= 0:
            break
        slice_s = min(poll_step, remaining)
        try:
            page.wait_for_timeout(int(max(1, slice_s * 1000)))
        except Exception as exc:
            if _page_closed(page) or "closed" in str(exc).lower():
                raise RuntimeError(reason) from exc
            time.sleep(slice_s)


def _wait_for_vibes_composer(
    page,
    *,
    project_base: str = "",
    timeout_ms: int = 45000,
    reload_after_ms: int = 20000,
    wait_interval_ms: int = 400,
    profile_label: str = ".local/chrome-profile",
    login_notify_delay_seconds: float = 30.0,
) -> None:
    """Wait until Vibes bottom composer (Advanced + Describe a video...) finishes React hydration."""
    try:
        page.bring_to_front()
    except Exception:
        pass
    started = time.monotonic()
    deadline = started + max(0.5, timeout_ms / 1000.0)
    reloaded = False
    escaped = False
    last_login_click = 0.0
    notified = False

    advanced_loc = page.locator(", ".join(selectors.VIBES["advanced"])).first
    prompt_loc = page.locator(", ".join(selectors.VIBES["prompt_input"])).first
    login_loc = page.locator(", ".join(selectors.VIBES["log_in"])).first
    dialog_loc = page.locator("[role='dialog']").first

    while time.monotonic() < deadline:
        if page.is_closed():
            raise RuntimeError("Automation browser closed while waiting for Vibes composer.")
        _dismiss_vibes_backdrop(page)
        try:
            if not escaped and dialog_loc.count() > 0 and dialog_loc.is_visible():
                escaped = True
                page.keyboard.press("Escape")
                page.wait_for_timeout(250)
                continue
        except Exception:
            pass
        try:
            if (
                advanced_loc.count() > 0
                and advanced_loc.is_visible()
                and prompt_loc.count() > 0
                and prompt_loc.is_visible()
            ):
                try:
                    advanced_loc.scroll_into_view_if_needed(timeout=2000)
                except Exception:
                    pass
                return
        except Exception:
            pass

        try:
            state_now = _vibes_login_state(page, base_origin=project_base)
            if state_now == "signed_out":
                if not notified and (time.monotonic() - started) >= max(0.0, float(login_notify_delay_seconds)):
                    notified = True
                    notify_owner_login(
                        f"Vibes needs sign-in in the open automation Chrome window ({profile_label}). Waiting for login..."
                    )
                if login_loc.count() > 0 and login_loc.is_visible() and (time.monotonic() - last_login_click) >= 10.0:
                    last_login_click = time.monotonic()
                    login_loc.click(timeout=5000)
                    page.wait_for_timeout(2000)
                    if project_base and not _on_vibes_project_root(page.url, project_base):
                        try:
                            if login_loc.count() == 0:
                                page.goto(project_base, wait_until="domcontentloaded")
                                page.wait_for_timeout(1500)
                        except Exception:
                            pass
                    continue
        except Exception:
            pass

        elapsed_ms = (time.monotonic() - started) * 1000.0
        if not reloaded and elapsed_ms >= reload_after_ms:
            reloaded = True
            escaped = False
            try:
                if project_base:
                    page.goto(project_base, wait_until="domcontentloaded")
                else:
                    page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(1200)
                continue
            except Exception:
                pass

        page.wait_for_timeout(wait_interval_ms)

    try:
        if _vibes_login_state(page, base_origin=project_base) == "signed_out":
            if not notified and (time.monotonic() - started) >= max(0.0, float(login_notify_delay_seconds)):
                notified = True
                notify_owner_login(
                    f"Vibes needs sign-in in the open automation Chrome window ({profile_label}). Waiting for login..."
                )
            raise RuntimeError(
                f"Vibes session requires sign-in at {page.url or project_base}. "
                f"Sign in inside the open automation Chrome window ({profile_label})."
            )
    except RuntimeError:
        raise
    except Exception:
        pass
    find_first(page, selectors.VIBES["advanced"], timeout_ms=2000)
    find_first(page, selectors.VIBES["prompt_input"], timeout_ms=2000)


def _collect_project_grid_items(page, project_base_url: str = "") -> list[dict]:
    """Read ready Vibes video cards from both modern data-analytics-media-id tiles and legacy <a> links."""
    base = _vibes_project_base(page.url, project_base_url)
    raw_items = page.evaluate(
        """() => {
            const found = [];
            for (const el of document.querySelectorAll('[data-analytics-media-id*="-content-"], div[role="button"][data-analytics-media-id]')) {
                const mediaId = (el.getAttribute('data-analytics-media-id') || '').trim();
                if (!mediaId || !mediaId.includes('-content-')) continue;
                const video = el.querySelector('video');
                const videoSrc = video ? (video.currentSrc || video.getAttribute('src') || '').trim() : '';
                if (!videoSrc) continue;
                const titleEl = el.querySelector('span');
                const promptSnippet = titleEl ? (titleEl.innerText || '').trim() : '';
                found.push({ kind: 'card', media_id: mediaId, href: '', prompt_snippet: promptSnippet });
            }
            for (const a of document.querySelectorAll('a[href*="/content/"], a[href*="content-"]')) {
                const href = (a.href || '').trim();
                if (!href) continue;
                const tail = href.split('/content/').pop().split('?')[0].split('#')[0];
                found.push({ kind: 'link', media_id: tail, href, prompt_snippet: '' });
            }
            return found;
        }"""
    )
    items: list[dict] = []
    seen_urls: set[str] = set()
    for row in raw_items or []:
        media_id = row.get("media_id") or ""
        url = (row.get("href") or "").strip()
        if not url:
            if not media_id:
                continue
            url = f"{base}/content/{media_id}" if base else f"/content/{media_id}"
        if url in seen_urls:
            continue
        seen_urls.add(url)
        batch_id = media_id.rsplit("-content-", 1)[0] if "-content-" in media_id else ""
        items.append(
            {
                "url": url,
                "media_id": media_id,
                "batch_id": batch_id,
                "prompt_snippet": row.get("prompt_snippet") or "",
            }
        )
    return items


def _collect_take_urls(page, baseline_urls: list[str] | None = None, project_base_url: str = "") -> list[str]:
    """Read distinct ready Vibes /content/...-content-0..3 URLs from the current project grid."""
    baseline = set(baseline_urls or [])
    return [
        item["url"]
        for item in _collect_project_grid_items(page, project_base_url)
        if item["url"] not in baseline
    ]


def _fetch_project_batches(page, project_id: str | None) -> list[dict] | None:
    """Query Vibes's /api/projects/<id>/batches endpoint (limit<=50, paginated) inside the authenticated page."""
    if not project_id:
        return None
    try:
        payload = page.evaluate(
            """async (pid) => {
                try {
                    const all = [];
                    let offset = 0;
                    for (let p = 0; p < 3; p++) {
                        const resp = await fetch(`/api/projects/${encodeURIComponent(pid)}/batches?limit=50&offset=${offset}`);
                        if (!resp.ok) return p === 0 ? null : all;
                        const data = await resp.json();
                        if (!data || !Array.isArray(data.batches)) return p === 0 ? null : all;
                        all.push(...data.batches);
                        if (data.nextOffset === null || data.nextOffset === undefined) break;
                        offset = data.nextOffset;
                    }
                    return all;
                } catch (e) {
                    return null;
                }
            }""",
            project_id,
        )
        return payload if isinstance(payload, list) else None
    except Exception:
        return None


def _dismiss_vibes_backdrop(page) -> None:
    """Dismiss any open full-screen Vibes popover backdrop blocking composer controls."""
    backdrop = page.locator("div[style*='position: fixed'][style*='inset: 0px']").first
    try:
        if backdrop.count() > 0 and backdrop.is_visible():
            box = backdrop.bounding_box() or {}
            x = min(600, max(20, int(box.get("width", 1200) * 0.5)))
            y = min(150, max(20, int(box.get("height", 800) * 0.15)))
            backdrop.click(position={"x": x, "y": y}, timeout=2000)
            page.wait_for_timeout(200)
    except Exception:
        pass


def _clear_attached_frame(page, remove_selectors: list[str]) -> None:
    """Clear an attached start/end frame thumbnail if Vibes kept it populated after Generate."""
    rem = page.locator(", ".join(remove_selectors)).first
    try:
        if rem.count() > 0 and rem.is_visible():
            rem.click(timeout=5000)
            page.wait_for_timeout(200)
    except Exception:
        pass


def _open_start_end_frame_menu(
    page,
    item_selectors: list[str],
    *,
    remove_selectors: list[str] | None = None,
) -> None:
    """Open the Start/End frame row and remove any leftover frame until item_selectors becomes visible."""
    target = page.locator(", ".join(item_selectors)).first
    for _ in range(3):
        if remove_selectors:
            _clear_attached_frame(page, remove_selectors)
        if target.is_visible():
            return
        _dismiss_vibes_backdrop(page)
        click_control(page, "Start, end frame", selectors.VIBES["start_end_frame"], timeout_ms=10000)
        page.wait_for_timeout(250)


_FILE_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif)$", re.I)


def _media_url_key(raw_url: str) -> str:
    """Normalize a Vibes CDN or /_next/image?url=... src to its stable CDN asset path key."""
    val = (raw_url or "").strip()
    if not val:
        return ""
    parsed = urlparse(val)
    if parsed.path.endswith("/_next/image") or "url=" in parsed.query:
        inner = parse_qs(parsed.query).get("url", [""])[0]
        if inner:
            val = unquote(inner)
            parsed = urlparse(val)
    path = parsed.path.rstrip("/")
    return path if len(path) > 1 else val


def _is_safe_fallback_thumb_alt(alt: str, filename: str) -> bool:
    """Reject 'Preview', video prompt alts, and other scene filenames during fallback selection."""
    text = (alt or "").strip()
    if text == "Preview":
        return False
    if text == filename or not text:
        return True
    if _FILE_EXT_RE.search(text) or len(text) > 80 or " " in text:
        return False
    return True


def _uploaded_image_catalog(
    api_batches: list[dict] | None,
    filename: str,
    *,
    exclude_batch_ids: set[str] | None = None,
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Return (matching_url_keys, new_matching_url_keys, matching_cids, other_cids) from Vibes API batches."""
    matching_keys: set[str] = set()
    new_matching_keys: set[str] = set()
    matching_cids: set[str] = set()
    other_cids: set[str] = set()
    excluded = exclude_batch_ids or set()
    for batch in api_batches or []:
        if batch.get("type") != "images":
            continue
        bid = batch.get("id") or ""
        for item in batch.get("content") or []:
            prompt_name = (item.get("prompt") or item.get("prompt_name") or "").strip()
            cid = (item.get("contentItemId") or item.get("id") or "").strip()
            key = _media_url_key(item.get("imageUrl") or "")
            if prompt_name == filename:
                if key:
                    matching_keys.add(key)
                    if bid and bid not in excluded:
                        new_matching_keys.add(key)
                if cid:
                    matching_cids.add(cid)
            elif cid:
                other_cids.add(cid)
    return matching_keys, new_matching_keys, matching_cids, other_cids


def _non_matching_media_keys(api_batches: list[dict] | None, filename: str) -> set[str]:
    """Return normalized URL keys of generated video takes and non-matching image uploads."""
    bad_keys: set[str] = set()
    for batch in api_batches or []:
        btype = batch.get("type")
        for item in batch.get("content") or []:
            prompt_name = (item.get("prompt") or item.get("prompt_name") or "").strip()
            if btype == "images" and prompt_name == filename:
                continue
            for field in ("imageUrl", "thumbnailUrl", "thumbUrl", "posterUrl", "videoUrl"):
                k = _media_url_key(item.get(field) or "")
                if k:
                    bad_keys.add(k)
    return bad_keys


def _is_video_card_thumb(thumb) -> bool:
    """Return True when an <img> sits inside a generated Vibes video card rather than an uploaded image."""
    try:
        return bool(
            thumb.evaluate(
                """(img) => {
                    if (img.closest('[data-analytics-media-id*="-content-"], a[href*="/content/"]')) return true;
                    const card = img.closest('[role="button"], [role="option"], [data-testid], div');
                    return !!(card && card.querySelector && card.querySelector('video'));
                }"""
            )
        )
    except Exception:
        return False


def _picker_img_srcs(picker_dialog) -> set[str]:
    try:
        return set(
            picker_dialog.evaluate(
                """(dlg) => Array.from(dlg.querySelectorAll("img:not([src*='no-media-asset'])"))
                    .map(i => i.getAttribute('src') || i.src || '')
                    .filter(Boolean)"""
            )
        )
    except Exception:
        return set()


def _select_uploaded_frame_thumbnail(
    picker_dialog,
    filename: str,
    *,
    before_srcs: set[str] | None = None,
    allow_fallback: bool,
    expected_url_keys: set[str] | None = None,
    excluded_url_keys: set[str] | None = None,
    prefer_new_for_alt: bool = False,
    selected_out: dict[str, str] | None = None,
) -> bool:
    """Click the newly uploaded image thumbnail matching filename (never selecting stale project thumbs or videos)."""
    imgs = picker_dialog.locator("img:not([src*='no-media-asset'])")
    try:
        count = imgs.count()
    except Exception:
        return False
    seen_before = before_srcs or set()
    before_keys = {_media_url_key(s) for s in seen_before if s}
    expected_keys = {k for k in (expected_url_keys or set()) if k}
    excluded_keys = {k for k in (excluded_url_keys or set()) if k}

    def _click_match(thumb, src: str, alt: str) -> bool:
        try:
            thumb.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass
        thumb.click(timeout=5000)
        if selected_out is not None:
            selected_out["src"] = src
            selected_out["alt"] = alt
        return True

    # Fast single-IPC DOM scan (avoids 4 Playwright calls per element on every poll iteration).
    rows: list[dict] | None = None
    try:
        raw_rows = picker_dialog.evaluate(
            """(dlg) => Array.from(dlg.querySelectorAll("img:not([src*='no-media-asset'])")).map((img, idx) => {
                const rect = img.getBoundingClientRect();
                const visible = !!(img.offsetParent || rect.width > 0 || rect.height > 0);
                let isVideo = !!img.closest('[data-analytics-media-id*="-content-"], a[href*="/content/"]');
                if (!isVideo) {
                    const card = img.closest('[role="button"], [role="option"], [data-testid], div');
                    isVideo = !!(card && card.querySelector && card.querySelector('video'));
                }
                return {
                    idx,
                    visible,
                    is_video: isVideo,
                    alt: (img.getAttribute('alt') || '').trim(),
                    src: (img.getAttribute('src') || img.src || '').trim(),
                };
            })"""
        )
        if isinstance(raw_rows, list):
            rows = raw_rows
    except Exception:
        rows = None

    if rows is None:
        rows = []
        for idx in range(count):
            thumb = imgs.nth(idx)
            try:
                rows.append(
                    {
                        "idx": idx,
                        "visible": bool(thumb.is_visible()),
                        "is_video": bool(_is_video_card_thumb(thumb)),
                        "alt": (thumb.get_attribute("alt") or "").strip(),
                        "src": (thumb.get_attribute("src") or "").strip(),
                    }
                )
            except Exception:
                continue

    new_alt_loc: tuple | None = None
    any_alt_loc: tuple | None = None
    fallback_loc: tuple | None = None
    for row in rows:
        if not row.get("visible") or row.get("is_video"):
            continue
        idx = int(row.get("idx", 0))
        alt = str(row.get("alt") or "")
        src = str(row.get("src") or "")
        key = _media_url_key(src)
        if key and key in excluded_keys:
            continue
        thumb = imgs.nth(idx)
        if expected_keys and key and key in expected_keys and _is_safe_fallback_thumb_alt(alt, filename):
            return _click_match(thumb, src, alt)
        if alt == filename:
            is_new = src not in seen_before and (not key or key not in before_keys)
            if is_new and new_alt_loc is None:
                new_alt_loc = (thumb, src, alt)
            if any_alt_loc is None:
                any_alt_loc = (thumb, src, alt)
            if not expected_keys and not prefer_new_for_alt:
                return _click_match(thumb, src, alt)
        if (
            allow_fallback
            and _is_safe_fallback_thumb_alt(alt, filename)
            and src not in seen_before
            and (not key or key not in before_keys)
            and fallback_loc is None
        ):
            fallback_loc = (thumb, src, alt)

    if new_alt_loc is not None:
        return _click_match(*new_alt_loc)
    if any_alt_loc is not None and not prefer_new_for_alt:
        return _click_match(*any_alt_loc)
    if fallback_loc is not None:
        return _click_match(*fallback_loc)
    return False


def _verify_attached_frame_preview(
    page,
    trigger_label: str,
    filename: str,
    valid_url_keys: set[str],
) -> None:
    """When composer preview <img> renders, verify its CDN key matches the intended uploaded frame."""
    if not valid_url_keys:
        return
    preview_key_name = "end_frame_preview" if "end" in trigger_label.lower() else "start_frame_preview"
    preview_selector = ", ".join(selectors.VIBES[preview_key_name])
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        preview = page.locator(preview_selector).first
        try:
            if preview.count() > 0 and preview.is_visible():
                src = (preview.get_attribute("src") or "").strip()
                actual_key = _media_url_key(src)
                if actual_key and actual_key not in valid_url_keys:
                    raise RuntimeError(
                        f"Attached {trigger_label} preview ({actual_key}) does not match uploaded {filename}; "
                        "aborting before Generate."
                    )
                return
        except RuntimeError:
            raise
        except Exception:
            pass
        page.wait_for_timeout(150)


def _attach_vibes_frame(
    page,
    trigger_label: str,
    trigger_selectors: list[str],
    image_path: Path,
    *,
    remove_selectors: list[str] | None = None,
    project_id: str | None = None,
) -> None:
    """Attach a start or end frame via Vibes frame picker and nested Upload images dialog."""
    _open_start_end_frame_menu(page, trigger_selectors, remove_selectors=remove_selectors)
    before_api = _fetch_project_batches(page, project_id)
    has_ready_api_media = any(
        (item.get("imageUrl") or item.get("videoUrl"))
        for b in (before_api or [])
        for item in (b.get("content") or [])
    )
    has_project_media = has_ready_api_media or bool(_collect_project_grid_items(page))
    before_img_batch_ids = {
        b.get("id") for b in (before_api or []) if b.get("type") == "images" and b.get("id")
    }

    click_control(page, trigger_label, trigger_selectors, timeout_ms=10000)
    picker_dialog = page.locator("[role='dialog']:has(button:has-text('Add to video'))").first

    # Wait briefly for Vibes's async "Select media" grid to populate before snapshotting before_srcs.
    before_srcs: set[str] = set()
    has_library_tabs = False
    if picker_dialog.count() > 0:
        has_library_tabs = picker_dialog.locator("button:has-text('This project')").count() > 0
        if has_project_media and has_library_tabs:
            settle_deadline = time.monotonic() + 4.5
            while time.monotonic() < settle_deadline:
                before_srcs = _picker_img_srcs(picker_dialog)
                if before_srcs:
                    page.wait_for_timeout(80)
                    before_srcs |= _picker_img_srcs(picker_dialog)
                    break
                page.wait_for_timeout(100)
        else:
            before_srcs = _picker_img_srcs(picker_dialog)

    had_existing_same_alt = False
    if picker_dialog.count() > 0:
        try:
            had_existing_same_alt = picker_dialog.locator(f"img[alt='{image_path.name}']").count() > 0
        except Exception:
            had_existing_same_alt = False

    click_control(page, "Upload", selectors.VIBES["upload_button"], timeout_ms=10000)

    fi_selector = ", ".join(selectors.VIBES["file_input"])
    file_input = None
    fi_deadline = time.monotonic() + 5.0
    while time.monotonic() < fi_deadline:
        matches = page.locator(fi_selector)
        if matches.count() > 0:
            file_input = matches.last
            break
        page.wait_for_timeout(150)
    if file_input is None:
        raise RuntimeError(f"File input did not appear for {trigger_label}.")
    file_input.set_input_files(str(image_path))

    add_selector = ", ".join(selectors.VIBES["add_to_video"])
    upload_dialog = page.locator("[role='dialog']:has-text('Upload images')").first
    confirm_deadline = time.monotonic() + 3.0
    while time.monotonic() < confirm_deadline:
        try:
            if upload_dialog.count() > 0 and upload_dialog.is_visible():
                confirm_btn = upload_dialog.locator("button:has-text('Upload')").last
                if confirm_btn.is_visible() and confirm_btn.is_enabled():
                    confirm_btn.click(timeout=5000)
                    break
            add_now = page.locator(add_selector).first
            if add_now.count() > 0 and add_now.is_visible() and add_now.is_enabled():
                break
        except Exception:
            pass
        page.wait_for_timeout(150)

    upload_finished_at = None
    clicked_thumb = False
    selected_meta: dict[str, str] = {}
    new_img_keys: set[str] = set()
    all_matching_keys: set[str] = set()
    last_api_poll = 0.0
    reclicked_upload = False
    add_start = time.monotonic()
    add_deadline = add_start + 90.0
    while time.monotonic() < add_deadline:
        add_btn = page.locator(add_selector).first
        try:
            if add_btn.is_visible() and add_btn.is_enabled():
                add_btn.click(timeout=5000)
                close_start = time.monotonic()
                close_deadline = close_start + 3.5
                nudged_close = False
                while time.monotonic() < close_deadline:
                    try:
                        p_cnt = picker_dialog.count()
                        if not isinstance(p_cnt, int) or p_cnt <= 0 or picker_dialog.is_visible() is not True:
                            break
                    except Exception:
                        break
                    if not nudged_close and (time.monotonic() - close_start) >= 1.5:
                        nudged_close = True
                        try:
                            page.keyboard.press("Escape")
                        except Exception:
                            pass
                        _dismiss_vibes_backdrop(page)
                    page.wait_for_timeout(120)
                _dismiss_vibes_backdrop(page)
                valid_keys = set(new_img_keys) | set(all_matching_keys)
                if (not valid_keys or selected_meta.get("alt") == image_path.name) and selected_meta.get("src"):
                    k = _media_url_key(selected_meta["src"])
                    if k:
                        valid_keys.add(k)
                _verify_attached_frame_preview(page, trigger_label, image_path.name, valid_keys)
                return
        except RuntimeError:
            raise
        except Exception:
            pass
        try:
            up_busy = upload_dialog.count() > 0 and upload_dialog.is_visible()
            if up_busy and not reclicked_upload and (time.monotonic() - add_start) >= 4.0:
                try:
                    confirm_btn = upload_dialog.locator("button:has-text('Upload')").last
                    if confirm_btn.is_visible() and confirm_btn.is_enabled():
                        confirm_btn.click(timeout=3000)
                        reclicked_upload = True
                except Exception:
                    pass
            if not up_busy:
                if upload_finished_at is None:
                    upload_finished_at = time.monotonic()
                elapsed_post_upload = time.monotonic() - upload_finished_at
                if project_id and not new_img_keys and (time.monotonic() - last_api_poll) >= 0.4:
                    last_api_poll = time.monotonic()
                    latest_api = _fetch_project_batches(page, project_id)
                    all_matching_keys, new_img_keys, _, _ = _uploaded_image_catalog(
                        latest_api,
                        image_path.name,
                        exclude_batch_ids=before_img_batch_ids,
                    )
                    excluded_keys = _non_matching_media_keys(latest_api, image_path.name)
                if picker_dialog.count() > 0 and picker_dialog.is_visible() and not clicked_thumb:
                    allow_fallback = (
                        not has_library_tabs
                        and not has_project_media
                        and elapsed_post_upload >= 35.0
                    )
                    prefer_new_for_alt = had_existing_same_alt and elapsed_post_upload < 6.0
                    if _select_uploaded_frame_thumbnail(
                        picker_dialog,
                        image_path.name,
                        before_srcs=before_srcs,
                        allow_fallback=allow_fallback,
                        expected_url_keys=new_img_keys,
                        excluded_url_keys=locals().get("excluded_keys") or _non_matching_media_keys(before_api, image_path.name),
                        prefer_new_for_alt=prefer_new_for_alt,
                        selected_out=selected_meta,
                    ):
                        clicked_thumb = True
                        page.wait_for_timeout(120)
                        continue
        except Exception:
            pass
        page.wait_for_timeout(120)
    raise RuntimeError(f"Timed out waiting to attach {image_path.name} via Add to video in Vibes.")


class _VibesRateLimited(RuntimeError):
    """Raised before Generate click when Vibes shows rate limiting or account generation limits."""

    def __init__(self, message: str, *, generation_limit: bool = False) -> None:
        super().__init__(message)
        self.generation_limit = generation_limit


_GENERATION_LIMIT_VIBES_ERR_RE = re.compile(
    r"reached your generation limit|generation limit|daily limit|credit limit|usage limit|monthly limit|video limit|"
    r"generation quota|out of credits|credits exhausted|limit reached|exceeded.*limit|plan limit|quota exceeded|"
    r"upgrade (?:your )?plan|upgrade to continue",
    re.I,
)
_RATE_LIMIT_VIBES_ERR_RE = re.compile(
    r"too many requests|please wait.*(?:before generating|a moment|try again)|rate limit|"
    r"try again in\b|\b429\b|concurrent.*limit|maximum.*generations|too many active|slow down|"
    r"reached your generation limit|generation limit|daily limit|credit limit|usage limit|monthly limit|video limit|"
    r"generation quota|out of credits|credits exhausted|limit reached|exceeded.*limit|plan limit|quota exceeded|"
    r"upgrade (?:your )?plan|upgrade to continue",
    re.I,
)


def _composer_generation_limit(page) -> bool:
    """Return True when Vibes composer displays an account generation-limit banner."""
    try:
        res = page.evaluate(
            "() => /reached your generation limit|generation limit|daily limit|credit limit|usage limit|monthly limit|video limit|generation quota|out of credits|credits exhausted|limit reached|quota exceeded|upgrade (?:your )?plan|upgrade to continue/i.test((document.body && document.body.innerText) || '')"
        )
        return res is True
    except Exception:
        return False


def _composer_rate_limited(page) -> bool:
    """Return True when Vibes composer displays a Too many requests / wait / generation-limit banner."""
    try:
        res = page.evaluate(
            "() => /too many requests|please wait before generating again|please wait a moment|rate limit|try again in\\b|concurrent.*limit|maximum.*generations|too many active|reached your generation limit|generation limit|daily limit|credit limit|usage limit|monthly limit|video limit|generation quota|out of credits|credits exhausted|limit reached|quota exceeded|upgrade (?:your )?plan|upgrade to continue/i.test((document.body && document.body.innerText) || '')"
        )
        return res is True
    except Exception:
        return False


def _raise_if_composer_limited(page, context_msg: str) -> None:
    """Raise _VibesRateLimited with generation_limit flag when Vibes throttles or caps the account."""
    if _composer_generation_limit(page):
        raise _VibesRateLimited(
            f"Vibes composer displayed generation limit {context_msg}; cooling down.",
            generation_limit=True,
        )
    if _composer_rate_limited(page):
        raise _VibesRateLimited(
            f"Vibes composer displayed Too many requests {context_msg}; cooling down.",
            generation_limit=False,
        )


def _vibes_dom_error_toast(page) -> str:
    """Return any immediate visible Vibes error toast text (e.g. Something went wrong), else empty string."""
    try:
        msgs = page.evaluate(
            """() => {
                const els = document.querySelectorAll(
                    '[role="alert"], [data-sonner-toast], [class*="toast" i], [class*="snackbar" i], [class*="alert" i], [class*="error" i]'
                );
                const out = [];
                for (const el of els) {
                    const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (txt && txt.length <= 240) out.push(txt);
                }
                return out;
            }"""
        )
    except Exception:
        return ""
    if not isinstance(msgs, (list, tuple)):
        return ""
    for msg in msgs:
        if isinstance(msg, str) and re.search(
            r"something went wrong|unexpected error occurred|generation failed|failed to submit|"
            r"all video generation submissions failed|reached your generation limit|generation limit|too many requests",
            msg,
            re.I,
        ):
            return msg.strip()
    return ""


def _wait_for_generate_enabled(page, *, timeout_ms: int = 25000):
    """Return Generate button after waiting up to timeout_ms for it to become enabled."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        try:
            btn = find_first(page, selectors.VIBES["generate"], timeout_ms=3000)
            if btn.is_enabled():
                return btn
        except Exception:
            _dismiss_vibes_backdrop(page)
        _raise_if_composer_limited(page, "while waiting for Generate")
        page.wait_for_timeout(250)
    _dismiss_vibes_backdrop(page)
    return find_first(page, selectors.VIBES["generate"], timeout_ms=3000)


def _ensure_batch_record(path: Path, scene_num: int, state: dict) -> tuple[str, dict]:
    """Return active batch (id, record) or initialize a new 'new' batch safely."""
    with _STATE_LOCK:
        batches = state.setdefault("vibes_batches", {}).setdefault(str(scene_num), {})
        active_id = batches.get("active_batch_id")
        if active_id and active_id in batches.get("batches", {}):
            existing = batches["batches"][active_id]
            if existing.get("phase") == "prepared":
                raise RuntimeError(
                    f"Previous Vibes run stopped at submission for scene {scene_num} batch {active_id}. "
                    "Inspect Vibes before clearing its marker; automatic retry could spend duplicate credits."
                )
            return active_id, existing
        active_id = f"batch-{scene_num:03}-{uuid.uuid4().hex[:8]}"
        batches["active_batch_id"] = active_id
        record = {"id": active_id, "phase": "new", "take_urls": []}
        batches.setdefault("batches", {})[active_id] = record
        _save_state(path, state)
        return active_id, record


def _validate_api_batch_sources(api_batch: dict, api_batches: list[dict], filename: str) -> str:
    """Return error string if Vibes attached a generated video or wrong uploaded image as start frame."""
    if not filename:
        return ""
    src_items = (api_batch.get("config") or {}).get("sourceContentItemIds") or []
    _, _, matching_cids, other_cids = _uploaded_image_catalog(api_batches, filename)
    bad_src = [
        str(s.get("id"))
        for s in src_items
        if s.get("id")
        and (
            "-content-" in str(s.get("id"))
            or (other_cids and s.get("id") in other_cids and s.get("id") not in matching_cids)
        )
    ]
    if bad_src:
        return f"Vibes attached wrong start frame source(s): {', '.join(bad_src)}"
    return ""


_RISKY_SUBMIT_HANDLE_RE = re.compile(
    r"@(?:CHAR|BG|BGD)-[A-Z0-9-]*\b(?:CHUDAIL|PISHACH|WITCH|DEMON|DEVIL|MONSTER|SKELET[A-Z]*|CORPSE|DEAD|GHOST|BHOOT|PRET|WRAITH|BLOOD)\b[A-Z0-9-]*",
    re.I,
)


def _sanitize_vibes_handles_for_submit(prompt_text: str) -> str:
    """Replace moderation-risky @CHAR-@entity suffixes before typing into Vibes while leaving clean @CHAR handles intact."""
    return _RISKY_SUBMIT_HANDLE_RE.sub("the shadowy figure", prompt_text or "")


def _prepare_vibes_composer_inputs(
    page,
    opening_file: Path,
    motion_prompt: str,
    *,
    ending_file: Path | None = None,
    vibes_project_url: str = "",
    project_id: str | None = None,
) -> tuple[str, str | None, str]:
    """Configure 720p + Start/End frame upload + motion prompt on the Vibes composer without clicking Generate."""
    motion_prompt = _sanitize_vibes_handles_for_submit(motion_prompt)
    project_base = _vibes_project_base(vibes_project_url or page.url)
    if project_base and not _on_vibes_project_root(page.url, project_base):
        page.goto(project_base, wait_until="domcontentloaded")
        page.wait_for_timeout(1500)

    pid = project_id or _extract_vibes_project_id(page.url or project_base)

    # 1. Wait for hydrated Vibes composer, clear any stray backdrop, then open Advanced -> 720p (retry reload once if hydrated late).
    for _composer_try in range(2):
        _wait_for_vibes_composer(page, project_base=project_base, timeout_ms=45000)
        _raise_if_composer_limited(page, "before upload")
        _dismiss_vibes_backdrop(page)
        try:
            adv_already_open = False
            try:
                res_loc = page.locator(", ".join(selectors.VIBES["resolution_720p"])).first
                res_cnt = res_loc.count()
                adv_already_open = isinstance(res_cnt, int) and res_cnt > 0 and (res_loc.is_visible() is True)
            except Exception:
                adv_already_open = False
            if not adv_already_open:
                click_control(page, "Advanced", selectors.VIBES["advanced"], timeout_ms=15000)
            click_control(page, "720p", selectors.VIBES["resolution_720p"], timeout_ms=10000)
            break
        except Exception:
            if _composer_try == 1 or not project_base:
                raise
            page.goto(project_base, wait_until="domcontentloaded")
            page.wait_for_timeout(1200)
    _dismiss_vibes_backdrop(page)

    # 2. Start, end frame -> clear any persistent prior frame, then upload opening PNG (End frame cleared unless supplied)
    try:
        _attach_vibes_frame(
            page,
            "Add start frame",
            selectors.VIBES["add_start_frame"],
            opening_file,
            remove_selectors=selectors.VIBES["remove_start_frame"],
            project_id=pid,
        )
    except RuntimeError as attach_err:
        err_text = str(attach_err)
        if not _WRONG_START_FRAME_RE.search(err_text):
            raise
        _clear_attached_frame(page, selectors.VIBES["remove_start_frame"])
        return project_base, pid, err_text
    if ending_file is not None:
        _attach_vibes_frame(
            page,
            "Add end frame",
            selectors.VIBES["add_end_frame"],
            ending_file,
            remove_selectors=selectors.VIBES["remove_end_frame"],
            project_id=pid,
        )
    else:
        _clear_attached_frame(page, selectors.VIBES["remove_end_frame"])
    _dismiss_vibes_backdrop(page)

    # 3. Describe a video... + readback verification (retry once after dismissing lingering dialog overlay).
    try:
        fill_control(page, "Describe a video...", selectors.VIBES["prompt_input"], motion_prompt, timeout_ms=15000)
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        _dismiss_vibes_backdrop(page)
        page.wait_for_timeout(200)
        fill_control(page, "Describe a video...", selectors.VIBES["prompt_input"], motion_prompt, timeout_ms=15000)
    return project_base, pid, ""


def _submit_vibes_batch(
    page,
    path: Path,
    scene_num: int,
    opening_file: Path,
    motion_prompt: str,
    state: dict,
    *,
    ending_file: Path | None = None,
    vibes_project_url: str = "",
    project_id: str | None = None,
    prepared_inputs: bool = False,
) -> dict:
    """Configure 720p + Start frame upload + motion prompt (unless pre-staged) and click Generate once for scene_num."""
    motion_prompt = _sanitize_vibes_handles_for_submit(motion_prompt)
    _, batch = _ensure_batch_record(path, scene_num, state)
    if batch.get("phase") != "new":
        return batch

    project_base = _vibes_project_base(vibes_project_url or page.url)
    pid = project_id or _extract_vibes_project_id(page.url or project_base)

    pre_checked_btn = None
    if prepared_inputs:
        need_reprepare = bool(project_base and not _on_vibes_project_root(page.url, project_base))
        if not need_reprepare:
            try:
                _raise_if_composer_limited(page, "before pre-staged Generate")
                btn = _wait_for_generate_enabled(page, timeout_ms=3500)
                if not btn.is_enabled():
                    need_reprepare = True
                else:
                    pre_checked_btn = btn
            except _VibesRateLimited:
                raise
            except Exception:
                need_reprepare = True
        if need_reprepare:
            prepared_inputs = False

    if not prepared_inputs:
        project_base, pid, wrong_frame_err = _prepare_vibes_composer_inputs(
            page,
            opening_file,
            motion_prompt,
            ending_file=ending_file,
            vibes_project_url=vibes_project_url,
            project_id=project_id,
        )
        if wrong_frame_err:
            with _STATE_LOCK:
                batch.update(provider_error=wrong_frame_err, take_urls=[], phase="generated")
                _save_state(path, state)
            return batch

    dom_items = _collect_project_grid_items(page, project_base)
    baseline_urls = [item["url"] for item in dom_items]
    api_batches = _fetch_project_batches(page, pid) or []
    baseline_batch_ids = sorted(
        {b.get("id") for b in api_batches if b.get("id")}
        | {item["batch_id"] for item in dom_items if item.get("batch_id")}
    )

    # 4. Verify Generate is actually enabled (not rate-limited) BEFORE recording prepared -> click once -> submitted.
    require_active(path)
    if pre_checked_btn is not None:
        gen_btn = pre_checked_btn
    else:
        _raise_if_composer_limited(page, "before Generate")
        gen_btn = _wait_for_generate_enabled(page, timeout_ms=25000)
        _raise_if_composer_limited(page, "while waiting for Generate")
    if not gen_btn.is_enabled():
        raise RuntimeError(
            f"Scene {scene_num}: Vibes Generate button stayed disabled after attaching start frame and prompt."
        )
    submit_click_mono = time.monotonic()
    with _STATE_LOCK:
        batch.update(
            phase="prepared",
            baseline_urls=baseline_urls,
            baseline_batch_ids=baseline_batch_ids,
            submitted_prompt=motion_prompt,
            started_at=c.now(),
        )
        _save_state(path, state)
    gen_btn.click(timeout=15000)
    with _STATE_LOCK:
        _LAST_SUBMIT_MONO_BY_BATCH[id(batch)] = submit_click_mono
        batch.update(phase="submitted", url=project_base or page.url)
        _save_state(path, state)

    # Brief check to bind server-side provider_batch_id and verify Vibes did not bind a wrong start frame or reject on submit.
    for _ in range(4):
        page.wait_for_timeout(250)
        latest = _fetch_project_batches(page, pid) or []
        for api_b in latest:
            bid = api_b.get("id")
            if (
                bid
                and api_b.get("type") == "videos"
                and bid not in baseline_batch_ids
                and _prompt_matches(api_b.get("prompt", ""), motion_prompt)
            ):
                bad_err = _validate_api_batch_sources(api_b, latest, opening_file.name)
                with _STATE_LOCK:
                    batch["provider_batch_id"] = bid
                    if bad_err:
                        _clear_attached_frame(page, selectors.VIBES["remove_start_frame"])
                        batch["provider_error"] = bad_err
                        batch["take_urls"] = []
                        batch["phase"] = "generated"
                        _save_state(path, state)
                        return batch
                    _save_state(path, state)
                return batch
        try:
            _raise_if_composer_limited(page, "after Generate click")
        except _VibesRateLimited:
            with _STATE_LOCK:
                batch["phase"] = "new"
                batch.pop("submitted_prompt", None)
                _save_state(path, state)
            raise
        toast_err = _vibes_dom_error_toast(page)
        has_new_batch = any(b.get("id") and b.get("id") not in baseline_batch_ids for b in latest)
        if toast_err and not has_new_batch:
            if _composer_generation_limit(page):
                with _STATE_LOCK:
                    batch["phase"] = "new"
                    batch.pop("submitted_prompt", None)
                    _save_state(path, state)
                raise _VibesRateLimited(f"You've reached your generation limit. {toast_err}".strip(), generation_limit=True)
            if _composer_rate_limited(page) or _GENERATION_LIMIT_VIBES_ERR_RE.search(toast_err) or _RATE_LIMIT_VIBES_ERR_RE.search(toast_err):
                is_gen = bool(_GENERATION_LIMIT_VIBES_ERR_RE.search(toast_err))
                with _STATE_LOCK:
                    batch["phase"] = "new"
                    batch.pop("submitted_prompt", None)
                    _save_state(path, state)
                raise _VibesRateLimited(toast_err, generation_limit=is_gen)
            with _STATE_LOCK:
                batch["provider_error"] = toast_err
                batch["take_urls"] = []
                batch["phase"] = "generated"
                _save_state(path, state)
            return batch
    return batch


_ORIG_SUBMIT_VIBES_BATCH = _submit_vibes_batch


def _claimed_vibes_ids(state: dict, exclude_batch_id: str) -> tuple[set[str], set[str]]:
    """Collect provider_batch_ids and take URLs already owned by any other scene batch."""
    batch_ids: set[str] = set()
    urls: set[str] = set()
    with _STATE_LOCK:
        for sc_data in (state.get("vibes_batches") or {}).values():
            for bid, row in (sc_data.get("batches") or {}).items():
                if bid == exclude_batch_id:
                    continue
                if row.get("provider_batch_id"):
                    batch_ids.add(row["provider_batch_id"])
                for u in row.get("take_urls") or []:
                    urls.add(u)
                    if "/content/" in u and "-content-" in u:
                        batch_ids.add(u.split("/content/")[-1].split("?")[0].rsplit("-content-", 1)[0])
    return batch_ids, urls


def _read_take_prompt_from_page(page, take_url: str, return_url: str) -> str:
    """Open a /content/ take briefly when DOM-only disambiguation needs its full prompt text."""
    try:
        page.goto(take_url, wait_until="domcontentloaded")
        page.wait_for_timeout(900)
        return page.evaluate("() => (document.body.innerText || '').replace(/\\s+/g, ' ').trim()")
    finally:
        if return_url and page.url != return_url:
            page.goto(return_url, wait_until="domcontentloaded")
            page.wait_for_timeout(700)


def _extract_api_batch_error(api_batch: dict) -> str:
    """Return batch-level or first item-level Vibes error string, if any."""
    top_err = (api_batch.get("error") or "").strip()
    if top_err:
        return top_err
    for item in api_batch.get("content") or []:
        item_err = (item.get("error") or "").strip()
        if item_err:
            return item_err
    if api_batch.get("hasError"):
        return "Generation failed on Vibes."
    return ""


def _extract_api_ready_urls(api_batch: dict, project_base: str) -> tuple[list[str], int, bool]:
    """Return (ready_take_urls, errored_count, is_complete) from one /api/projects/<id>/batches item."""
    contents = sorted(
        api_batch.get("content") or [],
        key=lambda item: item.get("orderIndex", 0),
    )
    ready_urls: list[str] = []
    errored = 0
    for item in contents:
        if item.get("error"):
            errored += 1
            continue
        cid = (item.get("contentItemId") or "").strip()
        if cid and item.get("videoUrl") and not item.get("isLoading"):
            ready_urls.append(f"{project_base}/content/{cid}" if project_base else f"/content/{cid}")
    if api_batch.get("hasError") or (api_batch.get("error") or "").strip():
        errored = max(errored, len(contents) - len(ready_urls), 1)
    is_complete = bool(api_batch.get("isComplete")) and not bool(api_batch.get("needsPolling"))
    return ready_urls, errored, is_complete


def _extract_api_video_url_map(api_batch: dict, project_base: str) -> dict[str, str]:
    """Return {take_url: direct_video_url} for completed non-errored items in an API batch."""
    urls: dict[str, str] = {}
    for item in api_batch.get("content") or []:
        if item.get("error") or item.get("isLoading"):
            continue
        cid = (item.get("contentItemId") or "").strip()
        vurl = (item.get("videoUrl") or "").strip()
        if cid and vurl.startswith("http"):
            take_url = f"{project_base}/content/{cid}" if project_base else f"/content/{cid}"
            urls[take_url] = vurl
    return urls


def _adaptive_partial_timeout_seconds(ready_count: int, timeout_seconds: int | float) -> float:
    """Cap live long waits when 1-2 takes are already ready so one stuck render never stalls a slot for 420s."""
    base = float(timeout_seconds)
    if base < 120.0:
        return base
    if ready_count >= 2:
        return min(base, 240.0)
    if ready_count >= 1:
        return min(base, 300.0)
    return base


def _merge_ordered_take_urls(prev_urls: list[str], ready_urls: list[str]) -> list[str]:
    """Preserve discovered take ordering while appending newly completed take URLs (up to 4)."""
    merged = list(dict.fromkeys(u for u in prev_urls if u))
    for url in ready_urls:
        if url and url not in merged:
            merged.append(url)
    return merged[:4]


def _unreviewed_take_urls(batch: dict) -> list[str]:
    """Return ready take URLs for this batch not yet recorded in rejected_reviews."""
    rejected = batch.get("rejected_reviews") or {}
    return [u for u in (batch.get("take_urls") or []) if u and u not in rejected]


def _can_wait_for_more_takes(batch: dict, wait_started: float, timeout_seconds: int) -> bool:
    """True when a partially-reviewed Vibes batch can still finish more takes without a replacement."""
    if batch.get("api_complete") or batch.get("partial_timeout") or (batch.get("provider_error") or "").strip():
        return False
    ready = batch.get("take_urls") or []
    if len(ready) >= 4:
        return False
    return (time.monotonic() - wait_started) < _adaptive_partial_timeout_seconds(len(ready), timeout_seconds)


def _sync_batch_takes(
    page,
    path: Path,
    state: dict,
    active_entries: list[dict],
    project_base: str,
    project_id: str | None,
    *,
    timeout_seconds: int,
    min_takes_to_review: int = 1,
    allow_prompt_disambiguation: bool = True,
    disambiguation_page=None,
) -> list[dict]:
    """Poll API/DOM once and surface batches ready for first-take or full/window-end review."""
    api_batches = _fetch_project_batches(page, project_id)
    dom_items = _collect_project_grid_items(page, project_base)
    finished: list[dict] = []

    for entry in list(active_entries):
        batch = entry["batch"]
        motion_prompt = entry["motion_prompt"]
        if batch.get("phase") == "generated":
            if (
                not batch.get("take_urls")
                and not batch.get("provider_error")
                and api_batches is not None
                and batch.get("provider_batch_id")
            ):
                matched_api = next((b for b in api_batches if b.get("id") == batch["provider_batch_id"]), None)
                if matched_api is not None:
                    err = _extract_api_batch_error(matched_api)
                    if err:
                        with _STATE_LOCK:
                            batch["provider_error"] = err
                            _save_state(path, state)
            finished.append(entry)
            continue

        claimed_bids, claimed_urls = _claimed_vibes_ids(state, batch["id"])
        baseline_urls = set(batch.get("baseline_urls") or [])
        baseline_bids = set(batch.get("baseline_batch_ids") or [])

        ready_urls: list[str] = []
        api_complete = False
        errored_count = 0
        provider_error = ""

        # 1. Primary: match authoritative Vibes API batch object
        if api_batches is not None:
            matched_api = None
            pbid = batch.get("provider_batch_id")
            if pbid:
                matched_api = next((b for b in api_batches if b.get("id") == pbid), None)
            if matched_api is None:
                cands = [
                    b
                    for b in api_batches
                    if b.get("type") == "videos"
                    and b.get("id")
                    and b["id"] not in baseline_bids
                    and b["id"] not in claimed_bids
                    and _prompt_matches(b.get("prompt", ""), motion_prompt)
                ]
                if len(cands) == 1:
                    matched_api = cands[0]
                    with _STATE_LOCK:
                        batch["provider_batch_id"] = matched_api["id"]
                        _save_state(path, state)
            if matched_api is not None:
                opening_file = entry.get("opening_file")
                bad_err = (
                    _validate_api_batch_sources(matched_api, api_batches, Path(opening_file).name)
                    if opening_file
                    else ""
                )
                if bad_err:
                    with _STATE_LOCK:
                        batch["take_urls"] = []
                        batch["phase"] = "generated"
                        batch["provider_error"] = bad_err
                        _save_state(path, state)
                    finished.append(entry)
                    continue
                ready_urls, errored_count, api_complete = _extract_api_ready_urls(matched_api, project_base)
                video_url_map = _extract_api_video_url_map(matched_api, project_base)
                provider_error = _extract_api_batch_error(matched_api)
                if provider_error or video_url_map:
                    with _STATE_LOCK:
                        if provider_error:
                            batch["provider_error"] = provider_error
                        if video_url_map:
                            batch.setdefault("take_video_urls", {}).update(video_url_map)

        # 2. Secondary / offline fallback: DOM cards or legacy <a> links
        if not ready_urls:
            unseen = [
                item
                for item in dom_items
                if item["url"] not in baseline_urls
                and item["url"] not in claimed_urls
                and (not item.get("batch_id") or (item["batch_id"] not in baseline_bids and item["batch_id"] not in claimed_bids))
            ]
            pbid = batch.get("provider_batch_id")
            if pbid:
                ready_urls = [item["url"] for item in unseen if item.get("batch_id") == pbid]
            else:
                groups: dict[str, list[dict]] = {}
                for item in unseen:
                    groups.setdefault(item.get("batch_id") or "", []).append(item)
                unclaimed_active = [e for e in active_entries if not e["batch"].get("provider_batch_id")]
                if len(groups) == 1 and (len(unclaimed_active) == 1 or "" in groups):
                    only_bid, items = next(iter(groups.items()))
                    if only_bid:
                        with _STATE_LOCK:
                            batch["provider_batch_id"] = only_bid
                            _save_state(path, state)
                    ready_urls = [item["url"] for item in items]
                elif allow_prompt_disambiguation and len(groups) >= 1 and len(unclaimed_active) >= 2:
                    read_page = disambiguation_page if disambiguation_page is not None else page
                    return_url = "" if read_page is not page else project_base
                    for bid, items in groups.items():
                        sample_text = _read_take_prompt_from_page(read_page, items[0]["url"], return_url)
                        if _prompt_matches(sample_text, motion_prompt):
                            if bid:
                                with _STATE_LOCK:
                                    batch["provider_batch_id"] = bid
                                    _save_state(path, state)
                            ready_urls = [item["url"] for item in items]
                            break

        ordered_ready = _merge_ordered_take_urls(batch.get("take_urls") or [], ready_urls)
        rejected_map = batch.get("rejected_reviews") or {}
        unreviewed_urls = [u for u in ordered_ready if u not in rejected_map]

        effective_timeout = _adaptive_partial_timeout_seconds(len(ordered_ready), timeout_seconds)
        live_elapsed = time.monotonic() - entry["wait_started"]
        wall_elapsed = _elapsed_since_iso(batch.get("started_at"))
        grace_elapsed = time.monotonic() - entry["session_started"]
        timed_out_window = (live_elapsed >= effective_timeout) or (
            wall_elapsed >= effective_timeout and grace_elapsed >= min(3.0, effective_timeout)
        )

        done_all = len(ordered_ready) >= 4
        done_early = len(unreviewed_urls) >= max(1, int(min_takes_to_review))
        done_partial_window = (bool(unreviewed_urls) or bool(rejected_map)) and (timed_out_window or api_complete)
        failed_complete = api_complete and len(ordered_ready) == 0 and errored_count > 0

        if done_all or done_early or done_partial_window:
            with _STATE_LOCK:
                batch["take_urls"] = ordered_ready
                batch["api_complete"] = bool(api_complete)
                if done_all or api_complete or timed_out_window:
                    batch["phase"] = "generated"
                if len(ordered_ready) < 4 and (timed_out_window or api_complete):
                    batch["partial_timeout"] = True
                _save_state(path, state)
            finished.append(entry)
        elif failed_complete:
            settled_err = provider_error or batch.get("provider_error") or "Generation failed on Vibes."
            if (
                api_batches is not None
                and batch.get("provider_batch_id")
                and re.search(r"all\s+video\s+generation\s+submissions\s+failed", settled_err, re.I)
            ):
                try:
                    page.wait_for_timeout(1500)
                    refetched = _fetch_project_batches(page, project_id) or []
                    settled_api = next((b for b in refetched if b.get("id") == batch["provider_batch_id"]), None)
                    if settled_api is not None:
                        better_err = _extract_api_batch_error(settled_api)
                        if better_err:
                            settled_err = better_err
                except Exception:
                    pass
            if not _is_vibes_generation_limit_error({"provider_error": settled_err}) and _composer_generation_limit(page):
                settled_err = f"You've reached your generation limit. {settled_err}".strip()
            elif not _is_vibes_rate_limit_error({"provider_error": settled_err}):
                dom_toast = _vibes_dom_error_toast(page)
                if dom_toast and _GENERATION_LIMIT_VIBES_ERR_RE.search(dom_toast):
                    settled_err = f"You've reached your generation limit. {settled_err}".strip()
            with _STATE_LOCK:
                batch["take_urls"] = []
                batch["api_complete"] = True
                batch["phase"] = "generated"
                batch["provider_error"] = settled_err
                _save_state(path, state)
            finished.append(entry)
        elif live_elapsed >= timeout_seconds or (wall_elapsed >= timeout_seconds and grace_elapsed >= 60.0):
            raise TimeoutError(
                f"Vibes batch {batch['id']} for scene {entry['scene']['scene']} "
                f"did not finish any takes within {timeout_seconds}s; resume to continue."
            )

    return finished


def _configure_and_submit_batch(
    page,
    path: Path,
    scene_num: int,
    opening_file: Path,
    motion_prompt: str,
    state: dict,
    *,
    ending_file: Path | None = None,
    timeout_seconds: int = 300,
    min_takes_to_review: int = 1,
    wait_started: float | None = None,
) -> dict:
    """Configure 720p + Start frame upload + prompt, submit once, and wait until >=1 unreviewed take finishes."""
    batch = _submit_vibes_batch(
        page,
        path,
        scene_num,
        opening_file,
        motion_prompt,
        state,
        ending_file=ending_file,
    )
    if batch.get("phase") == "generated":
        return batch

    project_base = _vibes_project_base(page.url, batch.get("url", ""))
    project_id = _extract_vibes_project_id(project_base)
    now_mono = time.monotonic()
    entry = {
        "scene": {"scene": scene_num},
        "opening_file": opening_file,
        "batch": batch,
        "motion_prompt": motion_prompt,
        "wait_started": now_mono if wait_started is None else wait_started,
        "session_started": now_mono,
    }
    while True:
        finished = _sync_batch_takes(
            page,
            path,
            state,
            [entry],
            project_base,
            project_id,
            timeout_seconds=timeout_seconds,
            min_takes_to_review=min_takes_to_review,
            allow_prompt_disambiguation=False,
        )
        if finished:
            return batch
        if page.is_closed():
            raise RuntimeError("Automation browser closed while waiting for Vibes takes.")
        page.wait_for_timeout(2000)


_ORIG_CONFIGURE_AND_SUBMIT_BATCH = _configure_and_submit_batch


def _capture_video_canvas_frame(video, shot: Path) -> bool:
    """Capture raw decoded video pixels via canvas when CORS allows, bypassing all player UI overlays."""
    try:
        data_url = video.evaluate(
            """v => {
                const w = v.videoWidth || v.clientWidth || 0;
                const h = v.videoHeight || v.clientHeight || 0;
                if (!w || !h) return '';
                const c = document.createElement('canvas');
                c.width = w;
                c.height = h;
                c.getContext('2d').drawImage(v, 0, 0, w, h);
                return c.toDataURL('image/png');
            }"""
        )
        if isinstance(data_url, str) and data_url.startswith("data:image/png;base64,"):
            import base64

            shot.write_bytes(base64.b64decode(data_url.split(",", 1)[1]))
            return True
    except Exception:
        pass
    return False


def _set_player_overlays_hidden(page, video, hide: bool) -> list:
    """Temporarily hide or restore floating player UI controls overlapping the video frame."""
    try:
        if hide:
            return video.evaluate(
                """v => {
                    const box = v.getBoundingClientRect();
                    const hidden = [];
                    const root = v.closest('[role="dialog"], main, [class*="player" i], [class*="media" i], [class*="preview" i]')
                        || (v.parentElement && v.parentElement.parentElement)
                        || v.parentElement
                        || document.body;
                    for (const el of root.querySelectorAll("button, svg, [role='button'], [role='slider'], [class*='control' i], [class*='overlay' i], [class*='scrubber' i], [class*='play' i]")) {
                        if (el === v || el.contains(v) || v.contains(el)) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        if (r.right >= box.left && r.left <= box.right && r.bottom >= box.top && r.top <= box.bottom) {
                            if (!el.hasAttribute('data-hf-prev-vis')) {
                                el.setAttribute('data-hf-prev-vis', el.style.visibility || '');
                            }
                            el.style.visibility = 'hidden';
                            hidden.push(true);
                        }
                    }
                    return hidden;
                }"""
            )
        page.evaluate(
            """() => {
                for (const el of document.querySelectorAll("[data-hf-prev-vis]")) {
                    el.style.visibility = el.getAttribute('data-hf-prev-vis') || '';
                    el.removeAttribute('data-hf-prev-vis');
                }
            }"""
        )
    except Exception:
        pass
    return []


def _select_primary_video_locator(page):
    """Return the main visible <video> locator on a /content/ player page (avoiding tiny sidebar thumbnails)."""
    videos = page.locator("video")
    try:
        count = videos.count()
    except Exception:
        return videos.first
    if not isinstance(count, int) or count <= 1:
        return videos.first
    best_idx = 0
    best_area = -1.0
    for idx in range(count):
        cand = videos.nth(idx)
        try:
            if not cand.is_visible():
                continue
            box = cand.bounding_box() or {}
            w = float(box.get("width") or 0)
            h = float(box.get("height") or 0)
            area = w * h
            if w >= 180 and h >= 100:
                area += 1_000_000.0
            if area > best_area:
                best_area = area
                best_idx = idx
        except Exception:
            continue
    return videos.nth(best_idx)


def _cached_take_mp4_path(review_dir: Path, take_url: str, file_idx: int) -> Path:
    """Return a deterministic temporary cache path inside review_dir for a sampled take MP4."""
    cid = take_url.split("/content/")[-1].split("?")[0].split("#")[0] if "/content/" in (take_url or "") else ""
    token = re.sub(r"[^a-zA-Z0-9_-]+", "", cid) or f"take-{file_idx}"
    return review_dir / f".cache-{token}.mp4"


def _cleanup_cached_review_mp4s(review_dir: Path) -> None:
    """Remove temporary take MP4 caches from review_dir after batch resolution or failure."""
    try:
        for mp4 in review_dir.glob(".cache-*.mp4*"):
            try:
                mp4.unlink(missing_ok=True)
            except Exception:
                pass
    except Exception:
        pass


def _sample_mp4_via_ffmpeg(
    page,
    take_url: str,
    review_dir: Path,
    file_idx: int,
    *,
    direct_video_url: str = "",
    keep_mp4_path: Path | None = None,
) -> list[Path] | None:
    """Download the take MP4 cleanly (caching optionally) and extract full-res start/middle/end frames via FFmpeg."""
    ffmpeg = c.binary("ffmpeg")
    if not ffmpeg:
        return None
    video_url = direct_video_url.strip() if direct_video_url else (_find_take_video_url(page, take_url) if page is not None else "")
    tmp_mp4 = keep_mp4_path if keep_mp4_path is not None else (review_dir / f".sample-{file_idx}.mp4")
    reused_cached = False
    if keep_mp4_path is not None and tmp_mp4.is_file():
        try:
            _verify_valid_mp4(tmp_mp4)
            reused_cached = True
        except Exception:
            reused_cached = False
    if not reused_cached and not video_url:
        return None
    extracted_ok = False
    try:
        if not reused_cached:
            _download_video_via_url(page, video_url, tmp_mp4)
        _, _, mp4_dur = c.media(tmp_mp4, "video")
        if mp4_dur <= 0:
            return None
        extracted: list[Path] = []
        for label, frac in (("start", 0.08), ("middle", 0.50), ("end", 0.88)):
            ts = max(0.0, min(mp4_dur - 0.05, mp4_dur * frac))
            shot = review_dir / f"take-{file_idx}-{label}.png"
            c.execute(
                [ffmpeg, "-y", "-v", "error", "-ss", f"{ts:.3f}", "-i", str(tmp_mp4), "-frames:v", "1", str(shot)]
            )
            if not shot.is_file() or shot.stat().st_size < 100:
                return None
            extracted.append(shot)
        extracted_ok = True
        return extracted
    except Exception:
        return None
    finally:
        if keep_mp4_path is None or not extracted_ok:
            try:
                tmp_mp4.unlink(missing_ok=True)
            except Exception:
                pass


def _sample_single_take_frames(page, url: str, review_dir: Path, file_idx: int) -> list[Path] | str:
    """Load one take player, sample full-res start/middle/end frames via canvas or direct FFmpeg extract, or return error."""
    for attempt in range(2):
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(1000 if attempt == 0 else 1400)
        try:
            unable = page.get_by_text(re.compile(r"Unable to play media", re.I)).first
            if unable.is_visible():
                return "Player reported Unable to play media."
        except Exception:
            pass

        video = _select_primary_video_locator(page)
        ready_deadline = time.monotonic() + 20.0
        duration = 0.0
        nudged_play = False
        while time.monotonic() < ready_deadline:
            try:
                video = _select_primary_video_locator(page)
                if video.is_visible():
                    info = video.evaluate("v => ({ready: v.readyState, duration: v.duration || 0})")
                    dur = float(info.get("duration") or 0)
                    ready = int(info.get("ready") or 0)
                    if dur > 0 and ready >= 2:
                        duration = dur
                        break
                    if dur > 0 and ready == 1 and not nudged_play and (ready_deadline - time.monotonic()) < 15.0:
                        nudged_play = True
                        video.evaluate("v => { v.muted = true; return v.play().catch(() => {}); }")
            except Exception:
                pass
            page.wait_for_timeout(400)

        if duration <= 0:
            if attempt == 0:
                continue
            return "Video player failed to load playable duration."

        frame_paths: list[Path] = []
        had_controls = False
        try:
            video.wait_for(state="visible", timeout=5000)
            had_controls = bool(
                video.evaluate(
                    """v => {
                        const had = v.hasAttribute('controls');
                        v.removeAttribute('controls');
                        v.controls = false;
                        return had;
                    }"""
                )
            )
            _set_player_overlays_hidden(page, video, True)
            mp4_fallback_checked = False
            for label, frac in (("start", 0.08), ("middle", 0.50), ("end", 0.88)):
                target_sec = max(0.0, min(duration - 0.05, duration * frac))
                video = _select_primary_video_locator(page)
                video.wait_for(state="visible", timeout=5000)
                video.evaluate(
                    """(v, t) => new Promise(resolve => {
                        const done = () => {
                            v.pause();
                            resolve(true);
                        };
                        v.pause();
                        if (Math.abs((v.currentTime || 0) - t) < 0.05) { done(); return; }
                        v.addEventListener('seeked', done, { once: true });
                        v.currentTime = t;
                        setTimeout(done, 2500);
                    })""",
                    target_sec,
                )
                page.wait_for_timeout(150)
                shot = review_dir / f"take-{file_idx}-{label}.png"
                if _capture_video_canvas_frame(video, shot):
                    frame_paths.append(shot)
                    continue
                if not mp4_fallback_checked:
                    mp4_fallback_checked = True
                    extracted = _sample_mp4_via_ffmpeg(
                        page,
                        url,
                        review_dir,
                        file_idx,
                        keep_mp4_path=_cached_take_mp4_path(review_dir, url, file_idx),
                    )
                    if extracted:
                        return extracted
                try:
                    video.screenshot(path=str(shot), timeout=5000)
                except Exception:
                    page.screenshot(path=str(shot), full_page=False)
                frame_paths.append(shot)
            return frame_paths
        except Exception:
            if attempt == 1:
                return "Video player detached or timed out while capturing frames."
        finally:
            try:
                _set_player_overlays_hidden(page, video, False)
            except Exception:
                pass
            if had_controls:
                try:
                    video.wait_for(state="attached", timeout=1500)
                    video.evaluate("v => { v.controls = true; v.setAttribute('controls', ''); }")
                except Exception:
                    pass
    return "Video player detached or timed out while capturing frames."


def _capture_take_contact_sheets(
    page,
    project_dir: Path,
    scene_num: int,
    batch_id: str,
    take_urls: list[str],
    *,
    between_takes_cb=None,
    file_index_offset: int = 0,
) -> tuple[dict[int, Path], dict[int, str]]:
    """Open each generated take player, sample start/middle/end frames, and build contact sheets."""
    sheets: dict[int, Path] = {}
    unavailable: dict[int, str] = {}
    review_dir = project_dir / "review" / f"scene-{scene_num:03}-{batch_id}"
    review_dir.mkdir(parents=True, exist_ok=True)

    for idx, url in enumerate(take_urls, 1):
        file_idx = file_index_offset + idx
        if idx > 1 and between_takes_cb is not None:
            try:
                between_takes_cb()
            except _VibesRateLimited:
                pass
        sampled = _sample_single_take_frames(page, url, review_dir, file_idx)
        if isinstance(sampled, str):
            unavailable[idx] = sampled
            continue
        sheet_path = review_dir / f"take-{file_idx}-sheet.jpg"
        sheets[idx] = vision_fallback.build_take_contact_sheet(file_idx, sampled, sheet_path)

    return sheets, unavailable


_ORIG_CAPTURE_TAKE_CONTACT_SHEETS = _capture_take_contact_sheets


def _capture_take_contact_sheets_direct(
    project_dir: Path,
    scene_num: int,
    batch_id: str,
    take_urls: list[str],
    video_urls: dict[str, str],
    *,
    file_index_offset: int = 0,
) -> tuple[dict[int, Path], list[tuple[int, str]]]:
    """Download direct CDN MP4s concurrently without browser tabs and extract full-res contact sheets via FFmpeg."""
    review_dir = project_dir / "review" / f"scene-{scene_num:03}-{batch_id}"
    review_dir.mkdir(parents=True, exist_ok=True)
    if not take_urls or not c.binary("ffmpeg"):
        return {}, [(idx, url) for idx, url in enumerate(take_urls, 1)]

    def _process_one(idx: int, url: str) -> tuple[int, str, Path | None]:
        file_idx = file_index_offset + idx
        direct = (video_urls.get(url) or "").strip()
        if not direct.startswith("http"):
            return idx, url, None
        cache_mp4 = _cached_take_mp4_path(review_dir, url, file_idx)
        frames = _sample_mp4_via_ffmpeg(
            None,
            url,
            review_dir,
            file_idx,
            direct_video_url=direct,
            keep_mp4_path=cache_mp4,
        )
        if not frames:
            return idx, url, None
        sheet_path = review_dir / f"take-{file_idx}-sheet.jpg"
        return idx, url, vision_fallback.build_take_contact_sheet(file_idx, frames, sheet_path)

    sheets: dict[int, Path] = {}
    fallback: list[tuple[int, str]] = []
    workers = min(3, len(take_urls))
    if workers <= 1:
        results = [_process_one(1, take_urls[0])]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda pair: _process_one(pair[0], pair[1]), enumerate(take_urls, 1)))
    for idx, url, sheet in results:
        if sheet is not None:
            sheets[idx] = sheet
        else:
            fallback.append((idx, url))
    return sheets, fallback


def _verify_valid_mp4(destination: Path) -> Path:
    """Ensure downloaded file exists, starts with MP4 ftyp header, and probes cleanly as video."""
    if not destination.is_file() or destination.stat().st_size < 12:
        raise RuntimeError(f"Downloaded Vibes take {destination.name} is empty.")
    with destination.open("rb") as stream:
        header = stream.read(12)
    if header[4:8] != b"ftyp":
        raise RuntimeError(f"Downloaded Vibes file {destination.name} is not a valid MP4.")
    c.media(destination, "video")
    return destination


def _find_take_video_url(page, take_url: str) -> str:
    """Extract the underlying MP4 CDN URL from the current take player DOM or Vibes batches API."""
    try:
        video = _select_primary_video_locator(page)
        if video.count() > 0:
            src = str(
                video.evaluate(
                    """v => v.currentSrc || v.getAttribute('src') || (v.querySelector('source') && v.querySelector('source').src) || ''"""
                )
                or ""
            ).strip()
            if src.startswith("http"):
                return src
    except Exception:
        pass
    try:
        dom_href = page.evaluate(
            """() => {
                const a = document.querySelector("a[href*='.mp4'], a[download]");
                return a ? (a.href || '') : '';
            }"""
        )
        if isinstance(dom_href, str) and dom_href.strip().startswith("http"):
            return dom_href.strip()
    except Exception:
        pass
    pid = _extract_vibes_project_id(take_url or page.url)
    cid = take_url.split("/content/")[-1].split("?")[0].split("#")[0] if "/content/" in (take_url or "") else ""
    if pid and cid:
        for batch in _fetch_project_batches(page, pid) or []:
            for item in batch.get("content") or []:
                if (item.get("contentItemId") or "").strip() == cid:
                    vurl = (item.get("videoUrl") or "").strip()
                    if vurl.startswith("http"):
                        return vurl
    return ""


def _download_video_via_url(page, video_url: str, destination: Path) -> Path:
    """Download a Vibes video URL via Playwright request context (carrying auth cookies) or requests fallback."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    ctx_req = getattr(getattr(page, "context", None), "request", None)
    if ctx_req is not None:
        resp = ctx_req.get(video_url, timeout=120000)
        status = getattr(resp, "status", 0)
        if getattr(resp, "ok", False) or (200 <= int(status or 0) < 300):
            destination.write_bytes(resp.body())
            return _verify_valid_mp4(destination)
    import requests
    from runtime.tls_bundle import ca_bundle_path

    r = requests.get(video_url, timeout=120, verify=ca_bundle_path() or True)
    r.raise_for_status()
    tmp_part = destination.with_suffix(destination.suffix + ".part")
    tmp_part.write_bytes(r.content)
    try:
        _verify_valid_mp4(tmp_part)
        tmp_part.replace(destination)
    finally:
        tmp_part.unlink(missing_ok=True)
    return destination


def _download_selected_take(page, take_url: str, destination: Path, download_dir: Path) -> Path:
    """Open the winning take's player and download its MP4, falling back across More menu, reload, or videoUrl."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    last_exc: Exception | None = None
    for attempt in range(2):
        page.goto(take_url, wait_until="domcontentloaded")
        if attempt > 0:
            page.wait_for_timeout(1200)
        dl_btn = None
        try:
            dl_btn = find_first(page, selectors.VIBES["download"], timeout_ms=10000 if attempt == 0 else 8000)
        except Exception as exc:
            last_exc = exc
            # Some Vibes layouts place Download inside a More (...) button menu.
            try:
                more_btn = page.locator(
                    "button[aria-label*='More' i], button:has-text('More'), button[aria-haspopup='menu']"
                ).first
                if more_btn.count() > 0 and more_btn.is_visible():
                    more_btn.click(timeout=3000)
                    page.wait_for_timeout(300)
                    dl_btn = find_first(page, selectors.VIBES["download"], timeout_ms=4000)
            except Exception as menu_exc:
                last_exc = menu_exc
        if dl_btn is not None:
            try:
                with page.expect_download(timeout=120000) as dl_info:
                    dl_btn.click(timeout=10000)
                dl = dl_info.value
                dl.save_as(str(destination))
                return _verify_valid_mp4(destination)
            except Exception as dl_exc:
                last_exc = dl_exc
        direct_url = _find_take_video_url(page, take_url)
        if direct_url:
            try:
                return _download_video_via_url(page, direct_url, destination)
            except Exception as url_exc:
                last_exc = url_exc
    raise last_exc or RuntimeError(f"Could not download Vibes take at {take_url}.")


_ORIG_DOWNLOAD_SELECTED_TAKE = _download_selected_take


_MODERATION_ERR_RE = re.compile(
    r"try a different prompt|content could not be generated|content policy|safety|inappropriate|blocked",
    re.I,
)
_MODERATION_REWRITES: list[tuple[re.Pattern[str], str]] = [
    *_SHARED_POLICY_REWRITES,
    (re.compile(r"\b(?:dead|buried)\b", re.I), "fades into shadow"),
    (re.compile(r"\bcurse\b", re.I), "solemn warning"),
    (re.compile(r"\bcrime\b|\bpast\s+wrong\b", re.I), "hidden secret"),
    (re.compile(r"\bfate\s+sealed\b", re.I), "quiet stillness"),
    (re.compile(r"\blunges?\b", re.I), "steps quickly"),
    (re.compile(r",?\s*(?:\bas\b|\bwhile\b|\bwith\b)?\s*(?:the\s+)?(?:wooden\s+)?doors?\s+creaks?(?:\s+(?:gently|softly|loudly|open))?", re.I), ""),
    (re.compile(r"\bno\s+(?:moody\s+mystery\s+elements|ambiguous\s+object\s+wrapping)\b[.,;]*", re.I), ""),
]


_AT_HANDLE_RE = re.compile(r"@[A-Za-z0-9_-]+")
_CAMERA_ACTION_TAIL_RE = re.compile(
    r"(?:,|;)?\s*\b(?:following|chasing|watching|showing|centering\s+on|framing|tracking(?!\s+(?:shot|camera|move|movement|pan)))\b.*$",
    re.I,
)
_CAMERA_ENTITY_TARGET_RE = re.compile(
    r"\s+\b(?:toward|towards|past|beside|onto|around|on|at|to|over|behind)\s+"
    r"(?:@[A-Za-z0-9_-]+|(?:the\s+|a\s+|an\s+|his\s+|her\s+|their\s+)?\w*\s*"
    r"(?:ghost|spirit|phantom|chudail|pret|child|girl|boy|woman|man|character|figure|bed|cot|charpai)\b).*$",
    re.I,
)
_CAMERA_PROPER_TARGET_RE = re.compile(
    r"\s+\b(?i:toward|towards|past|beside|onto|around|on|at|to|over|behind)\s+"
    r"(?:@[A-Za-z0-9_-]+|(?:the\s+|his\s+|her\s+)?[A-Z][a-z]{2,}\b).*$"
)


def _humanize_at_handles(text: str) -> str:
    """Replace @CHAR-01-RAGHAV reference tags with natural human names for Vibes I2V retry clarity."""
    def _repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        parts = re.sub(r"^@(?:CHAR-\d+-|BGD-\d+-|#?BGD-)", "", tok, flags=re.I).split("-")
        clean = " ".join(p.capitalize() for p in parts if p)
        return clean or tok
    return _AT_HANDLE_RE.sub(_repl, text or "")


def _apply_moderation_rewrites(text: str) -> str:
    """Rewrite flagged prose terms while preserving literal @CHAR/@BG asset handles intact."""
    handles: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        idx = len(handles)
        handles.append(match.group(0))
        return f"__HF_AT_HANDLE_{idx}__"

    cleaned = _AT_HANDLE_RE.sub(_stash, text or "")
    for pattern, replacement in _MODERATION_REWRITES:
        cleaned = pattern.sub(replacement, cleaned)
    for idx, handle in enumerate(handles):
        cleaned = cleaned.replace(f"__HF_AT_HANDLE_{idx}__", handle)
    return cleaned


def _sanitize_fallback_text(text: str, *, strip_handles: bool = False) -> str:
    """Apply moderation rewrites and strip control clutter without double punctuation."""
    raw = _humanize_at_handles(text) if strip_handles else (text or "")
    cleaned = _apply_moderation_rewrites(" ".join(raw.split()).strip())
    cleaned = re.sub(r"--ar\s+16:9", "", cleaned, flags=re.I)
    cleaned = re.sub(r",?\s*(?:with\s+)?no\s+(?:speech|mouths?|lip\s+movements?|dialogue|cuts?|text)\b[.,;]*", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,.:;")
    return cleaned


def _ambient_camera_phrase(camera_text: str, *, fallback: str = "shot") -> str:
    """Extract clean camera framing + directional movement while stripping character/pose targets."""
    raw = " ".join((camera_text or "").split()).strip()
    if not raw:
        return fallback
    cleaned = _CAMERA_ACTION_TAIL_RE.sub("", raw)
    cleaned = _CAMERA_ENTITY_TARGET_RE.sub("", cleaned)
    cleaned = _CAMERA_PROPER_TARGET_RE.sub("", cleaned)
    cleaned = _sanitize_fallback_text(cleaned, strip_handles=False)
    cleaned = _AT_HANDLE_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,.:;")
    return cleaned or fallback


def _is_prompt_moderation_error(provider_error: str) -> bool:
    """Return True when Vibes rejected the generation prompt under content/safety checks."""
    return bool(_MODERATION_ERR_RE.search(provider_error or ""))


def _extract_clean_retry_action(scene: dict, current_prompt: str) -> str:
    """Extract clean calm visual action prose without raw SCENE/CLIP LENGTH/MOUTH RULE boilerplate."""
    raw_action = (scene.get("action") or "").strip()
    if raw_action:
        raw_action = re.split(r"\bMOUTH\s*/\s*DIALOGUE\s+RULE\b", raw_action, maxsplit=1, flags=re.I)[0]
    if not raw_action:
        mp = str(scene.get("motion_prompt") or current_prompt or "")
        act_m = re.search(r"(?is)SCENE\s+ACTION\s*:?\s*(.+?)(?=\bMOUTH\s*/\s*DIALOGUE\s+RULE\b|\bCAMERA\s+MOVEMENT\b|\Z)", mp)
        raw_action = act_m.group(1) if act_m else re.sub(
            r"(?im)^(?:SCENE\s+\d+\b.*|CLIP\s+LENGTH\s*:.*|MOUTH\s*/\s*DIALOGUE\s+RULE\s*:.*)$", "", mp
        )
    return _sanitize_fallback_text(raw_action, strip_handles=True)


def _safe_retry_motion_prompt(scene: dict, current_prompt: str) -> str:
    """Build a concise policy-safe animation prompt matching winning Vibes prompts without header bloat or room hallucinations."""
    action = _extract_clean_retry_action(scene, current_prompt) or "subtle natural movement"
    camera = _sanitize_fallback_text(scene.get("camera") or "shot", strip_handles=True) or "shot"
    return (
        "2D flat cel-shaded cartoon illustration, 16:9. "
        f"Gently animate the attached starting image in one continuous {camera}: {action}. "
        "Preserve exact still scene setting, character appearance, clothing, and lighting. "
        "Subtle atmospheric motion only, calm expression, quiet silent scene."
    )


def _minimal_ambient_motion_prompt(scene: dict) -> str:
    """Second-stage ultra-benign ambient-motion fallback preserving directional camera motion without character/pose triggers."""
    camera = _ambient_camera_phrase(scene.get("camera") or "", fallback="shot")
    return (
        f"2D flat cel-shaded cartoon illustration. Gentle atmospheric lighting flicker "
        f"and subtle environmental breeze in a quiet continuous {camera}. Keep the still scene intact, smooth subtle motion."
    )


class _SpilloverScene(Exception):
    """Internal signal deferring one struggling scene to finish on the healthier peer Chrome account."""

    def __init__(self, scene: dict, origin_account: str, prompt: str, reason: str):
        super().__init__(reason)
        self.scene = scene
        self.origin_account = origin_account
        self.prompt = prompt
        self.reason = reason


_DEFAULT_WINNING_PROMPT_EXAMPLE = (
    "SCENE 01 — Lantern Glow\n"
    "CLIP LENGTH: 5 seconds\n"
    "SCENE ACTION: Soft warm lantern light flickers gently as @CHAR stands calmly in the quiet courtyard, "
    "subtle slow gaze shift and gentle breathing motion while night mist drifts slowly across the stone floor. "
    "All characters keep relaxed closed mouths in quiet silence.\n"
    "CAMERA MOVEMENT: Slow, steady dolly push-in."
)


def _approved_prompt_examples(plan: dict, compiled: dict | None, state: dict, exclude_scene: int, limit: int = 3) -> list[str]:
    """Return up to `limit` proven passing video prompts from selected/clean scenes (or canonical winning template)."""
    motions = (compiled or {}).get("motions") or {}
    with _STATE_LOCK:
        selections = dict(state.get("selections") or {})
        vibes_batches = deepcopy(state.get("vibes_batches") or {})
        muse_batches = deepcopy(state.get("muse_batches") or {})

    def _is_vibes_clean_pass(b_obj: object, *, require_unrejected: bool) -> bool:
        if not isinstance(b_obj, dict) or not b_obj.get("take_urls") or (b_obj.get("provider_error") or "").strip():
            return False
        if require_unrejected:
            rejected = b_obj.get("rejected_reviews") or {}
            if isinstance(rejected, dict) and len(rejected) >= len(b_obj.get("take_urls") or []):
                return False
        return True

    def _is_muse_clean_pass(b_obj: object) -> bool:
        return (
            isinstance(b_obj, dict)
            and b_obj.get("phase") in ("generated", "selected")
            and not (b_obj.get("error") or "").strip()
        )

    def _scene_has_failed_batch(scene_key: str) -> bool:
        v_batches = (vibes_batches.get(scene_key) or {}).get("batches") or {}
        for b_obj in v_batches.values():
            if not isinstance(b_obj, dict):
                continue
            if (b_obj.get("provider_error") or "").strip() or (b_obj.get("error") or "").strip():
                return True
            take_urls = b_obj.get("take_urls") or []
            rejected = b_obj.get("rejected_reviews") or {}
            if take_urls and isinstance(rejected, dict) and len(rejected) >= len(take_urls) and scene_key not in selections:
                return True
        m_batches = (muse_batches.get(scene_key) or {}).get("batches") or {}
        for b_obj in m_batches.values():
            if not isinstance(b_obj, dict):
                continue
            if (b_obj.get("error") or "").strip() or b_obj.get("phase") == "failed":
                return True
        return False

    def _winning_submitted(scene_key: str) -> str:
        batches = (vibes_batches.get(scene_key) or {}).get("batches") or {}
        is_selected = scene_key in selections
        for b_obj in reversed(list(batches.values())):
            if _is_vibes_clean_pass(b_obj, require_unrejected=not is_selected):
                sub = str(b_obj.get("submitted_prompt") or "").strip()
                if sub:
                    return sub
        m_node = muse_batches.get(scene_key) or {}
        m_batches = m_node.get("batches") or {}
        for b_obj in reversed(list(m_batches.values())):
            if _is_muse_clean_pass(b_obj):
                rewritten_multiline = str(m_node.get("last_rewritten_prompt") or "").strip()
                if rewritten_multiline:
                    return rewritten_multiline
                compiled_p = ((motions.get(scene_key) or {}).get("prompt") or "").strip()
                if compiled_p:
                    return compiled_p
                raw_mp = str(b_obj.get("prompt") or "").strip()
                stripped = re.sub(r"^Animate\s+this\s+still[^:]*:\s*", "", raw_mp, flags=re.I).strip()
                if stripped:
                    return stripped
        return ""

    examples: list[str] = []
    seen: set[int] = set()
    for k in sorted(selections.keys(), key=lambda x: int(x) if str(x).isdigit() else 9999):
        if not str(k).isdigit() or int(k) == exclude_scene:
            continue
        prompt_text = _winning_submitted(str(k)) or ((motions.get(str(k)) or {}).get("prompt") or "").strip()
        if prompt_text:
            examples.append(prompt_text)
            seen.add(int(k))
        if len(examples) >= limit:
            return examples
    batch_keys = sorted(
        {k for k in (*vibes_batches.keys(), *muse_batches.keys()) if str(k).isdigit()},
        key=lambda x: int(x),
    )
    for k in batch_keys:
        if int(k) == exclude_scene or int(k) in seen:
            continue
        sub = _winning_submitted(str(k))
        if sub:
            examples.append(sub)
            seen.add(int(k))
        if len(examples) >= limit:
            return examples
    for sc in (plan.get("scenes") or []):
        sn = int(sc["scene"])
        if sn == exclude_scene or sn in seen:
            continue
        if _scene_has_failed_batch(str(sn)):
            continue
        prompt_text = ((motions.get(str(sn)) or {}).get("prompt") or "").strip()
        if prompt_text:
            examples.append(prompt_text)
            seen.add(sn)
        if len(examples) >= limit:
            break
    if not examples:
        examples.append(_DEFAULT_WINNING_PROMPT_EXAMPLE)
    return examples


def _soft_approved_style_fallback(scene: dict) -> str:
    """Deterministic approved-style prompt rewrite using gentle calm motion and static shot framing."""
    raw_mp = str(scene.get("motion_prompt") or "")
    if re.match(r"^(?:#{1,4}\s*)?(?:\*\*)?SCENE\s+\d+\b", raw_mp, re.I):
        softer_action = _extract_clean_retry_action(scene, raw_mp)
    else:
        raw_action = _sanitize_vibes_motion_text(
            raw_mp or scene.get("action") or "",
            audio_mode=scene.get("audio_mode", "narration"),
        )
        softer_action = _sanitize_fallback_text(raw_action, strip_handles=True)
    camera = _ambient_camera_phrase(scene.get("camera") or "", fallback="Locked medium shot at eye level")
    camera_line = (
        f"CAMERA: {camera.rstrip('.')}."
        if re.search(r"\b(?:pan|tilt|zoom|dolly|push|pull|track|orbit|drift|move)\b", camera, re.I)
        else f"CAMERA: {camera.rstrip('.')}, gentle slow dolly motion."
    )
    if not softer_action:
        softer_action = "Subtle calm posture hold as warm lamp light glows gently across the room"
    effects = _sanitize_fallback_text(scene.get("effects") or "") or (
        "Natural fabric weight, subtle warm lamp flicker, and gentle dust drift in the light"
    )
    ending = _sanitize_fallback_text(scene.get("ending") or "")
    perf = (
        "Keep framing steady, native voice only for the active speaker while others stay silent."
        if scene.get("audio_mode", "narration") == "native"
        else "Keep framing steady and all characters' mouths calmly closed with no speech."
    )
    lines = [
        (
            "2D semi-realistic cel-shaded cartoon illustration, bold clean outlines, moody teal-amber lighting. "
            "Animate the attached still frame smoothly in one continuous 5-second shot, keeping exact characters, wardrobe, and room geometry."
        ),
        f"ACTION: {softer_action.rstrip('.')}.",
        camera_line,
    ]
    if ending and ending.casefold() != softer_action.casefold():
        lines.append(f"ENDING: {ending.rstrip('.')}.")
    lines.extend([
        f"PHYSICS & EFFECTS: {effects.rstrip('.')}.",
        f"PERFORMANCE RULE: {perf}",
    ])
    return "\n".join(lines)


def _rewrite_motion_prompt_from_approved(
    scene: dict,
    plan: dict,
    compiled: dict | None,
    state: dict,
    current_prompt: str,
    provider_error: str,
    *,
    llm_fn=None,
    allow_live_llm: bool = True,
) -> str:
    """Rewrite a failing scene's prompt using already-approved scenes' structure and tone as style examples."""
    approved = _approved_prompt_examples(plan, compiled, state, scene["scene"], limit=3)
    can_call_llm = llm_fn is not None or (allow_live_llm and bool((credentials() or {}).get("NVIDIA_API_KEY")))
    if can_call_llm and approved:
        try:
            from runtime import storyboard_builder

            examples_block = "\n---\n".join(approved)
            audio_mode = scene.get("audio_mode", "narration")
            mouth_rule = (
                "Keep all characters' mouths calmly closed with no speech."
                if audio_mode not in ("native",)
                else "Keep exact framing steady, preserve any spoken DIALOGUE (DEVANAGARI ONLY) line and native lip-sync only for the active speaker."
            )
            llm_prompt = (
                "Other scenes in this SAME video succeeded in Vibes on the first try with these EXACT approved prompts:\n"
                f"{examples_block}\n\n"
                f"Scene {scene['scene']} FAILED in Vibes.\n"
                f"Audio mode: {audio_mode}\n"
                f"Opening frame: {scene.get('opening', '')}\n"
                f"Original action: {scene.get('action', '')}\n"
                f"Original camera: {scene.get('camera', '')}\n"
                f"Original effects: {scene.get('effects', '')}\n"
                f"Failed prompt: {current_prompt}\n"
                f"Error: {provider_error or 'All takes rejected or submission failed'}\n\n"
                "Rewrite ONLY this scene's Vibes image-to-video motion prompt so it matches the EXACT 5-part format, clarity, "
                "calm filmability, and ~400-650 char length of the approved examples above "
                "(2D semi-realistic cel-shaded intro + ACTION: + CAMERA: + PHYSICS & EFFECTS: + PERFORMANCE RULE:). "
                "Replace heavy physical bends, trembling, creepy/violent verbs, sound-only cues, and @CHAR code tags "
                "with smooth gentle camera motion, calm posture or restrained movement, warm lamp flicker, and subtle breeze or dust drift "
                f"that cleanly animates the attached still image. {mouth_rule} Return plain positive prose only with no markdown headers and no negative restriction lists.\n"
                'Return ONLY strict JSON: {"prompt": str}'
            )
            raw = storyboard_builder._invoke_json(
                llm_prompt,
                system=(
                    "You rewrite single Vibes.ai image-to-video prompts so they match proven passing prompts "
                    "from the same storyboard. Output ONLY strict JSON with key 'prompt'."
                ),
                max_tokens=550,
                temperature=0.3,
                llm_fn=llm_fn,
            )
            candidate = str((raw or {}).get("prompt") or "").strip() if isinstance(raw, dict) else ""
            if candidate and 80 <= len(candidate) <= 950:
                cleaned_lines = []
                for ln in candidate.splitlines():
                    ln_s = ln.strip()
                    if not ln_s:
                        continue
                    ln_s = _apply_moderation_rewrites(re.sub(r"^#+\s*", "", ln_s))
                    cleaned_lines.append(ln_s)
                rewritten = "\n".join(cleaned_lines).strip()
                if audio_mode != "native" and "mouths calmly closed" not in rewritten.lower() and "closed mouths" not in rewritten.lower():
                    rewritten += "\nPERFORMANCE RULE: Keep framing steady and all characters' mouths calmly closed with no speech."
                diag_llm = diagnose_vibes_prompt(rewritten, audio_mode=audio_mode, apply_fix=True)
                if not diag_llm["ok"] and diag_llm["fixed_prompt"]:
                    rewritten = diag_llm["fixed_prompt"]
                if rewritten and rewritten != (current_prompt or "").strip():
                    return rewritten
        except Exception:
            pass
    fallback = _soft_approved_style_fallback(scene)
    if fallback != (current_prompt or "").strip():
        return fallback
    return _safe_retry_motion_prompt(scene, current_prompt)


def _camera_only_motion_prompt() -> str:
    """Third-stage minimal prompt omitting scene/style nouns when Vibes moderates earlier phrasings."""
    return "Slow smooth gentle camera push-in, calm natural lighting, smooth subtle motion."


def _normalize_chatgpt_moderation_rewrite(rewritten: str, *, scene: dict) -> str:
    """Clean ChatGPT rewrite prose using section + policy sanitizers without mangling plain safe prompts."""
    text = (rewritten or "").strip()
    if not text:
        return text
    mode = scene.get("audio_mode", "narration")
    if re.search(
        r"^(?:\*\*)?(?:SCENE\s+ACTION|MOUTH\s*/\s*DIALOGUE\s+RULE|CAMERA\s+MOVEMENT|CLIP\s+LENGTH)\s*:",
        text,
        re.I | re.M,
    ):
        text = sanitize_chatgpt_vibes_motion(text, mode)
    text = _apply_moderation_rewrites(text)
    if mode != "native":
        text = re.sub(r",?\s*(?:with\s+)?no\s+(?:lip\s+movements?|dialogue)\b[.,;]*", "", text, flags=re.I)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _next_retry_motion_prompt(scene: dict, current_prompt: str, batch: dict) -> str:
    """Escalate through softened, ambient, and camera-only prompts on moderation errors without oscillating."""
    if not _is_prompt_moderation_error(batch.get("provider_error", "")):
        return current_prompt
    camera_only = _camera_only_motion_prompt()
    ambient = _minimal_ambient_motion_prompt(scene)
    safe_prompt = _safe_retry_motion_prompt(scene, current_prompt)
    cur_norm = _norm_text(current_prompt)
    if cur_norm == _norm_text(camera_only):
        return camera_only
    if cur_norm == _norm_text(ambient):
        return camera_only
    if cur_norm == _norm_text(safe_prompt):
        return ambient
    return safe_prompt


def _is_broken_stub_motion_prompt(text: str) -> bool:
    """Detect truncated 1-word/header-only motion prompts (e.g. 'SCENE') before sending to Vibes."""
    compact = " ".join((text or "").split()).strip()
    if len(compact) < 25:
        return True
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) == 1 and len(compact) < 100:
        return bool(re.fullmatch(r"(?:#{1,4}\s*)?(?:\*\*)?SCENE(?:\s+\d+(?:\s*[—:\-–].*)?)?(?:\*\*)?", lines[0], re.I))
    return False


def _initial_scene_motion_prompt(scene: dict, compiled_prompt: str) -> str:
    """Normalize legacy bloated, broken-stub, or contradictory non-native prompts into clean Vibes prompts."""
    text = compiled_prompt or ""
    mode = scene.get("audio_mode", "narration")
    if _is_broken_stub_motion_prompt(text):
        return _soft_approved_style_fallback(scene)
    if "SOUND CUES:" in text or "CONTINUITY:" in text:
        return build_motion_prompt(scene, mode)
    cleaned_for_speech_check = re.sub(
        r"\b(?:(?:no|not|without|never|neither)\s+(?:(?:any|one|character|characters|person|people)\s+)?(?:speaking|speaks?|speak)|"
        r"(?:does|do)\s+not\s+speak)\b",
        "",
        text,
        flags=re.I,
    )
    if mode != "native" and re.search(
        r"\b(?:mouth\s+open(?:ing|s)?(?:\s+wide)?|opens?\s+(?:her|his|their)\s+mouth(?:\s+(?:wide|to\s+speak))?|speaks?|speaking)\b",
        cleaned_for_speech_check,
        re.I,
    ):
        return build_motion_prompt(scene, mode)
    return compiled_prompt


def _resume_scene_motion_prompt(scene: dict, batches_node: dict, compiled_prompt: str, repl_ids: list[str]) -> str:
    """Restore submitted prompt, peer-spillover rewrite, or escalate from the latest failed replacement batch."""
    base_prompt = _initial_scene_motion_prompt(scene, compiled_prompt)
    active_id = (batches_node or {}).get("active_batch_id")
    all_batches = (batches_node or {}).get("batches") or {}
    existing = all_batches.get(active_id) if active_id else None
    if existing and existing.get("submitted_prompt") and not _is_broken_stub_motion_prompt(existing["submitted_prompt"]):
        return existing["submitted_prompt"]
    if (batches_node or {}).get("spillover_prompt") and not _is_broken_stub_motion_prompt(batches_node["spillover_prompt"]):
        return batches_node["spillover_prompt"]
    for prev_id in reversed(repl_ids or []):
        prev = all_batches.get(prev_id)
        if prev and prev.get("submitted_prompt") and not _is_broken_stub_motion_prompt(prev["submitted_prompt"]):
            return _next_retry_motion_prompt(scene, prev["submitted_prompt"], prev)
        if prev and prev.get("provider_error"):
            return _next_retry_motion_prompt(scene, base_prompt, prev)
    return base_prompt


_TRANSIENT_VIBES_ERR_RE = re.compile(
    r"stream encountered an error|failed to fetch|temporarily unavailable|"
    r"internal server error|bad gateway|gateway timeout|econnreset|socket hang up|"
    r"something went wrong|all video generation submissions failed|"
    r"try again\s+later|server error|service unavailable|network error|"
    r"too many requests|please wait.*(?:before generating|a moment|try again)|rate limit|"
    r"try again in\b|\b429\b|concurrent.*limit|maximum.*generations|too many active|slow down|"
    r"reached your generation limit|generation limit|daily limit|credit limit|"
    r"out of credits|credits exhausted|limit reached|exceeded.*limit|plan limit|quota exceeded",
    re.I,
)
_TRANSIENT_COOLDOWN_VIBES_ERR_RE = re.compile(
    r"all\s+video\s+generation\s+submissions\s+failed|something\s+went\s+wrong|"
    r"stream\s+encountered\s+an\s+error|internal\s+server\s+error|"
    r"bad\s+gateway|gateway\s+timeout|temporarily\s+unavailable|service\s+unavailable|"
    r"failed\s+to\s+fetch",
    re.I,
)
_WRONG_START_FRAME_RE = re.compile(
    r"wrong\s+start\s+frame\s+source|does\s+not\s+match\s+uploaded|timed\s+out\s+waiting\s+to\s+attach",
    re.I,
)
_MAX_TRANSIENT_VIBES_RETRIES = 3
_MAX_RATE_LIMIT_VIBES_RETRIES = 15
_MAX_WRONG_FRAME_RETRIES = 6


def _is_vibes_generation_limit_error(batch: dict) -> bool:
    """Return True when Vibes failed due to an account generation-limit banner or error."""
    return bool(_GENERATION_LIMIT_VIBES_ERR_RE.search(batch.get("provider_error") or ""))


def _is_vibes_rate_limit_error(batch: dict) -> bool:
    """Return True when Vibes failed due to a rate-limit / too-many-requests / generation-limit throttle."""
    return bool(_RATE_LIMIT_VIBES_ERR_RE.search(batch.get("provider_error") or ""))


def _is_vibes_transient_cooldown_error(batch: dict) -> bool:
    """Return True when Vibes failed with a backend queue/server error needing progressive backoff."""
    return bool(not batch.get("take_urls") and _TRANSIENT_COOLDOWN_VIBES_ERR_RE.search(batch.get("provider_error") or ""))


def _is_prompt_moderation_only(batch: dict | None) -> bool:
    """Return True when Vibes failed strictly due to prompt/content moderation rather than throttling."""
    if not isinstance(batch, dict):
        return False
    return bool(
        _is_prompt_moderation_error(batch.get("provider_error") or "")
        and not _is_vibes_rate_limit_error(batch)
        and not _is_vibes_transient_cooldown_error(batch)
    )


def _is_wrong_start_frame_error(batch: dict) -> bool:
    """Return True when Vibes bound an unintended image/video frame instead of opening PNG."""
    return bool(not batch.get("take_urls") and _WRONG_START_FRAME_RE.search(batch.get("provider_error") or ""))


def _is_transient_vibes_error(batch: dict) -> bool:
    """Return True when Vibes failed due to a transient backend/stream error with no playable takes."""
    if batch.get("take_urls"):
        return False
    return bool(_TRANSIENT_VIBES_ERR_RE.search(batch.get("provider_error") or ""))


def _transient_cooldown_seconds(submit_gap_seconds: float, consecutive_hits: int = 1) -> float:
    """Progressive backoff on Vibes server/submission failures without harming fast unit tests."""
    gap = float(submit_gap_seconds)
    if gap < 5.0:
        return min(3.0, max(0.25, gap * 1.5))
    tier = max(0, int(consecutive_hits) - 1)
    schedule = (75.0, 150.0, 240.0, 360.0)
    return schedule[min(tier, len(schedule) - 1)]


def _second_failure_wait_seconds(submit_gap_seconds: float) -> float:
    """Wait 2 minutes (120s) after a second failure before recreating/retrying; scaled for fast tests (<5s)."""
    gap = float(submit_gap_seconds)
    if gap < 5.0:
        return min(1.5, max(0.15, gap * 1.5))
    return 120.0


def _generation_limit_confirm_wait_seconds(submit_gap_seconds: float) -> float:
    """Brief confirmation delay before rechecking a confirmed account generation-limit banner once."""
    gap = float(submit_gap_seconds)
    if gap < 5.0:
        return min(0.25, max(0.05, gap * 0.5))
    return 20.0


def _generation_limit_abort_error(
    path: Path,
    plan: dict,
    state: dict,
    worker_label: str,
    reason: str,
) -> RuntimeError:
    """Build an actionable generation-limit error preserving completed scene progress."""
    current_hash = c.plan_hash(plan)
    with _STATE_LOCK:
        completed_cnt = sum(
            1
            for sc in plan.get("scenes") or []
            if state.get("selections", {}).get(str(sc["scene"]), {}).get("plan_sha256") == current_hash
        )
    total_cnt = len(plan.get("scenes") or [])
    return RuntimeError(
        f"Vibes {worker_label} reached its generation limit ({reason or 'generation limit'}) after completing "
        f"{completed_cnt} / {total_cnt} scenes. Progress is saved in {path.parent.name} — resume once your Vibes "
        "limit resets or sign in with another Google account on .local/chrome-profile-2."
    )


def _clear_unsubmitted_new_batch(path: Path, state: dict, scene_num: int) -> None:
    """Remove empty 'new' batch markers created before _submit_vibes_batch exited on rate limiting."""
    with _STATE_LOCK:
        sc_node = (state.get("vibes_batches") or {}).get(str(scene_num)) or {}
        active_id = sc_node.get("active_batch_id")
        batches = sc_node.get("batches") or {}
        if active_id and active_id in batches:
            rec = batches[active_id]
            if rec.get("phase") == "new" and not rec.get("submitted_prompt") and not rec.get("provider_batch_id"):
                batches.pop(active_id, None)
                sc_node["active_batch_id"] = None
                _save_state(path, state)


def _record_replacement_and_clear(path: Path, state: dict, scene_num: int, batch_id: str) -> None:
    """Append failed batch_id to replacement_batches and clear active_batch_id for retry."""
    with _STATE_LOCK:
        repl = state.setdefault("replacement_batches", {}).setdefault(str(scene_num), [])
        if batch_id not in repl:
            repl.append(batch_id)
        state["vibes_batches"][str(scene_num)]["active_batch_id"] = None
        _save_state(path, state)


def _try_chatgpt_rewrite(
    prompt_text: str,
    chatgpt_rewrite_fn,
    *,
    winning_examples: list[str] | tuple[str, ...] | None = None,
    failure_reason: str = "",
    worker_label: str = "Vibes",
) -> str:
    """Invoke ChatGPT thread rewrite helper safely, returning non-empty changed prompt or empty string."""
    if chatgpt_rewrite_fn is None:
        return ""
    kwargs: dict[str, object] = {}
    try:
        params = inspect.signature(chatgpt_rewrite_fn).parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if winning_examples and (has_var_kw or "winning_examples" in params):
            kwargs["winning_examples"] = list(winning_examples)
        if failure_reason and (has_var_kw or "failure_reason" in params):
            kwargs["failure_reason"] = failure_reason
    except (TypeError, ValueError):
        pass
    try:
        rewritten = str(chatgpt_rewrite_fn(prompt_text, **kwargs) or "").strip()
    except Exception as exc:
        print(f"[{worker_label}] ChatGPT thread rewrite skipped ({exc}); using fallback rewrite.", flush=True)
        return ""
    if rewritten and rewritten != (prompt_text or "").strip():
        return rewritten
    return ""


class _ChatGPTRewriteBroker:
    """Coordinate same-thread ChatGPT prompt rewrites across concurrent Account 1 and Account 2 workers."""

    def __init__(self, project_path: Path, primary_profile: Path, *, timeout_seconds: int = 180, poll_seconds: float = 0.8):
        self._project_path = project_path
        self._primary_profile = primary_profile
        self._timeout_seconds = max(60, int(timeout_seconds))
        self._poll_seconds = max(0.3, min(1.5, float(poll_seconds)))
        self._cond = threading.Condition()
        self._primary_active = False
        self._draining = False
        self._primary_thread_id: int | None = None
        self._primary_context = None
        self._primary_page = None
        self._pending: list[tuple[str, dict, threading.Event]] = []

    def attach_primary(self, context, page) -> None:
        with self._cond:
            self._primary_active = True
            self._draining = False
            self._primary_thread_id = threading.get_ident()
            self._primary_context = context
            self._primary_page = page
            self._cond.notify_all()

    def _run_on_context(
        self,
        context,
        page,
        prompt_text: str,
        *,
        winning_examples: list[str] | tuple[str, ...] | None = None,
        failure_reason: str = "",
    ) -> str:
        from runtime import chatgpt_runner

        return chatgpt_runner.rewrite_prompt_in_thread(
            self._project_path,
            prompt_text,
            context=context,
            page=page,
            profile_dir=self._primary_profile,
            timeout_seconds=self._timeout_seconds,
            poll_seconds=self._poll_seconds,
            winning_examples=winning_examples,
            failure_reason=failure_reason,
        )

    def service_pending(self) -> None:
        with self._cond:
            if (
                not self._primary_active
                or self._primary_thread_id != threading.get_ident()
                or self._primary_context is None
                or not self._pending
            ):
                return
            jobs = list(self._pending)
            self._pending.clear()
            context = self._primary_context
            page = self._primary_page
        for prompt_text, result_box, done_ev in jobs:
            try:
                result_box["text"] = self._run_on_context(
                    context,
                    page,
                    prompt_text,
                    winning_examples=result_box.pop("_winning_examples", None),
                    failure_reason=str(result_box.pop("_failure_reason", "") or ""),
                )
            except Exception as exc:
                result_box["error"] = exc
            finally:
                with self._cond:
                    done_ev.set()
                    self._cond.notify_all()

    def drain_and_detach_before_close(self) -> None:
        self.service_pending()
        with self._cond:
            if self._primary_thread_id == threading.get_ident():
                self._primary_context = None
                self._primary_page = None
                self._draining = True
                self._cond.notify_all()

    def mark_primary_closed(self) -> None:
        with self._cond:
            self._primary_active = False
            self._draining = False
            self._primary_thread_id = None
            self._primary_context = None
            self._primary_page = None
            self._cond.notify_all()

    def rewrite(
        self,
        prompt_text: str,
        *,
        winning_examples: list[str] | tuple[str, ...] | None = None,
        failure_reason: str = "",
    ) -> str:
        from runtime import chatgpt_runner

        clean_examples = list(winning_examples or ())
        with self._cond:
            wait_deadline = time.monotonic() + float(self._timeout_seconds) + 30.0
            while self._draining:
                rem = wait_deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Timed out waiting for Account 1 browser shutdown before ChatGPT rewrite.")
                self._cond.wait(timeout=min(1.0, rem))

            if self._primary_active and self._primary_context is not None:
                if self._primary_thread_id == threading.get_ident():
                    context = self._primary_context
                    page = self._primary_page
                else:
                    result_box: dict = {
                        "_winning_examples": clean_examples,
                        "_failure_reason": failure_reason,
                    }
                    done_ev = threading.Event()
                    job = (prompt_text, result_box, done_ev)
                    self._pending.append(job)
                    self._cond.notify_all()
                    self._cond.wait_for(
                        lambda: done_ev.is_set() or (not self._primary_active and not self._draining),
                        timeout=float(self._timeout_seconds) + 30.0,
                    )
                    if done_ev.is_set():
                        if result_box.get("error") is not None:
                            raise result_box["error"]
                        return str(result_box.get("text") or "")
                    if job in self._pending:
                        self._pending.remove(job)
                    if not done_ev.is_set() and (self._primary_active or self._draining):
                        raise TimeoutError("Timed out waiting for Account 1 to service ChatGPT thread rewrite.")
                    context = None
                    page = None
            else:
                context = None
                page = None

        if context is not None:
            return self._run_on_context(
                context,
                page,
                prompt_text,
                winning_examples=clean_examples,
                failure_reason=failure_reason,
            )
        # Never open a nested sync_playwright() session on an active worker's thread (Account 2 already owns one).
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="cgpt-rewrite") as pool:
            return pool.submit(
                chatgpt_runner.rewrite_prompt_in_thread,
                self._project_path,
                prompt_text,
                profile_dir=self._primary_profile,
                timeout_seconds=self._timeout_seconds,
                poll_seconds=self._poll_seconds,
                winning_examples=clean_examples,
                failure_reason=failure_reason,
            ).result()


def _prepare_retry_or_raise(
    path: Path,
    state: dict,
    scene: dict,
    current_prompt: str,
    batch: dict,
    attempts_used: dict[int, int],
    max_replacements: int,
    *,
    plan: dict | None = None,
    compiled: dict | None = None,
    spillover_origin: str | None = None,
    allow_live_llm: bool = True,
    llm_rewrite_fn=None,
    chatgpt_rewrite_fn=None,
    worker_label: str = "Vibes",
) -> str:
    """Resolve failed Vibes batch via approved-style rewrite, peer-Chrome spillover, retry ladder, or actionable error."""
    n = scene["scene"]
    provider_err = (batch.get("provider_error") or "").strip()
    if (
        not batch.get("take_urls")
        and current_prompt == _camera_only_motion_prompt()
        and _is_prompt_moderation_error(provider_err)
    ):
        if spillover_origin is not None and plan is not None:
            _record_replacement_and_clear(path, state, n, batch["id"])
            rewritten = _rewrite_motion_prompt_from_approved(
                scene, plan, compiled, state, current_prompt, provider_err, llm_fn=llm_rewrite_fn, allow_live_llm=allow_live_llm
            )
            raise _SpilloverScene(scene, spillover_origin, rewritten, provider_err)
        raise RuntimeError(
            f"Scene {n}: Vibes rejected opening-{n:03} even with a neutral camera-only prompt ({provider_err}). "
            f"Regenerate opening-{n:03} in Flow (use less intense body-distortion or dissolving horror detail)."
        )

    if _is_wrong_start_frame_error(batch):
        with _STATE_LOCK:
            node = state.setdefault("vibes_batches", {}).setdefault(str(n), {})
            wf_used = int(node.get("wrong_frame_retry_count", 0))
            if wf_used < _MAX_WRONG_FRAME_RETRIES:
                node["wrong_frame_retry_count"] = wf_used + 1
                node["active_batch_id"] = None
                _save_state(path, state)
                return current_prompt
        if spillover_origin is not None and plan is not None:
            _record_replacement_and_clear(path, state, n, batch["id"])
            rewritten = _rewrite_motion_prompt_from_approved(
                scene, plan, compiled, state, current_prompt, provider_err, llm_fn=llm_rewrite_fn, allow_live_llm=allow_live_llm
            )
            raise _SpilloverScene(scene, spillover_origin, rewritten, provider_err)

    used = attempts_used.get(n, 0)
    is_rate_limit = _is_vibes_rate_limit_error(batch) and not batch.get("take_urls")
    is_transient = _is_vibes_transient_cooldown_error(batch)
    is_moderation = _is_prompt_moderation_error(provider_err)

    if plan is not None and compiled is not None:
        with _STATE_LOCK:
            node = state.setdefault("vibes_batches", {}).setdefault(str(n), {})
            rewrite_tried = bool(node.get("llm_rewrite_tried"))
            chatgpt_tries = int(node.get("chatgpt_rewrite_count", 0))
            transient_used_pre = int(node.get("transient_retry_count", 0))
        if spillover_origin is not None and is_rate_limit and not batch.get("take_urls"):
            _record_replacement_and_clear(path, state, n, batch["id"])
            if chatgpt_rewrite_fn is not None and llm_rewrite_fn is None and chatgpt_tries < 2:
                spill_prompt = current_prompt
            else:
                spill_prompt = _rewrite_motion_prompt_from_approved(
                    scene, plan, compiled, state, current_prompt, provider_err, llm_fn=llm_rewrite_fn, allow_live_llm=allow_live_llm
                )
            raise _SpilloverScene(scene, spillover_origin, spill_prompt, provider_err or "rate limit")
        should_skip_rewrite_for_throttle = bool(
            is_rate_limit
            and chatgpt_rewrite_fn is not None
            and llm_rewrite_fn is None
        )
        if not should_skip_rewrite_for_throttle and not rewrite_tried and current_prompt != _camera_only_motion_prompt() and (
            is_moderation or is_rate_limit or used < max_replacements or max_replacements > 0 or spillover_origin is not None
        ):
            rewritten = ""
            used_chatgpt_thread = False
            if chatgpt_rewrite_fn is not None and llm_rewrite_fn is None and chatgpt_tries < 2:
                winning_examples = _approved_prompt_examples(plan, compiled, state, n, limit=3)
                rewritten = _try_chatgpt_rewrite(
                    current_prompt,
                    chatgpt_rewrite_fn,
                    winning_examples=winning_examples,
                    failure_reason=provider_err,
                    worker_label=worker_label,
                )
                used_chatgpt_thread = bool(rewritten)
                if rewritten:
                    cleaned_cg = _normalize_chatgpt_moderation_rewrite(rewritten, scene=scene)
                    if cleaned_cg:
                        diag_cg = diagnose_vibes_prompt(
                            cleaned_cg,
                            audio_mode=scene.get("audio_mode", "narration"),
                            apply_fix=True,
                        )
                        if not diag_cg["ok"] and diag_cg["fixed_prompt"]:
                            cleaned_cg = diag_cg["fixed_prompt"]
                    if cleaned_cg and _norm_text(cleaned_cg) != _norm_text(current_prompt):
                        rewritten = cleaned_cg
                    else:
                        rewritten = ""
                        used_chatgpt_thread = False
            if not rewritten:
                rewritten = _rewrite_motion_prompt_from_approved(
                    scene, plan, compiled, state, current_prompt, provider_err, llm_fn=llm_rewrite_fn, allow_live_llm=allow_live_llm
                )
            with _STATE_LOCK:
                node = state.setdefault("vibes_batches", {}).setdefault(str(n), {})
                next_cg_tries = chatgpt_tries + (1 if used_chatgpt_thread else 0)
                if used_chatgpt_thread:
                    node["chatgpt_rewrite_count"] = next_cg_tries
                    node["second_failure_cooldown"] = bool(next_cg_tries >= 2)
                    # Allow up to 2 ChatGPT recreations (Attempt 1 immediate, Attempt 2 after 2-min wait) before locking fallback.
                    node["llm_rewrite_tried"] = bool(next_cg_tries >= 2)
                else:
                    node["second_failure_cooldown"] = bool(chatgpt_tries >= 1 or int(node.get("transient_retry_count", 0)) >= 1)
                    node["llm_rewrite_tried"] = True
                node["last_rewritten_prompt"] = rewritten
                if not is_rate_limit and not is_transient and used < max_replacements and (not used_chatgpt_thread or next_cg_tries >= 2):
                    attempts_used[n] = used + 1
                _record_replacement_and_clear(path, state, n, batch["id"])
            print(
                f"[{worker_label}] Scene {n} errored ({provider_err or 'rejected'}); "
                + (
                    f"asked ChatGPT thread to recreate prompt (try #{next_cg_tries}, {'after 2m cooldown' if node.get('second_failure_cooldown') else ('after server cooldown' if is_transient else 'immediate retry')})."
                    if used_chatgpt_thread
                    else "recreated prompt matching winning scenes for retry."
                ),
                flush=True,
            )
            return rewritten
        if spillover_origin is not None and rewrite_tried and not (
            is_moderation and not batch.get("take_urls") and current_prompt != _camera_only_motion_prompt()
        ):
            if chatgpt_rewrite_fn is not None and llm_rewrite_fn is None:
                _record_replacement_and_clear(path, state, n, batch["id"])
                spill_prompt = _camera_only_motion_prompt() if is_moderation else current_prompt
                raise _SpilloverScene(scene, spillover_origin, spill_prompt, provider_err or "all takes rejected")
            rewritten = _rewrite_motion_prompt_from_approved(
                scene, plan, compiled, state, current_prompt, provider_err, llm_fn=llm_rewrite_fn, allow_live_llm=allow_live_llm
            )
            _record_replacement_and_clear(path, state, n, batch["id"])
            raise _SpilloverScene(scene, spillover_origin, rewritten, provider_err or "all takes rejected")

    if is_rate_limit:
        with _STATE_LOCK:
            node = state.setdefault("vibes_batches", {}).setdefault(str(n), {})
            rl_used = int(node.get("rate_limit_retry_count", 0))
            if rl_used < _MAX_RATE_LIMIT_VIBES_RETRIES:
                node["rate_limit_retry_count"] = rl_used + 1
                node["active_batch_id"] = None
                _save_state(path, state)
                return current_prompt

    if _is_transient_vibes_error(batch) and (max_replacements > 0 or _is_vibes_rate_limit_error(batch)):
        with _STATE_LOCK:
            node = state.setdefault("vibes_batches", {}).setdefault(str(n), {})
            transient_used = int(node.get("transient_retry_count", 0))
            cg_done = int(node.get("chatgpt_rewrite_count", 0)) >= 2 or bool(node.get("llm_rewrite_tried"))
            transient_cap = (0 if spillover_origin is not None else 1) if cg_done else _MAX_TRANSIENT_VIBES_RETRIES
            if transient_used < transient_cap:
                node["transient_retry_count"] = transient_used + 1
                node["active_batch_id"] = None
                _save_state(path, state)
                return current_prompt

    if used < max_replacements:
        attempts_used[n] = used + 1
        _record_replacement_and_clear(path, state, n, batch["id"])
        return _next_retry_motion_prompt(scene, current_prompt, batch)
    if (
        max_replacements > 0
        and is_moderation
        and not batch.get("take_urls")
        and current_prompt != _camera_only_motion_prompt()
    ):
        with _STATE_LOCK:
            node = state.setdefault("vibes_batches", {}).setdefault(str(n), {})
            mod_used = int(node.get("moderation_retry_count", 0))
            if mod_used < 3:
                node["moderation_retry_count"] = mod_used + 1
                _record_replacement_and_clear(path, state, n, batch["id"])
                return _next_retry_motion_prompt(scene, current_prompt, batch)
    if spillover_origin is not None and plan is not None:
        _record_replacement_and_clear(path, state, n, batch["id"])
        rewritten = _rewrite_motion_prompt_from_approved(
            scene, plan, compiled, state, current_prompt, provider_err, llm_fn=llm_rewrite_fn, allow_live_llm=allow_live_llm
        )
        raise _SpilloverScene(scene, spillover_origin, rewritten, provider_err or "all takes rejected")
    raise RuntimeError(_format_rejection_error(n, max_replacements, batch))


def _format_rejection_error(scene_num: int, max_replacements: int, batch: dict) -> str:
    """Format an actionable RuntimeError explaining exhausted takes and any provider error."""
    base = f"Scene {scene_num}: all takes rejected across initial and {max_replacements} replacement batch(es)"
    provider_err = (batch.get("provider_error") or "").strip()
    if provider_err:
        hint = (
            " Regenerate this scene's opening still in Flow if Vibes keeps rejecting the image/prompt "
            "(all scenes require a 720p Vibes clip)."
            if _is_prompt_moderation_error(provider_err)
            else ""
        )
        return f"{base} (Vibes error: {provider_err}).{hint}"
    return f"{base}."


def _cached_vibes_batch_winner(
    path: Path,
    plan: dict,
    scene: dict,
    batch: dict,
    state: dict,
) -> tuple[int | None, str, str]:
    """Return (cached_winner_take_or_None, inputs_fp, current_hash) from matching prior reviews."""
    n = scene["scene"]
    current_hash = c.plan_hash(plan)
    with _STATE_LOCK:
        batch_id = batch["id"]
        take_urls = list(batch.get("take_urls") or [])
        inputs_fp = c.input_fingerprint(path, plan, state, n)
        existing_reviews = deepcopy(state.get("reviews", {}).get(str(n), {}).get(batch_id, {}))
    winner: int | None = None
    try:
        c.validate_vibes_batch_reviews(str(n), existing_reviews, current_hash, inputs_fp)
        expected_urls = [take_urls[idx - 1] if idx <= len(take_urls) else "" for idx in range(1, 5)]
        recorded_urls = [existing_reviews[str(idx)].get("url", "") for idx in range(1, 5)]
        if expected_urls == recorded_urls:
            winner = next(
                (idx for idx in range(1, len(take_urls) + 1) if existing_reviews[str(idx)]["verdict"] == "pass"),
                None,
            )
    except (ValueError, KeyError, TypeError):
        winner = None
    return winner, inputs_fp, current_hash


def _build_missing_take_reasons(batch: dict, take_urls: list[str], unavailable: dict[int, str]) -> dict[int, str]:
    """Populate unavailable reasons for any missing take slots (len(take_urls)+1 .. 4)."""
    with _STATE_LOCK:
        provider_err = (batch.get("provider_error") or "").strip()
        partial_or_complete = bool(batch.get("partial_timeout") or batch.get("api_complete"))
    if provider_err:
        missing_reason = f"Vibes error: {provider_err}"
    elif partial_or_complete:
        missing_reason = "Did not finish within the 5-minute batch window."
    else:
        missing_reason = "Not sampled after first completed take check."
    for missing_idx in range(len(take_urls) + 1, 5):
        unavailable.setdefault(missing_idx, missing_reason)
    return unavailable


def _missing_slot_observation(reason: str) -> dict:
    """Build a valid reject observation payload for an unavailable or unsampled take slot."""
    return {
        "verdict": "reject",
        "start": reason,
        "middle": reason,
        "end": reason,
        "motion": "No motion reviewed for this slot.",
        "speech": "Unavailable.",
        "continuity": reason,
    }


def _record_rejected_urls(batch: dict, reviewed_urls: list[str], raw_review: dict | None) -> None:
    """Cache take-level reject observations keyed by URL so prior failures aren't re-captured."""
    rejected = batch.setdefault("rejected_reviews", {})
    takes = (raw_review or {}).get("takes") or {}
    for local_idx, url in enumerate(reviewed_urls, 1):
        obs = takes.get(str(local_idx))
        if isinstance(obs, dict):
            row = {k: str(obs.get(k) or "Rejected in take review.") for k in ("start", "middle", "end", "motion", "speech", "continuity")}
            rejected[url] = {"verdict": "reject", **row}
        elif url not in rejected:
            rejected[url] = _missing_slot_observation("Rejected in earlier batch check.")


def _merge_vibes_batch_review(
    batch: dict,
    reviewed_urls: list[str],
    raw_review: dict | None,
) -> tuple[dict, int | None]:
    """Combine prior rejected URLs, newly reviewed URLs, and unsampled slots into a 4-slot review."""
    with _STATE_LOCK:
        take_urls = list(batch.get("take_urls") or [])
        rejected = dict(batch.get("rejected_reviews") or {})
        provider_err = (batch.get("provider_error") or "").strip()
        is_partial_or_done = bool(batch.get("partial_timeout") or batch.get("api_complete"))
    raw_takes = (raw_review or {}).get("takes") or {}
    newly_by_url: dict[str, dict] = {}
    for local_idx, url in enumerate(reviewed_urls, 1):
        obs = raw_takes.get(str(local_idx))
        if isinstance(obs, dict):
            newly_by_url[url] = obs

    selected_local = (raw_review or {}).get("selected_take")
    winner_url = None
    if isinstance(selected_local, int) and 1 <= selected_local <= len(reviewed_urls):
        candidate_url = reviewed_urls[selected_local - 1]
        if (newly_by_url.get(candidate_url) or {}).get("verdict") == "pass":
            winner_url = candidate_url

    if provider_err:
        empty_reason = f"Vibes error: {provider_err}"
    elif winner_url is not None:
        empty_reason = "Not sampled after an earlier take passed review."
    elif is_partial_or_done:
        empty_reason = "Did not finish within the 5-minute batch window."
    else:
        empty_reason = "Still rendering when reviewed; awaiting remaining takes."

    takes_out: dict[str, dict] = {}
    for slot in range(1, 5):
        if slot <= len(take_urls):
            url = take_urls[slot - 1]
            obs = rejected.get(url) or newly_by_url.get(url)
            takes_out[str(slot)] = obs if isinstance(obs, dict) else _missing_slot_observation(empty_reason)
        else:
            takes_out[str(slot)] = _missing_slot_observation(empty_reason)

    winner_slot = (take_urls.index(winner_url) + 1) if (winner_url and winner_url in take_urls) else None
    return {"takes": takes_out, "selected_take": winner_slot}, winner_slot


def _record_vibes_batch_review(
    path: Path,
    state: dict,
    scene: dict,
    batch: dict,
    review: dict,
    take_urls: list[str],
    inputs_fp: str,
    current_hash: str,
) -> int | None:
    """Persist all 4 take review slots into state.json and return winning take index (or None)."""
    n = scene["scene"]
    batch_id = batch["id"]
    with _STATE_LOCK:
        for idx in range(1, 5):
            obs = review["takes"][str(idx)]
            take_url = take_urls[idx - 1] if idx <= len(take_urls) else ""
            state.setdefault("reviews", {}).setdefault(str(n), {}).setdefault(batch_id, {})[str(idx)] = {
                "url": take_url,
                "verdict": obs["verdict"],
                "reviewed_by": "agent",
                "full_playback": bool(take_url),
                "observations": {
                    k: obs[k] for k in ("start", "middle", "end", "motion", "speech", "continuity")
                },
                "native_sync_verified": scene["audio_mode"] == "native",
                "speech_only_verified": scene["audio_mode"] == "native",
                "input_sha256": inputs_fp,
                "plan_sha256": current_hash,
                "at": c.now(),
            }
        _save_state(path, state)
    return review.get("selected_take")


def _resolve_take_mp4_to_dest(
    page,
    take_url: str,
    take_video_urls: dict,
    review_dir: Path,
    cand_idx: int,
    attempt_dest: Path,
    active_dl_dir: Path,
    *,
    page_getter=None,
) -> Path:
    """Reuse sampled cache MP4 or direct CDN URL when _download_selected_take is unmocked, else use browser download."""
    if _download_selected_take is _ORIG_DOWNLOAD_SELECTED_TAKE:
        cached = _cached_take_mp4_path(review_dir, take_url, cand_idx)
        if cached.is_file():
            try:
                _verify_valid_mp4(cached)
                attempt_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cached, attempt_dest)
                return _verify_valid_mp4(attempt_dest)
            except Exception:
                pass
        direct_url = (take_video_urls.get(take_url) or "").strip()
        if direct_url.startswith("http"):
            try:
                return _download_video_via_url(page, direct_url, attempt_dest)
            except Exception:
                pass
    target_page = page_getter() if page is None and callable(page_getter) else page
    return _download_selected_take(target_page, take_url, attempt_dest, active_dl_dir)


def _download_and_select_winner_resilient(
    page,
    path: Path,
    scene: dict,
    batch: dict,
    state: dict,
    active_dl_dir: Path,
    winner: int,
    take_urls: list[str],
    current_hash: str,
    *,
    pick_best: bool = False,
    page_getter=None,
) -> None:
    """Download the winning take (reusing sampled cache MP4 / direct videoUrl when valid) and record selection."""
    n = scene["scene"]
    batch_id = batch["id"]
    review_dir = path.parent / "review" / f"scene-{n:03}-{batch_id}"
    take_video_urls = batch.get("take_video_urls") or {}
    candidates = [winner]
    if pick_best and len(take_urls) > 1:
        remaining = [idx for idx in range(1, len(take_urls) + 1) if idx != winner]
        with _STATE_LOCK:
            batch_reviews = dict(state.get("reviews", {}).get(str(n), {}).get(batch_id, {}))
        obs_by_idx = {
            str(idx): {
                "verdict": (batch_reviews.get(str(idx)) or {}).get("verdict") or "reject",
                **((batch_reviews.get(str(idx)) or {}).get("observations") or {}),
            }
            for idx in remaining
        }
        ordered_rem = list(remaining)
        while ordered_rem:
            best_rem = vision_fallback._rank_best_take_number(ordered_rem, obs_by_idx)
            candidates.append(best_rem)
            ordered_rem.remove(best_rem)

    last_exc: Exception | None = None
    chosen = winner
    dl_dest: Path | None = None
    try:
        for cand_idx in candidates:
            if cand_idx < 1 or cand_idx > len(take_urls):
                continue
            attempt_dest = path.parent / "download-intents" / f"scene-{n:03}-{batch_id}-take-{cand_idx}.mp4"
            try:
                _resolve_take_mp4_to_dest(
                    page,
                    take_urls[cand_idx - 1],
                    take_video_urls,
                    review_dir,
                    cand_idx,
                    attempt_dest,
                    active_dl_dir,
                    page_getter=page_getter,
                )
                chosen = cand_idx
                dl_dest = attempt_dest
                break
            except Exception as exc:
                last_exc = exc
                if not pick_best:
                    raise
        if dl_dest is None:
            raise last_exc or RuntimeError(f"Scene {n}: Failed to download any generated take from batch {batch_id}.")

        with _STATE_LOCK:
            review_row = state.setdefault("reviews", {}).setdefault(str(n), {}).setdefault(batch_id, {}).setdefault(str(chosen), {})
            if pick_best and review_row and review_row.get("verdict") != "pass":
                review_row["verdict"] = "pass"
            item = c.import_file(path, dl_dest, "videos", f"scene-{n:03}-take-{chosen}")
            item.update(
                batch=batch_id,
                take=chosen,
                provider="vibes",
                source_url=take_urls[chosen - 1],
                review_sha256=c.plan_hash(state["reviews"][str(n)][batch_id][str(chosen)]),
                plan_sha256=current_hash,
            )
            state.setdefault("selections", {})[str(n)] = item
            _save_state(path, state)
    finally:
        _cleanup_cached_review_mp4s(review_dir)


def _download_and_select_winner(
    page,
    path: Path,
    scene: dict,
    batch: dict,
    state: dict,
    active_dl_dir: Path,
    winner: int,
    take_urls: list[str],
    current_hash: str,
) -> None:
    """Download the winning take's MP4 and record the verified selection in state.json."""
    _download_and_select_winner_resilient(
        page, path, scene, batch, state, active_dl_dir, winner, take_urls, current_hash, pick_best=False
    )


_ORIG_DOWNLOAD_AND_SELECT_WINNER = _download_and_select_winner


def _effective_batch_pick_best(
    pick_best: bool,
    sheets: dict,
    attempts_count: int,
    max_replacements: int,
) -> bool:
    """Only force best-take selection when comparing >=2 takes or after replacement budget is exhausted."""
    if not pick_best:
        return False
    return len(sheets) >= 2 or attempts_count >= max_replacements


def _review_and_download_batch(
    page,
    path: Path,
    plan: dict,
    scene: dict,
    batch: dict,
    state: dict,
    active_dl_dir: Path,
    vision_fn,
    *,
    allow_partial_wait: bool = False,
    wait_started: float | None = None,
    timeout_seconds: int = 300,
    pick_best: bool = False,
    max_replacements: int = 1,
) -> bool:
    """Capture sheets for unreviewed takes, run VLM review, record batch slots, and download winner."""
    n = scene["scene"]
    batch_id = batch["id"]
    take_urls = list(batch.get("take_urls") or [])
    winner, inputs_fp, current_hash = _cached_vibes_batch_winner(path, plan, scene, batch, state)
    prior_attempts = len((state.get("replacement_batches") or {}).get(str(n), []))
    use_pick_best = pick_best

    if winner is None:
        unreviewed_urls = _unreviewed_take_urls(batch)
        if unreviewed_urls:
            offset = len(batch.get("rejected_reviews") or {})
            if _capture_take_contact_sheets is _ORIG_CAPTURE_TAKE_CONTACT_SHEETS:
                sheets, unavailable = _capture_take_contact_sheets(
                    page, path.parent, n, batch_id, unreviewed_urls, file_index_offset=offset
                )
            else:
                sheets, unavailable = _capture_take_contact_sheets(page, path.parent, n, batch_id, unreviewed_urls)
            _build_missing_take_reasons(batch, unreviewed_urls, unavailable)
            use_pick_best = _effective_batch_pick_best(pick_best, sheets, prior_attempts, max_replacements)
            review_kwargs = {"vision_fn": vision_fn, **({"pick_best": True} if use_pick_best else {})}
            raw_review = vision_fallback.review_vibes_takes(scene, sheets, unavailable, **review_kwargs)
        else:
            raw_review = None
        merged_review, winner = _merge_vibes_batch_review(batch, unreviewed_urls, raw_review)
        if winner is None and allow_partial_wait and wait_started is not None and _can_wait_for_more_takes(
            batch, wait_started, timeout_seconds
        ):
            with _STATE_LOCK:
                _record_rejected_urls(batch, unreviewed_urls, raw_review)
                batch["phase"] = "submitted"
                _save_state(path, state)
            return False
        if winner is None:
            _record_rejected_urls(batch, unreviewed_urls, raw_review)
        batch["phase"] = "generated"
        winner = _record_vibes_batch_review(path, state, scene, batch, merged_review, take_urls, inputs_fp, current_hash)

    if winner is not None and 1 <= winner <= len(take_urls):
        if _download_and_select_winner is _ORIG_DOWNLOAD_AND_SELECT_WINNER and use_pick_best:
            _download_and_select_winner_resilient(
                page, path, scene, batch, state, active_dl_dir, winner, take_urls, current_hash, pick_best=True
            )
        else:
            _download_and_select_winner(
                page, path, scene, batch, state, active_dl_dir, winner, take_urls, current_hash
            )
        return True
    return False


_ORIG_REVIEW_AND_DOWNLOAD_BATCH = _review_and_download_batch


def _open_review_page(submit_page):
    """Create a dedicated browser tab for take sampling/downloads so submit_page stays on the Vibes composer."""
    ctx = getattr(submit_page, "context", None)
    new_page = getattr(ctx, "new_page", None) if ctx is not None else None
    if callable(new_page) and type(submit_page).__module__.startswith("playwright."):
        try:
            extra = new_page()
            if getattr(extra, "goto", None) is not None:
                return extra, True
            if getattr(extra, "close", None) is not None:
                extra.close()
        except Exception:
            pass
    return submit_page, False


_ORIG_OPEN_REVIEW_PAGE = _open_review_page


def _capture_and_review_background(
    scene_copy: dict,
    project_dir: Path,
    batch_id: str,
    unreviewed_urls: list[str],
    video_urls: dict[str, str],
    offset: int,
    attempts_count: int,
    max_replacements: int,
    pick_best: bool,
    vision_fn,
) -> dict:
    """Worker-thread helper: capture direct CDN MP4 sheets concurrently and run Vision review if all succeeded."""
    sheets, fallback = _capture_take_contact_sheets_direct(
        project_dir,
        scene_copy["scene"],
        batch_id,
        unreviewed_urls,
        video_urls,
        file_index_offset=offset,
    )
    if fallback:
        return {"sheets": sheets, "fallback": fallback, "use_pick_best": None, "raw_review": None}
    use_pick_best = _effective_batch_pick_best(pick_best, sheets, attempts_count, max_replacements)
    review_kwargs = {"vision_fn": vision_fn, **({"pick_best": True} if use_pick_best else {})}
    raw_review = vision_fallback.review_vibes_takes(scene_copy, sheets, {}, **review_kwargs)
    return {"sheets": sheets, "fallback": [], "use_pick_best": use_pick_best, "raw_review": raw_review}


def _rate_limit_cooldown_seconds(
    submit_gap_seconds: float,
    consecutive_hits: int = 1,
    *,
    generation_limit: bool = False,
) -> float:
    """Return cooldown backoff: fast for test gaps (<5s), progressive real backoff for live runs."""
    gap = float(submit_gap_seconds)
    if gap < 5.0:
        return min(75.0, max(0.5, gap * 2.5))
    tier = max(0, int(consecutive_hits) - 1)
    if generation_limit:
        schedule = (600.0, 1200.0, 1800.0)
    elif gap < 60.0:
        schedule = (120.0, 360.0, 600.0)
    else:
        schedule = (300.0, 360.0, 600.0)
    return schedule[min(tier, len(schedule) - 1)]


def _partition_scenes_for_dual_accounts(
    plan: dict,
    pending_scenes: list[dict],
    state: dict,
    secondary_pid: str | None,
) -> tuple[list[dict], list[dict]]:
    """Split pending scenes into two strictly non-overlapping halves (e.g. 1..60 vs 61..120).

    Existing submitted/generated batches stay pinned to their owning Vibes project URL so resumes
    never orphan or duplicate live jobs; all other scenes split deterministically at the plan midpoint.
    """
    all_scenes = plan.get("scenes") or []
    cutoff_idx = max(1, (len(all_scenes) + 1) // 2)
    cutoff_scene = all_scenes[cutoff_idx - 1]["scene"] if all_scenes else 0
    primary_scenes: list[dict] = []
    secondary_scenes: list[dict] = []
    primary_pinned: set[int] = set()
    secondary_pinned: set[int] = set()

    for scene in pending_scenes:
        n = scene["scene"]
        batches = state.get("vibes_batches", {}).get(str(n), {})
        active_id = batches.get("active_batch_id")
        existing = batches.get("batches", {}).get(active_id) if active_id else None
        if existing and existing.get("phase") == "prepared":
            raise RuntimeError(
                f"Previous Vibes run stopped at submission for scene {n} batch {active_id}. "
                "Inspect Vibes before clearing its marker; automatic retry could spend duplicate credits."
            )
        if existing and existing.get("phase") in ("submitted", "generated"):
            owner_pid = _extract_vibes_project_id(existing.get("url") or "")
            if secondary_pid and owner_pid == secondary_pid:
                secondary_scenes.append(scene)
                secondary_pinned.add(n)
            else:
                primary_scenes.append(scene)
                primary_pinned.add(n)
        elif n <= cutoff_scene:
            primary_scenes.append(scene)
        else:
            secondary_scenes.append(scene)

    # When resuming with one side empty (e.g., scenes 6..9 done and 1..5 pending), rebalance unpinned scenes so both Chromes run together.
    if not secondary_scenes and len(primary_scenes) >= 2:
        unpinned = [s for s in primary_scenes if s["scene"] not in primary_pinned]
        if len(unpinned) >= 2:
            move_count = len(unpinned) // 2
            moved = {s["scene"] for s in unpinned[-move_count:]}
            secondary_scenes = [s for s in primary_scenes if s["scene"] in moved]
            primary_scenes = [s for s in primary_scenes if s["scene"] not in moved]
    elif not primary_scenes and len(secondary_scenes) >= 2:
        unpinned = [s for s in secondary_scenes if s["scene"] not in secondary_pinned]
        if len(unpinned) >= 2:
            move_count = len(unpinned) // 2
            moved = {s["scene"] for s in unpinned[:move_count]}
            primary_scenes = [s for s in secondary_scenes if s["scene"] in moved]
            secondary_scenes = [s for s in secondary_scenes if s["scene"] not in moved]

    overlap = {s["scene"] for s in primary_scenes} & {s["scene"] for s in secondary_scenes}
    c.need(not overlap, f"Dual-account scene partitions overlap: {sorted(overlap)}")
    return primary_scenes, secondary_scenes


def _format_scene_range(scenes: list[dict]) -> str:
    """Return a concise readable summary of scene numbers owned by a worker."""
    nums = [s["scene"] for s in scenes]
    if not nums:
        return "none (0)"
    if len(nums) == 1:
        return f"scene {nums[0]} (1)"
    return f"scenes {nums[0]}..{nums[-1]} ({len(nums)})"


def _build_scene_request(path: Path, scene: dict, compiled: dict, state: dict) -> dict:
    """Build submission request dict (opening PNG + resumed motion prompt) for one scene."""
    n = scene["scene"]
    with _STATE_LOCK:
        opening_file = c.checked_file(path, state["assets"][f"opening-{n:03}"])
        batches = state.get("vibes_batches", {}).get(str(n), {})
        active_id = batches.get("active_batch_id")
        existing = (batches.get("batches") or {}).get(active_id) if active_id else None
        repl_ids = (state.get("replacement_batches") or {}).get(str(n), [])
        motion_prompt = _resume_scene_motion_prompt(scene, batches, compiled["motions"][str(n)]["prompt"], repl_ids)
        if not (existing and existing.get("phase") in ("prepared", "submitted", "generated")):
            if re.search(r"SCENE\s+ACTION|CLIP\s+LENGTH", motion_prompt, re.I):
                diag = diagnose_vibes_prompt(
                    motion_prompt,
                    audio_mode=scene.get("audio_mode", "narration"),
                    apply_fix=True,
                )
                if diag["changed"]:
                    motion_prompt = diag["fixed_prompt"]
    return {"scene": scene, "opening_file": opening_file, "motion_prompt": motion_prompt}


def _short_worker_tag(label: str) -> str:
    """Format compact worker identifier for live Telegram progress lines."""
    if "2" in (label or ""):
        return "A2"
    if "spill" in (label or "").casefold():
        return "Spill"
    return "A1"


def _format_active_scenes(entries: list[dict], *, limit: int = 3) -> str:
    """Summarize scene numbers currently executing in a pipelined worker."""
    nums = sorted({int(e["scene"]["scene"]) for e in entries if e.get("scene")})
    if not nums:
        return ""
    shown = ",".join(f"Sc{n}" for n in nums[:limit])
    return f"{shown}+{len(nums) - limit}" if len(nums) > limit else shown


def _retry_status_reason(batch: dict) -> str:
    """Summarize why a batch was requeued for compact Telegram status display."""
    err = batch.get("provider_error") or ""
    if _is_prompt_moderation_error(err):
        return "moderation"
    if _is_vibes_rate_limit_error(batch):
        return "rate limit"
    return "retry"


def _is_non_recoverable_worker_error(err: Exception) -> bool:
    """Return True for fatal auth, config, or user-stop errors that must not auto-retry."""
    msg = str(err).lower()
    return (
        isinstance(err, ValueError)
        or "requires login" in msg
        or "verify login" in msg
        or "needs sign-in" in msg
        or "stopped" in msg
        or "paused" in msg
        or "captcha" in msg
    )


def _run_pipelined_vibes(
    page,
    path: Path,
    plan: dict,
    pending_scenes: list[dict],
    compiled: dict,
    state: dict,
    vibes_project_url: str,
    active_dl_dir: Path,
    vision_fn,
    *,
    max_replacements: int,
    timeout_seconds: int,
    submit_gap_seconds: float,
    max_in_flight: int,
    poll_seconds: float,
    min_takes_to_review: int = 1,
    on_scene_selected=None,
    on_status_change=None,
    worker_label: str = "Account 1",
    initial_delay_seconds: float = 0.0,
    global_submit_gate: list | None = None,
    spillover_origin: str | None = None,
    spillover_items: list | None = None,
    account_stats: dict | None = None,
    account_gen_limited: dict[str, bool] | None = None,
    llm_rewrite_fn=None,
    chatgpt_rewrite_fn=None,
    fresh_retry_budget: bool = False,
    pick_best: bool = False,
) -> None:
    """Pipeline Vibes submissions and review the first finished take per batch without pausing composer submits."""
    project_base = _vibes_project_base(vibes_project_url or page.url)
    project_id = _extract_vibes_project_id(project_base)

    to_submit: list[dict] = []
    in_flight: list[dict] = []
    needs_capture: list[dict] = []
    needs_download: list[dict] = []
    in_review: dict = {}
    deferred_failures: list[tuple[int, str]] = []
    stats_key = spillover_origin or ("secondary" if "2" in worker_label else "primary")
    peer_key = "secondary" if stats_key == "primary" else "primary"

    def _peer_healthy() -> bool:
        return bool(
            spillover_origin is not None
            and spillover_items is not None
            and not (account_gen_limited or {}).get(peer_key)
        )

    def _effective_in_flight_limit() -> int:
        if float(submit_gap_seconds) >= 5.0:
            if consecutive_rl_hits >= 2 or consecutive_srv_hits >= 2:
                return 1
            if consecutive_rl_hits >= 1 or consecutive_srv_hits >= 1:
                return min(max_in_flight, 2)
        return max_in_flight

    def _emit_status(detail: str) -> None:
        if on_status_change is not None:
            on_status_change(detail)

    def _bump_stat(field: str) -> None:
        if account_stats is not None:
            with _PROGRESS_LOCK:
                entry = account_stats.setdefault(stats_key, {"errors": 0, "success": 0})
                entry[field] = int(entry.get(field, 0)) + 1

    def _mark_scene_selected() -> None:
        _bump_stat("success")
        active_lbl = _format_active_scenes(in_flight)
        _emit_status(f"{active_lbl} running" if active_lbl else "")
        if on_scene_selected is not None:
            on_scene_selected()

    def _enqueue_retry_or_defer(scene: dict, opening_file: Path, motion_prompt: str, batch: dict) -> bool:
        nonlocal needs_cooldown_reload
        _bump_stat("errors")
        try:
            next_prompt = _prepare_retry_or_raise(
                path,
                state,
                scene,
                motion_prompt,
                batch,
                attempts_used,
                max_replacements,
                plan=plan,
                compiled=compiled,
                spillover_origin=spillover_origin,
                allow_live_llm=float(submit_gap_seconds) >= 5.0,
                llm_rewrite_fn=llm_rewrite_fn,
                chatgpt_rewrite_fn=chatgpt_rewrite_fn,
                worker_label=worker_label,
            )
        except _SpilloverScene as sp:
            is_gen_limit = _is_vibes_generation_limit_error(batch) or bool(
                _GENERATION_LIMIT_VIBES_ERR_RE.search(sp.reason or "")
            )
            if spillover_items is not None:
                with _PROGRESS_LOCK:
                    spillover_items.append(sp)
                    flushed = []
                    if (is_gen_limit or consecutive_rl_hits >= 3) and _peer_healthy():
                        if account_gen_limited is not None:
                            account_gen_limited[stats_key] = True
                        flushed = list(to_submit)
                        to_submit.clear()
                        for rem_req in flushed:
                            spillover_items.append(
                                _SpilloverScene(
                                    rem_req["scene"],
                                    spillover_origin,
                                    rem_req["motion_prompt"],
                                    f"account-queue-transfer: {sp.reason or 'generation limit'}",
                                )
                            )
                if flushed:
                    needs_cooldown_reload = True
                    print(
                        f"[{worker_label}] Account generation limit hit on Scene {scene['scene']}; "
                        f"moved Scene {scene['scene']} + {len(flushed)} remaining queued scene(s) to peer Chrome.",
                        flush=True,
                    )
                    _emit_status(f"Sc{scene['scene']} queue transfer")
                    return False
            print(
                f"[{worker_label}] Deferring Scene {scene['scene']} to healthy peer Chrome after remaining scenes finish ({sp.reason}).",
                flush=True,
            )
            _emit_status(f"Sc{scene['scene']} spillover")
            return False
        except RuntimeError as exc:
            n = scene["scene"]
            deferred_failures.append((n, str(exc)))
            print(
                f"[{worker_label}] Scene {n} could not recover ({exc}); continuing remaining scenes...",
                flush=True,
            )
            _emit_status(f"Sc{n} failed")
            return False
        with _STATE_LOCK:
            sc_node = dict((state.get("vibes_batches") or {}).get(str(scene["scene"])) or {})
        is_second_wait = bool(sc_node.get("second_failure_cooldown"))
        is_rl = _is_vibes_rate_limit_error(batch) or _is_vibes_transient_cooldown_error(batch)
        is_prompt_mod = _is_prompt_moderation_only(batch)
        is_first_recreate = bool(not is_rl and not is_second_wait and int(sc_node.get("chatgpt_rewrite_count", 0)) == 1)
        prompt_retry_now = bool(is_prompt_mod or is_first_recreate)
        to_submit.insert(
            0,
            {
                "scene": scene,
                "opening_file": opening_file,
                "motion_prompt": next_prompt,
                "prompt_retry_now": prompt_retry_now,
            },
        )
        _emit_status(f"Sc{scene['scene']} retry ({_retry_status_reason(batch)})")
        return True

    with _STATE_LOCK:
        attempts_used: dict[int, int] = {
            scene["scene"]: (
                0 if fresh_retry_budget else len((state.get("replacement_batches") or {}).get(str(scene["scene"]), []))
            )
            for scene in pending_scenes
        }
    session_start = time.monotonic()

    for scene in pending_scenes:
        n = scene["scene"]
        req = _build_scene_request(path, scene, compiled, state)
        with _STATE_LOCK:
            batches = state.get("vibes_batches", {}).get(str(n), {})
            active_id = batches.get("active_batch_id")
            existing = batches.get("batches", {}).get(active_id) if active_id else None
        if existing and existing.get("phase") == "prepared":
            raise RuntimeError(
                f"Previous Vibes run stopped at submission for scene {n} batch {active_id}. "
                "Inspect Vibes before clearing its marker; automatic retry could spend duplicate credits."
            )
        if existing and existing.get("phase") in ("submitted", "generated"):
            in_flight.append(
                {
                    "scene": scene,
                    "opening_file": req["opening_file"],
                    "motion_prompt": req["motion_prompt"],
                    "batch": existing,
                    "wait_started": time.monotonic(),
                    "session_started": session_start,
                }
            )
        else:
            to_submit.append(req)

    submit_page = page
    if _open_review_page is not _ORIG_OPEN_REVIEW_PAGE:
        review_page, owns_review_page = _open_review_page(submit_page)
    else:
        review_page, owns_review_page = None, False

    def _ensure_review_page():
        nonlocal review_page, owns_review_page
        if review_page is None:
            review_page, owns_review_page = _open_review_page(submit_page)
        return review_page

    last_submit_mono = 0.0
    rate_limit_until = 0.0
    initial_ready_at = session_start + max(0.0, float(initial_delay_seconds))
    needs_cooldown_reload = False
    staged_req_key: tuple | None = None
    prestage_attempted_key: tuple | None = None
    consecutive_rl_hits = 0
    consecutive_srv_hits = 0
    consec_gen_limit_hits = 0
    gen_limit_abort_err: RuntimeError | None = None
    clean_successes_since_rl = 0
    submit_ui_retries: dict[int, int] = {}
    current_gap = float(submit_gap_seconds)
    executor = ThreadPoolExecutor(max_workers=3)
    completed_ok = False

    def _handle_worker_rate_limited(
        scene: dict,
        prompt_text: str,
        rl_err: _VibesRateLimited,
        *,
        from_prestage: bool = False,
        req_to_requeue: dict | None = None,
    ) -> None:
        nonlocal rate_limit_until, needs_cooldown_reload, consecutive_rl_hits, current_gap, consec_gen_limit_hits, gen_limit_abort_err
        _bump_stat("errors")
        is_gen_limit = bool(getattr(rl_err, "generation_limit", False))
        if is_gen_limit and account_gen_limited is not None:
            account_gen_limited[stats_key] = True
        if _peer_healthy():
            with _PROGRESS_LOCK:
                if from_prestage and to_submit and to_submit[0].get("scene", {}).get("scene") == scene.get("scene"):
                    to_submit.pop(0)
                spillover_items.append(
                    _SpilloverScene(scene, spillover_origin, prompt_text, str(rl_err) or "rate limit")
                )
                if is_gen_limit or consecutive_rl_hits >= 3:
                    remaining_items = list(to_submit)
                    to_submit.clear()
                    for rem_req in remaining_items:
                        spillover_items.append(
                            _SpilloverScene(
                                rem_req["scene"],
                                spillover_origin,
                                rem_req["motion_prompt"],
                                f"account-queue-transfer: {str(rl_err) or 'account rate/generation limit'}",
                            )
                        )
                else:
                    remaining_items = []
            if remaining_items or is_gen_limit:
                print(
                    f"[{worker_label}] Hit account {'generation' if is_gen_limit else 'rate'} limit; "
                    f"moving Scene {scene['scene']}"
                    + (f" + {len(remaining_items)} queued scene(s)" if remaining_items else "")
                    + " to peer Chrome.",
                    flush=True,
                )
            else:
                consecutive_rl_hits += 1
                if float(submit_gap_seconds) >= 5.0:
                    current_gap = min(95.0, max(current_gap, float(submit_gap_seconds)) + 15.0)
                    rate_limit_until = max(rate_limit_until, time.monotonic() + 15.0)
                print(
                    f"[{worker_label}] Moving Scene {scene['scene']} to healthy peer Chrome after rate limit.",
                    flush=True,
                )
            needs_cooldown_reload = True
            _emit_status(f"Sc{scene['scene']} spillover")
            if project_base:
                try:
                    submit_page.goto(project_base, wait_until="domcontentloaded")
                except Exception:
                    pass
            return

        if is_gen_limit:
            consec_gen_limit_hits += 1
            if consec_gen_limit_hits >= 2:
                to_submit.clear()
                gen_limit_abort_err = _generation_limit_abort_error(path, plan, state, worker_label, str(rl_err))
                _emit_status("generation limit")
                print(f"[{worker_label}] {gen_limit_abort_err}", flush=True)
                return
            if req_to_requeue is not None:
                req_to_requeue["prompt_retry_now"] = False
                to_submit.insert(0, req_to_requeue)
            confirm_wait = _generation_limit_confirm_wait_seconds(submit_gap_seconds)
            rate_limit_until = max(rate_limit_until, time.monotonic() + confirm_wait)
            needs_cooldown_reload = True
            _emit_status("limit recheck")
            if float(submit_gap_seconds) >= 5.0:
                print(
                    f"[{worker_label}] Vibes generation limit seen; waiting {int(confirm_wait)}s and reloading once to confirm...",
                    flush=True,
                )
            if project_base:
                try:
                    submit_page.goto(project_base, wait_until="domcontentloaded")
                except Exception:
                    pass
            return

        if req_to_requeue is not None:
            req_to_requeue["prompt_retry_now"] = False
            to_submit.insert(0, req_to_requeue)
        note_rate_limit(generation_limit=False)
        if project_base:
            try:
                submit_page.goto(project_base, wait_until="domcontentloaded")
            except Exception:
                pass

    def note_rate_limit(batch_obj: dict | None = None, *, generation_limit: bool = False, scene_num: int | None = None) -> None:
        nonlocal rate_limit_until, needs_cooldown_reload, consecutive_rl_hits, consecutive_srv_hits, consec_gen_limit_hits, clean_successes_since_rl, current_gap
        is_gen_limit = generation_limit or (batch_obj is not None and _is_vibes_generation_limit_error(batch_obj))
        if batch_obj is not None and not is_gen_limit and not _is_vibes_rate_limit_error(batch_obj):
            sc_node = {}
            if scene_num is not None:
                with _STATE_LOCK:
                    sc_node = dict((state.get("vibes_batches") or {}).get(str(scene_num)) or {})
            if sc_node.get("second_failure_cooldown"):
                cooldown = _second_failure_wait_seconds(submit_gap_seconds)
                rate_limit_until = max(rate_limit_until, time.monotonic() + cooldown)
                needs_cooldown_reload = True
                _emit_status(f"Sc{scene_num} 2m wait")
                if float(submit_gap_seconds) >= 5.0:
                    print(
                        f"[{worker_label}] Scene {scene_num} failed again; waiting {int(cooldown)}s (2 min) before retrying recreated prompt...",
                        flush=True,
                    )
                return
            if scene_num is not None and not _is_vibes_transient_cooldown_error(batch_obj) and int(sc_node.get("chatgpt_rewrite_count", 0)) == 1:
                return
            if _is_prompt_moderation_only(batch_obj):
                return
        clean_successes_since_rl = 0
        if is_gen_limit and not _peer_healthy():
            consec_gen_limit_hits += 1
            if consec_gen_limit_hits >= 2:
                to_submit.clear()
                reason_txt = str((batch_obj or {}).get("provider_error") or "generation limit")
                gen_limit_abort_err = _generation_limit_abort_error(path, plan, state, worker_label, reason_txt)
                _emit_status("generation limit")
                print(f"[{worker_label}] {gen_limit_abort_err}", flush=True)
                return
            confirm_wait = _generation_limit_confirm_wait_seconds(submit_gap_seconds)
            rate_limit_until = max(rate_limit_until, time.monotonic() + confirm_wait)
            needs_cooldown_reload = True
            _emit_status("limit recheck")
            if float(submit_gap_seconds) >= 5.0:
                print(
                    f"[{worker_label}] Vibes generation limit seen; waiting {int(confirm_wait)}s before rechecking once...",
                    flush=True,
                )
            return
        if batch_obj is None or _is_vibes_rate_limit_error(batch_obj) or (
            consecutive_rl_hits > 0 and _is_vibes_transient_cooldown_error(batch_obj)
        ):
            consecutive_rl_hits += 1
            cooldown = _rate_limit_cooldown_seconds(
                submit_gap_seconds,
                consecutive_rl_hits,
                generation_limit=is_gen_limit,
            )
            if float(submit_gap_seconds) >= 5.0:
                if is_gen_limit:
                    current_gap = min(100.0, max(current_gap, float(submit_gap_seconds)))
                else:
                    current_gap = min(95.0, max(current_gap, float(submit_gap_seconds)) + 20.0)
            rate_limit_until = max(rate_limit_until, time.monotonic() + cooldown)
            needs_cooldown_reload = True
            _emit_status("cooldown" if not is_gen_limit else "limit cooldown")
            if float(submit_gap_seconds) >= 5.0:
                kind = "generation limit" if is_gen_limit else "rate limit"
                print(
                    f"[{worker_label}] Vibes {kind} hit (#{consecutive_rl_hits}); "
                    f"cooling down {int(cooldown)}s (gap={current_gap:.0f}s)...",
                    flush=True,
                )
        elif _is_vibes_transient_cooldown_error(batch_obj):
            consecutive_srv_hits += 1
            cooldown = _transient_cooldown_seconds(submit_gap_seconds, consecutive_srv_hits)
            if float(submit_gap_seconds) >= 5.0:
                current_gap = min(95.0, max(current_gap, float(submit_gap_seconds)) + 15.0)
            rate_limit_until = max(rate_limit_until, time.monotonic() + cooldown)
            needs_cooldown_reload = True
            _emit_status("cooldown" if not is_gen_limit else "limit cooldown")
            if float(submit_gap_seconds) >= 5.0:
                print(
                    f"[{worker_label}] Vibes server submission error (#{consecutive_srv_hits}: {batch_obj.get('provider_error')}); "
                    f"cooling down {int(cooldown)}s (gap={current_gap:.0f}s)...",
                    flush=True,
                )
        elif _is_wrong_start_frame_error(batch_obj):
            needs_cooldown_reload = True
            if float(submit_gap_seconds) >= 5.0:
                rate_limit_until = max(rate_limit_until, time.monotonic() + 8.0)
                print(
                    f"[{worker_label}] Reloading Vibes composer to clear start-frame state before retry...",
                    flush=True,
                )

    def service_completed_reviews() -> bool:
        nonlocal needs_cooldown_reload
        done_futs = [fut for fut in list(in_review) if fut.done()]
        if not done_futs:
            return False
        for fut in done_futs:
            job = in_review.pop(fut)
            scene = job["scene"]
            batch = job["batch"]
            unreviewed_urls = job["unreviewed_urls"]
            try:
                res = fut.result()
            except Exception as rev_exc:
                _cleanup_cached_review_mp4s(path.parent / "review" / f"scene-{scene['scene']:03}-{batch['id']}")
                with _STATE_LOCK:
                    batch["provider_error"] = str(rev_exc)
                    batch["phase"] = "generated"
                    _save_state(path, state)
                if _enqueue_retry_or_defer(scene, job["opening_file"], job["motion_prompt"], batch):
                    note_rate_limit(batch, scene_num=scene["scene"])
                else:
                    needs_cooldown_reload = True
                continue
            if job.get("background_capture"):
                sheets = dict(res.get("sheets") or {})
                unavailable: dict[int, str] = {}
                fallback_items = res.get("fallback") or []
                if fallback_items:
                    offset = int(job.get("offset") or 0)
                    rpg = _ensure_review_page()
                    for idx, url in fallback_items:
                        sub_sheets, sub_unavail = _capture_take_contact_sheets(
                            rpg,
                            path.parent,
                            scene["scene"],
                            batch["id"],
                            [url],
                            between_takes_cb=maybe_submit_and_harvest,
                            file_index_offset=offset + idx - 1,
                        )
                        if 1 in sub_sheets:
                            sheets[idx] = sub_sheets[1]
                        elif 1 in sub_unavail:
                            unavailable[idx] = sub_unavail[1]
                    _build_missing_take_reasons(batch, unreviewed_urls, unavailable)
                    use_pick_best = _effective_batch_pick_best(
                        pick_best,
                        sheets,
                        attempts_used.get(scene["scene"], 0),
                        max_replacements,
                    )
                    review_kwargs = {"vision_fn": vision_fn, **({"pick_best": True} if use_pick_best else {})}
                    raw_review = vision_fallback.review_vibes_takes(
                        deepcopy(scene),
                        dict(sheets),
                        dict(unavailable),
                        **review_kwargs,
                    )
                else:
                    _build_missing_take_reasons(batch, unreviewed_urls, {})
                    raw_review = res.get("raw_review")
            else:
                raw_review = res
            take_urls = list(batch.get("take_urls") or [])
            merged_review, winner = _merge_vibes_batch_review(batch, unreviewed_urls, raw_review)
            if winner is not None and 1 <= winner <= len(take_urls):
                with _STATE_LOCK:
                    batch["phase"] = "generated"
                winner = _record_vibes_batch_review(
                    path, state, scene, batch, merged_review, take_urls, job["inputs_fp"], job["current_hash"]
                )
                needs_download.append(
                    {
                        "scene": scene,
                        "opening_file": job["opening_file"],
                        "motion_prompt": job["motion_prompt"],
                        "batch": batch,
                        "winner": winner,
                        "take_urls": take_urls,
                        "current_hash": job["current_hash"],
                    }
                )
            elif _can_wait_for_more_takes(batch, job["entry"]["wait_started"], timeout_seconds):
                with _STATE_LOCK:
                    _record_rejected_urls(batch, unreviewed_urls, raw_review)
                    batch["phase"] = "submitted"
                    _save_state(path, state)
                in_flight.append(job["entry"])
            else:
                _cleanup_cached_review_mp4s(path.parent / "review" / f"scene-{scene['scene']:03}-{batch['id']}")
                with _STATE_LOCK:
                    _record_rejected_urls(batch, unreviewed_urls, raw_review)
                    batch["phase"] = "generated"
                _record_vibes_batch_review(
                    path, state, scene, batch, merged_review, take_urls, job["inputs_fp"], job["current_hash"]
                )
                if _enqueue_retry_or_defer(scene, job["opening_file"], job["motion_prompt"], batch):
                    note_rate_limit(batch, scene_num=scene["scene"])
                else:
                    needs_cooldown_reload = True
        return True

    def maybe_prestage_next() -> bool:
        nonlocal staged_req_key, prestage_attempted_key, needs_cooldown_reload
        if (
            _submit_vibes_batch is not _ORIG_SUBMIT_VIBES_BATCH
            or float(submit_gap_seconds) < 5.0
            or not to_submit
            or len(in_flight) >= _effective_in_flight_limit()
            or needs_cooldown_reload
        ):
            return False
        next_req = to_submit[0]
        if next_req.get("prompt_retry_now") and (not rate_limit_until or time.monotonic() >= rate_limit_until):
            return False
        req_key = (next_req["scene"]["scene"], str(next_req["opening_file"]), next_req["motion_prompt"])
        if staged_req_key == req_key or prestage_attempted_key == req_key:
            return False
        now_mono = time.monotonic()
        rem_candidates: list[float] = []
        if initial_ready_at and now_mono < initial_ready_at and not next_req.get("prompt_retry_now"):
            rem_candidates.append(initial_ready_at - now_mono)
        if rate_limit_until and now_mono < rate_limit_until:
            rem_candidates.append(rate_limit_until - now_mono)
        if not next_req.get("prompt_retry_now") and last_submit_mono and (now_mono - last_submit_mono) < current_gap:
            rem_candidates.append(current_gap - (now_mono - last_submit_mono))
        if not next_req.get("prompt_retry_now") and global_submit_gate is not None and global_submit_gate[1]:
            rem_g = global_submit_gate[2] - (now_mono - global_submit_gate[1])
            if rem_g > 0:
                rem_candidates.append(rem_g)
        rem_wait = max(rem_candidates) if rem_candidates else 0.0
        if rem_wait < 3.0 or rem_wait > 55.0:
            return False
        if _page_closed(submit_page):
            raise RuntimeError(f"[{worker_label}] Automation browser closed while pre-staging Vibes composer.")
        prestage_attempted_key = req_key
        try:
            _, _, wrong_frame_err = _prepare_vibes_composer_inputs(
                submit_page,
                next_req["opening_file"],
                next_req["motion_prompt"],
                vibes_project_url=vibes_project_url,
                project_id=project_id,
            )
        except _VibesRateLimited as rl_err:
            staged_req_key = None
            _handle_worker_rate_limited(next_req["scene"], next_req["motion_prompt"], rl_err, from_prestage=True)
            return False
        except Exception:
            staged_req_key = None
            needs_cooldown_reload = True
            return False
        if wrong_frame_err:
            staged_req_key = None
            return False
        staged_req_key = req_key
        _emit_status(f"{_format_active_scenes(in_flight)} · Sc{next_req['scene']['scene']} staged")
        return True

    def maybe_submit_one() -> bool:
        nonlocal last_submit_mono, rate_limit_until, needs_cooldown_reload, staged_req_key, prestage_attempted_key, consecutive_rl_hits, current_gap
        if not to_submit or len(in_flight) >= _effective_in_flight_limit():
            return False
        prompt_retry_now = bool(to_submit[0].get("prompt_retry_now"))
        now_mono = time.monotonic()
        if initial_ready_at and now_mono < initial_ready_at and not prompt_retry_now:
            return False
        if rate_limit_until and now_mono < rate_limit_until:
            return False
        if not prompt_retry_now and last_submit_mono and (now_mono - last_submit_mono) < current_gap:
            return False
        gate_claimed = False
        if global_submit_gate is not None and not prompt_retry_now:
            gate_lock, last_global_mono, min_global_gap = global_submit_gate
            with gate_lock:
                now_g = time.monotonic()
                if last_global_mono and (now_g - last_global_mono) < min_global_gap:
                    return False
                global_submit_gate[1] = now_g + 120.0
                gate_claimed = True
        try:
            if _page_closed(submit_page):
                raise RuntimeError(f"[{worker_label}] Automation browser closed while spacing Vibes submissions.")
            if needs_cooldown_reload:
                needs_cooldown_reload = False
                staged_req_key = None
                prestage_attempted_key = None
                if project_base:
                    submit_page.goto(project_base, wait_until="domcontentloaded")
                    _wait_for_vibes_composer(submit_page, project_base=project_base, timeout_ms=45000)
            elif project_base and not _on_vibes_project_root(submit_page.url, project_base):
                staged_req_key = None
                prestage_attempted_key = None
                submit_page.goto(project_base, wait_until="domcontentloaded")
                _wait_for_vibes_composer(submit_page, project_base=project_base, timeout_ms=45000)

            req = to_submit.pop(0)
            scene = req["scene"]
            req_key = (scene["scene"], str(req["opening_file"]), req["motion_prompt"])
            is_prestaged = staged_req_key == req_key
            staged_req_key = None
            prestage_attempted_key = None
            try:
                if _submit_vibes_batch is _ORIG_SUBMIT_VIBES_BATCH:
                    batch = _submit_vibes_batch(
                        submit_page,
                        path,
                        scene["scene"],
                        req["opening_file"],
                        req["motion_prompt"],
                        state,
                        vibes_project_url=vibes_project_url,
                        project_id=project_id,
                        prepared_inputs=is_prestaged,
                    )
                else:
                    batch = _submit_vibes_batch(
                        submit_page,
                        path,
                        scene["scene"],
                        req["opening_file"],
                        req["motion_prompt"],
                        state,
                        vibes_project_url=vibes_project_url,
                        project_id=project_id,
                    )
            except _VibesRateLimited as rl_err:
                _clear_unsubmitted_new_batch(path, state, scene["scene"])
                _handle_worker_rate_limited(scene, req["motion_prompt"], rl_err, from_prestage=False, req_to_requeue=req)
                return False
            except Exception as sub_exc:
                with _STATE_LOCK:
                    sc_node = (state.get("vibes_batches") or {}).get(str(scene["scene"])) or {}
                    active_id = sc_node.get("active_batch_id")
                    cur_batch = (sc_node.get("batches") or {}).get(active_id or "") or {}
                    is_unsubmitted_new = cur_batch.get("phase", "new") == "new" and not cur_batch.get("provider_batch_id")
                can_retry_composer = (
                    _submit_vibes_batch is _ORIG_SUBMIT_VIBES_BATCH
                    and is_unsubmitted_new
                    and not _is_non_recoverable_worker_error(sub_exc)
                    and not _page_closed(submit_page)
                )
                if not can_retry_composer:
                    raise
                _clear_unsubmitted_new_batch(path, state, scene["scene"])
                _bump_stat("errors")
                ui_tries = submit_ui_retries.get(scene["scene"], 0) + 1
                submit_ui_retries[scene["scene"]] = ui_tries
                if ui_tries <= 2:
                    req["prompt_retry_now"] = False
                    to_submit.insert(0, req)
                    needs_cooldown_reload = True
                    rate_limit_until = max(
                        rate_limit_until,
                        time.monotonic() + (8.0 if float(submit_gap_seconds) >= 5.0 else 0.15),
                    )
                    _emit_status(f"Sc{scene['scene']} retry")
                    print(
                        f"[{worker_label}] Scene {scene['scene']} composer retry #{ui_tries} after UI error: {sub_exc}",
                        flush=True,
                    )
                    if project_base:
                        try:
                            submit_page.goto(project_base, wait_until="domcontentloaded")
                        except Exception:
                            pass
                    return False
                if spillover_origin is not None and spillover_items is not None:
                    with _PROGRESS_LOCK:
                        spillover_items.append(
                            _SpilloverScene(scene, spillover_origin, req["motion_prompt"], str(sub_exc) or "composer error")
                        )
                    print(
                        f"[{worker_label}] Moving Scene {scene['scene']} to healthy peer Chrome after repeated composer errors: {sub_exc}",
                        flush=True,
                    )
                    return False
                raise
            with _STATE_LOCK:
                recorded_click_mono = _LAST_SUBMIT_MONO_BY_BATCH.pop(id(batch), None)
            last_submit_mono = float(recorded_click_mono if recorded_click_mono is not None else time.monotonic())
            in_flight.append(
                {
                    "scene": scene,
                    "opening_file": req["opening_file"],
                    "motion_prompt": req["motion_prompt"],
                    "batch": batch,
                    "wait_started": time.monotonic(),
                    "session_started": session_start,
                }
            )
            _emit_status(f"{_format_active_scenes(in_flight)} running")
            return True
        finally:
            if gate_claimed and global_submit_gate is not None:
                with global_submit_gate[0]:
                    global_submit_gate[1] = time.monotonic()

    def sync_in_flight() -> bool:
        if not in_flight:
            return False
        if project_base and not _on_vibes_project_root(submit_page.url, project_base):
            submit_page.goto(project_base, wait_until="domcontentloaded")
            submit_page.wait_for_timeout(1500)
        finished = _sync_batch_takes(
            submit_page,
            path,
            state,
            in_flight,
            project_base,
            project_id,
            timeout_seconds=timeout_seconds,
            min_takes_to_review=min_takes_to_review,
            allow_prompt_disambiguation=True,
            disambiguation_page=review_page if owns_review_page else None,
        )
        for entry in finished:
            in_flight.remove(entry)
            scene = entry["scene"]
            batch = entry["batch"]
            if _review_and_download_batch is not _ORIG_REVIEW_AND_DOWNLOAD_BATCH:
                selected_ok = _review_and_download_batch(
                    _ensure_review_page(), path, plan, scene, batch, state, active_dl_dir, vision_fn
                )
                if not selected_ok:
                    if _enqueue_retry_or_defer(scene, entry["opening_file"], entry["motion_prompt"], batch):
                        note_rate_limit(batch, scene_num=scene["scene"])
                    else:
                        needs_cooldown_reload = True
                else:
                    _mark_scene_selected()
            else:
                take_urls = list(batch.get("take_urls") or [])
                winner, inputs_fp, current_hash = _cached_vibes_batch_winner(path, plan, scene, batch, state)
                if winner is not None and 1 <= winner <= len(take_urls):
                    with _STATE_LOCK:
                        batch["phase"] = "generated"
                        _save_state(path, state)
                    needs_download.append(
                        {
                            "scene": scene,
                            "opening_file": entry["opening_file"],
                            "motion_prompt": entry["motion_prompt"],
                            "batch": batch,
                            "winner": winner,
                            "take_urls": take_urls,
                            "current_hash": current_hash,
                        }
                    )
                else:
                    unreviewed_urls = _unreviewed_take_urls(batch)
                    if not unreviewed_urls and _can_wait_for_more_takes(batch, entry["wait_started"], timeout_seconds):
                        with _STATE_LOCK:
                            batch["phase"] = "submitted"
                            _save_state(path, state)
                        in_flight.append(entry)
                    elif not unreviewed_urls and not (take_urls and not (batch.get("rejected_reviews") or {})):
                        merged_review, _ = _merge_vibes_batch_review(batch, [], None)
                        with _STATE_LOCK:
                            batch["phase"] = "generated"
                        _record_vibes_batch_review(
                            path, state, scene, batch, merged_review, take_urls, inputs_fp, current_hash
                        )
                        if _enqueue_retry_or_defer(scene, entry["opening_file"], entry["motion_prompt"], batch):
                            note_rate_limit(batch, scene_num=scene["scene"])
                        else:
                            needs_cooldown_reload = True
                    else:
                        needs_capture.append(
                            {
                                **entry,
                                "take_urls": take_urls,
                                "unreviewed_urls": unreviewed_urls,
                                "inputs_fp": inputs_fp,
                                "current_hash": current_hash,
                            }
                        )
        return bool(finished)

    def maybe_submit_and_harvest() -> None:
        service_completed_reviews()
        if _review_and_download_batch is _ORIG_REVIEW_AND_DOWNLOAD_BATCH:
            sync_in_flight()
        maybe_submit_one()

    try:
        while to_submit or in_flight or needs_capture or in_review or needs_download:
            if _page_closed(submit_page):
                raise RuntimeError(f"[{worker_label}] Automation browser closed while running Vibes pipeline.")

            progressed = False
            if service_completed_reviews():
                progressed = True
            if maybe_submit_one():
                progressed = True
            if maybe_prestage_next():
                progressed = True
                if maybe_submit_one():
                    progressed = True

            if sync_in_flight():
                progressed = True
                # Refill any freed generation slot immediately before starting review/download work.
                if maybe_submit_one():
                    progressed = True
                if maybe_prestage_next():
                    progressed = True
                    if maybe_submit_one():
                        progressed = True

            if service_completed_reviews():
                progressed = True

            if needs_download:
                dl_job = needs_download.pop(0)
                try:
                    if _download_and_select_winner is _ORIG_DOWNLOAD_AND_SELECT_WINNER:
                        _download_and_select_winner_resilient(
                            review_page,
                            path,
                            dl_job["scene"],
                            dl_job["batch"],
                            state,
                            active_dl_dir,
                            dl_job["winner"],
                            dl_job["take_urls"],
                            dl_job["current_hash"],
                            pick_best=pick_best,
                            page_getter=_ensure_review_page,
                        )
                    else:
                        _download_and_select_winner(
                            _ensure_review_page(),
                            path,
                            dl_job["scene"],
                            dl_job["batch"],
                            state,
                            active_dl_dir,
                            dl_job["winner"],
                            dl_job["take_urls"],
                            dl_job["current_hash"],
                        )
                except Exception as dl_exc:
                    batch = dl_job["batch"]
                    with _STATE_LOCK:
                        batch["provider_error"] = str(dl_exc)
                        _save_state(path, state)
                    if _enqueue_retry_or_defer(
                        dl_job["scene"],
                        dl_job["opening_file"],
                        dl_job["motion_prompt"],
                        batch,
                    ):
                        needs_cooldown_reload = True
                    else:
                        needs_cooldown_reload = True
                    progressed = True
                    continue
                consecutive_rl_hits = 0
                consecutive_srv_hits = 0
                consec_gen_limit_hits = 0
                clean_successes_since_rl += 1
                if current_gap > float(submit_gap_seconds) and clean_successes_since_rl >= 3:
                    current_gap = max(float(submit_gap_seconds), current_gap - 10.0)
                    clean_successes_since_rl = 0
                    if float(submit_gap_seconds) >= 5.0:
                        print(
                            f"[{worker_label}] 3 clean scenes completed; easing submit gap back to {current_gap:.0f}s.",
                            flush=True,
                        )
                _mark_scene_selected()
                progressed = True
                continue

            if needs_capture:
                cap_job = needs_capture.pop(0)
                scene = cap_job["scene"]
                batch = cap_job["batch"]
                unreviewed_urls = cap_job["unreviewed_urls"]
                offset = len(batch.get("rejected_reviews") or {})
                video_urls = batch.get("take_video_urls") or {}
                can_direct_bg = (
                    bool(unreviewed_urls)
                    and _capture_take_contact_sheets is _ORIG_CAPTURE_TAKE_CONTACT_SHEETS
                    and bool(c.binary("ffmpeg"))
                    and all((video_urls.get(u) or "").strip().startswith("http") for u in unreviewed_urls)
                )
                if can_direct_bg:
                    fut = executor.submit(
                        _capture_and_review_background,
                        deepcopy(scene),
                        path.parent,
                        batch["id"],
                        list(unreviewed_urls),
                        dict(video_urls),
                        offset,
                        attempts_used.get(scene["scene"], 0),
                        max_replacements,
                        pick_best,
                        vision_fn,
                    )
                    in_review[fut] = {
                        "scene": scene,
                        "opening_file": cap_job["opening_file"],
                        "motion_prompt": cap_job["motion_prompt"],
                        "batch": batch,
                        "entry": {
                            k: cap_job[k]
                            for k in ("scene", "opening_file", "motion_prompt", "batch", "wait_started", "session_started")
                        },
                        "unreviewed_urls": unreviewed_urls,
                        "inputs_fp": cap_job["inputs_fp"],
                        "current_hash": cap_job["current_hash"],
                        "background_capture": True,
                        "offset": offset,
                    }
                    progressed = True
                    continue
                if unreviewed_urls:
                    rpg = _ensure_review_page()
                    if _capture_take_contact_sheets is _ORIG_CAPTURE_TAKE_CONTACT_SHEETS:
                        sheets, unavailable = _capture_take_contact_sheets(
                            rpg,
                            path.parent,
                            scene["scene"],
                            batch["id"],
                            unreviewed_urls,
                            between_takes_cb=maybe_submit_and_harvest,
                            file_index_offset=offset,
                        )
                    else:
                        sheets, unavailable = _capture_take_contact_sheets(
                            rpg, path.parent, scene["scene"], batch["id"], unreviewed_urls
                        )
                else:
                    sheets, unavailable = {}, {}
                _build_missing_take_reasons(batch, unreviewed_urls, unavailable)
                use_pick_best = _effective_batch_pick_best(
                    pick_best,
                    sheets,
                    attempts_used.get(scene["scene"], 0),
                    max_replacements,
                )
                review_kwargs = {"vision_fn": vision_fn, **({"pick_best": True} if use_pick_best else {})}
                fut = executor.submit(
                    vision_fallback.review_vibes_takes,
                    deepcopy(scene),
                    dict(sheets),
                    dict(unavailable),
                    **review_kwargs,
                )
                in_review[fut] = {
                    "scene": scene,
                    "opening_file": cap_job["opening_file"],
                    "motion_prompt": cap_job["motion_prompt"],
                    "batch": batch,
                    "entry": {
                        k: cap_job[k]
                        for k in ("scene", "opening_file", "motion_prompt", "batch", "wait_started", "session_started")
                    },
                    "unreviewed_urls": unreviewed_urls,
                    "inputs_fp": cap_job["inputs_fp"],
                    "current_hash": cap_job["current_hash"],
                }
                progressed = True
                continue

            if not progressed:
                _run_thread_tick()
                sleep_for = poll_seconds
                now_mono = time.monotonic()
                if to_submit and len(in_flight) < _effective_in_flight_limit():
                    head_prompt_retry = bool(to_submit[0].get("prompt_retry_now"))
                    if initial_ready_at and now_mono < initial_ready_at and not head_prompt_retry:
                        sleep_for = min(sleep_for, initial_ready_at - now_mono)
                    elif rate_limit_until and now_mono < rate_limit_until:
                        sleep_for = min(sleep_for, rate_limit_until - now_mono)
                    elif not head_prompt_retry and last_submit_mono:
                        remaining_gap = current_gap - (now_mono - last_submit_mono)
                        if remaining_gap > 0:
                            sleep_for = min(sleep_for, remaining_gap)
                    if not head_prompt_retry and global_submit_gate is not None and global_submit_gate[1]:
                        rem_g = global_submit_gate[2] - (now_mono - global_submit_gate[1])
                        if rem_g > 0:
                            sleep_for = min(sleep_for, rem_g)
                sleep_for = max(0.05, sleep_for)
                if in_review:
                    wait_futures(list(in_review.keys()), timeout=min(sleep_for, 0.5), return_when=FIRST_COMPLETED)
                else:
                    _sleep_with_page_check(
                        submit_page,
                        sleep_for,
                        f"[{worker_label}] Automation browser closed while running Vibes pipeline.",
                    )

        if gen_limit_abort_err is not None:
            raise gen_limit_abort_err
        if deferred_failures:
            raise RuntimeError(
                deferred_failures[0][1]
                if len(deferred_failures) == 1
                else "Multiple scenes failed in Vibes:\n" + "\n".join(msg for _, msg in deferred_failures)
            )
        completed_ok = True
    finally:
        executor.shutdown(wait=completed_ok, cancel_futures=not completed_ok)
        if owns_review_page and completed_ok and review_page is not None:
            try:
                if not review_page.is_closed():
                    review_page.close()
            except Exception:
                pass


def reset_vibes_state(
    project: str | Path,
    *,
    clear_selections: bool = False,
    close_browsers: bool = True,
    profile_dir: Path | str | None = None,
    secondary_profile_dir: Path | str | None | bool = None,
) -> dict:
    """Reset Vibes project URLs (and optionally prior video selections) while preserving Flow images and storyboard."""
    path, plan, state = c.project(project)
    require_active(path)
    with store.lock(path.parent):
        c.approved(plan, state)
        ctx_file = path.parent / "browser-context.json"
        ctx = c.read(ctx_file) if ctx_file.exists() else {}
        removed_urls = []
        for key in ("vibes_project_url", "vibes_project_id", "vibes_project_url_2", "vibes_project_id_2"):
            if key in ctx:
                if "url" in key and ctx[key]:
                    removed_urls.append(ctx[key])
                ctx.pop(key, None)
        if ctx_file.exists():
            store.save(ctx_file, ctx)

        if clear_selections:
            for top_key in ("vibes_batches", "replacement_batches", "reviews", "selections"):
                state[top_key] = {}
        else:
            current_hash = c.plan_hash(plan)
            selections = state.get("selections") or {}
            batches = state.get("vibes_batches") or {}
            repl = state.get("replacement_batches") or {}
            for sc in plan.get("scenes", []):
                sk = str(sc["scene"])
                sel = selections.get(sk) or {}
                if sel.get("plan_sha256") != current_hash:
                    batches.pop(sk, None)
                    repl.pop(sk, None)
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
    return {
        "project": str(path),
        "cleared_vibes_urls": removed_urls,
        "cleared_all_scenes": bool(clear_selections),
        "closed_profiles": closed_profiles,
    }


def run_vibes(
    project: str | Path,
    *,
    profile_dir: Path | str | None = None,
    secondary_profile_dir: Path | str | None | bool = None,
    download_dir: Path | str | None = None,
    vision_fn=vision_fallback.call_vision_json,
    timeout_seconds: int = 420,
    submit_gap_seconds: float = 30.0,
    max_in_flight: int = 4,
    poll_seconds: float = 2.0,
    min_takes_to_review: int = 1,
    fresh_vibes: bool = False,
    clear_selections: bool = False,
    llm_rewrite_fn=None,
    chatgpt_rewrite_fn=None,
    pick_best: bool | None = None,
) -> dict:
    """Animate scenes in Vibes with pipelined submissions, first-ready-take review, and optional dual Chrome accounts."""
    if fresh_vibes or clear_selections:
        reset_vibes_state(
            project,
            clear_selections=clear_selections,
            close_browsers=True,
            profile_dir=profile_dir,
            secondary_profile_dir=secondary_profile_dir,
        )
    path, plan, state = c.project(project)
    require_active(path)
    with store.lock(path.parent):
        c.approved(plan, state)
        gallery.require_continue(path, plan, state)
        compiled_file = path.parent / "visual-prompts.json"
        compiled_data = c.read(compiled_file) if compiled_file.exists() else {}
        if (
            fresh_vibes
            or not compiled_file.exists()
            or compiled_data.get("plan_sha256") != c.plan_hash(plan)
            or compiled_data.get("compiler_version") != COMPILER_VERSION
        ):
            compile_plan(path)
        compiled = c.read(compiled_file)

        current_hash = c.plan_hash(plan)
        pending_scenes = [
            s for s in plan["scenes"]
            if state.get("selections", {}).get(str(s["scene"]), {}).get("plan_sha256") != current_hash
        ]
        if not pending_scenes:
            return {"project": str(path), "selected_scenes": len(plan["scenes"]), "cached": True}

        context_file = path.parent / "browser-context.json"
        context_data = c.read(context_file) if context_file.exists() else {}
        max_replacements = int(credentials().get("MAX_REPLACEMENT_BATCHES", "1"))
        c.need(0 <= max_replacements <= 5, "MAX_REPLACEMENT_BATCHES must be 0-5")
        dl_dir = Path(download_dir or default_download_dir()).resolve()

        primary_resolved = Path(profile_dir or default_profile_dir()).expanduser().resolve()
        if secondary_profile_dir is False:
            secondary_profile = None
        elif isinstance(secondary_profile_dir, (str, Path)):
            cand = Path(secondary_profile_dir).expanduser().resolve()
            secondary_profile = cand if cand != primary_resolved else None
        else:
            secondary_profile = detect_secondary_profile(primary_resolved)

        use_dual_accounts = bool(
            secondary_profile is not None
            and len(pending_scenes) >= 2
            and max_in_flight >= 1
            and _configure_and_submit_batch is _ORIG_CONFIGURE_AND_SUBMIT_BATCH
        )

        with _STATE_LOCK:
            for top_key in ("vibes_batches", "replacement_batches", "reviews", "selections"):
                state.setdefault(top_key, {})

        live_progress_enabled = not str(context_data.get("vibes_project_url") or "").startswith(("http://127.0.0.1", "http://localhost"))
        vid_progress = notifications.LiveProgress(path, "videos", enabled=live_progress_enabled)
        worker_status: dict[str, str] = {}

        def _update_vibes_progress():
            with _PROGRESS_LOCK:
                with _STATE_LOCK:
                    done = sum(
                        1
                        for s in plan["scenes"]
                        if state.get("selections", {}).get(str(s["scene"]), {}).get("plan_sha256") == current_hash
                    )
                total = len(plan["scenes"])
                active = [f"{tag}: {detail}" for tag, detail in sorted(worker_status.items()) if detail]
                suffix = f" ({' | '.join(active)})" if active and done < total else ""
                vid_progress.update(f"Animating scenes: {done} / {total} ready{suffix}")

        def _set_worker_status(worker_label: str, detail: str = "") -> None:
            tag = _short_worker_tag(worker_label)
            with _PROGRESS_LOCK:
                if detail:
                    worker_status[tag] = detail
                else:
                    worker_status.pop(tag, None)
            _update_vibes_progress()

        _update_vibes_progress()

        is_live_vibes = open_session is _ORIG_OPEN_SESSION and float(submit_gap_seconds) >= 5.0
        effective_min_takes = 3 if (int(min_takes_to_review) == 1 and is_live_vibes) else int(min_takes_to_review)
        effective_pick_best = bool(pick_best) if pick_best is not None else is_live_vibes

        allow_live_chatgpt_rewrite = chatgpt_rewrite_fn is not None or (
            open_session is _ORIG_OPEN_SESSION and llm_rewrite_fn is None
        )
        chatgpt_broker = (
            _ChatGPTRewriteBroker(
                path,
                primary_resolved,
                timeout_seconds=max(90, min(240, int(timeout_seconds))),
                poll_seconds=min(1.0, max(0.3, float(poll_seconds))),
            )
            if (chatgpt_rewrite_fn is None and allow_live_chatgpt_rewrite)
            else None
        )
        effective_chatgpt_rewrite_fn = (
            chatgpt_rewrite_fn
            if chatgpt_rewrite_fn is not None
            else (chatgpt_broker.rewrite if chatgpt_broker is not None else None)
        )

        def _ensure_project_for_worker(page, url_key: str, id_key: str, profile_label: str) -> str:
            if _ensure_vibes_project is not _ORIG_ENSURE_VIBES_PROJECT:
                updated = _ensure_vibes_project(page, path, context_data)
            else:
                updated = _ensure_vibes_project(
                    page,
                    path,
                    dict(context_data),
                    url_key=url_key,
                    id_key=id_key,
                    profile_label=profile_label,
                )
            with _CONTEXT_LOCK:
                context_data.update(updated)
            return context_data[url_key]

        spillover_items: list[_SpilloverScene] = []
        account_stats: dict[str, dict[str, int]] = {
            "primary": {"errors": 0, "success": 0},
            "secondary": {"errors": 0, "success": 0},
        }
        account_gen_limited: dict[str, bool] = {"primary": False, "secondary": False}
        non_recoverable_workers: set[str] = set()
        allow_live_llm = float(submit_gap_seconds) >= 5.0

        def _bump_account_stat(account_key: str, field: str) -> None:
            with _PROGRESS_LOCK:
                entry = account_stats.setdefault(account_key, {"errors": 0, "success": 0})
                entry[field] = int(entry.get(field, 0)) + 1

        def _run_sequential_worker(
            page,
            active_dl_dir: Path,
            vibes_project_url: str,
            *,
            worker_scenes: list[dict] | None = None,
            worker_label: str = "Account 1",
            spillover_origin: str | None = None,
            fresh_retry_budget: bool = False,
        ) -> None:
            stats_key = spillover_origin or ("secondary" if "2" in worker_label else "primary")
            peer_key = "secondary" if stats_key == "primary" else "primary"
            scenes_to_run = worker_scenes if worker_scenes is not None else pending_scenes
            last_seq_submit = 0.0
            seq_rl_hits = 0
            seq_gen_limit_hits = 0
            skip_next_seq_gap = False
            seq_ui_tries: dict[int, int] = {}
            seq_attempts_used = {
                s["scene"]: (
                    0 if fresh_retry_budget else len((state.get("replacement_batches") or {}).get(str(s["scene"]), []))
                )
                for s in scenes_to_run
            }
            seq_deferred: list[tuple[int, str]] = []
            for seq_idx, scene in enumerate(scenes_to_run):
                n = scene["scene"]
                opening_file = c.checked_file(path, state["assets"][f"opening-{n:03}"])
                batches = state.get("vibes_batches", {}).get(str(n), {})
                repl_ids = (state.get("replacement_batches") or {}).get(str(n), [])
                motion_prompt = _resume_scene_motion_prompt(scene, batches, compiled["motions"][str(n)]["prompt"], repl_ids)
                batch_wait_started: dict[str, float] = {}

                while True:
                    if last_seq_submit and not skip_next_seq_gap:
                        remaining_gap = float(submit_gap_seconds) - (time.monotonic() - last_seq_submit)
                        if remaining_gap > 0:
                            _sleep_with_page_check(
                                page,
                                remaining_gap,
                                "Automation browser closed while spacing Vibes submissions.",
                                poll_step=0.3,
                            )
                    skip_next_seq_gap = False
                    if not _on_vibes_project_root(page.url, vibes_project_url):
                        page.goto(vibes_project_url, wait_until="domcontentloaded")
                    batches = state.get("vibes_batches", {}).get(str(n), {})
                    active_id = batches.get("active_batch_id") or ""
                    pre_phase = (batches.get("batches") or {}).get(active_id, {}).get("phase")
                    call_started = time.monotonic()
                    submit_kwargs = (
                        {"min_takes_to_review": effective_min_takes, "wait_started": batch_wait_started.get(active_id)}
                        if _configure_and_submit_batch is _ORIG_CONFIGURE_AND_SUBMIT_BATCH
                        else {}
                    )
                    try:
                        _set_worker_status(worker_label, f"Sc{n} running")
                        last_batch = _configure_and_submit_batch(
                            page, path, n, opening_file, motion_prompt, state, timeout_seconds=timeout_seconds, **submit_kwargs
                        )
                    except _VibesRateLimited as rl_err:
                        _clear_unsubmitted_new_batch(path, state, n)
                        _bump_account_stat(stats_key, "errors")
                        seq_rl_hits += 1
                        is_gen_limit = bool(getattr(rl_err, "generation_limit", False))
                        if is_gen_limit:
                            account_gen_limited[stats_key] = True
                        if spillover_origin is not None and not account_gen_limited.get(peer_key):
                            with _PROGRESS_LOCK:
                                spillover_items.append(
                                    _SpilloverScene(scene, spillover_origin, motion_prompt, str(rl_err) or "rate limit")
                                )
                                if is_gen_limit:
                                    for rem_sc in scenes_to_run[seq_idx + 1 :]:
                                        rn = rem_sc["scene"]
                                        rem_batches = state.get("vibes_batches", {}).get(str(rn), {})
                                        rem_repl = (state.get("replacement_batches") or {}).get(str(rn), [])
                                        rem_mp = _resume_scene_motion_prompt(
                                            rem_sc, rem_batches, compiled["motions"][str(rn)]["prompt"], rem_repl
                                        )
                                        spillover_items.append(
                                            _SpilloverScene(
                                                rem_sc,
                                                spillover_origin,
                                                rem_mp,
                                                f"account-queue-transfer: {str(rl_err) or 'generation limit'}",
                                            )
                                        )
                            print(
                                f"[{worker_label}] Moving Scene {n} to healthy peer Chrome after rate/generation limit.",
                                flush=True,
                            )
                            _set_worker_status(worker_label, f"Sc{n} spillover")
                            if is_gen_limit:
                                return
                            break
                        if is_gen_limit:
                            seq_gen_limit_hits += 1
                            if seq_gen_limit_hits >= 2:
                                raise _generation_limit_abort_error(path, plan, state, worker_label, str(rl_err))
                            cooldown = _generation_limit_confirm_wait_seconds(submit_gap_seconds)
                            _set_worker_status(worker_label, f"Sc{n} limit recheck")
                            _sleep_with_page_check(
                                page,
                                cooldown,
                                "Automation browser closed while rechecking Vibes generation limit.",
                            )
                        else:
                            cooldown = _rate_limit_cooldown_seconds(
                                submit_gap_seconds,
                                seq_rl_hits,
                                generation_limit=False,
                            )
                            _set_worker_status(worker_label, f"Sc{n} cooldown")
                            _sleep_with_page_check(
                                page,
                                cooldown,
                                "Automation browser closed while waiting out Vibes rate limit.",
                            )
                        if vibes_project_url:
                            page.goto(vibes_project_url, wait_until="domcontentloaded")
                        continue
                    except Exception as sub_exc:
                        with _STATE_LOCK:
                            sc_node = (state.get("vibes_batches") or {}).get(str(n)) or {}
                            cur_aid = sc_node.get("active_batch_id")
                            cur_batch = (sc_node.get("batches") or {}).get(cur_aid or "") or {}
                            is_unsubmitted_new = cur_batch.get("phase", "new") == "new" and not cur_batch.get("provider_batch_id")
                        can_retry_seq = (
                            _configure_and_submit_batch is _ORIG_CONFIGURE_AND_SUBMIT_BATCH
                            and is_unsubmitted_new
                            and not _is_non_recoverable_worker_error(sub_exc)
                            and not _page_closed(page)
                        )
                        if not can_retry_seq:
                            raise
                        _clear_unsubmitted_new_batch(path, state, n)
                        _bump_account_stat(stats_key, "errors")
                        ui_try = seq_ui_tries.get(n, 0) + 1
                        seq_ui_tries[n] = ui_try
                        if ui_try <= 2:
                            _sleep_with_page_check(
                                page,
                                8.0 if float(submit_gap_seconds) >= 5.0 else 0.15,
                                "Automation browser closed while retrying Vibes composer.",
                                poll_step=0.2,
                            )
                            if vibes_project_url:
                                page.goto(vibes_project_url, wait_until="domcontentloaded")
                            continue
                        if spillover_origin is not None and not account_gen_limited.get(peer_key):
                            with _PROGRESS_LOCK:
                                spillover_items.append(
                                    _SpilloverScene(scene, spillover_origin, motion_prompt, str(sub_exc) or "composer error")
                                )
                            print(
                                f"[{worker_label}] Moving Scene {n} to healthy peer Chrome after repeated composer errors: {sub_exc}",
                                flush=True,
                            )
                            _set_worker_status(worker_label, f"Sc{n} spillover")
                            break
                        raise
                    batch_wait_started.setdefault(last_batch["id"], call_started)
                    if pre_phase not in ("submitted", "generated"):
                        last_seq_submit = time.monotonic()
                    review_kwargs = (
                        {
                            "allow_partial_wait": True,
                            "wait_started": batch_wait_started[last_batch["id"]],
                            "timeout_seconds": timeout_seconds,
                            "max_replacements": max_replacements,
                            **({"pick_best": True} if effective_pick_best else {}),
                        }
                        if _review_and_download_batch is _ORIG_REVIEW_AND_DOWNLOAD_BATCH
                        else {}
                    )
                    if _review_and_download_batch(
                        page, path, plan, scene, last_batch, state, active_dl_dir, vision_fn, **review_kwargs
                    ):
                        seq_rl_hits = 0
                        seq_gen_limit_hits = 0
                        _bump_account_stat(stats_key, "success")
                        _set_worker_status(worker_label, "")
                        break
                    if _can_wait_for_more_takes(last_batch, batch_wait_started[last_batch["id"]], timeout_seconds):
                        continue
                    _bump_account_stat(stats_key, "errors")
                    try:
                        motion_prompt = _prepare_retry_or_raise(
                            path,
                            state,
                            scene,
                            motion_prompt,
                            last_batch,
                            seq_attempts_used,
                            max_replacements,
                            plan=plan,
                            compiled=compiled,
                            spillover_origin=spillover_origin,
                            allow_live_llm=allow_live_llm,
                            llm_rewrite_fn=llm_rewrite_fn,
                            chatgpt_rewrite_fn=effective_chatgpt_rewrite_fn,
                            worker_label=worker_label,
                        )
                    except _SpilloverScene as sp:
                        is_gen_lim = _is_vibes_generation_limit_error(last_batch) or bool(
                            _GENERATION_LIMIT_VIBES_ERR_RE.search(sp.reason or "")
                        )
                        if is_gen_lim:
                            account_gen_limited[stats_key] = True
                        with _PROGRESS_LOCK:
                            spillover_items.append(sp)
                            if is_gen_lim:
                                for rem_sc in scenes_to_run[seq_idx + 1 :]:
                                    rn = rem_sc["scene"]
                                    rem_batches = state.get("vibes_batches", {}).get(str(rn), {})
                                    rem_repl = (state.get("replacement_batches") or {}).get(str(rn), [])
                                    rem_mp = _resume_scene_motion_prompt(
                                        rem_sc, rem_batches, compiled["motions"][str(rn)]["prompt"], rem_repl
                                    )
                                    spillover_items.append(
                                        _SpilloverScene(
                                            rem_sc,
                                            spillover_origin,
                                            rem_mp,
                                            f"account-queue-transfer: {sp.reason or 'generation limit'}",
                                        )
                                    )
                        print(
                            f"[{worker_label}] Deferring Scene {n}"
                            + (f" + {len(scenes_to_run[seq_idx + 1:])} remaining scene(s)" if is_gen_lim else "")
                            + f" to healthy peer Chrome ({sp.reason}).",
                            flush=True,
                        )
                        _set_worker_status(worker_label, f"Sc{n} spillover")
                        if is_gen_lim:
                            return
                        break
                    except RuntimeError as exc:
                        if not (_is_prompt_moderation_error(last_batch.get("provider_error", "")) or max_replacements > 0):
                            raise
                        seq_deferred.append((n, str(exc)))
                        print(f"[{worker_label}] Scene {n} could not recover ({exc}); continuing remaining scenes...", flush=True)
                        _set_worker_status(worker_label, f"Sc{n} failed")
                        break
                    _set_worker_status(worker_label, f"Sc{n} retry ({_retry_status_reason(last_batch)})")
                    with _STATE_LOCK:
                        seq_sc_node = dict((state.get("vibes_batches") or {}).get(str(n)) or {})
                    if not _is_vibes_rate_limit_error(last_batch) and seq_sc_node.get("second_failure_cooldown"):
                        cooldown = _second_failure_wait_seconds(submit_gap_seconds)
                        _set_worker_status(worker_label, f"Sc{n} 2m wait")
                        _sleep_with_page_check(
                            page,
                            cooldown,
                            "Automation browser closed while waiting 2 minutes before Vibes prompt retry.",
                        )
                        if vibes_project_url:
                            page.goto(vibes_project_url, wait_until="domcontentloaded")
                        skip_next_seq_gap = True
                    elif (
                        _is_prompt_moderation_only(last_batch)
                        or (
                            not _is_vibes_rate_limit_error(last_batch)
                            and not _is_vibes_transient_cooldown_error(last_batch)
                            and int(seq_sc_node.get("chatgpt_rewrite_count", 0)) == 1
                        )
                    ):
                        skip_next_seq_gap = True
                    elif _is_vibes_rate_limit_error(last_batch):
                        seq_rl_hits += 1
                        if _is_vibes_generation_limit_error(last_batch):
                            seq_gen_limit_hits += 1
                            if seq_gen_limit_hits >= 2:
                                raise _generation_limit_abort_error(
                                    path,
                                    plan,
                                    state,
                                    worker_label,
                                    str(last_batch.get("provider_error") or "generation limit"),
                                )
                            cooldown = _generation_limit_confirm_wait_seconds(submit_gap_seconds)
                            _set_worker_status(worker_label, f"Sc{n} limit recheck")
                        else:
                            cooldown = _rate_limit_cooldown_seconds(
                                submit_gap_seconds,
                                seq_rl_hits,
                                generation_limit=False,
                            )
                        _sleep_with_page_check(
                            page,
                            cooldown,
                            "Automation browser closed while waiting out Vibes rate limit.",
                        )
                        if vibes_project_url:
                            page.goto(vibes_project_url, wait_until="domcontentloaded")
                    elif _is_vibes_transient_cooldown_error(last_batch) or _is_wrong_start_frame_error(last_batch):
                        seq_rl_hits += 1
                        cooldown = 8.0 if _is_wrong_start_frame_error(last_batch) else _transient_cooldown_seconds(submit_gap_seconds, seq_rl_hits)
                        _sleep_with_page_check(
                            page,
                            cooldown,
                            "Automation browser closed while cooling down Vibes submission.",
                        )
                        if vibes_project_url:
                            page.goto(vibes_project_url, wait_until="domcontentloaded")
            if seq_deferred:
                raise RuntimeError(
                    seq_deferred[0][1]
                    if len(seq_deferred) == 1
                    else "Multiple scenes failed in Vibes:\n" + "\n".join(msg for _, msg in seq_deferred)
                )

        def _execute_profile_session(
            *,
            worker_index: int = 0,
            worker_profile,
            worker_dl_dir: Path,
            url_key: str,
            id_key: str,
            profile_label: str,
            assigned_scenes: list[dict],
            worker_label: str,
            force_pipeline: bool = False,
            initial_delay_seconds: float = 0.0,
            global_submit_gate: list | None = None,
            spillover_origin: str | None = None,
            fresh_retry_budget: bool = False,
        ) -> None:
            if not assigned_scenes:
                return
            try:
                with open_session(worker_profile, headless=False, download_dir=worker_dl_dir) as (context, active_dl_dir):
                    page = select_page(context, ("vibes.ai",))
                    if worker_index == 0 and chatgpt_broker is not None:
                        chatgpt_broker.attach_primary(context, page)
                        _THREAD_TICK_STATE.tick_cb = chatgpt_broker.service_pending
                    try:
                        worker_url = _ensure_project_for_worker(page, url_key, id_key, profile_label)
                        if worker_index == 0 and str(worker_url or "").startswith(("http://127.0.0.1", "http://localhost")):
                            vid_progress.enabled = False
                        use_pipeline = (
                            force_pipeline
                            or (
                                len(assigned_scenes) > 1
                                and max_in_flight > 1
                                and _configure_and_submit_batch is _ORIG_CONFIGURE_AND_SUBMIT_BATCH
                            )
                        )
                        if use_pipeline:
                            _run_pipelined_vibes(
                                page,
                                path,
                                plan,
                                assigned_scenes,
                                compiled,
                                state,
                                worker_url,
                                active_dl_dir,
                                vision_fn,
                                max_replacements=max_replacements,
                                timeout_seconds=timeout_seconds,
                                submit_gap_seconds=submit_gap_seconds,
                                max_in_flight=max(1, max_in_flight),
                                poll_seconds=poll_seconds,
                                min_takes_to_review=effective_min_takes,
                                on_scene_selected=_update_vibes_progress,
                                on_status_change=lambda detail, lbl=worker_label: _set_worker_status(lbl, detail),
                                worker_label=worker_label,
                                initial_delay_seconds=initial_delay_seconds,
                                global_submit_gate=global_submit_gate,
                                spillover_origin=spillover_origin,
                                spillover_items=spillover_items,
                                account_stats=account_stats,
                                account_gen_limited=account_gen_limited,
                                llm_rewrite_fn=llm_rewrite_fn,
                                chatgpt_rewrite_fn=effective_chatgpt_rewrite_fn,
                                fresh_retry_budget=fresh_retry_budget,
                                pick_best=effective_pick_best,
                            )
                        else:
                            _run_sequential_worker(
                                page,
                                active_dl_dir,
                                worker_url,
                                worker_scenes=assigned_scenes,
                                worker_label=worker_label,
                                spillover_origin=spillover_origin,
                                fresh_retry_budget=fresh_retry_budget,
                            )
                    finally:
                        if worker_index == 0:
                            _THREAD_TICK_STATE.tick_cb = None
                            if chatgpt_broker is not None:
                                chatgpt_broker.drain_and_detach_before_close()
            finally:
                _set_worker_status(worker_label, "")
                if worker_index == 0 and chatgpt_broker is not None:
                    chatgpt_broker.mark_primary_closed()

        def _rewrite_for_spillover(scene_obj: dict, failed_prompt: str, reason_msg: str) -> str:
            sn = scene_obj["scene"]
            if str(reason_msg or "").startswith("account-queue-transfer:"):
                if re.search(r"SCENE\s+ACTION|CLIP\s+LENGTH", failed_prompt or "", re.I):
                    return diagnose_vibes_prompt(
                        failed_prompt,
                        audio_mode=scene_obj.get("audio_mode", "narration"),
                        apply_fix=True,
                    )["fixed_prompt"]
                return failed_prompt
            winning_examples = _approved_prompt_examples(plan, compiled, state, sn, limit=3)
            with _STATE_LOCK:
                node = state.setdefault("vibes_batches", {}).setdefault(str(sn), {})
                chatgpt_tries = int(node.get("chatgpt_rewrite_count", 0))
            if effective_chatgpt_rewrite_fn is not None and llm_rewrite_fn is None and chatgpt_tries < 2:
                rewritten_cg = _try_chatgpt_rewrite(
                    failed_prompt,
                    effective_chatgpt_rewrite_fn,
                    winning_examples=winning_examples,
                    failure_reason=reason_msg,
                    worker_label="Spillover",
                )
                if rewritten_cg:
                    if _is_prompt_moderation_error(reason_msg):
                        rewritten_cg = _normalize_chatgpt_moderation_rewrite(rewritten_cg, scene=scene_obj) or rewritten_cg
                    elif re.search(r"SCENE\s+ACTION|CLIP\s+LENGTH", rewritten_cg, re.I):
                        rewritten_cg = diagnose_vibes_prompt(
                            rewritten_cg,
                            audio_mode=scene_obj.get("audio_mode", "narration"),
                            apply_fix=True,
                        )["fixed_prompt"]
                    with _STATE_LOCK:
                        node = state.setdefault("vibes_batches", {}).setdefault(str(sn), {})
                        node["chatgpt_rewrite_count"] = chatgpt_tries + 1
                        node["llm_rewrite_tried"] = True
                        node["last_rewritten_prompt"] = rewritten_cg
                        _save_state(path, state)
                    return rewritten_cg
            rewritten = _rewrite_motion_prompt_from_approved(
                scene_obj,
                plan,
                compiled,
                state,
                failed_prompt,
                reason_msg,
                llm_fn=llm_rewrite_fn,
                allow_live_llm=allow_live_llm,
            )
            if _norm_text(rewritten) != _norm_text(failed_prompt):
                return rewritten
            return _soft_approved_style_fallback(scene_obj)

        secondary_dl_dir = dl_dir / "account-2"

        try:
            phase1_errors: list[Exception] = []
            worker_failures: dict[str, Exception] = {}
            dual_worker_specs: list[dict] = []
            if use_dual_accounts:
                secondary_dl_dir.mkdir(parents=True, exist_ok=True)
                secondary_pid = context_data.get("vibes_project_id_2")
                primary_scenes, secondary_scenes = _partition_scenes_for_dual_accounts(
                    plan, pending_scenes, state, secondary_pid
                )

                print(
                    f"Dual-account Vibes split active | Account 1 ({profile_dir or '.local/chrome-profile'}): "
                    f"{_format_scene_range(primary_scenes)} | Account 2 ({secondary_profile}): "
                    f"{_format_scene_range(secondary_scenes)} | gap={submit_gap_seconds:.0f}s/account, max_in_flight={max_in_flight}",
                    flush=True,
                )

                # Both browsers open and submit their first prompt together at t=0, then wait submit_gap_seconds independently.
                shared_gate = None

                worker_specs = []
                if primary_scenes:
                    worker_specs.append(
                        dict(
                            worker_index=0,
                            worker_profile=profile_dir,
                            worker_dl_dir=dl_dir,
                            url_key="vibes_project_url",
                            id_key="vibes_project_id",
                            profile_label=str(profile_dir or ".local/chrome-profile"),
                            assigned_scenes=primary_scenes,
                            worker_label="Account 1",
                            force_pipeline=True,
                            initial_delay_seconds=0.0,
                            global_submit_gate=shared_gate,
                            spillover_origin="primary",
                        )
                    )
                if secondary_scenes:
                    worker_specs.append(
                        dict(
                            worker_index=1,
                            worker_profile=secondary_profile,
                            worker_dl_dir=secondary_dl_dir,
                            url_key="vibes_project_url_2",
                            id_key="vibes_project_id_2",
                            profile_label=str(secondary_profile),
                            assigned_scenes=secondary_scenes,
                            worker_label="Account 2",
                            force_pipeline=True,
                            initial_delay_seconds=0.0,
                            global_submit_gate=shared_gate,
                            spillover_origin="secondary",
                        )
                    )
                dual_worker_specs = list(worker_specs)

                with ThreadPoolExecutor(max_workers=max(1, len(worker_specs))) as worker_pool:
                    fut_map = {
                        worker_pool.submit(_execute_profile_session, **spec): (
                            ("secondary" if spec["worker_index"] == 1 else "primary"),
                            spec["worker_label"],
                        )
                        for spec in worker_specs
                    }
                    for fut in as_completed(fut_map):
                        role_key, w_label = fut_map[fut]
                        try:
                            fut.result()
                        except Exception as exc:
                            print(f"[{w_label}] Worker failed: {exc}", flush=True)
                            worker_failures[role_key] = exc
                            if _is_non_recoverable_worker_error(exc):
                                non_recoverable_workers.add(role_key)
                            if _is_vibes_generation_limit_error({"provider_error": str(exc)}):
                                account_gen_limited[role_key] = True
                            phase1_errors.append(exc)
            else:
                single_origin = "primary" if secondary_profile is not None else None
                try:
                    _execute_profile_session(
                        worker_index=0,
                        worker_profile=profile_dir,
                        worker_dl_dir=dl_dir,
                        url_key="vibes_project_url",
                        id_key="vibes_project_id",
                        profile_label=str(profile_dir or ".local/chrome-profile"),
                        assigned_scenes=pending_scenes,
                        worker_label="Account 1",
                        force_pipeline=False,
                        spillover_origin=single_origin,
                    )
                except Exception as exc:
                    if _is_non_recoverable_worker_error(exc):
                        non_recoverable_workers.add("primary")
                    if _is_vibes_generation_limit_error({"provider_error": str(exc)}):
                        account_gen_limited["primary"] = True
                    if single_origin is not None and not _is_non_recoverable_worker_error(exc) and (
                        max_replacements > 0 or float(submit_gap_seconds) >= 5.0
                    ):
                        spilled_nums = {sp.scene["scene"] for sp in spillover_items}
                        for sc in pending_scenes:
                            sn = sc["scene"]
                            if state.get("selections", {}).get(str(sn), {}).get("plan_sha256") != current_hash and sn not in spilled_nums:
                                rewritten = _rewrite_motion_prompt_from_approved(
                                    sc,
                                    plan,
                                    compiled,
                                    state,
                                    compiled["motions"][str(sn)]["prompt"],
                                    str(exc),
                                    llm_fn=llm_rewrite_fn,
                                    allow_live_llm=allow_live_llm,
                                )
                                spillover_items.append(_SpilloverScene(sc, "primary", rewritten, str(exc)))
                        _bump_account_stat("primary", "errors")
                    else:
                        phase1_errors.append(exc)

            unroutable_spills: list[_SpilloverScene] = []
            max_spill_rounds = 2 if secondary_profile is not None else 0
            for spill_round in range(1, max_spill_rounds + 1):
                if not spillover_items:
                    break
                secondary_dl_dir.mkdir(parents=True, exist_ok=True)
                pending_spills = list(spillover_items)
                spillover_items.clear()
                unique_spills: list[_SpilloverScene] = []
                seen_spill_scenes: set[int] = set()
                for sp in pending_spills:
                    sn = sp.scene["scene"]
                    if sn in seen_spill_scenes:
                        continue
                    if state.get("selections", {}).get(str(sn), {}).get("plan_sha256") == current_hash:
                        continue
                    seen_spill_scenes.add(sn)
                    unique_spills.append(sp)

                if not unique_spills:
                    break

                routed_targets: dict[str, list[dict]] = {"primary": [], "secondary": []}
                for sp in unique_spills:
                    sn = sp.scene["scene"]
                    target_key = "secondary" if sp.origin_account == "primary" else "primary"
                    if target_key in non_recoverable_workers or account_gen_limited.get(target_key):
                        alt_key = "primary" if target_key == "secondary" else "secondary"
                        if alt_key not in non_recoverable_workers and not account_gen_limited.get(alt_key):
                            target_key = alt_key
                        else:
                            unroutable_spills.append(sp)
                            continue
                    fresh_prompt = _rewrite_for_spillover(sp.scene, sp.prompt, sp.reason)
                    with _STATE_LOCK:
                        node = state.setdefault("vibes_batches", {}).setdefault(str(sn), {})
                        node["active_batch_id"] = None
                        node["spillover_prompt"] = fresh_prompt
                        for counter in (
                            "transient_retry_count",
                            "rate_limit_retry_count",
                            "wrong_frame_retry_count",
                            "moderation_retry_count",
                        ):
                            node[counter] = 0
                        _save_state(path, state)
                    routed_targets[target_key].append(sp.scene)

                for target_key in ("secondary", "primary"):
                    target_scenes = routed_targets[target_key]
                    if not target_scenes:
                        continue
                    origin_key = "primary" if target_key == "secondary" else "secondary"
                    target_label = "Account 2" if target_key == "secondary" else "Account 1"
                    can_bounce_again = (
                        spill_round < max_spill_rounds
                        and origin_key not in non_recoverable_workers
                        and not account_gen_limited.get(origin_key)
                    )
                    next_spill_origin = target_key if can_bounce_again else None
                    print(
                        f"[Spillover] Moving {_format_scene_range(target_scenes)} "
                        f"to {target_label} ({account_stats[target_key]['errors']} error(s) vs "
                        f"{account_stats[origin_key]['errors']} on {origin_key}) using rewritten prompt...",
                        flush=True,
                    )
                    try:
                        if target_key == "secondary":
                            _execute_profile_session(
                                worker_index=1,
                                worker_profile=secondary_profile,
                                worker_dl_dir=secondary_dl_dir,
                                url_key="vibes_project_url_2",
                                id_key="vibes_project_id_2",
                                profile_label=str(secondary_profile),
                                assigned_scenes=target_scenes,
                                worker_label="Account 2",
                                force_pipeline=(
                                    len(target_scenes) > 1
                                    and max_in_flight > 1
                                    and _configure_and_submit_batch is _ORIG_CONFIGURE_AND_SUBMIT_BATCH
                                ),
                                spillover_origin=next_spill_origin,
                                fresh_retry_budget=True,
                            )
                        else:
                            _execute_profile_session(
                                worker_index=0,
                                worker_profile=profile_dir,
                                worker_dl_dir=dl_dir,
                                url_key="vibes_project_url",
                                id_key="vibes_project_id",
                                profile_label=str(profile_dir or ".local/chrome-profile"),
                                assigned_scenes=target_scenes,
                                worker_label="Account 1",
                                force_pipeline=(
                                    len(target_scenes) > 1
                                    and max_in_flight > 1
                                    and _configure_and_submit_batch is _ORIG_CONFIGURE_AND_SUBMIT_BATCH
                                ),
                                spillover_origin=next_spill_origin,
                                fresh_retry_budget=True,
                            )
                    except Exception as spill_exc:
                        if _is_non_recoverable_worker_error(spill_exc):
                            non_recoverable_workers.add(target_key)
                        if _is_vibes_generation_limit_error({"provider_error": str(spill_exc)}):
                            account_gen_limited[target_key] = True
                        phase1_errors.append(spill_exc)

            if unroutable_spills:
                completed_cnt = sum(
                    1
                    for sc in plan["scenes"]
                    if state.get("selections", {}).get(str(sc["scene"]), {}).get("plan_sha256") == current_hash
                )
                rem_nums = [sp.scene["scene"] for sp in unroutable_spills]
                if account_gen_limited.get("primary") and account_gen_limited.get("secondary"):
                    phase1_errors.append(
                        RuntimeError(
                            f"Both Chrome Vibes accounts reached their generation limit after completing {completed_cnt} / {len(plan['scenes'])} scenes "
                            f"(remaining scenes: {rem_nums}). Progress is saved — resume once limits reset or sign in with another Google account on .local/chrome-profile-2."
                        )
                    )
                else:
                    phase1_errors.append(
                        RuntimeError(
                            f"Scenes {rem_nums} could not complete on either Chrome account ({unroutable_spills[0].reason})."
                        )
                    )

            if len(worker_failures) == 1 and len(dual_worker_specs) == 2:
                failed_key, failed_exc = next(iter(worker_failures.items()))
                if not _is_non_recoverable_worker_error(failed_exc):
                    healthy_spec = next(
                        s for s in dual_worker_specs if ("secondary" if s["worker_index"] == 1 else "primary") != failed_key
                    )
                    recovered_scenes = [
                        sc for sc in pending_scenes
                        if state.get("selections", {}).get(str(sc["scene"]), {}).get("plan_sha256") != current_hash
                    ]
                    if recovered_scenes:
                        print(
                            f"[Recovery] {failed_key} exited early ({failed_exc}); continuing remaining "
                            f"{len(recovered_scenes)} scene(s) on {healthy_spec['worker_label']}...",
                            flush=True,
                        )
                        try:
                            _execute_profile_session(
                                worker_index=healthy_spec["worker_index"],
                                worker_profile=healthy_spec["worker_profile"],
                                worker_dl_dir=healthy_spec["worker_dl_dir"],
                                url_key=healthy_spec["url_key"],
                                id_key=healthy_spec["id_key"],
                                profile_label=healthy_spec["profile_label"],
                                assigned_scenes=recovered_scenes,
                                worker_label=healthy_spec["worker_label"],
                                force_pipeline=(
                                    len(recovered_scenes) > 1
                                    and max_in_flight > 1
                                    and _configure_and_submit_batch is _ORIG_CONFIGURE_AND_SUBMIT_BATCH
                                ),
                                spillover_origin=None,
                                fresh_retry_budget=True,
                            )
                            if all(
                                state.get("selections", {}).get(str(sc["scene"]), {}).get("plan_sha256") == current_hash
                                for sc in recovered_scenes
                            ):
                                phase1_errors = [e for e in phase1_errors if e is not failed_exc]
                        except Exception as rec_exc:
                            phase1_errors.append(rec_exc)

            if phase1_errors:
                if len(phase1_errors) == 1:
                    raise phase1_errors[0]
                raise RuntimeError("\n".join(str(e) for e in phase1_errors))
        except Exception as exc:
            if open_session is _ORIG_OPEN_SESSION and float(submit_gap_seconds) >= 5.0:
                try:
                    from runtime import intake_callbacks

                    intake_callbacks.send_vibes_reset_card(
                        path,
                        reason=f"Vibes stopped on an error ({str(exc)[:180]}).",
                    )
                except Exception:
                    pass
            raise

        c.touch_session("vibes", url=selectors.VIBES_URL)
        vid_progress.update("Videos ready.")

        result = {
            "project": str(path),
            "vibes_project_url": context_data.get("vibes_project_url"),
            "selected_scenes": len(plan["scenes"]),
        }
        if context_data.get("vibes_project_url_2"):
            result["vibes_project_url_2"] = context_data["vibes_project_url_2"]
            result["dual_accounts"] = bool(use_dual_accounts)
        return result
