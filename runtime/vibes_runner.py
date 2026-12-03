"""Deterministic pipelined Vibes animation runner with non-blocking review/download and 5-minute partial-batch tolerance."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import re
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
from runtime.visual_prompts import build_motion_prompt, compile_plan

_ORIG_OPEN_SESSION = open_session
_STATE_LOCK = threading.RLock()
_CONTEXT_LOCK = threading.RLock()
_PROGRESS_LOCK = threading.RLock()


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
    marker = "action after opening:"
    if marker in exp:
        tail = exp.split(marker, 1)[1][:140].strip()
        if len(tail) >= 24 and tail in cand:
            return True
    if len(cand) >= 420 and cand in exp:
        return True
    return False


def _ensure_vibes_project(
    page,
    path: Path,
    context_data: dict,
    *,
    url_key: str = "vibes_project_url",
    id_key: str = "vibes_project_id",
    profile_label: str = ".local/chrome-profile",
    timeout_ms: int = 600000,
) -> dict:
    """Open saved Vibes project, auto-SSO if session cookie exists, or click Create new and save URL."""
    try:
        page.bring_to_front()
    except Exception:
        pass
    target_url = context_data.get(url_key) or selectors.VIBES_URL
    expected_pid = _extract_vibes_project_id(target_url)
    base_origin = "/".join(target_url.split("/")[:3])
    if expected_pid:
        if _extract_vibes_project_id(page.url) != expected_pid:
            page.goto(target_url, wait_until="domcontentloaded")
    elif not page.url.startswith(base_origin):
        page.goto(target_url, wait_until="domcontentloaded")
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
                if context_data.get("vibes_project_url") and not _extract_vibes_project_id(page.url):
                    if page.url.startswith(base_origin) and login_btn.count() == 0:
                        page.goto(context_data["vibes_project_url"], wait_until="domcontentloaded")
                        page.wait_for_timeout(2000)
                continue
        except Exception:
            pass
        if not notified and (time.monotonic() - started) >= 8.0:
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
        merged.update(context_data)
        merged[id_key] = pid
        merged[url_key] = project_url
        context_data.clear()
        context_data.update(merged)
        store.save(ctx_file, context_data)
    _wait_for_vibes_composer(
        page,
        project_base=context_data[url_key],
        timeout_ms=min(45000, max(5000, timeout_ms)),
    )
    return context_data


_ORIG_ENSURE_VIBES_PROJECT = _ensure_vibes_project


def _wait_for_vibes_composer(
    page,
    *,
    project_base: str = "",
    timeout_ms: int = 45000,
    reload_after_ms: int = 20000,
    wait_interval_ms: int = 400,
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
            if login_loc.count() > 0 and login_loc.is_visible():
                if not notified and (time.monotonic() - started) >= 5.0:
                    notified = True
                    notify_owner_login(
                        "Vibes needs sign-in in the open automation Chrome window (.local/chrome-profile). Waiting for login..."
                    )
                if (time.monotonic() - last_login_click) >= 10.0:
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
        if login_loc.count() > 0 and login_loc.is_visible():
            raise RuntimeError(
                f"Vibes session requires sign-in at {page.url or project_base}. "
                "Sign in inside the open automation Chrome window (.local/chrome-profile)."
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

    new_alt_loc: tuple | None = None
    any_alt_loc: tuple | None = None
    fallback_loc: tuple | None = None
    for idx in range(count):
        thumb = imgs.nth(idx)
        try:
            if not thumb.is_visible():
                continue
            alt = (thumb.get_attribute("alt") or "").strip()
            src = (thumb.get_attribute("src") or "").strip()
            key = _media_url_key(src)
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
        except Exception:
            continue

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
                    page.wait_for_timeout(200)
                    before_srcs |= _picker_img_srcs(picker_dialog)
                    break
                page.wait_for_timeout(150)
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
                page.wait_for_timeout(200)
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
                if project_id and not new_img_keys and (time.monotonic() - last_api_poll) >= 1.0:
                    last_api_poll = time.monotonic()
                    latest_api = _fetch_project_batches(page, project_id)
                    all_matching_keys, new_img_keys, _, _ = _uploaded_image_catalog(
                        latest_api,
                        image_path.name,
                        exclude_batch_ids=before_img_batch_ids,
                    )
                if picker_dialog.count() > 0 and picker_dialog.is_visible() and not clicked_thumb:
                    allow_fallback = (
                        not has_library_tabs
                        and (not has_project_media or bool(before_srcs))
                        and elapsed_post_upload >= 35.0
                    )
                    prefer_new_for_alt = had_existing_same_alt and elapsed_post_upload < 6.0
                    if _select_uploaded_frame_thumbnail(
                        picker_dialog,
                        image_path.name,
                        before_srcs=before_srcs,
                        allow_fallback=allow_fallback,
                        expected_url_keys=new_img_keys,
                        prefer_new_for_alt=prefer_new_for_alt,
                        selected_out=selected_meta,
                    ):
                        clicked_thumb = True
                        page.wait_for_timeout(250)
                        continue
        except Exception:
            pass
        page.wait_for_timeout(300)
    raise RuntimeError(f"Timed out waiting to attach {image_path.name} via Add to video in Vibes.")


class _VibesRateLimited(RuntimeError):
    """Raised before Generate click when Vibes shows rate limiting or account generation limits."""

    def __init__(self, message: str, *, generation_limit: bool = False) -> None:
        super().__init__(message)
        self.generation_limit = generation_limit


_GENERATION_LIMIT_VIBES_ERR_RE = re.compile(
    r"reached your generation limit|generation limit|daily limit|quota exceeded",
    re.I,
)
_RATE_LIMIT_VIBES_ERR_RE = re.compile(
    r"too many requests|please wait.*(?:before generating|a moment|try again)|rate limit|"
    r"reached your generation limit|generation limit|daily limit|quota exceeded",
    re.I,
)


def _composer_generation_limit(page) -> bool:
    """Return True when Vibes composer displays an account generation-limit banner."""
    try:
        return bool(
            page.evaluate(
                "() => /reached your generation limit|generation limit|quota exceeded/i.test((document.body && document.body.innerText) || '')"
            )
        )
    except Exception:
        return False


def _composer_rate_limited(page) -> bool:
    """Return True when Vibes composer displays a Too many requests / wait / generation-limit banner."""
    try:
        return bool(
            page.evaluate(
                "() => /too many requests|please wait before generating again|please wait a moment|reached your generation limit|generation limit|quota exceeded/i.test((document.body && document.body.innerText) || '')"
            )
        )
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


def _wait_for_generate_enabled(page, *, timeout_ms: int = 15000):
    """Return Generate button after waiting up to timeout_ms for it to become enabled."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        btn = find_first(page, selectors.VIBES["generate"], timeout_ms=3000)
        if btn.is_enabled():
            return btn
        _raise_if_composer_limited(page, "while waiting for Generate")
        page.wait_for_timeout(200)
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
) -> dict:
    """Configure 720p + Start frame upload + motion prompt and click Generate once for scene_num."""
    _, batch = _ensure_batch_record(path, scene_num, state)
    if batch.get("phase") != "new":
        return batch

    project_base = _vibes_project_base(vibes_project_url or page.url)
    if project_base and not _on_vibes_project_root(page.url, project_base):
        page.goto(project_base, wait_until="domcontentloaded")
        page.wait_for_timeout(1500)

    pid = project_id or _extract_vibes_project_id(page.url or project_base)

    # 1. Wait for hydrated Vibes composer, clear any stray backdrop, then open Advanced -> 720p.
    _wait_for_vibes_composer(page, project_base=project_base, timeout_ms=45000)
    _raise_if_composer_limited(page, "before upload")
    _dismiss_vibes_backdrop(page)
    click_control(page, "Advanced", selectors.VIBES["advanced"], timeout_ms=15000)
    click_control(page, "720p", selectors.VIBES["resolution_720p"], timeout_ms=10000)
    _dismiss_vibes_backdrop(page)

    # 2. Start, end frame -> clear any persistent prior frame, then upload opening PNG (End frame cleared unless supplied)
    _attach_vibes_frame(
        page,
        "Add start frame",
        selectors.VIBES["add_start_frame"],
        opening_file,
        remove_selectors=selectors.VIBES["remove_start_frame"],
        project_id=pid,
    )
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

    # 3. Describe a video... + readback verification
    fill_control(page, "Describe a video...", selectors.VIBES["prompt_input"], motion_prompt, timeout_ms=15000)

    dom_items = _collect_project_grid_items(page, project_base)
    baseline_urls = [item["url"] for item in dom_items]
    api_batches = _fetch_project_batches(page, pid) or []
    baseline_batch_ids = sorted(
        {b.get("id") for b in api_batches if b.get("id")}
        | {item["batch_id"] for item in dom_items if item.get("batch_id")}
    )

    # 4. Verify Generate is actually enabled (not rate-limited) BEFORE recording prepared -> click once -> submitted.
    require_active(path)
    _raise_if_composer_limited(page, "before Generate")
    gen_btn = _wait_for_generate_enabled(page, timeout_ms=15000)
    _raise_if_composer_limited(page, "while waiting for Generate")
    if not gen_btn.is_enabled():
        raise RuntimeError(
            f"Scene {scene_num}: Vibes Generate button stayed disabled after attaching start frame and prompt."
        )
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
        batch.update(phase="submitted", url=project_base or page.url)
        _save_state(path, state)

    # Brief check to bind server-side provider_batch_id and verify Vibes did not bind a wrong start frame.
    for _ in range(2):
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
                        batch["provider_error"] = bad_err
                        batch["take_urls"] = []
                        batch["phase"] = "generated"
                        _save_state(path, state)
                        raise RuntimeError(f"Scene {scene_num}: {bad_err}")
                    _save_state(path, state)
                return batch
    return batch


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
    if len(batch.get("take_urls") or []) >= 4:
        return False
    return (time.monotonic() - wait_started) < timeout_seconds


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
                provider_error = _extract_api_batch_error(matched_api)
                if provider_error:
                    with _STATE_LOCK:
                        batch["provider_error"] = provider_error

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

        live_elapsed = time.monotonic() - entry["wait_started"]
        wall_elapsed = _elapsed_since_iso(batch.get("started_at"))
        grace_elapsed = time.monotonic() - entry["session_started"]
        timed_out_window = (live_elapsed >= timeout_seconds) or (
            wall_elapsed >= timeout_seconds and grace_elapsed >= min(3.0, float(timeout_seconds))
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
            with _STATE_LOCK:
                batch["take_urls"] = []
                batch["api_complete"] = True
                batch["phase"] = "generated"
                batch["provider_error"] = provider_error or batch.get("provider_error") or "Generation failed on Vibes."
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
                    const root = v.parentElement || document.body;
                    for (const el of root.querySelectorAll("button, [role='slider'], [class*='control'], [class*='overlay'], [class*='scrubber']")) {
                        if (el === v) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        if (r.right >= box.left && r.left <= box.right && r.bottom >= box.top && r.top <= box.bottom) {
                            el.setAttribute('data-hf-prev-vis', el.style.visibility || '');
                            el.style.visibility = 'hidden';
                            hidden.push(true);
                        }
                    }
                    return hidden;
                }"""
            )
        video.evaluate(
            """v => {
                const root = v.parentElement || document.body;
                for (const el of root.querySelectorAll("[data-hf-prev-vis]")) {
                    el.style.visibility = el.getAttribute('data-hf-prev-vis') || '';
                    el.removeAttribute('data-hf-prev-vis');
                }
            }"""
        )
    except Exception:
        pass
    return []


def _sample_single_take_frames(page, url: str, review_dir: Path, file_idx: int) -> list[Path] | str:
    """Load one take player, sample start/middle/end frames with one reload retry on DOM detach, or return error."""
    for attempt in range(2):
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(1000 if attempt == 0 else 1400)
        try:
            unable = page.get_by_text(re.compile(r"Unable to play media", re.I)).first
            if unable.is_visible():
                return "Player reported Unable to play media."
        except Exception:
            pass

        video = page.locator("video").first
        ready_deadline = time.monotonic() + 20.0
        duration = 0.0
        while time.monotonic() < ready_deadline:
            try:
                if video.is_visible():
                    info = video.evaluate("v => ({ready: v.readyState, duration: v.duration || 0})")
                    if info.get("ready", 0) >= 1 and info.get("duration", 0) > 0:
                        duration = float(info["duration"])
                        break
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
            for label, frac in (("start", 0.08), ("middle", 0.50), ("end", 0.88)):
                target_sec = max(0.0, min(duration - 0.05, duration * frac))
                video.wait_for(state="visible", timeout=5000)
                video.evaluate(
                    """(v, t) => new Promise(resolve => {
                        const done = () => resolve(true);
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
                if not _capture_video_canvas_frame(video, shot):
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


def _download_selected_take(page, take_url: str, destination: Path, download_dir: Path) -> Path:
    """Open the winning take's player and download its MP4."""
    page.goto(take_url, wait_until="domcontentloaded")
    dl_btn = find_first(page, selectors.VIBES["download"], timeout_ms=15000)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with page.expect_download(timeout=120000) as dl_info:
        dl_btn.click(timeout=10000)
    dl = dl_info.value
    dl.save_as(str(destination))
    if not destination.is_file() or destination.stat().st_size < 12:
        raise RuntimeError(f"Downloaded Vibes take {destination.name} is empty.")
    with destination.open("rb") as stream:
        header = stream.read(12)
    if header[4:8] != b"ftyp":
        raise RuntimeError(f"Downloaded Vibes file {destination.name} is not a valid MP4.")
    c.media(destination, "video")
    return destination


_MODERATION_ERR_RE = re.compile(
    r"try a different prompt|content could not be generated|content policy|safety|inappropriate|blocked",
    re.I,
)
_MODERATION_REWRITES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bmouth\s+hidden\b", re.I), "face angled away quietly"),
    (re.compile(r"\bbody\s+tense\b", re.I), "standing completely still"),
    (re.compile(r"\bcurse\b", re.I), "solemn warning"),
    (re.compile(r"\bcrime\b|\bpast\s+wrong\b", re.I), "hidden secret"),
    (re.compile(r"\bdies\b|\bdied\b|\bdead\b|\bkill(?:ed|s|ing)?\b|\bmurder(?:ed|s)?\b|\bburied\b", re.I), "fades into shadow"),
    (re.compile(r"\bfate\s+sealed\b", re.I), "quiet stillness"),
    (re.compile(r"\bscream(?:s|ing)?\b", re.I), "startled look"),
    (re.compile(r"\bblood\b", re.I), "dim amber glow"),
]


def _is_prompt_moderation_error(provider_error: str) -> bool:
    """Return True when Vibes rejected the generation prompt under content/safety checks."""
    return bool(_MODERATION_ERR_RE.search(provider_error or ""))


def _safe_retry_motion_prompt(scene: dict, current_prompt: str) -> str:
    """Build a concise policy-safe animation prompt when Vibes rejects the compiled prompt wording."""
    action = (scene.get("motion_prompt") or scene.get("action") or "").strip()
    camera = (scene.get("camera") or "shot").strip()
    for pattern, replacement in _MODERATION_REWRITES:
        action = pattern.sub(replacement, action)
    action = re.sub(r"\bno\s+(?:speech|mouths?|cuts?|text)\b[.,;]*", "", action, flags=re.I)
    action = re.sub(r"\s{2,}", " ", action).strip(" ,.") or "subtle natural movement"
    return (
        "2D flat cel-shaded cartoon illustration, 16:9. "
        f"Gently animate the attached starting image in one continuous {camera}: {action}. "
        "Preserve exact character appearance, clothing, room, and teal-amber night lighting. "
        "Subtle atmospheric motion only, calm closed mouths, quiet silent scene."
    )


def _minimal_ambient_motion_prompt(scene: dict) -> str:
    """Second-stage ultra-benign ambient-motion fallback omitting character/pose references."""
    camera = (scene.get("camera") or "shot").strip()
    return (
        f"2D flat cel-shaded cartoon illustration, 16:9. Gentle atmospheric lighting flicker "
        f"and subtle environmental breeze in a quiet continuous {camera}. Keep the still scene intact, smooth subtle motion."
    )


def _camera_only_motion_prompt() -> str:
    """Third-stage minimal prompt omitting scene/style nouns when Vibes moderates earlier phrasings."""
    return "Slow smooth gentle camera push-in, calm natural lighting, smooth subtle motion."


def _next_retry_motion_prompt(scene: dict, current_prompt: str, batch: dict) -> str:
    """Escalate through softened, ambient, and camera-only prompts on moderation errors without oscillating."""
    if not _is_prompt_moderation_error(batch.get("provider_error", "")):
        return current_prompt
    camera_only = _camera_only_motion_prompt()
    ambient = _minimal_ambient_motion_prompt(scene)
    safe_prompt = _safe_retry_motion_prompt(scene, current_prompt)
    if current_prompt == camera_only:
        return camera_only
    if current_prompt == ambient:
        return camera_only
    if current_prompt == safe_prompt:
        return ambient
    return safe_prompt


def _initial_scene_motion_prompt(scene: dict, compiled_prompt: str) -> str:
    """Normalize legacy bloated or contradictory non-native speech motion prompts into clean Vibes prompts."""
    text = compiled_prompt or ""
    if "SOUND CUES:" in text or "CONTINUITY:" in text:
        return build_motion_prompt(scene, scene.get("audio_mode", "narration"))
    mode = scene.get("audio_mode", "narration")
    if mode != "native" and re.search(
        r"\b(?:mouth\s+open(?:ing|s)?(?:\s+wide)?|opens?\s+(?:her|his|their)\s+mouth(?:\s+(?:wide|to\s+speak))?|speaks?|speaking)\b",
        text,
        re.I,
    ):
        return build_motion_prompt(scene, mode)
    return compiled_prompt


def _resume_scene_motion_prompt(scene: dict, batches_node: dict, compiled_prompt: str, repl_ids: list[str]) -> str:
    """Restore submitted prompt or escalate from the latest failed replacement batch instead of resetting."""
    base_prompt = _initial_scene_motion_prompt(scene, compiled_prompt)
    active_id = (batches_node or {}).get("active_batch_id")
    all_batches = (batches_node or {}).get("batches") or {}
    existing = all_batches.get(active_id) if active_id else None
    if existing and existing.get("submitted_prompt"):
        return existing["submitted_prompt"]
    for prev_id in reversed(repl_ids or []):
        prev = all_batches.get(prev_id)
        if prev and prev.get("submitted_prompt"):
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
    r"reached your generation limit|generation limit|daily limit|quota exceeded",
    re.I,
)
_MAX_TRANSIENT_VIBES_RETRIES = 3
_MAX_RATE_LIMIT_VIBES_RETRIES = 15


def _is_vibes_generation_limit_error(batch: dict) -> bool:
    """Return True when Vibes failed due to an account generation-limit banner or error."""
    return bool(_GENERATION_LIMIT_VIBES_ERR_RE.search(batch.get("provider_error") or ""))


def _is_vibes_rate_limit_error(batch: dict) -> bool:
    """Return True when Vibes failed due to a rate-limit / too-many-requests / generation-limit throttle."""
    return bool(_RATE_LIMIT_VIBES_ERR_RE.search(batch.get("provider_error") or ""))


def _is_transient_vibes_error(batch: dict) -> bool:
    """Return True when Vibes failed due to a transient backend/stream error with no playable takes."""
    if batch.get("take_urls"):
        return False
    return bool(_TRANSIENT_VIBES_ERR_RE.search(batch.get("provider_error") or ""))


def _record_replacement_and_clear(path: Path, state: dict, scene_num: int, batch_id: str) -> None:
    """Append failed batch_id to replacement_batches and clear active_batch_id for retry."""
    with _STATE_LOCK:
        repl = state.setdefault("replacement_batches", {}).setdefault(str(scene_num), [])
        if batch_id not in repl:
            repl.append(batch_id)
        state["vibes_batches"][str(scene_num)]["active_batch_id"] = None
        _save_state(path, state)


def _prepare_retry_or_raise(
    path: Path,
    state: dict,
    scene: dict,
    current_prompt: str,
    batch: dict,
    attempts_used: dict[int, int],
    max_replacements: int,
) -> str:
    """Resolve failed Vibes batch into either a rate-limit / transient retry, replacement prompt, or actionable error."""
    n = scene["scene"]
    provider_err = (batch.get("provider_error") or "").strip()
    if (
        not batch.get("take_urls")
        and current_prompt == _camera_only_motion_prompt()
        and _is_prompt_moderation_error(provider_err)
    ):
        raise RuntimeError(
            f"Scene {n}: Vibes rejected opening-{n:03} even with a neutral camera-only prompt ({provider_err}). "
            f"Regenerate opening-{n:03} in Flow (use less intense body-distortion or dissolving horror detail)."
        )

    if _is_vibes_rate_limit_error(batch) and not batch.get("take_urls"):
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
            if transient_used < _MAX_TRANSIENT_VIBES_RETRIES:
                node["transient_retry_count"] = transient_used + 1
                node["active_batch_id"] = None
                _save_state(path, state)
                return current_prompt

    used = attempts_used.get(n, 0)
    if used < max_replacements:
        attempts_used[n] = used + 1
        _record_replacement_and_clear(path, state, n, batch["id"])
        return _next_retry_motion_prompt(scene, current_prompt, batch)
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
    n = scene["scene"]
    batch_id = batch["id"]
    dl_dest = path.parent / "download-intents" / f"scene-{n:03}-{batch_id}-take-{winner}.mp4"
    _download_selected_take(page, take_urls[winner - 1], dl_dest, active_dl_dir)
    with _STATE_LOCK:
        item = c.import_file(path, dl_dest, "videos", f"scene-{n:03}-take-{winner}")
        item.update(
            batch=batch_id,
            take=winner,
            source_url=take_urls[winner - 1],
            review_sha256=c.plan_hash(state["reviews"][str(n)][batch_id][str(winner)]),
            plan_sha256=current_hash,
        )
        state.setdefault("selections", {})[str(n)] = item
        _save_state(path, state)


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
) -> bool:
    """Capture sheets for unreviewed takes, run VLM review, record batch slots, and download winner."""
    n = scene["scene"]
    batch_id = batch["id"]
    take_urls = list(batch.get("take_urls") or [])
    winner, inputs_fp, current_hash = _cached_vibes_batch_winner(path, plan, scene, batch, state)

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
            raw_review = vision_fallback.review_vibes_takes(scene, sheets, unavailable, vision_fn=vision_fn)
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
    schedule = (600.0, 1200.0, 1800.0) if generation_limit else (180.0, 360.0, 600.0)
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
            else:
                primary_scenes.append(scene)
        elif n <= cutoff_scene:
            primary_scenes.append(scene)
        else:
            secondary_scenes.append(scene)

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
        repl_ids = (state.get("replacement_batches") or {}).get(str(n), [])
        motion_prompt = _resume_scene_motion_prompt(scene, batches, compiled["motions"][str(n)]["prompt"], repl_ids)
    return {"scene": scene, "opening_file": opening_file, "motion_prompt": motion_prompt}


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
    worker_label: str = "Account 1",
    initial_delay_seconds: float = 0.0,
) -> None:
    """Pipeline Vibes submissions and review the first finished take per batch without pausing composer submits."""
    project_base = _vibes_project_base(vibes_project_url or page.url)
    project_id = _extract_vibes_project_id(project_base)

    to_submit: list[dict] = []
    in_flight: list[dict] = []
    needs_capture: list[dict] = []
    needs_download: list[dict] = []
    in_review: dict = {}

    with _STATE_LOCK:
        attempts_used: dict[int, int] = {
            scene["scene"]: len((state.get("replacement_batches") or {}).get(str(scene["scene"]), []))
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
    review_page, owns_review_page = _open_review_page(submit_page)
    last_submit_mono = 0.0
    rate_limit_until = 0.0
    initial_ready_at = session_start + max(0.0, float(initial_delay_seconds))
    needs_cooldown_reload = False
    consecutive_rl_hits = 0
    current_gap = float(submit_gap_seconds)
    executor = ThreadPoolExecutor(max_workers=2)
    completed_ok = False

    def note_rate_limit(batch_obj: dict | None = None, *, generation_limit: bool = False) -> None:
        nonlocal rate_limit_until, needs_cooldown_reload, consecutive_rl_hits, current_gap
        is_gen_limit = generation_limit or (batch_obj is not None and _is_vibes_generation_limit_error(batch_obj))
        if batch_obj is None or _is_vibes_rate_limit_error(batch_obj):
            consecutive_rl_hits += 1
            cooldown = _rate_limit_cooldown_seconds(
                submit_gap_seconds,
                consecutive_rl_hits,
                generation_limit=is_gen_limit,
            )
            if float(submit_gap_seconds) >= 5.0:
                current_gap = min(90.0, max(current_gap, float(submit_gap_seconds) * 1.25))
            rate_limit_until = max(rate_limit_until, time.monotonic() + cooldown)
            needs_cooldown_reload = True
            if float(submit_gap_seconds) >= 5.0:
                kind = "generation limit" if is_gen_limit else "rate limit"
                print(
                    f"[{worker_label}] Vibes {kind} hit (#{consecutive_rl_hits}); "
                    f"cooling down {int(cooldown)}s (gap={current_gap:.0f}s)...",
                    flush=True,
                )

    def service_completed_reviews() -> bool:
        done_futs = [fut for fut in list(in_review) if fut.done()]
        if not done_futs:
            return False
        for fut in done_futs:
            job = in_review.pop(fut)
            raw_review = fut.result()
            scene = job["scene"]
            batch = job["batch"]
            take_urls = list(batch.get("take_urls") or [])
            unreviewed_urls = job["unreviewed_urls"]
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
                with _STATE_LOCK:
                    _record_rejected_urls(batch, unreviewed_urls, raw_review)
                    batch["phase"] = "generated"
                _record_vibes_batch_review(
                    path, state, scene, batch, merged_review, take_urls, job["inputs_fp"], job["current_hash"]
                )
                note_rate_limit(batch)
                next_prompt = _prepare_retry_or_raise(
                    path, state, scene, job["motion_prompt"], batch, attempts_used, max_replacements
                )
                to_submit.insert(
                    0,
                    {"scene": scene, "opening_file": job["opening_file"], "motion_prompt": next_prompt},
                )
        return True

    def maybe_submit_one() -> bool:
        nonlocal last_submit_mono, needs_cooldown_reload
        if not to_submit or len(in_flight) >= max_in_flight:
            return False
        now_mono = time.monotonic()
        if initial_ready_at and now_mono < initial_ready_at:
            return False
        if rate_limit_until and now_mono < rate_limit_until:
            return False
        if last_submit_mono and (now_mono - last_submit_mono) < current_gap:
            return False
        if submit_page.is_closed():
            raise RuntimeError(f"[{worker_label}] Automation browser closed while spacing Vibes submissions.")
        if needs_cooldown_reload:
            needs_cooldown_reload = False
            if project_base:
                submit_page.goto(project_base, wait_until="domcontentloaded")
                _wait_for_vibes_composer(submit_page, project_base=project_base, timeout_ms=45000)
        elif project_base and not _on_vibes_project_root(submit_page.url, project_base):
            submit_page.goto(project_base, wait_until="domcontentloaded")
            _wait_for_vibes_composer(submit_page, project_base=project_base, timeout_ms=45000)

        req = to_submit.pop(0)
        scene = req["scene"]
        try:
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
            to_submit.insert(0, req)
            note_rate_limit(generation_limit=bool(getattr(rl_err, "generation_limit", False)))
            if project_base:
                try:
                    submit_page.goto(project_base, wait_until="domcontentloaded")
                except Exception:
                    pass
            return False
        last_submit_mono = time.monotonic()
        in_flight.append(
            {
                "scene": scene,
                "opening_file": req["opening_file"],
                "motion_prompt": req["motion_prompt"],
                "batch": batch,
                "wait_started": last_submit_mono,
                "session_started": session_start,
            }
        )
        return True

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
                    review_page, path, plan, scene, batch, state, active_dl_dir, vision_fn
                )
                if not selected_ok:
                    note_rate_limit(batch)
                    next_prompt = _prepare_retry_or_raise(
                        path, state, scene, entry["motion_prompt"], batch, attempts_used, max_replacements
                    )
                    to_submit.insert(
                        0,
                        {"scene": scene, "opening_file": entry["opening_file"], "motion_prompt": next_prompt},
                    )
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
                        note_rate_limit(batch)
                        next_prompt = _prepare_retry_or_raise(
                            path, state, scene, entry["motion_prompt"], batch, attempts_used, max_replacements
                        )
                        to_submit.insert(
                            0,
                            {"scene": scene, "opening_file": entry["opening_file"], "motion_prompt": next_prompt},
                        )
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
            if submit_page.is_closed():
                raise RuntimeError(f"[{worker_label}] Automation browser closed while running Vibes pipeline.")

            progressed = False
            if service_completed_reviews():
                progressed = True
            if maybe_submit_one():
                progressed = True

            if sync_in_flight():
                progressed = True
                # Refill any freed generation slot immediately before starting review/download work.
                if maybe_submit_one():
                    progressed = True

            if service_completed_reviews():
                progressed = True

            if needs_download:
                dl_job = needs_download.pop(0)
                _download_and_select_winner(
                    review_page,
                    path,
                    dl_job["scene"],
                    dl_job["batch"],
                    state,
                    active_dl_dir,
                    dl_job["winner"],
                    dl_job["take_urls"],
                    dl_job["current_hash"],
                )
                consecutive_rl_hits = 0
                if on_scene_selected is not None:
                    on_scene_selected()
                progressed = True
                continue

            if needs_capture:
                cap_job = needs_capture.pop(0)
                scene = cap_job["scene"]
                batch = cap_job["batch"]
                unreviewed_urls = cap_job["unreviewed_urls"]
                if unreviewed_urls:
                    offset = len(batch.get("rejected_reviews") or {})
                    if _capture_take_contact_sheets is _ORIG_CAPTURE_TAKE_CONTACT_SHEETS:
                        sheets, unavailable = _capture_take_contact_sheets(
                            review_page,
                            path.parent,
                            scene["scene"],
                            batch["id"],
                            unreviewed_urls,
                            between_takes_cb=maybe_submit_and_harvest,
                            file_index_offset=offset,
                        )
                    else:
                        sheets, unavailable = _capture_take_contact_sheets(
                            review_page, path.parent, scene["scene"], batch["id"], unreviewed_urls
                        )
                else:
                    sheets, unavailable = {}, {}
                _build_missing_take_reasons(batch, unreviewed_urls, unavailable)
                fut = executor.submit(
                    vision_fallback.review_vibes_takes,
                    deepcopy(scene),
                    dict(sheets),
                    dict(unavailable),
                    vision_fn=vision_fn,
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
                sleep_for = poll_seconds
                now_mono = time.monotonic()
                if to_submit and len(in_flight) < max_in_flight:
                    if initial_ready_at and now_mono < initial_ready_at:
                        sleep_for = min(sleep_for, initial_ready_at - now_mono)
                    elif rate_limit_until and now_mono < rate_limit_until:
                        sleep_for = min(sleep_for, rate_limit_until - now_mono)
                    elif last_submit_mono:
                        remaining_gap = current_gap - (now_mono - last_submit_mono)
                        if remaining_gap > 0:
                            sleep_for = min(sleep_for, remaining_gap)
                sleep_for = max(0.05, sleep_for)
                if in_review:
                    wait_futures(list(in_review.keys()), timeout=min(sleep_for, 0.5), return_when=FIRST_COMPLETED)
                else:
                    submit_page.wait_for_timeout(int(sleep_for * 1000))

        completed_ok = True
    finally:
        executor.shutdown(wait=completed_ok, cancel_futures=not completed_ok)
        if owns_review_page and completed_ok:
            try:
                if not review_page.is_closed():
                    review_page.close()
            except Exception:
                pass


def run_vibes(
    project: str | Path,
    *,
    profile_dir: Path | str | None = None,
    secondary_profile_dir: Path | str | None | bool = None,
    download_dir: Path | str | None = None,
    vision_fn=vision_fallback.call_vision_json,
    timeout_seconds: int = 420,
    submit_gap_seconds: float = 30.0,
    max_in_flight: int = 3,
    poll_seconds: float = 2.0,
    min_takes_to_review: int = 1,
) -> dict:
    """Animate scenes in Vibes with pipelined submissions, first-ready-take review, and optional dual Chrome accounts."""
    path, plan, state = c.project(project)
    require_active(path)
    with store.lock(path.parent):
        c.approved(plan, state)
        gallery.require_continue(path, plan, state)
        compiled_file = path.parent / "visual-prompts.json"
        if not compiled_file.exists() or c.read(compiled_file).get("plan_sha256") != c.plan_hash(plan):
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

        def _update_vibes_progress():
            with _PROGRESS_LOCK:
                with _STATE_LOCK:
                    done = sum(
                        1
                        for s in plan["scenes"]
                        if state.get("selections", {}).get(str(s["scene"]), {}).get("plan_sha256") == current_hash
                    )
                vid_progress.update(f"Animating scenes: {done} / {len(plan['scenes'])} ready")

        _update_vibes_progress()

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

        def _run_sequential_primary(page, active_dl_dir: Path, vibes_project_url: str) -> None:
            last_seq_submit = 0.0
            seq_rl_hits = 0
            seq_attempts_used = {
                s["scene"]: len((state.get("replacement_batches") or {}).get(str(s["scene"]), []))
                for s in pending_scenes
            }
            for scene in pending_scenes:
                n = scene["scene"]
                opening_file = c.checked_file(path, state["assets"][f"opening-{n:03}"])
                batches = state.get("vibes_batches", {}).get(str(n), {})
                repl_ids = (state.get("replacement_batches") or {}).get(str(n), [])
                motion_prompt = _resume_scene_motion_prompt(scene, batches, compiled["motions"][str(n)]["prompt"], repl_ids)
                batch_wait_started: dict[str, float] = {}

                while True:
                    while last_seq_submit and (time.monotonic() - last_seq_submit) < submit_gap_seconds:
                        if page.is_closed():
                            raise RuntimeError("Automation browser closed while spacing Vibes submissions.")
                        page.wait_for_timeout(300)
                    if not _on_vibes_project_root(page.url, vibes_project_url):
                        page.goto(vibes_project_url, wait_until="domcontentloaded")
                    batches = state.get("vibes_batches", {}).get(str(n), {})
                    active_id = batches.get("active_batch_id") or ""
                    pre_phase = (batches.get("batches") or {}).get(active_id, {}).get("phase")
                    call_started = time.monotonic()
                    submit_kwargs = (
                        {"min_takes_to_review": min_takes_to_review, "wait_started": batch_wait_started.get(active_id)}
                        if _configure_and_submit_batch is _ORIG_CONFIGURE_AND_SUBMIT_BATCH
                        else {}
                    )
                    try:
                        last_batch = _configure_and_submit_batch(
                            page, path, n, opening_file, motion_prompt, state, timeout_seconds=timeout_seconds, **submit_kwargs
                        )
                    except _VibesRateLimited as rl_err:
                        seq_rl_hits += 1
                        cooldown = _rate_limit_cooldown_seconds(
                            submit_gap_seconds,
                            seq_rl_hits,
                            generation_limit=bool(getattr(rl_err, "generation_limit", False)),
                        )
                        wait_end = time.monotonic() + cooldown
                        while time.monotonic() < wait_end:
                            if page.is_closed():
                                raise RuntimeError("Automation browser closed while waiting out Vibes rate limit.")
                            page.wait_for_timeout(500)
                        if vibes_project_url:
                            page.goto(vibes_project_url, wait_until="domcontentloaded")
                        continue
                    batch_wait_started.setdefault(last_batch["id"], call_started)
                    if pre_phase not in ("submitted", "generated"):
                        last_seq_submit = time.monotonic()
                    review_kwargs = (
                        {
                            "allow_partial_wait": True,
                            "wait_started": batch_wait_started[last_batch["id"]],
                            "timeout_seconds": timeout_seconds,
                        }
                        if _review_and_download_batch is _ORIG_REVIEW_AND_DOWNLOAD_BATCH
                        else {}
                    )
                    if _review_and_download_batch(
                        page, path, plan, scene, last_batch, state, active_dl_dir, vision_fn, **review_kwargs
                    ):
                        seq_rl_hits = 0
                        _update_vibes_progress()
                        break
                    if _can_wait_for_more_takes(last_batch, batch_wait_started[last_batch["id"]], timeout_seconds):
                        continue
                    if _is_vibes_rate_limit_error(last_batch):
                        seq_rl_hits += 1
                        cooldown = _rate_limit_cooldown_seconds(
                            submit_gap_seconds,
                            seq_rl_hits,
                            generation_limit=_is_vibes_generation_limit_error(last_batch),
                        )
                        wait_end = time.monotonic() + cooldown
                        while time.monotonic() < wait_end:
                            if page.is_closed():
                                raise RuntimeError("Automation browser closed while waiting out Vibes rate limit.")
                            page.wait_for_timeout(500)
                    motion_prompt = _prepare_retry_or_raise(
                        path, state, scene, motion_prompt, last_batch, seq_attempts_used, max_replacements
                    )

        if use_dual_accounts:
            secondary_dl_dir = dl_dir / "account-2"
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

            def _run_worker(
                *,
                worker_index: int,
                worker_profile,
                worker_dl_dir: Path,
                url_key: str,
                id_key: str,
                profile_label: str,
                assigned_scenes: list[dict],
                worker_label: str,
            ) -> None:
                if not assigned_scenes:
                    return
                if worker_index > 0:
                    time.sleep(0.6)
                with open_session(worker_profile, headless=False, download_dir=worker_dl_dir) as (context, active_dl_dir):
                    page = select_page(context, ("vibes.ai",))
                    worker_url = _ensure_project_for_worker(page, url_key, id_key, profile_label)
                    if worker_index == 0 and str(worker_url or "").startswith(("http://127.0.0.1", "http://localhost")):
                        vid_progress.enabled = False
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
                        min_takes_to_review=min_takes_to_review,
                        on_scene_selected=_update_vibes_progress,
                        worker_label=worker_label,
                        initial_delay_seconds=(
                            min(30.0, float(submit_gap_seconds) * 0.5)
                            if (worker_index > 0 and float(submit_gap_seconds) >= 5.0)
                            else 0.0
                        ),
                    )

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
                    )
                )

            with ThreadPoolExecutor(max_workers=max(1, len(worker_specs))) as worker_pool:
                futs = [worker_pool.submit(_run_worker, **spec) for spec in worker_specs]
                for fut in futs:
                    fut.result()
        else:
            with open_session(profile_dir, headless=False, download_dir=dl_dir) as (context, active_dl_dir):
                page = select_page(context, ("vibes.ai",))
                vibes_project_url = _ensure_project_for_worker(
                    page,
                    "vibes_project_url",
                    "vibes_project_id",
                    str(profile_dir or ".local/chrome-profile"),
                )
                if str(vibes_project_url or "").startswith(("http://127.0.0.1", "http://localhost")):
                    vid_progress.enabled = False

                use_pipeline = (
                    len(pending_scenes) > 1
                    and max_in_flight > 1
                    and _configure_and_submit_batch is _ORIG_CONFIGURE_AND_SUBMIT_BATCH
                )
                if use_pipeline:
                    _run_pipelined_vibes(
                        page,
                        path,
                        plan,
                        pending_scenes,
                        compiled,
                        state,
                        vibes_project_url,
                        active_dl_dir,
                        vision_fn,
                        max_replacements=max_replacements,
                        timeout_seconds=timeout_seconds,
                        submit_gap_seconds=submit_gap_seconds,
                        max_in_flight=max_in_flight,
                        poll_seconds=poll_seconds,
                        min_takes_to_review=min_takes_to_review,
                        on_scene_selected=_update_vibes_progress,
                    )
                else:
                    _run_sequential_primary(page, active_dl_dir, vibes_project_url)

        vid_progress.update(
            f"Scene animation is complete ({len(plan['scenes'])} / {len(plan['scenes'])} ready). Starting voiceover next."
        )

        result = {
            "project": str(path),
            "vibes_project_url": context_data.get("vibes_project_url"),
            "selected_scenes": len(plan["scenes"]),
        }
        if context_data.get("vibes_project_url_2"):
            result["vibes_project_url_2"] = context_data["vibes_project_url_2"]
            result["dual_accounts"] = bool(use_dual_accounts)
        return result
