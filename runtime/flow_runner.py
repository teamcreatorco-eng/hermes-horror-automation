"""Deterministic Google Flow runner following the exact manual 3-wave workflow."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import re
import time
import uuid

from studio import core as c
from studio import gallery
from studio.handoff import editor_text_matches
from runtime import asset_evidence
from runtime import download_delivery
from runtime import notifications
from runtime import operation_store as store
from runtime import ui_selectors as selectors
from runtime.browser_session import default_download_dir, notify_owner_login, open_session, select_page
from runtime.media_files import validate_image_download
from runtime.plan_checks import check_plan
from runtime.run_lifecycle import require_active
from runtime.settings import credentials
from runtime.telegram_api import Telegram
from runtime.ui_actions import click_control, fill_control, find_first
from runtime import vision_fallback
from runtime.vision_fallback import SelectorNotFoundError
from runtime.visual_prompts import compile_plan, tag as asset_tag

_ORIG_OPEN_SESSION = open_session

FLOW_PROJECT_RE = re.compile(r"/project/([A-Za-z0-9_-]+)")
FLOW_EDIT_RE = re.compile(r"/edit/([A-Za-z0-9_-]+)")


def _src_key(src: str) -> str:
    """Normalize a Flow image src URL by stripping trailing sizing/query parameters."""
    raw = (src or "").strip()
    if not raw:
        return ""
    return raw.split("=", 1)[0].split("?", 1)[0]


def collect_media_state(page) -> list[dict]:
    """Read current Flow grid tiles using img[data-media-id] and FLOW-GRID-TILE-CONTAINER."""
    return page.evaluate(
        """() => {
            const seen = new Set();
            const items = [];
            for (const img of document.querySelectorAll('img[data-media-id]')) {
                const mediaId = img.getAttribute('data-media-id') || '';
                if (!mediaId || seen.has(mediaId)) continue;
                seen.add(mediaId);
                const container = img.closest('FLOW-GRID-TILE-CONTAINER, [role="group"]');
                const label = container ? (container.getAttribute('aria-label') || '') : (img.getAttribute('alt') || '');
                const src = img.currentSrc || img.getAttribute('src') || '';
                const srcKey = src ? src.split('=')[0].split('?')[0] : '';
                items.push({
                    media_id: mediaId,
                    src,
                    src_key: srcKey,
                    label: label.trim()
                });
            }
            return items;
        }"""
    )


def diff_new_media_ids(current: list[dict], baseline_ids: list[str], claimed_ids: set[str] | None = None) -> list[str]:
    """Return newly appeared media IDs absent from baseline and already-owned jobs."""
    excluded = set(baseline_ids) | set(claimed_ids or set())
    found = []
    for item in current:
        mid = item.get("media_id")
        if mid and mid not in excluded and mid not in found:
            found.append(mid)
    return found


def _extract_project_id(url: str) -> str | None:
    match = FLOW_PROJECT_RE.search(url or "")
    return match.group(1) if match else None


def _recover_flow_project_url(state: dict | None) -> str:
    """Recover the authoritative /project/<id> URL from saved reference or opening assets."""
    assets = (state or {}).get("assets") or {}
    preferred = [k for k in assets if str(k).startswith(("CHAR-", "BG-"))] + [
        k for k in assets if not str(k).startswith(("CHAR-", "BG-"))
    ]
    for key in preferred:
        src = str((assets.get(key) or {}).get("source_url") or "").split("/edit/")[0].strip()
        if _extract_project_id(src):
            return src
    return ""


def _is_flow_signed_out(page) -> bool:
    """Return True when Flow is visibly on a Google/Flow sign-in wall rather than a signed-in workspace or home."""
    url = (page.url or "").lower()
    if any(tok in url for tok in ("accounts.google.", "servicelogin", "/signin", "auth.")):
        return True
    signed_in_loc = page.locator(", ".join(selectors.FLOW["home_signed_in_markers"] + selectors.FLOW["prompt_input"]))
    try:
        for i in range(min(signed_in_loc.count(), 6)):
            if signed_in_loc.nth(i).is_visible():
                return False
    except Exception:
        pass
    wall_loc = page.locator(", ".join(selectors.FLOW["login_wall_markers"]))
    try:
        for i in range(min(wall_loc.count(), 6)):
            if wall_loc.nth(i).is_visible():
                return True
    except Exception:
        pass
    return False


def _ensure_standard_flow_mode(page) -> None:
    """Close Flow Agent side drawer and turn off Flow Agent toggle so the standard Flow composer is active."""
    try:
        close_loc = page.locator(", ".join(selectors.FLOW["agent_panel_close"]))
        for idx in range(min(close_loc.count(), 4)):
            cand = close_loc.nth(idx)
            if cand.is_visible():
                txt = (cand.inner_text() or "").strip()
                if "right_panel_close" in txt or "Close" in (cand.get_attribute("aria-label") or ""):
                    cand.click(timeout=3000)
                    page.wait_for_timeout(350)
                    break
    except Exception:
        pass
    try:
        agent_btn = page.locator("button[aria-label='Flow agent']").first
        agent_active = False
        if agent_btn.count() > 0 and agent_btn.is_visible():
            pressed = (agent_btn.get_attribute("aria-pressed") or "").lower()
            cls = (agent_btn.get_attribute("class") or "").lower()
            btn_txt = (agent_btn.inner_text() or "").lower()
            agent_active = pressed == "true" or "checked" in cls or ("spark" in btn_txt and "spark_off" not in btn_txt)
        trig = page.locator(", ".join(selectors.FLOW["settings_trigger"])).first
        trig_ready = trig.count() > 0 and trig.is_visible() and trig.is_enabled()
        if trig_ready and not agent_active:
            return
        if agent_btn.count() > 0 and agent_btn.is_visible() and (agent_active or not trig_ready):
            agent_btn.click(timeout=4000)
            page.wait_for_timeout(450)
    except Exception:
        pass


def _ensure_flow_project(
    page,
    path: Path,
    plan: dict,
    context_data: dict,
    *,
    state: dict | None = None,
    timeout_ms: int = 600000,
    ensure_standard_mode: bool = True,
) -> dict:
    """Open saved Flow project (recovering from saved assets if stale) or click Projects -> New project, then set title/16:9/x1."""
    saved_url = (context_data.get("flow_project_url") or "").split("/edit/")[0].strip()
    asset_url = _recover_flow_project_url(state)
    has_saved_refs = any(str(k).startswith(("CHAR-", "BG-")) for k in ((state or {}).get("assets") or {}))
    if asset_url and (not _extract_project_id(saved_url) or (has_saved_refs and _extract_project_id(asset_url) != _extract_project_id(saved_url))):
        target_url = asset_url
    else:
        target_url = saved_url or selectors.FLOW_URL

    expected_pid = _extract_project_id(target_url)
    base_origin = "/".join(target_url.split("/")[:3])
    if expected_pid:
        if _extract_project_id(page.url) != expected_pid:
            page.goto(target_url, wait_until="domcontentloaded")
    elif not page.url.startswith(base_origin):
        page.goto(target_url, wait_until="domcontentloaded")
    try:
        page.bring_to_front()
    except Exception:
        pass
    started = time.monotonic()
    deadline = started + (timeout_ms / 1000.0)
    notified = False
    projects_tab_clicked_at = 0.0
    while time.monotonic() < deadline:
        current_pid = _extract_project_id(page.url)
        if expected_pid:
            if current_pid == expected_pid:
                break
        elif current_pid:
            break
        if not expected_pid:
            prompt_box = page.locator(", ".join(selectors.FLOW["prompt_input"])).first
            new_btn = page.locator(", ".join(selectors.FLOW["new_project"])).first
            projects_tab = page.locator(", ".join(selectors.FLOW["projects_tab"])).first
            try:
                if prompt_box.count() > 0 and prompt_box.is_visible():
                    break
                if new_btn.count() > 0 and new_btn.is_visible() and new_btn.is_enabled():
                    click_control(page, "New project", selectors.FLOW["new_project"], timeout_ms=10000)
                    page.wait_for_url(re.compile(r".*/project/[A-Za-z0-9_-]+"), timeout=30000)
                    break
                if (
                    projects_tab.count() > 0
                    and projects_tab.is_visible()
                    and (time.monotonic() - projects_tab_clicked_at) >= 3.0
                ):
                    # New Flow home lands on Quick flows; switch to Projects tab so New project mounts cleanly.
                    projects_tab.click(timeout=8000)
                    projects_tab_clicked_at = time.monotonic()
                    page.wait_for_timeout(600)
                    continue
            except Exception:
                pass
        elapsed = time.monotonic() - started
        if not notified and (_is_flow_signed_out(page) or (elapsed >= 8.0 and (time.monotonic() - projects_tab_clicked_at) >= 5.0)):
            notified = True
            print("Waiting for Google Flow ready (sign in inside the automation Chrome window if prompted)...", flush=True)
            notify_owner_login("Google Flow needs sign-in in the open automation Chrome window (.local/chrome-profile). Waiting for login...")
        page.wait_for_timeout(500)

    pid = _extract_project_id(page.url)
    if not pid or (expected_pid and pid != expected_pid):
        raise RuntimeError(
            f"Could not open Google Flow project ({target_url}). Verify login or project access in .local/chrome-profile."
        )
    context_data["project_id"] = pid
    context_data["flow_project_url"] = page.url.split("/edit/")[0]
    context_data.setdefault("revision", 1)
    store.save(path.parent / "browser-context.json", context_data)
    if ensure_standard_mode:
        _ensure_standard_flow_mode(page)
        find_first(page, selectors.FLOW["prompt_input"], timeout_ms=min(20000, max(3000, timeout_ms)))
    else:
        find_first(
            page,
            selectors.FLOW["prompt_input"]
            + selectors.FLOW["agent_toggle"]
            + selectors.FLOW["use_side_panel"]
            + selectors.FLOW["side_panel_open_marker"]
            + selectors.FLOW["agent_add_new"],
            timeout_ms=min(20000, max(3000, timeout_ms)),
        )

    # Set project title through Editable text when still default or mismatched.
    title_loc = page.locator(", ".join(selectors.FLOW["project_title_input"])).first
    try:
        if title_loc.is_visible():
            current_title = title_loc.input_value() if title_loc.evaluate("e => e.tagName") in ("INPUT", "TEXTAREA") else title_loc.inner_text()
            if current_title.strip() != plan["title"].strip():
                fill_control(page, "Editable text", selectors.FLOW["project_title_input"], plan["title"], timeout_ms=5000, verify=False)
                page.keyboard.press("Enter")
    except Exception:
        pass

    if ensure_standard_mode:
        _verify_image_settings(page)
    return context_data


def _settings_summary_ok(summary: str) -> tuple[bool, bool]:
    lowered = (summary or "").lower()
    has_16x9 = "16:9" in lowered or "crop_16_9" in lowered
    has_x1 = "x1" in lowered or "×1" in lowered
    return has_16x9, has_x1


def _verify_image_settings(page, *, timeout_ms: int = 8000):
    """Ensure Settings trigger reflects Nano Banana 2.1, landscape 16:9, and x1 output count before generating."""
    try:
        trigger = find_first(page, selectors.FLOW["settings_trigger"], timeout_ms=timeout_ms)
    except Exception:
        return
    try:
        if not trigger.is_enabled():
            _ensure_standard_flow_mode(page)
            page.wait_for_timeout(300)
            if not trigger.is_enabled():
                return
    except Exception:
        pass
    summary = trigger.inner_text() or ""
    has_16x9, has_x1 = _settings_summary_ok(summary)
    has_nb21 = "nano banana 2.1" in summary.lower()
    if has_16x9 and has_x1 and has_nb21:
        return

    click_control(page, "Settings trigger", selectors.FLOW["settings_trigger"], timeout_ms=5000)
    page.wait_for_timeout(250)

    mode_img = page.locator(", ".join(selectors.FLOW["mode_image"])).first
    try:
        if mode_img.is_visible():
            selected = mode_img.get_attribute("aria-checked") or mode_img.get_attribute("data-state")
            if selected == "false":
                mode_img.click(timeout=3000)
                page.wait_for_timeout(150)
    except Exception:
        pass

    model_trig_seen = False
    if not has_nb21:
        model_trig = page.locator(", ".join(selectors.FLOW["settings_model_trigger"])).first
        try:
            if model_trig.count() > 0 and model_trig.is_visible():
                model_trig_seen = True
                if "nano banana 2.1" not in (model_trig.inner_text() or "").lower():
                    model_trig.click(timeout=5000)
                    page.wait_for_timeout(250)
                    click_control(page, "Nano Banana 2.1", selectors.FLOW["model_nano_banana_2_1"], timeout_ms=5000, allow_vision=True)
                    page.wait_for_timeout(200)
            else:
                nb21_direct = page.locator(", ".join(selectors.FLOW["model_nano_banana_2_1"])).first
                if nb21_direct.count() > 0 and nb21_direct.is_visible():
                    nb21_direct.click(timeout=5000)
                    page.wait_for_timeout(200)
        except Exception:
            if model_trig_seen:
                raise

    if not has_16x9:
        direct_16x9 = any(page.locator(s).first.is_visible() for s in selectors.FLOW["aspect_16x9"][:4] if page.locator(s).count() > 0)
        if not direct_16x9:
            ar_trig = page.locator(", ".join(selectors.FLOW["aspect_ratio_trigger"])).first
            try:
                if ar_trig.count() > 0 and ar_trig.is_visible():
                    ar_trig.click(timeout=5000)
                    page.wait_for_timeout(200)
            except Exception:
                pass
        click_control(page, "16:9", selectors.FLOW["aspect_16x9"], timeout_ms=5000, allow_vision=True)
        page.wait_for_timeout(150)
    if not has_x1:
        if not any(page.locator(s).first.is_visible() for s in selectors.FLOW["count_x1"] if page.locator(s).count() > 0):
            click_control(page, "Settings trigger", selectors.FLOW["settings_trigger"], timeout_ms=5000)
            page.wait_for_timeout(200)
        click_control(page, "x1", selectors.FLOW["count_x1"], timeout_ms=5000, allow_vision=True)
        page.wait_for_timeout(150)

    page.keyboard.press("Escape")
    page.wait_for_timeout(250)
    updated = trigger.inner_text() or ""
    updated_low = updated.lower()
    if (
        (model_trig_seen or "nano banana" in updated_low)
        and "nano banana 2.1" not in updated_low
    ):
        raise RuntimeError(
            f"Google Flow image model stayed '{updated.strip()}' instead of Nano Banana 2.1; refusing to spend wrong-model credits."
        )
    _, now_x1 = _settings_summary_ok(updated)
    if not now_x1:
        raise RuntimeError(
            f"Google Flow output count stayed '{updated.strip()}' instead of x1; refusing to spend 2x/4x credits."
        )


def _clear_ingredients(page):
    """Remove any lingering Ingredient chips before building the next prompt."""
    for _ in range(12):
        chips = page.locator(", ".join(selectors.FLOW["ingredient_chips"]))
        if chips.count() == 0:
            break
        first = chips.first
        try:
            remove = first.locator("button, [aria-label*='Remove' i], [aria-label*='Delete' i], [aria-label*='close' i]").first
            if remove.count() > 0 and remove.is_visible():
                remove.click(timeout=3000)
            else:
                first.click(timeout=3000)
                page.keyboard.press("Backspace")
        except Exception:
            break


def _project_base_url(current_url: str = "", fallback_url: str = "") -> str:
    """Return the canonical .../project/<id> URL without any trailing /edit/... suffix."""
    for candidate in (current_url, fallback_url):
        raw = (candidate or "").strip()
        if not raw:
            continue
        match = re.match(r"^(https?://[^/?#]+/project/[A-Za-z0-9_-]+)", raw)
        if match:
            return match.group(1)
        if "/project/" in raw:
            return raw.split("/edit/")[0].split("?")[0].rstrip("/")
    return ""


def _scroll_grid_top(page) -> bool:
    """Scroll Flow's virtualized project grid back to row 0 so newest tiles mount in DOM."""
    try:
        moved = page.evaluate(
            """() => {
                let anyMoved = false;
                const nodes = [
                    document.scrollingElement,
                    ...document.querySelectorAll('.cdk-virtual-scrollable, cdk-virtual-scroll-viewport, main, section, div, [role="grid"], [role="list"]'),
                ];
                const seen = new Set();
                for (const el of nodes) {
                    if (!el || seen.has(el)) continue;
                    seen.add(el);
                    if (el.scrollHeight <= el.clientHeight + 20) continue;
                    if (el.scrollTop > 0) {
                        el.scrollTop = 0;
                        anyMoved = true;
                    }
                }
                if ((window.scrollY || 0) > 0) {
                    window.scrollTo(0, 0);
                    anyMoved = true;
                }
                return anyMoved;
            }"""
        )
    except Exception:
        return False
    if moved:
        page.wait_for_timeout(200)
    return bool(moved)


def _scroll_find_media(page, media_id: str, *, max_steps: int = 16) -> bool:
    """Sweep Flow's virtualized grid containers top-to-bottom until img[data-media-id] mounts."""
    if not media_id:
        return False
    sel = f'img[data-media-id="{media_id}"]'
    if page.locator(sel).count() > 0:
        return True
    try:
        if _scroll_grid_top(page) and page.locator(sel).count() > 0:
            return True
    except Exception:
        return page.locator(sel).count() > 0
    for _ in range(max_steps):
        moved = page.evaluate(
            """() => {
                const targets = [];
                const seen = new Set();
                for (const el of [document.scrollingElement, ...document.querySelectorAll('main, section, div, [role="grid"], [role="list"]')]) {
                    if (!el || seen.has(el)) continue;
                    seen.add(el);
                    if (el.scrollHeight > el.clientHeight + 20) {
                        targets.push(el);
                    }
                }
                let anyMoved = false;
                for (const el of targets) {
                    const before = el.scrollTop;
                    const maxTop = Math.max(0, el.scrollHeight - el.clientHeight);
                    if (before < maxTop - 2) {
                        const step = Math.max(300, Math.round(el.clientHeight * 0.75));
                        el.scrollTop = Math.min(maxTop, before + step);
                        if (el.scrollTop !== before) anyMoved = true;
                    }
                }
                return anyMoved;
            }"""
        )
        if not moved:
            break
        page.wait_for_timeout(150)
        if page.locator(sel).count() > 0:
            return True
    return page.locator(sel).count() > 0


def _open_edit_view(page, media_id: str, *, label: str = "", project_url: str = "") -> str:
    """Open /edit/<media_id> by scrolling/double-clicking the tile or navigating directly if virtualized."""
    project_base = _project_base_url(page.url, project_url)
    tile_img = page.locator(f'img[data-media-id="{media_id}"]').first
    if not _scroll_find_media(page, media_id) and not project_base:
        tile_img.wait_for(state="attached", timeout=10000)

    src_key = ""
    if tile_img.count() > 0:
        grid_item = next((m for m in collect_media_state(page) if m.get("media_id") == media_id), {})
        src_key = grid_item.get("src_key") or _src_key(grid_item.get("src", ""))
        try:
            tile_img.scroll_into_view_if_needed(timeout=5000)
        except Exception:
            pass
        try:
            click_control(
                page,
                label or f"Flow tile {media_id}",
                [
                    f'img[data-media-id="{media_id}"]',
                    f'FLOW-GRID-TILE-CONTAINER:has(img[data-media-id="{media_id}"])',
                ],
                timeout_ms=10000,
                double=True,
            )
            page.wait_for_url(re.compile(r".*/edit/.*"), timeout=15000)
            return src_key
        except Exception:
            if not project_base:
                raise

    c.need(bool(project_base), f"Flow tile {media_id} not mounted in virtualized grid and project URL is unknown")
    page.goto(f"{project_base}/edit/{media_id}", wait_until="domcontentloaded")
    page.wait_for_url(re.compile(r".*/edit/.*"), timeout=15000)
    return src_key


def _return_to_project_grid(page, *, project_url: str = "") -> None:
    """Return from /edit/<id> to /project/<id>, falling back to direct project navigation when needed."""
    project_base = _project_base_url(page.url, project_url)
    try:
        click_control(page, "Finished editing", selectors.FLOW["finished_editing"], timeout_ms=10000)
        page.wait_for_url(re.compile(r".*/project/[^/]+/?$"), timeout=8000)
        return
    except Exception:
        if not project_base:
            raise
    page.goto(project_base, wait_until="domcontentloaded")
    page.wait_for_url(re.compile(r".*/project/[^/]+/?$"), timeout=15000)


def _tile_locator(page, *, media_id: str = "", src_key: str = ""):
    """Resolve a unique Flow grid tile container by data-media-id or fallback src_key."""
    target_id = media_id
    if target_id:
        loc = page.locator(
            f'FLOW-GRID-TILE-CONTAINER:has(img[data-media-id="{target_id}"]), '
            f'[role="group"]:has(img[data-media-id="{target_id}"])'
        ).first
        if loc.count() > 0 or _scroll_find_media(page, target_id):
            if loc.count() > 0:
                return loc
    if src_key:
        matches = [m["media_id"] for m in collect_media_state(page) if m.get("src_key") == src_key]
        if len(matches) == 1:
            resolved_id = matches[0]
            return page.locator(
                f'FLOW-GRID-TILE-CONTAINER:has(img[data-media-id="{resolved_id}"]), '
                f'[role="group"]:has(img[data-media-id="{resolved_id}"])'
            ).first
    return None


def _resolve_live_src_key(page, *, media_id: str, fallback_src_key: str) -> str:
    """Read the current session's src_key for a known data-media-id tile (handles rotating /asb/ URLs)."""
    if media_id:
        tile = _tile_locator(page, media_id=media_id)
        if tile is not None and tile.count() > 0:
            img = tile.locator(f'img[data-media-id="{media_id}"]').first
            try:
                raw = img.evaluate("e => e.currentSrc || e.getAttribute('src') || ''")
                key = (raw or "").split("=")[0].split("?")[0].strip()
                if key:
                    return key
            except Exception:
                pass
    return fallback_src_key


def _rename_flow_tile(page, media_id: str, tag_name: str) -> bool:
    """Rename a generated CHAR/BG tile to its deterministic @CHAR / #BGD tag when Flow exposes Rename."""
    tile = _tile_locator(page, media_id=media_id)
    if tile is None or tile.count() == 0:
        return False
    for _ in range(2):
        try:
            if (tile.get_attribute("aria-label") or "").strip() == tag_name:
                return True
        except Exception:
            pass
        more_btn = tile.locator(", ".join(selectors.FLOW["more_options"])).first
        if more_btn.count() == 0:
            return False
        try:
            _close_flow_overlays(page)
            tile.scroll_into_view_if_needed(timeout=3000)
            tile.hover(timeout=3000)
            more_btn.wait_for(state="visible", timeout=3000)
            more_btn.click(timeout=5000)
            rename_item = page.locator(", ".join(selectors.FLOW["menu_rename"])).first
            rename_item.wait_for(state="visible", timeout=3000)
            rename_item.click(timeout=5000)

            target_input = None
            input_deadline = time.monotonic() + 2.0
            while time.monotonic() < input_deadline:
                tile_input = tile.locator(", ".join(selectors.FLOW["rename_input"])).first
                dialog_input = page.locator("[role='dialog'] input[type='text'], [role='dialog'] input").first
                if tile_input.count() > 0 and tile_input.is_visible():
                    target_input = tile_input
                    break
                if dialog_input.count() > 0 and dialog_input.is_visible():
                    target_input = dialog_input
                    break
                is_text_focus = page.evaluate(
                    """() => {
                        const el = document.activeElement;
                        if (!el || el.tagName !== 'INPUT') return false;
                        if (el.id === 'header-title') return false;
                        const aria = el.getAttribute('aria-label') || '';
                        if (['Search', 'Search assets'].includes(aria)) return false;
                        return el.offsetParent !== null;
                    }"""
                )
                if is_text_focus:
                    target_input = page.locator("input:focus").first
                    break
                page.wait_for_timeout(100)

            if target_input is None:
                _close_flow_overlays(page)
                continue
            target_input.fill(tag_name)
            target_input.press("Enter")
            page.wait_for_timeout(350)
            if (tile.get_attribute("aria-label") or "").strip() == tag_name:
                return True
        except Exception:
            _close_flow_overlays(page)
    return (tile.get_attribute("aria-label") or "").strip() == tag_name


def _picker_is_open(page) -> bool:
    """Return True when Flow's Ingredient picker is open (including 'No assets found' where Asset list hides)."""
    candidates = [
        *selectors.FLOW["asset_list"],
        *selectors.FLOW["asset_search"],
        "button[aria-label='Add ingredients to the prompt box'][aria-expanded='true']",
    ]
    for selector in candidates:
        matches = page.locator(selector)
        try:
            count = matches.count()
        except Exception:
            count = 0
        for idx in range(count):
            try:
                if matches.nth(idx).is_visible():
                    return True
            except Exception:
                continue
    return False


def _close_flow_overlays(page) -> None:
    """Dismiss any open Flow menu or cdk-overlay backdrop without touching composer chips."""
    for _ in range(2):
        backdrop = page.locator(".cdk-overlay-backdrop.cdk-overlay-backdrop-showing").first
        menu = page.locator("[role='menu']").first
        has_backdrop = backdrop.count() > 0
        has_menu = menu.count() > 0 and menu.is_visible()
        if not has_backdrop and not has_menu and not _picker_is_open(page):
            return
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
        except Exception:
            return


def _ensure_picker_open(page):
    """Ensure the Flow ingredient Asset list is open and any stale Search assets filter is cleared."""
    for attempt in range(2):
        if not _picker_is_open(page):
            backdrop = page.locator(".cdk-overlay-backdrop.cdk-overlay-backdrop-showing").first
            if backdrop.count() > 0:
                _close_flow_overlays(page)
            click_control(page, "Add ingredients to the prompt box", selectors.FLOW["add_ingredients"], timeout_ms=10000)
            try:
                find_first(page, [*selectors.FLOW["asset_list"], *selectors.FLOW["asset_search"]], timeout_ms=10000)
            except SelectorNotFoundError:
                if attempt == 0:
                    _close_flow_overlays(page)
                    page.wait_for_timeout(250)
                    continue
                raise
        search_box = page.locator(", ".join(selectors.FLOW["asset_search"])).first
        if search_box.count() > 0 and search_box.is_visible():
            try:
                if search_box.input_value():
                    search_box.fill("")
                    page.wait_for_timeout(350)
            except Exception:
                pass
        try:
            find_first(page, selectors.FLOW["asset_list"], timeout_ms=10000)
            return
        except SelectorNotFoundError:
            if attempt == 0:
                _close_flow_overlays(page)
                page.wait_for_timeout(250)
                continue
            raise


def _find_matching_picker_options_tiered(
    page,
    *,
    ref_id: str,
    tag_name: str,
    media_id: str,
    src_key: str,
    name_token: str,
    prompt_token: str,
) -> tuple[int, list]:
    """Return (tier_index, options) for Asset list matching: Tier 0 src/media_id, Tier 1 tag/ref, Tier 2 metadata."""
    options = page.locator(", ".join(selectors.FLOW["asset_options"]))
    count = options.count()
    tier0 = []
    tier1 = []
    tier2 = []
    tag_cf = tag_name.casefold()
    ref_cf = ref_id.casefold()
    media_cf = media_id.casefold()
    for idx in range(count):
        opt = options.nth(idx)
        try:
            if not opt.is_visible():
                continue
            text = (opt.inner_text() or "").strip().casefold()
            meta_dom = opt.evaluate(
                """e => ({
                    html: e.outerHTML || '',
                    srcs: Array.from(e.querySelectorAll('img'))
                        .map(i => {
                            const raw = i.currentSrc || i.getAttribute('src') || '';
                            return raw ? raw.split('=')[0].split('?')[0] : '';
                        })
                        .filter(Boolean)
                })"""
            )
            html = (meta_dom.get("html") or "").casefold()
            opt_src_keys = meta_dom.get("srcs") or []
            if (src_key and src_key in opt_src_keys) or (media_cf and media_cf in html):
                tier0.append(opt)
            elif (tag_cf and tag_cf in text) or (ref_cf in text):
                tier1.append(opt)
            elif (name_token and name_token in text) or (prompt_token and prompt_token in text):
                tier2.append(opt)
        except Exception:
            continue
    if tier0:
        return 0, tier0
    if tier1:
        return 1, tier1
    return 2, tier2


def _find_matching_picker_options(page, **criteria):
    """Find uniquely matching Asset list options using strict src_key/media_id Tier 0, tag/ref Tier 1, then metadata Tier 2."""
    return _find_matching_picker_options_tiered(page, **criteria)[1]


def _click_matched_option(page, *, skip_ambiguous_tier2: bool = False, **criteria) -> bool:
    """Click the single unambiguous picker option for criteria, or raise on >1 strict match."""
    tier_idx, candidates = _find_matching_picker_options_tiered(page, **criteria)
    if len(candidates) == 1:
        candidates[0].click(timeout=10000)
        return True
    if len(candidates) > 1:
        if skip_ambiguous_tier2 and tier_idx == 2:
            return False
        raise RuntimeError(
            f"Asset list for {criteria['ref_id']} matched {len(candidates)} options; refusing to guess an unrelated ingredient."
        )
    return False


def _add_tile_to_prompt(page, *, media_id: str, src_key: str) -> bool:
    """Attach a saved tile via its grid More options -> Add to prompt menu item."""
    tile = _tile_locator(page, media_id=media_id, src_key=src_key)
    if tile is None or tile.count() == 0:
        return False
    more_btn = tile.locator(", ".join(selectors.FLOW["more_options"])).first
    if more_btn.count() == 0:
        return False
    try:
        tile.scroll_into_view_if_needed(timeout=3000)
        tile.hover(timeout=3000)
        more_btn.wait_for(state="visible", timeout=3000)
        more_btn.click(timeout=5000)
        add_item = page.locator(", ".join(selectors.FLOW["menu_add_to_prompt"])).first
        add_item.wait_for(state="visible", timeout=3000)
        add_item.click(timeout=5000)
        return True
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return False


def _wait_for_chips(page, chips, expected_count: int, timeout_seconds: float) -> bool:
    """Poll until the composer displays at least expected_count Ingredient chips."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if chips.count() >= expected_count:
            return True
        page.wait_for_timeout(150)
    return chips.count() >= expected_count


def _confirm_and_wait_for_chips(page, chips, expected_count: int, timeout_seconds: float) -> bool:
    """Confirm new UI 'Add to prompt' modal button if clicking option only selected preview, then wait for chip."""
    if chips.count() >= expected_count:
        return True
    confirm_loc = page.locator(", ".join(selectors.FLOW["confirm_add_to_prompt"]))
    try:
        for idx in range(confirm_loc.count()):
            btn = confirm_loc.nth(idx)
            if btn.is_visible() and btn.is_enabled():
                btn.click(timeout=5000)
                break
    except Exception:
        pass
    return _wait_for_chips(page, chips, expected_count, timeout_seconds)


def _attach_ingredients(page, references: list[str], plan: dict, state: dict, *, chip_timeout_seconds: float = 10.0):
    """Attach each saved reference sequentially (#BGD then @CHARs) and verify every Ingredient chip lands."""
    _close_flow_overlays(page)
    _clear_ingredients(page)
    if not references:
        return
    ref_meta = {item["id"]: item for item in plan["characters"] + plan["backgrounds"]}
    chips = page.locator(", ".join(selectors.FLOW["ingredient_chips"]))
    has_grid_menu = page.locator(", ".join(selectors.FLOW["more_options"])).count() > 0

    for ref_id in references:
        meta = ref_meta[ref_id]
        saved = state.get("assets", {}).get(ref_id, {})
        if not saved:
            raise RuntimeError(f"Required reference {ref_id} has not been generated yet.")
        before_chips = chips.count()
        expected_count = before_chips + 1
        tag_name = asset_tag(ref_id)
        name_token = meta.get("name", "").strip().casefold()
        prompt_token = (meta.get("reference_prompt") or meta.get("empty_prompt") or "")[:40].strip().casefold()
        media_id = (saved.get("provider_asset_id") or "").strip()
        src_key = _resolve_live_src_key(
            page, media_id=media_id, fallback_src_key=(saved.get("provider_src_key") or "").strip()
        )
        criteria = {
            "ref_id": ref_id,
            "tag_name": tag_name,
            "media_id": media_id,
            "src_key": src_key,
            "name_token": name_token,
            "prompt_token": prompt_token,
        }

        matched_any = False
        chip_added = False
        can_grid_fallback = bool(has_grid_menu and (media_id or src_key))

        # Strategy 1: Open picker and filter via Search assets first (brings target to row 0 cleanly in Flow).
        try:
            _ensure_picker_open(page)
            search_box = page.locator(", ".join(selectors.FLOW["asset_search"])).first
            if search_box.count() > 0 and search_box.is_visible():
                for query in dict.fromkeys(q for q in (tag_name, ref_id) if q):
                    search_box.fill(query)
                    page.wait_for_timeout(300)
                    if _click_matched_option(page, skip_ambiguous_tier2=can_grid_fallback, **criteria):
                        matched_any = True
                        wait_cap = min(chip_timeout_seconds, 2.0) if has_grid_menu else chip_timeout_seconds
                        if _confirm_and_wait_for_chips(page, chips, expected_count, wait_cap):
                            chip_added = True
                            break
                        _ensure_picker_open(page)

            # Strategy 2: Match from the unfiltered Asset list (works in harnesses or unrenamed Flow tiles).
            if not chip_added:
                _ensure_picker_open(page)
                if _click_matched_option(page, skip_ambiguous_tier2=can_grid_fallback, **criteria):
                    matched_any = True
                    wait_cap = min(chip_timeout_seconds, 2.0) if has_grid_menu else chip_timeout_seconds
                    chip_added = _confirm_and_wait_for_chips(page, chips, expected_count, wait_cap)
        except SelectorNotFoundError:
            if not can_grid_fallback:
                raise
            _close_flow_overlays(page)

        # Strategy 3: Fallback to the tile's own More options -> Add to prompt menu item.
        if not chip_added:
            _close_flow_overlays(page)
            if _add_tile_to_prompt(page, media_id=media_id, src_key=src_key):
                matched_any = True
                chip_added = _wait_for_chips(page, chips, expected_count, chip_timeout_seconds)

        if not matched_any:
            raise RuntimeError(
                f"Asset list for {ref_id} matched 0 options; refusing to guess an unrelated ingredient."
            )
        if not chip_added:
            raise RuntimeError(
                f"Expected at least {expected_count} Ingredient chips after attaching {ref_id}, found {chips.count()}. "
                "Never submit using typed @tags alone."
            )

    if chips.count() < len(references):
        raise RuntimeError(
            f"Expected {len(references)} Ingredient chips in composer, found {chips.count()}. "
            "Never submit using typed @tags alone."
        )


def _extract_flow_rpc_bindings(response) -> list[dict]:
    """Best-effort parse of Flow ogiZ0b/as29s batchexecute payloads linking prompt text to pre-assigned media_id."""
    url = response.url or ""
    if "batchexecute" not in url or ("ogiZ0b" not in url and "as29s" not in url):
        return []
    found = []
    try:
        raw = response.text() or ""
    except Exception:
        return []
    uuid_re = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

    def _walk_strings(node, out):
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, list):
            for child in node:
                _walk_strings(child, out)

    for line in raw.splitlines():
        if not line.strip().startswith("[["):
            continue
        try:
            outer = json.loads(line)
        except Exception:
            continue
        for row in outer:
            if not (isinstance(row, list) and len(row) >= 3 and row[1] in ("ogiZ0b", "as29s")):
                continue
            try:
                inner = json.loads(row[2])
            except Exception:
                continue
            strs = []
            _walk_strings(inner, strs)
            uuids = [s for s in strs if uuid_re.fullmatch(s)]
            prompts = [s for s in strs if len(s) >= 24 and not uuid_re.fullmatch(s)]
            if uuids and prompts:
                found.append({"media_id": uuids[0], "texts": prompts})
    return found


def _prompt_match_token(prompt_text: str) -> str:
    """Return a unique lowercase clause identifying this asset, skipping shared style/header boilerplate."""
    clean = " ".join((prompt_text or "").split())
    for marker in (
        "OPENING POSE & PROPS:",
        "EXACT OPENING POSES, HANDS AND PROP CUSTODY:",
        "EMPTY BACKGROUND PLATE:",
        "CHARACTER REFERENCE:",
    ):
        idx = clean.find(marker)
        if idx != -1:
            return clean[idx : idx + 140].casefold()
    return clean[:120].casefold()


def _rpc_entry_matches_prompt(entry: dict, prompt_text: str) -> bool:
    """Return True when a parsed ogiZ0b/as29s RPC payload text matches prompt_text uniquely."""
    full_norm = " ".join((prompt_text or "").split()).casefold()
    token = _prompt_match_token(prompt_text)
    for raw_t in entry.get("texts", []):
        norm_t = " ".join(str(raw_t or "").split()).casefold()
        if not norm_t:
            continue
        if norm_t == full_norm or (token and token in norm_t):
            return True
    return False


def _mark_baseline_containers(page):
    """Tag untagged existing grid tile containers before clicking Start generation."""
    page.evaluate(
        """() => {
            for (const el of document.querySelectorAll('FLOW-GRID-TILE-CONTAINER, [role="group"]')) {
                if (!el.getAttribute('data-hf-key')) {
                    el.setAttribute('data-hf-baseline', '1');
                }
            }
        }"""
    )


def _bind_submitted_tile(page, key: str, prompt_text: str, *, timeout_seconds: float = 4.0) -> str | None:
    """Wait briefly for the newly created pending/completed tile container and stamp data-hf-key=key."""
    snippet = _prompt_match_token(prompt_text)[:48]
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        res = page.evaluate(
            """([assetKey, promptSnip]) => {
                const candidates = Array.from(document.querySelectorAll('FLOW-GRID-TILE-CONTAINER, [role="group"]'))
                    .filter(el => !el.getAttribute('data-hf-key') && !el.getAttribute('data-hf-baseline'));
                if (!candidates.length) return null;
                let chosen = candidates.find(el => {
                    const txt = ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')).replace(/\\s+/g, ' ').toLowerCase();
                    return promptSnip && txt.includes(promptSnip);
                });
                if (!chosen && candidates.length === 1) {
                    chosen = candidates[0];
                }
                if (!chosen) return null;
                chosen.setAttribute('data-hf-key', assetKey);
                const img = chosen.querySelector('img[data-media-id]');
                const ready = img && img.getAttribute('data-media-id') && (!img.complete || img.naturalWidth > 0);
                return { media_id: ready ? img.getAttribute('data-media-id') : null };
            }""",
            [key, snippet],
        )
        if res is not None:
            return res.get("media_id")
        page.wait_for_timeout(150)
    return None


def _check_flow_health(page, approved_state: dict):
    """Fail closed on Flow account verification / browser close, auto-accepting optional Approve prompt once."""
    try:
        unusual = page.get_by_text(re.compile(r"unusual activity", re.I)).first
        if unusual.is_visible():
            raise RuntimeError("Google Flow requested account verification; resolve in browser and resume.")
    except RuntimeError:
        raise
    except Exception:
        pass
    if not approved_state.get("done"):
        approve = page.locator(", ".join(selectors.FLOW["approve_button"])).first
        try:
            if approve.is_visible() and approve.is_enabled():
                approve.click(timeout=5000)
                approved_state["done"] = True
        except Exception:
            pass
    if page.is_closed():
        raise RuntimeError("Automation browser closed while waiting for Flow generation.")


def _tile_ready_media_id(page, key: str) -> str | None:
    """Return rendered img[data-media-id] inside FLOW-GRID-TILE-CONTAINER[data-hf-key=key] if finished."""
    return page.evaluate(
        """(assetKey) => {
            const tile = document.querySelector(`[data-hf-key="${assetKey}"]`);
            if (!tile) return null;
            const img = tile.querySelector('img[data-media-id]');
            if (!img) return null;
            const mid = img.getAttribute('data-media-id') || '';
            if (!mid) return null;
            if (img.complete && img.naturalWidth === 0) return null;
            return mid;
        }""",
        key,
    )


def _submit_wave_job(
    page,
    path: Path,
    key: str,
    packet: dict,
    plan: dict,
    state: dict,
    ledger_file: Path,
    ledger: dict,
    rpc_bindings: list[dict],
    *,
    submit_gap_seconds: float = 6.0,
):
    """Enforce inter-prompt delay, attach ingredients, submit once with prepared->accepted guards, and bind DOM tile."""
    jobs = ledger.setdefault("jobs", {})
    plan_hash = c.plan_hash(plan)
    packet_hash = c.plan_hash(packet)
    dependencies = {ref: state["assets"][ref]["sha256"] for ref in packet.get("references", [])}

    _verify_image_settings(page)
    _attach_ingredients(page, packet.get("references", []), plan, state)
    fill_control(page, "What do you want to create?", selectors.FLOW["prompt_input"], packet["prompt"])
    submit = find_first(page, selectors.FLOW["start_generation"], timeout_ms=15000)
    enable_deadline = time.monotonic() + 15.0
    while not submit.is_enabled() and time.monotonic() < enable_deadline:
        page.wait_for_timeout(200)
    if not submit.is_enabled():
        raise RuntimeError(f"Start generation stayed disabled for {key}; prompt or ingredients not accepted.")

    last_submit = float(ledger.get("last_submit") or 0)
    remaining_gap = submit_gap_seconds - (time.time() - last_submit)
    if remaining_gap > 0:
        page.wait_for_timeout(int(remaining_gap * 1000))

    require_active(path)
    _scroll_grid_top(page)
    baseline_ids = [item["media_id"] for item in collect_media_state(page)]
    _mark_baseline_containers(page)

    job = {
        "status": "submitting",
        "phase": "prepared",
        "url": page.url,
        "baseline_ids": baseline_ids,
        "plan_sha256": plan_hash,
        "prompt_sha256": packet_hash,
        "dependencies": dependencies,
        "started_at": c.now(),
        "at": c.now(),
        "controller": True,
    }
    jobs[key] = job
    store.save(ledger_file, ledger)
    store.checkpoint(path.parent)

    click_control(page, "Start generation", selectors.FLOW["start_generation"], timeout_ms=15000)
    now_wall = time.time()
    job["status"] = "accepted"
    job["phase"] = "submitted"
    job["receipt"] = f"flow-{key}-{uuid.uuid4().hex[:12]}"
    job["url"] = page.url
    ledger["last_submit"] = now_wall
    store.save(ledger_file, ledger)
    store.checkpoint(path.parent)

    _bind_submitted_tile(page, key, packet["prompt"], timeout_seconds=4.0)
    for entry in rpc_bindings:
        mid = entry.get("media_id")
        if mid and mid not in {j.get("rpc_media_id") for j in jobs.values()} and _rpc_entry_matches_prompt(entry, packet["prompt"]):
            job["rpc_media_id"] = mid
            store.save(ledger_file, ledger)
            break


def _has_active_pending_tiles(page) -> bool:
    """Return True if Flow grid currently shows any in-progress (0%..99%) tile without an img[data-media-id]."""
    return bool(
        page.evaluate(
            """() => Array.from(document.querySelectorAll('FLOW-GRID-TILE-CONTAINER'))
                .some(el => !el.querySelector('img[data-media-id]') && /\\b\\d{1,2}%/.test(el.innerText || ''))"""
        )
    )


def _read_tile_history_prompt(page, media_id: str, *, project_url: str = "") -> str:
    """Open /edit/<id> briefly to read authoritative History prompt text, then return cleanly to project grid."""
    base = _project_base_url(page.url, project_url)
    try:
        _open_edit_view(page, media_id, label=f"Flow tile {media_id}", project_url=base)
    except Exception:
        return ""
    try:
        find_first(
            page,
            [
                "[role='region'][aria-label='History']",
                "region[aria-label='History']",
                *selectors.FLOW["read_only_image"],
            ],
            timeout_ms=25000,
        )
        for _ in range(2):
            history_text = page.evaluate(
                """() => {
                    const region = document.querySelector('[role="region"][aria-label="History"], region[aria-label="History"]');
                    return region ? String(region.innerText || '').replace(/\\s+/g, ' ').trim() : '';
                }"""
            )
            if history_text:
                return history_text
            page.wait_for_timeout(500)
        return ""
    except (SelectorNotFoundError, TimeoutError):
        return ""
    finally:
        _return_to_project_grid(page, project_url=base)


def _reconcile_orphaned_tiles(
    page,
    unresolved: list[str],
    in_flight: list[str],
    ready: list[str],
    compiled: dict,
    jobs: dict,
    ledger_file: Path,
    ledger: dict,
    path: Path,
    claimed: set[str],
):
    """When >= 2 in-flight/resumed jobs lack media IDs on a settled grid, match unclaimed tiles by History prompt."""
    if len(unresolved) < 2:
        return
    if in_flight:
        _scroll_grid_top(page)
    current = collect_media_state(page)
    candidates = []
    for item in current:
        mid = item.get("media_id")
        if not mid or mid in claimed:
            continue
        if any(mid not in (jobs[k].get("baseline_ids") or []) for k in unresolved):
            candidates.append(mid)
    if not candidates:
        return
    base_url = _project_base_url(page.url)
    # Inspect at most len(unresolved) + 2 newest unclaimed candidate tiles cleanly via /edit/ History.
    for mid in candidates[: len(unresolved) + 2]:
        history_norm = _read_tile_history_prompt(page, mid, project_url=base_url).casefold()
        if not history_norm:
            continue
        matched_keys = [
            k
            for k in list(unresolved)
            if mid not in (jobs[k].get("baseline_ids") or [])
            and _prompt_match_token(compiled["images"][k]["prompt"]) in history_norm
        ]
        if len(matched_keys) == 1:
            key = matched_keys[0]
            job = jobs[key]
            job["provider_media_id"] = mid
            job["phase"] = "complete"
            job["provider_status"] = "complete"
            claimed.add(mid)
            unresolved.remove(key)
            if key in in_flight:
                in_flight.remove(key)
            if key not in ready:
                ready.append(key)
            store.save(ledger_file, ledger)
            store.checkpoint(path.parent)
            if not unresolved:
                break


def _sync_in_flight_jobs(
    page,
    in_flight: list[str],
    ready: list[str],
    compiled: dict,
    jobs: dict,
    rpc_bindings: list[dict],
    ledger_file: Path,
    ledger: dict,
    path: Path,
    *,
    allow_history_reconcile: bool = False,
):
    """Move finished Flow generations from in_flight to ready via RPC binding, DOM binding, 1:1 diff, or History."""
    if in_flight:
        _scroll_grid_top(page)
    current = collect_media_state(page)
    current_ids = {m["media_id"] for m in current if m.get("media_id")}
    claimed = {j.get("provider_media_id") for j in jobs.values() if j.get("provider_media_id")}
    claimed_rpc = {j.get("rpc_media_id") for j in jobs.values() if j.get("rpc_media_id")}
    unresolved = []

    for key in list(in_flight):
        job = jobs[key]
        prompt_text = compiled["images"][key]["prompt"]
        baseline_set = set(job.get("baseline_ids") or [])

        # Continuously bind late-arriving ogiZ0b/as29s RPC payloads matching this job's unique prompt clause.
        if not job.get("rpc_media_id"):
            for entry in rpc_bindings:
                mid = entry.get("media_id")
                if mid and mid not in claimed and mid not in claimed_rpc and mid not in baseline_set:
                    if _rpc_entry_matches_prompt(entry, prompt_text):
                        job["rpc_media_id"] = mid
                        claimed_rpc.add(mid)
                        store.save(ledger_file, ledger)
                        break

        media_id = job.get("provider_media_id")
        if not media_id and job.get("rpc_media_id") in current_ids:
            candidate = job["rpc_media_id"]
            if candidate not in claimed and candidate not in baseline_set:
                media_id = candidate
        if not media_id:
            dom_candidate = _tile_ready_media_id(page, key)
            if dom_candidate and dom_candidate not in claimed and dom_candidate not in baseline_set:
                media_id = dom_candidate
        if media_id:
            claimed.add(media_id)
            job["provider_media_id"] = media_id
            job["phase"] = "complete"
            job["provider_status"] = "complete"
            in_flight.remove(key)
            if key not in ready:
                ready.append(key)
            store.save(ledger_file, ledger)
            store.checkpoint(path.parent)
        else:
            unresolved.append(key)

    # Deterministic 1:1 fallback when a resumed/unmarked job is the sole unresolved in-flight item.
    if len(unresolved) == 1:
        key = unresolved[0]
        job = jobs[key]
        new_ids = diff_new_media_ids(current, list(job.get("baseline_ids") or []), claimed)
        if len(new_ids) > 1:
            raise RuntimeError(
                f"Multiple new Flow media tiles appeared ({new_ids}) for {key}; refusing to pick an unrelated tile."
            )
        if len(new_ids) == 1:
            media_id = new_ids[0]
            job["provider_media_id"] = media_id
            job["phase"] = "complete"
            job["provider_status"] = "complete"
            in_flight.remove(key)
            if key not in ready:
                ready.append(key)
            store.save(ledger_file, ledger)
            store.checkpoint(path.parent)
    elif allow_history_reconcile and len(unresolved) >= 2 and not _has_active_pending_tiles(page):
        _reconcile_orphaned_tiles(page, unresolved, in_flight, ready, compiled, jobs, ledger_file, ledger, path, claimed)


def _register_flow_reference(
    page,
    path: Path,
    key: str,
    packet: dict,
    plan: dict,
    state: dict,
    context_data: dict,
    ledger_file: Path,
    ledger: dict,
    media_id: str,
):
    """Rename a Flow character/background tile (@CHAR / #BGD) and register verified-reference without downloading PNG."""
    grid_item = next((m for m in collect_media_state(page) if m.get("media_id") == media_id), {})
    src_key = grid_item.get("src_key") or _src_key(grid_item.get("src", ""))
    tag_name = packet.get("tag") or asset_tag(key)
    _rename_flow_tile(page, media_id, tag_name)

    job = ledger["jobs"][key]
    ref_digest = hashlib.sha256(
        json.dumps(
            {
                "asset_id": key,
                "provider_project_id": context_data["project_id"],
                "provider_media_id": media_id,
                "provider_src_key": src_key,
                "prompt_sha256": job["prompt_sha256"],
                "submission_receipt": job["receipt"],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    provenance = {
        "status": "verified-reference",
        "sha256": ref_digest,
        "provider_project_id": context_data["project_id"],
        "provider_media_id": media_id,
        "provider_src_key": src_key,
        "submission_receipt": job["receipt"],
        "prompt_sha256": job["prompt_sha256"],
        "dependencies": {},
        "visual_review": "not_performed",
        "inspection_basis": "in-provider Flow reference tile only; local PNG not downloaded",
    }
    state.setdefault("assets", {})[key] = {
        "sha256": ref_digest,
        "plan_sha256": c.plan_hash(plan),
        "source_url": context_data.get("flow_project_url") or page.url,
        "provenance": provenance,
        "provider_asset_id": media_id,
        "provider_src_key": src_key,
        "tag": tag_name,
    }
    c.update(path, state)
    job["status"] = "complete"
    store.save(ledger_file, ledger)
    store.checkpoint(path.parent)


def _run_wave(
    page,
    path: Path,
    wave_keys: list[str],
    compiled: dict,
    plan: dict,
    state: dict,
    context_data: dict,
    ledger_file: Path,
    ledger: dict,
    active_dl_dir: Path,
    rpc_bindings: list[dict],
    *,
    collect_mode: str,
    timeout_seconds: int = 300,
    poll_seconds: float = 1.5,
    submit_gap_seconds: float = 6.0,
    max_in_flight: int = 3,
    download_event_timeout_ms: int = 20000,
    on_asset_complete=None,
):
    """Run one wave end-to-end: submit queued prompts spaced apart, wait for all tiles, then collect/rename."""
    if not wave_keys:
        return
    jobs = ledger.setdefault("jobs", {})
    to_submit = []
    in_flight = []
    ready = []

    for key in wave_keys:
        job = jobs.get(key)
        # Archive old completed job ONLY when explicitly removed from state['assets'] (e.g. gallery Regenerate N).
        if job and job.get("status") == "complete" and key not in state.get("assets", {}):
            ledger.setdefault("superseded_jobs", []).append({**job, "asset": key})
            jobs.pop(key, None)
            store.save(ledger_file, ledger)
            job = None
        if job:
            if job.get("status") == "submitting" or job.get("phase") == "prepared":
                raise RuntimeError(
                    f"Previous run stopped at submission for {key} (phase='prepared'). "
                    "Inspect Flow before clearing its marker; automatic retry could duplicate credits."
                )
            if job.get("provider_media_id"):
                ready.append(key)
            else:
                in_flight.append(key)
        else:
            to_submit.append(key)

    approved_state = {"done": False}
    wait_started = {key: time.monotonic() for key in in_flight}
    # On resume with >=2 orphaned accepted jobs, try immediate History reconciliation before polling further.
    if len(in_flight) >= 2:
        _sync_in_flight_jobs(
            page,
            in_flight,
            ready,
            compiled,
            jobs,
            rpc_bindings,
            ledger_file,
            ledger,
            path,
            allow_history_reconcile=True,
        )

    def _maybe_finish_active_download(*, force_timeout: bool = False) -> None:
        nonlocal active_dl, download_idx
        if active_dl is None:
            return
        dl_page.wait_for_timeout(50)
        now_dl = time.monotonic()
        timed_out = force_timeout or (now_dl >= active_dl["deadline"])
        check_disk = bool(timed_out or dl_events or (now_dl - active_dl["last_disk_check"]) >= 0.4)
        if check_disk:
            active_dl["last_disk_check"] = now_dl
        saved = _try_finish_tile_download(
            active_dl["req"],
            dl_events,
            dl_page,
            path,
            plan,
            state,
            context_data,
            ledger_file,
            ledger,
            check_disk=check_disk,
            timed_out=timed_out,
        )
        if saved is not None:
            active_dl = None
            download_idx += 1
            if on_asset_complete is not None:
                on_asset_complete()

    use_dual_tab = (
        collect_mode != "reference"
        and getattr(getattr(page, "context", None), "new_page", None) is not None
    )
    dl_page = page.context.new_page() if use_dual_tab else None
    dl_events: list = []
    active_dl: dict | None = None
    download_idx = 0
    if dl_page is not None:
        dl_page.on("download", lambda dl: dl_events.append(dl))
        try:
            page.bring_to_front()
        except Exception:
            pass
        print(
            f"Flow dual-tab mode active: Tab 1 generating {len(wave_keys)} tiles · Tab 2 downloading 2K assets in parallel",
            flush=True,
        )

    try:
        while to_submit or in_flight or (dl_page is not None and download_idx < len(wave_keys)):
            did_work = False
            now_mono = time.monotonic()
            reconcile_now = bool(in_flight) and all((now_mono - wait_started.get(k, now_mono)) >= 12.0 for k in in_flight)
            if in_flight:
                _sync_in_flight_jobs(
                    page,
                    in_flight,
                    ready,
                    compiled,
                    jobs,
                    rpc_bindings,
                    ledger_file,
                    ledger,
                    path,
                    allow_history_reconcile=reconcile_now,
                )

            if to_submit and len(in_flight) < max_in_flight:
                last_submit = float(ledger.get("last_submit") or 0)
                gap_left = submit_gap_seconds - (time.time() - last_submit)
                prep_lead = min(max(0.0, float(submit_gap_seconds)) * 0.4, 2.0)
                if last_submit <= 0 or gap_left <= prep_lead:
                    key = to_submit.pop(0)
                    _submit_wave_job(
                        page,
                        path,
                        key,
                        compiled["images"][key],
                        plan,
                        state,
                        ledger_file,
                        ledger,
                        rpc_bindings,
                        submit_gap_seconds=submit_gap_seconds,
                    )
                    in_flight.append(key)
                    wait_started[key] = time.monotonic()
                    _sync_in_flight_jobs(page, in_flight, ready, compiled, jobs, rpc_bindings, ledger_file, ledger, path)
                    did_work = True

            if dl_page is not None:
                while download_idx < len(wave_keys) and active_dl is None:
                    dl_key = wave_keys[download_idx]
                    dl_job = jobs.get(dl_key)
                    if dl_key in state.get("assets", {}) and dl_job and dl_job.get("status") == "complete":
                        download_idx += 1
                        continue
                    if dl_job and dl_job.get("provider_media_id"):
                        req = _start_tile_download(
                            dl_page,
                            path,
                            dl_key,
                            compiled["images"][dl_key],
                            context_data,
                            dl_job["provider_media_id"],
                            active_dl_dir,
                            dl_events=dl_events,
                            download_event_timeout_ms=download_event_timeout_ms,
                            navigate_direct=True,
                        )
                        active_dl = {
                            "req": req,
                            "deadline": time.monotonic() + (req["dl_timeout_ms"] / 1000.0),
                            "last_disk_check": time.monotonic(),
                        }
                        try:
                            page.bring_to_front()
                        except Exception:
                            pass
                        did_work = True
                    break

                if active_dl is not None:
                    prev_active = active_dl
                    _maybe_finish_active_download(force_timeout=False)
                    if active_dl is None and prev_active is not None:
                        did_work = True
                        # Immediately start next already-generated tile without wasting a poll cycle.
                        continue

            if in_flight:
                now_mono = time.monotonic()
                for key in in_flight:
                    started = wait_started.get(key, now_mono)
                    if now_mono - started > timeout_seconds:
                        raise TimeoutError(
                            f"Flow did not finish {key} within {timeout_seconds}s; submission saved, resume without regenerating."
                        )
                _check_flow_health(page, approved_state)

            if not did_work and (to_submit or in_flight or (dl_page is not None and download_idx < len(wave_keys))):
                sleep_sec = float(poll_seconds)
                if active_dl is not None and not to_submit and not in_flight:
                    sleep_sec = min(sleep_sec, 0.15)
                elif active_dl is not None:
                    sleep_sec = min(sleep_sec, 0.25)
                page.wait_for_timeout(max(30, int(sleep_sec * 1000)))
    finally:
        if dl_page is not None:
            try:
                dl_page.close()
            except Exception:
                pass

    if dl_page is None:
        # Reference collection (or single-page mock fallback): collect strictly in order.
        for key in wave_keys:
            packet = compiled["images"][key]
            media_id = jobs[key]["provider_media_id"]
            if collect_mode == "reference":
                _register_flow_reference(page, path, key, packet, plan, state, context_data, ledger_file, ledger, media_id)
            else:
                _open_tile_and_download_1k(
                    page,
                    path,
                    key,
                    packet,
                    plan,
                    state,
                    context_data,
                    ledger_file,
                    ledger,
                    media_id,
                    active_dl_dir,
                    download_event_timeout_ms=download_event_timeout_ms,
                )
            if on_asset_complete is not None:
                on_asset_complete()


def _start_tile_download(
    page,
    path: Path,
    key: str,
    packet: dict,
    context_data: dict,
    media_id: str,
    download_dir: Path,
    *,
    dl_events: list,
    download_event_timeout_ms: int = 20000,
    navigate_direct: bool = False,
) -> dict:
    """Open /edit/<id>, verify preview & prompt, click Download -> 2K (or 1K fallback), and return non-blocking state."""
    project_url = context_data.get("flow_project_url") or ""
    project_base = _project_base_url(project_url or page.url, project_url)
    src_key = ""
    if navigate_direct and project_base:
        try:
            page.bring_to_front()
        except Exception:
            pass
        page.goto(f"{project_base}/edit/{media_id}", wait_until="domcontentloaded")
        page.wait_for_url(re.compile(r".*/edit/.*"), timeout=15000)
    else:
        src_key = _open_edit_view(
            page,
            media_id,
            label=f"Flow tile {key} ({media_id})",
            project_url=project_url,
        )

    view_img = find_first(page, selectors.FLOW["read_only_image"], timeout_ms=25000)
    dims = [0, 0]
    load_deadline = time.monotonic() + 15.0
    while time.monotonic() < load_deadline:
        dims = view_img.evaluate("e => [e.naturalWidth || e.width || 0, e.naturalHeight || e.height || 0]")
        if isinstance(dims, list) and len(dims) == 2 and all(isinstance(n, int) and n > 0 for n in dims):
            break
        page.wait_for_timeout(200)
    if not src_key:
        src_key = _src_key(view_img.get_attribute("src") or "")
        if not src_key:
            hist_img = page.locator("[role='region'][aria-label='History'] img, img.image.clickable").first
            try:
                if hist_img.count() > 0:
                    src_key = _src_key(hist_img.get_attribute("src") or "")
            except Exception:
                pass
    if not isinstance(dims, list) or len(dims) != 2 or not all(isinstance(n, int) and n > 0 for n in dims):
        raise RuntimeError(f"Flow detail image for {key} did not finish loading.")

    prompt_check = page.evaluate(
        """(expected) => {
            const clean = s => String(s || '').replace(/\\s+/g, ' ').trim();
            const norm = clean(expected);
            const region = document.querySelector('[role="region"][aria-label="History"], region[aria-label="History"]');
            if (!region) return true;
            return clean(region.innerText).includes(norm.slice(0, 60));
        }""",
        packet["prompt"],
    )
    if not prompt_check:
        raise RuntimeError(f"Opened Flow detail view History prompt did not match {key}.")

    download_dir.mkdir(parents=True, exist_ok=True)
    baseline = download_delivery.capture(download_dir)
    intent_dir = path.parent / "download-intents"
    intent_dir.mkdir(parents=True, exist_ok=True)
    dest = intent_dir / f"{key}-{uuid.uuid4().hex[:8]}.png"

    click_control(page, "Download media", selectors.FLOW["download_media"], timeout_ms=10000)

    target_2k = False
    chosen_option = selectors.FLOW["download_1k_original"]
    chosen_label = "1K Original size"
    try:
        find_first(page, selectors.FLOW["download_2k"], timeout_ms=2000)
        target_2k = True
        chosen_option = selectors.FLOW["download_2k"]
        chosen_label = "2K"
    except SelectorNotFoundError:
        pass

    dl_timeout_ms = max(download_event_timeout_ms, 60000) if (target_2k and download_event_timeout_ms >= 5000) else download_event_timeout_ms
    dl_events.clear()
    click_control(page, chosen_label, chosen_option, timeout_ms=10000)
    return {
        "key": key,
        "packet": packet,
        "media_id": media_id,
        "dims": dims,
        "src_key": src_key,
        "baseline": baseline,
        "dest": dest,
        "target_2k": target_2k,
        "chosen_label": chosen_label,
        "expected_dims": None if target_2k else dims,
        "dl_timeout_ms": dl_timeout_ms,
    }


def _try_finish_tile_download(
    dl_req: dict,
    dl_events: list,
    page,
    path: Path,
    plan: dict,
    state: dict,
    context_data: dict,
    ledger_file: Path,
    ledger: dict,
    *,
    check_disk: bool = True,
    timed_out: bool = False,
) -> Path | None:
    """Collect a finished Playwright download event or directory drop, validate, and persist asset/ledger."""
    key = dl_req["key"]
    packet = dl_req["packet"]
    dims = dl_req["dims"]
    target_2k = dl_req["target_2k"]
    downloaded_path: Path | None = None

    if dl_events:
        dl = dl_events.pop(0)
        dl.save_as(str(dl_req["dest"]))
        downloaded_path = dl_req["dest"]
    elif check_disk:
        rec = download_delivery.reconcile(dl_req["baseline"], dl_req["expected_dims"])
        if rec["status"] == "candidate_found":
            downloaded_path = Path(rec["candidates"][0]["file"])
        elif rec["status"] == "ambiguous":
            raise RuntimeError(f"Multiple new downloads found for {key}; refusing to guess.")

    if not downloaded_path or not downloaded_path.is_file():
        if timed_out:
            raise RuntimeError(f"{dl_req['chosen_label']} download did not arrive for {key}.")
        return None

    validate_image_download(downloaded_path)
    info = c.probe(downloaded_path)
    stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    w, h = stream.get("width"), stream.get("height")
    if not (isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0):
        raise RuntimeError(f"Downloaded image missing valid dimensions for {key}.")
    aspect_ok = abs((w / float(h)) - (dims[0] / float(dims[1]))) <= 0.03
    if target_2k:
        if not (w >= dims[0] and h >= dims[1] and aspect_ok):
            raise RuntimeError(
                f"Downloaded 2K image dimensions {[w, h]} invalid compared to Flow preview {dims} for {key}."
            )
    elif [w, h] != dims:
        raise RuntimeError(f"Downloaded image dimensions differ from Flow original {dims} for {key}.")

    job = ledger["jobs"][key]
    dependencies = {ref: state["assets"][ref]["sha256"] for ref in packet.get("references", [])}
    observed = {
        "asset_id": key,
        "file_sha256": c.digest(downloaded_path),
        "dimensions": [w, h],
        "download": {"method": "browser-original", "confirmed": True},
        "provider_project_id": context_data["project_id"],
        "provider_media_id": dl_req["media_id"],
        "submission_receipt": job["receipt"],
        "prompt_sha256": job["prompt_sha256"],
        "dependencies": dependencies,
    }
    expected = {
        "asset_id": key,
        "prompt_sha256": job["prompt_sha256"],
        "dependencies": dependencies,
        "provider_project_id": context_data["project_id"],
        "submission_receipt": job["receipt"],
        "provider_media_id": dl_req["media_id"],
    }
    proof = asset_evidence.verify_asset(downloaded_path, expected, observed)
    c.need(proof["ready"], "; ".join(proof["errors"]))
    item = c.import_file(path, downloaded_path, "assets", key)
    item.update(
        plan_sha256=c.plan_hash(plan),
        source_url=page.url,
        provenance=proof["provenance"],
        provider_asset_id=dl_req["media_id"],
        provider_src_key=dl_req["src_key"],
    )
    state.setdefault("assets", {})[key] = item
    c.update(path, state)
    job["status"] = "complete"
    store.save(ledger_file, ledger)
    store.checkpoint(path.parent)
    return Path(path.parent / item["file"])


def _open_tile_and_download_1k(
    page,
    path: Path,
    key: str,
    packet: dict,
    plan: dict,
    state: dict,
    context_data: dict,
    ledger_file: Path,
    ledger: dict,
    media_id: str,
    download_dir: Path,
    *,
    download_event_timeout_ms: int = 20000,
) -> Path:
    """Open /edit/<id> (via tile double-click or direct /edit/<id> when virtualized), download 2K (or 1K fallback), validate & register."""
    dl_events: list = []
    handler = lambda dl: dl_events.append(dl)
    page.on("download", handler)
    try:
        req = _start_tile_download(
            page,
            path,
            key,
            packet,
            context_data,
            media_id,
            download_dir,
            dl_events=dl_events,
            download_event_timeout_ms=download_event_timeout_ms,
            navigate_direct=False,
        )
        deadline = time.monotonic() + (req["dl_timeout_ms"] / 1000.0)
        saved: Path | None = None
        while time.monotonic() < deadline:
            page.wait_for_timeout(150)
            saved = _try_finish_tile_download(
                req,
                dl_events,
                page,
                path,
                plan,
                state,
                context_data,
                ledger_file,
                ledger,
                check_disk=True,
                timed_out=False,
            )
            if saved is not None:
                break
        if saved is None:
            fallback_polls = 20 if req["target_2k"] else 10
            for idx in range(fallback_polls):
                page.wait_for_timeout(1000)
                saved = _try_finish_tile_download(
                    req,
                    dl_events,
                    page,
                    path,
                    plan,
                    state,
                    context_data,
                    ledger_file,
                    ledger,
                    check_disk=True,
                    timed_out=(idx == fallback_polls - 1),
                )
                if saved is not None:
                    break
    finally:
        remove_listener = getattr(page, "remove_listener", None)
        if callable(remove_listener):
            try:
                remove_listener("download", handler)
            except Exception:
                pass

    project_url = context_data.get("flow_project_url") or ""
    _return_to_project_grid(page, project_url=project_url)
    if packet.get("kind") in ("character", "background") or key.startswith(("CHAR-", "BG-")):
        _rename_flow_tile(page, media_id, packet.get("tag") or asset_tag(key))
    return saved


def _image_progress_text(char_keys: list[str], bg_keys: list[str], opening_keys: list[str], state: dict) -> str:
    """Format one compact single-message counter across all Flow characters, backgrounds, and scenes."""
    assets = state.get("assets", {})
    done_c = sum(1 for k in char_keys if k in assets)
    done_b = sum(1 for k in bg_keys if k in assets)
    done_o = sum(1 for k in opening_keys if k in assets)
    total = len(char_keys) + len(bg_keys) + len(opening_keys)
    done = done_c + done_b + done_o
    return (
        f"Generating your images: {done} / {total} done "
        f"(Characters {done_c}/{len(char_keys)} · Backgrounds {done_b}/{len(bg_keys)} · Scene stills {done_o}/{len(opening_keys)})"
    )


def _verify_and_collect_bad_openings(
    path: Path,
    plan: dict,
    state: dict,
    compiled: dict,
    compiled_file: Path,
    checked_keys: list[str],
    *,
    vision_fn=vision_fallback.call_vision_json,
    on_progress=None,
    max_workers: int | None = None,
) -> list[str]:
    """Audit generated Wave 3 opening stills against expected setting & cast; mark mismatched ones for 1x repair."""
    bgs_by_id = {b["id"]: b for b in plan.get("backgrounds", [])}
    scenes_by_id = {f"opening-{s['scene']:03}": s for s in plan.get("scenes", [])}
    chars_snapshot = [dict(ch) for ch in plan.get("characters", [])]

    work_items: list[tuple[str, Path, dict, dict]] = []
    for key in checked_keys:
        sc = scenes_by_id.get(key)
        item = (state.get("assets") or {}).get(key) or {}
        if not sc or not item.get("file"):
            continue
        prov = item.get("provenance") or {}
        if prov.get("visual_review") in ("verified-vlm", "verified-vlm-repaired"):
            continue
        img_file = Path(path.parent) / item["file"]
        if not img_file.is_file():
            continue
        bg_asset = dict(bgs_by_id.get(sc.get("background"), {}) or {})
        work_items.append((key, img_file, dict(sc), bg_asset))

    if not work_items:
        return []

    total = len(work_items)
    if on_progress is not None:
        try:
            on_progress(0, total)
        except Exception:
            pass

    def _audit_entry(entry: tuple[str, Path, dict, dict]) -> tuple[str, dict | None]:
        k, img_f, sc_obj, bg_obj = entry
        try:
            verdict = vision_fallback.review_flow_opening_image(
                img_f,
                sc_obj,
                bg_obj,
                chars_snapshot,
                vision_fn=vision_fn,
            )
            return k, verdict
        except Exception:
            return k, None

    bad_set: set[str] = set()
    prompt_updated = False
    state_dirty = False
    passed_since_save = 0
    done_count = 0

    def _handle_result(key: str, verdict: dict | None) -> None:
        nonlocal prompt_updated, state_dirty, passed_since_save, done_count
        done_count += 1
        if isinstance(verdict, dict) and verdict.get("pass") is False:
            sc = scenes_by_id.get(key, {})
            bg_asset = bgs_by_id.get(sc.get("background"), {}) or {}
            reason = verdict.get("reason") or "setting or cast mismatch"
            pkt = (compiled.get("images") or {}).get(key)
            if isinstance(pkt, dict) and "STRICT SETTING FIX:" not in pkt.get("prompt", ""):
                bg_name = bg_asset.get("name") or sc.get("background", "")
                pkt["prompt"] = (
                    pkt["prompt"]
                    + f"\nSTRICT SETTING FIX: Previous attempt failed ({reason}). Render ONLY inside {bg_name}; no unrequested doorways or vehicles."
                )
                prompt_updated = True
            state.get("assets", {}).pop(key, None)
            bad_set.add(key)
            state_dirty = True
        elif isinstance(verdict, dict) and verdict.get("pass") is True:
            item = (state.get("assets") or {}).get(key)
            if isinstance(item, dict):
                prov = item.setdefault("provenance", {})
                if isinstance(prov, dict):
                    prov["visual_review"] = "verified-vlm"
                    state_dirty = True
                    passed_since_save += 1
                    if passed_since_save >= 8:
                        c.update(path, state)
                        passed_since_save = 0
        if on_progress is not None and (done_count == total or done_count % 4 == 0):
            try:
                on_progress(done_count, total)
            except Exception:
                pass

    resolved_workers = (4 if vision_fn is vision_fallback.call_vision_json else 1) if max_workers is None else max(1, int(max_workers))
    worker_count = min(resolved_workers, total)
    if worker_count > 1:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futs = [pool.submit(_audit_entry, entry) for entry in work_items]
            for fut in as_completed(futs):
                k, verdict = fut.result()
                _handle_result(k, verdict)
    else:
        for entry in work_items:
            k, verdict = _audit_entry(entry)
            _handle_result(k, verdict)

    if prompt_updated:
        store.save(compiled_file, compiled)
    if state_dirty:
        c.update(path, state)
    return [k for k in checked_keys if k in bad_set]


def run_flow(
    project: str | Path,
    *,
    profile_dir: Path | str | None = None,
    download_dir: Path | str | None = None,
    send_gallery: bool = True,
    timeout_seconds: int = 300,
    download_event_timeout_ms: int = 20000,
    submit_gap_seconds: float = 6.0,
    max_in_flight: int = 3,
    poll_seconds: float = 1.5,
    verify_openings: bool | None = None,
    vision_fn=vision_fallback.call_vision_json,
) -> dict:
    """Run deterministic Wave 1 (characters) -> Wave 2 (backgrounds) -> Wave 3 (openings) in one browser session."""
    path, plan, state = c.project(project)
    require_active(path)
    with store.lock(path.parent):
        c.approved(plan, state)
        review_file = path.parent / "semantic-review.json"
        # Approved plans already passed script acceptance; allow Flow regeneration even if new authoring rules were added later.
        checked = check_plan(plan, c.read(review_file) if review_file.exists() else None, pre_approval=False)
        c.need(checked["ready"], "Complete semantic-review.json before Flow generation.")

        compiled_file = path.parent / "visual-prompts.json"
        if not compiled_file.exists() or c.read(compiled_file).get("plan_sha256") != c.plan_hash(plan):
            compile_plan(path)
        compiled = c.read(compiled_file)

        char_keys = [a["id"] for a in plan["characters"]]
        bg_keys = [a["id"] for a in plan["backgrounds"]]
        opening_keys = [f"opening-{s['scene']:03}" for s in plan["scenes"]]
        ordered_keys = char_keys + bg_keys + opening_keys

        missing_chars = [k for k in char_keys if not asset_evidence.registered_asset_ready(path, k, plan, state, compiled)]
        missing_bgs = [k for k in bg_keys if not asset_evidence.registered_asset_ready(path, k, plan, state, compiled)]
        missing_openings = [k for k in opening_keys if not asset_evidence.registered_asset_ready(path, k, plan, state, compiled)]

        if missing_chars or missing_bgs or missing_openings:
            img_progress = notifications.LiveProgress(path, "images", enabled=bool(send_gallery))
            img_progress.update(_image_progress_text(char_keys, bg_keys, opening_keys, state))
            context_file = path.parent / "browser-context.json"
            context_data = c.read(context_file) if context_file.exists() else {}
            ledger_file = store.queue_file(path.parent, context_data.get("revision", 1))
            ledger = c.read(ledger_file) if ledger_file.exists() else {"jobs": {}, "last_submit": 0}
            dl_dir = Path(download_dir or default_download_dir()).resolve()

            with open_session(profile_dir, headless=False, download_dir=dl_dir) as (context, active_dl_dir):
                page = select_page(context, ("flow.google", "labs.google"))
                rpc_bindings: list[dict] = []
                page.on("response", lambda resp: rpc_bindings.extend(_extract_flow_rpc_bindings(resp)))
                context_data = _ensure_flow_project(page, path, plan, context_data, state=state)

                common = dict(
                    compiled=compiled,
                    plan=plan,
                    state=state,
                    context_data=context_data,
                    ledger_file=ledger_file,
                    ledger=ledger,
                    active_dl_dir=active_dl_dir,
                    rpc_bindings=rpc_bindings,
                    timeout_seconds=timeout_seconds,
                    poll_seconds=poll_seconds,
                    submit_gap_seconds=submit_gap_seconds,
                    max_in_flight=max_in_flight,
                    download_event_timeout_ms=download_event_timeout_ms,
                    on_asset_complete=lambda: img_progress.update(_image_progress_text(char_keys, bg_keys, opening_keys, state)),
                )
                _run_wave(page, path, missing_chars, **common, collect_mode="reference")
                _run_wave(page, path, missing_bgs, **common, collect_mode="reference")
                _run_wave(page, path, missing_openings, **common, collect_mode="download_1k")
                should_verify = (
                    bool(verify_openings)
                    if verify_openings is not None
                    else (open_session is _ORIG_OPEN_SESSION and bool((credentials() or {}).get("NVIDIA_API_KEY")))
                )
                if should_verify and missing_openings:
                    img_progress.update(f"Auditing scene consistency (0/{len(missing_openings)})...")
                    bad_openings = _verify_and_collect_bad_openings(
                        path,
                        plan,
                        state,
                        compiled,
                        compiled_file,
                        missing_openings,
                        vision_fn=vision_fn,
                        on_progress=lambda d, t: img_progress.update(f"Auditing scene consistency ({d}/{t})..."),
                    )
                    if bad_openings:
                        img_progress.update(_image_progress_text(char_keys, bg_keys, opening_keys, state))
                        _run_wave(page, path, bad_openings, **common, collect_mode="download_1k")
            img_progress.update(_image_progress_text(char_keys, bg_keys, opening_keys, state))

        # Refresh latest state and deliver Telegram scene gallery checkpoint if requested.
        path, plan, state = c.project(path)
        gallery_result = None
        if send_gallery and state.get("gallery", {}).get("status") != "continued":
            secrets = credentials()
            owner = secrets.get("TELEGRAM_ALLOWED_USERS", "")
            token = secrets.get("TELEGRAM_BOT_TOKEN", "")
            if owner.isdigit() and token:
                gallery_result = gallery._send(path, plan, state, Telegram(token), owner)
        c.touch_session("flow", url=selectors.FLOW_URL)
        return {
            "project": str(path),
            "flow_project_url": (c.read(path.parent / "browser-context.json").get("flow_project_url") if (path.parent / "browser-context.json").exists() else None),
            "assets_ready": len(ordered_keys),
            "gallery": gallery_result,
        }
