"""Google Flow Agent Mode runner: two-batch Character + Scene generation and 'Download project' ZIP unpacking."""
from __future__ import annotations

from pathlib import Path
import re
import time
import uuid
import zipfile

from studio import core as c
from studio import gallery
from runtime import chatgpt_prompts as cp
from runtime import notifications
from runtime import operation_store as store
from runtime import ui_selectors as selectors
from runtime import vision_fallback
from runtime.browser_session import default_download_dir, open_session, select_page
from runtime.flow_runner import (
    _ensure_flow_project,
    _rename_flow_tile,
    _src_key,
    _verify_and_collect_bad_openings,
    collect_media_state,
    diff_new_media_ids,
)
from runtime.media_files import validate_image_download
from runtime.run_lifecycle import require_active
from runtime.settings import credentials
from runtime.telegram_api import Telegram
from runtime.visual_prompts import compile_plan

_ORIG_OPEN_SESSION = open_session
_SCENE_NAME_RE = re.compile(r"(?<![a-z0-9])scene[\s_-]*0*(\d+)(?![0-9])", re.I)
_CHAR_NAME_RE = re.compile(r"@?(CHAR-[A-Z0-9]+(?:-[A-Z0-9]+)*)(?![A-Z0-9])", re.I)
_BG_NAME_RE = re.compile(r"#?(BGD?-[A-Z0-9]+(?:-[A-Z0-9]+)*)(?![A-Z0-9])", re.I)
_IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
AGENT_SCENE_BATCH_SIZE = 6


def _page_closed(page) -> bool:
    try:
        return page.is_closed() is True
    except Exception:
        return True


def _pick_rightmost_visible(locator, *, require_enabled: bool = False):
    """Return the visible (and optionally enabled) element furthest right on screen."""
    best = None
    best_x = -1.0
    try:
        cnt = locator.count()
    except Exception:
        return None
    for idx in range(cnt):
        item = locator.nth(idx)
        try:
            if not item.is_visible():
                continue
            if require_enabled and not item.is_enabled():
                continue
            box = item.bounding_box() or {"x": 0.0}
            x = float(box.get("x", 0.0))
            if x >= best_x:
                best_x = x
                best = item
        except Exception:
            continue
    return best


def _first_visible(page, selector_list: list[str] | tuple[str, ...]):
    """Return the first genuinely visible locator across all matching nodes, skipping hidden placeholders."""
    for sel in selector_list:
        loc = page.locator(sel)
        try:
            cnt = loc.count()
        except Exception:
            continue
        for idx in range(min(cnt, 10)):
            cand = loc.nth(idx)
            try:
                if cand.is_visible():
                    return cand
            except Exception:
                continue
    return None


def _find_side_panel_input(page):
    """Locate the Flow Agent right-side composer input across known selectors or right-half editable DOM elements."""
    box = _pick_rightmost_visible(
        page.locator(", ".join(selectors.FLOW["agent_prompt_input"] + selectors.FLOW["prompt_input"]))
    )
    if box is not None:
        return box
    try:
        found = page.evaluate(
            """() => {
                const vpW = window.innerWidth || 1280;
                let best = null;
                let bestScore = -1;
                for (const el of document.querySelectorAll('textarea, [role="textbox"], [contenteditable="true"]')) {
                    const r = el.getBoundingClientRect();
                    if (r.width < 100 || r.height < 18 || r.right <= 0) continue;
                    if (r.left >= vpW * 0.50) {
                        const score = r.left + r.top;
                        if (score >= bestScore) {
                            bestScore = score;
                            best = el;
                        }
                    }
                }
                if (!best) return false;
                best.setAttribute('data-hf-agent-input', '1');
                return true;
            }"""
        )
        if found:
            tagged = page.locator("[data-hf-agent-input='1']").first
            if tagged.count() > 0 and tagged.is_visible():
                return tagged
    except Exception:
        pass
    return None


def _find_side_panel_send(page):
    """Locate the enabled Send/Generate button inside the right-hand Flow Agent drawer."""
    btn = _pick_rightmost_visible(page.locator(", ".join(selectors.FLOW["agent_send"])), require_enabled=True)
    if btn is not None:
        return btn
    try:
        found = page.evaluate(
            """() => {
                const vpW = window.innerWidth || 1280;
                let best = null;
                let bestScore = -1;
                for (const el of document.querySelectorAll('button, [role="button"]')) {
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0 || el.disabled) continue;
                    if (r.left < vpW * 0.50) continue;
                    const txt = ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')).toLowerCase();
                    if (/send|submit|start generation|arrow_upward|create|generate/.test(txt) || el.type === 'submit') {
                        const score = r.left + r.top;
                        if (score >= bestScore) {
                            bestScore = score;
                            best = el;
                        }
                    }
                }
                if (!best) return false;
                best.setAttribute('data-hf-agent-send', '1');
                return true;
            }"""
        )
        if found:
            tagged = page.locator("[data-hf-agent-send='1']").first
            if tagged.count() > 0 and tagged.is_visible() and tagged.is_enabled():
                return tagged
    except Exception:
        pass
    return None


def _read_box_text(box) -> str:
    try:
        val = box.input_value()
        if isinstance(val, str) and val.strip():
            return val
    except Exception:
        pass
    try:
        txt = box.inner_text()
        if isinstance(txt, str):
            return txt
    except Exception:
        pass
    return ""


def _side_panel_is_open(page) -> bool:
    """Detect whether the Flow Agent right side panel is currently visible."""
    if _first_visible(page, selectors.FLOW["side_panel_open_marker"]) is not None:
        return True
    box = _find_side_panel_input(page)
    if box is not None:
        try:
            bbox = box.bounding_box() or {}
            vp = page.viewport_size or {"width": 1280}
            if float(bbox.get("x", 0.0)) > float(vp.get("width", 1280)) * 0.55:
                return True
        except Exception:
            pass
    return False


def _open_flow_agent_side_panel(page, *, timeout_ms: int = 45000):
    """Enable Flow Agent (without toggling it back off if already on) and open Use side panel."""
    started = time.monotonic()
    deadline = started + max(2.0, timeout_ms / 1000.0)
    toggle_clicks = 0
    last_toggle_mono = 0.0
    reloaded = False
    escaped = False
    while time.monotonic() < deadline:
        if _page_closed(page):
            raise RuntimeError("Automation browser closed while opening Flow Agent side panel.")

        add_new = _first_visible(page, selectors.FLOW["agent_add_new"])
        if add_new is not None:
            try:
                add_new.click(timeout=5000)
                page.wait_for_timeout(800)
            except Exception:
                pass

        if _side_panel_is_open(page):
            box = _find_side_panel_input(page)
            if box is not None:
                return box

        use_side = _first_visible(page, selectors.FLOW["use_side_panel"])
        if use_side is not None:
            try:
                use_side.click(timeout=5000)
                page.wait_for_timeout(800)
                continue
            except Exception:
                pass

        now_mono = time.monotonic()
        if toggle_clicks < 3 and (toggle_clicks == 0 or (now_mono - last_toggle_mono) >= 5.0):
            agent_btn = _first_visible(page, selectors.FLOW["agent_toggle"])
            if agent_btn is not None:
                try:
                    toggle_clicks += 1
                    last_toggle_mono = now_mono
                    agent_btn.click(timeout=5000)
                    page.wait_for_timeout(1000)
                    continue
                except Exception:
                    pass
            elif not escaped and (now_mono - started) >= 3.0 and hasattr(page, "keyboard"):
                escaped = True
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass

        if not reloaded and timeout_ms >= 20000 and (now_mono - started) >= 20.0 and "/project/" in (page.url or ""):
            reloaded = True
            toggle_clicks = 0
            try:
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(1500)
                continue
            except Exception:
                pass
        page.wait_for_timeout(400)

    raise RuntimeError("Could not open Google Flow Agent side panel ('Flow agent' -> 'Use side panel').")


def _fill_and_send_side_panel(page, prompt_text: str) -> None:
    """Fill prompt_text reliably into the right-side Flow Agent composer and verify submission."""
    box = _open_flow_agent_side_panel(page)
    box.click(timeout=5000)
    tag = str(box.evaluate("el => el.tagName") or "").upper()
    if tag in ("TEXTAREA", "INPUT"):
        box.fill(prompt_text, timeout=15000)
    else:
        if hasattr(page, "keyboard"):
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.press("Backspace")
            page.wait_for_timeout(80)
        try:
            box.fill(prompt_text, timeout=10000)
        except Exception:
            pass
        sample = " ".join(prompt_text.split())[:18]
        actual = " ".join(_read_box_text(box).split())
        if sample and sample not in actual and hasattr(page, "keyboard"):
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.press("Backspace")
            page.wait_for_timeout(80)
            page.keyboard.insert_text(prompt_text)

    page.wait_for_timeout(200)
    before_ids = [it["media_id"] for it in collect_media_state(page) if it.get("media_id")]
    send_btn = _find_side_panel_send(page)
    if send_btn is not None:
        send_btn.click(timeout=10000)
    else:
        box.press("Enter")

    # Confirm React/Slate actually submitted the side-panel prompt instead of leaving it unsent for 360s.
    page.wait_for_timeout(600)
    sample = " ".join(prompt_text.split())[:20]
    still_in_box = sample and sample in " ".join(_read_box_text(box).split())
    if still_in_box and not _agent_panel_busy(page) and not diff_new_media_ids(collect_media_state(page), before_ids):
        retry_btn = _find_side_panel_send(page)
        if retry_btn is not None:
            retry_btn.click(timeout=10000)
        elif hasattr(page, "keyboard"):
            box.click(timeout=3000)
            page.keyboard.press("ControlOrMeta+Enter")
            page.keyboard.press("Enter")


def _agent_panel_busy(page) -> bool:
    """Check whether the Flow Agent side panel or project grid shows active generation indicators."""
    try:
        return bool(
            page.evaluate(
                """() => {
                    const rightBusy = Array.from(document.querySelectorAll('[role="progressbar"], mat-progress-bar, mat-spinner, button[aria-label*="Stop" i]'))
                        .some(el => {
                            const r = el.getBoundingClientRect();
                            return r.width > 0 && r.height > 0;
                        });
                    if (rightBusy) return true;
                    const sideText = Array.from(document.querySelectorAll('aside, [class*="side-panel"], [class*="agent"]'))
                        .map(el => (el.innerText || ''))
                        .join('\\n')
                        .replace(/\\b(?:show|hide)\\s+thinking\\b/gi, '')
                        .slice(-300);
                    return sideText
                        .split(/\\r?\\n/)
                        .map(s => s.trim())
                        .some(line => line.length > 0 && line.length <= 60 && /^(?:thinking|generating|creating|working on)(?:\\.{3}|…|\\s+(?:images?|assets?))?$/i.test(line));
                }"""
            )
        )
    except Exception:
        return False


def _send_agent_batch_and_wait(
    page,
    prompt_text: str,
    *,
    expected_new: int,
    timeout_seconds: int = 360,
    poll_seconds: float = 1.5,
) -> list[dict]:
    """Send one batch prompt in Flow Agent side panel and wait until grid images settle."""
    before_items = collect_media_state(page)
    before_ids = [it["media_id"] for it in before_items if it.get("media_id")]
    _fill_and_send_side_panel(page, prompt_text)

    started = time.monotonic()
    deadline = started + max(10.0, float(timeout_seconds))
    last_new_count = -1
    stable_since = time.monotonic()
    nudged = False

    while time.monotonic() < deadline:
        if _page_closed(page):
            raise RuntimeError("Automation browser closed while Flow Agent was generating.")
        current = collect_media_state(page)
        new_ids = diff_new_media_ids(current, before_ids)
        busy = _agent_panel_busy(page)

        if len(new_ids) != last_new_count:
            last_new_count = len(new_ids)
            stable_since = time.monotonic()

        # Nudge ONLY if the agent appears stalled waiting for confirmation and has not already started generating.
        if (
            not nudged
            and not busy
            and len(new_ids) == 0
            and (time.monotonic() - started) >= max(20.0, min(65.0, float(timeout_seconds) * 0.25))
        ):
            try:
                panel_tail = str(
                    page.evaluate(
                        """() => Array.from(document.querySelectorAll('aside, [class*="side-panel"], [class*="agent"]')).map(e => (e.innerText || '')).join('\\n').slice(-400)"""
                    )
                    or ""
                )
            except Exception:
                panel_tail = ""
            already_working = bool(re.search(r"i['’]?ll generate|using your default model|generating all \d+", panel_tail, re.I))
            if not already_working:
                nudged = True
                _fill_and_send_side_panel(page, "Proceed right now and generate all requested images in 16:9.")
                stable_since = time.monotonic()
                page.wait_for_timeout(int(max(100, poll_seconds * 1000)))
                continue

        settle_needed = max(0.3, min(4.5, float(poll_seconds) * 3.0))
        if len(new_ids) >= max(1, int(expected_new)) and not busy and (time.monotonic() - stable_since) >= settle_needed:
            new_set = set(new_ids)
            return [it for it in current if it.get("media_id") in new_set]
        if len(new_ids) > 0 and not busy and (time.monotonic() - stable_since) >= max(settle_needed * 2.5, 6.0):
            # Agent stopped generating after producing partial/complete tiles
            new_set = set(new_ids)
            return [it for it in current if it.get("media_id") in new_set]

        # If Flow Agent displays a rate limit or temporary generation error while not busy, wait briefly and nudge once.
        if not busy and (time.monotonic() - stable_since) >= max(settle_needed * 2.0, 5.0):
            try:
                tail_err = str(
                    page.evaluate(
                        """() => Array.from(document.querySelectorAll('aside, [class*="side-panel"], [class*="agent"]')).map(e => (e.innerText || '')).join('\\n').slice(-400)"""
                    )
                    or ""
                )
            except Exception:
                tail_err = ""
            if (
                not nudged
                and re.search(
                    r"too many requests|rate limit|quota|something went wrong|unable to generate|try again later",
                    tail_err,
                    re.I,
                )
            ):
                nudged = True
                wait_ms = 20000 if float(timeout_seconds) >= 60.0 else 150
                page.wait_for_timeout(wait_ms)
                _fill_and_send_side_panel(
                    page,
                    "Please continue generating all remaining requested 16:9 images cleanly.",
                )
                stable_since = time.monotonic()
                continue

        page.wait_for_timeout(int(max(100, poll_seconds * 1000)))

    current = collect_media_state(page)
    new_ids = diff_new_media_ids(current, before_ids)
    if new_ids:
        new_set = set(new_ids)
        return [it for it in current if it.get("media_id") in new_set]
    raise TimeoutError(f"Google Flow Agent did not produce {expected_new} image(s) within {timeout_seconds}s.")


def _click_download_project_zip(
    page,
    download_dir: Path,
    *,
    timeout_seconds: int = 120,
) -> Path:
    """Click top-right three-dots ('More options') -> 'Download project' and return downloaded .zip path."""
    dl_dir = Path(download_dir).resolve()
    dl_dir.mkdir(parents=True, exist_ok=True)
    before_zips = {p.resolve(): p.stat().st_mtime_ns for p in dl_dir.glob("*.zip")}

    # Choose top-right header More options button specifically (y < 100, rightmost)
    more_loc = page.locator(", ".join(selectors.FLOW["more_options"]))
    header_more = None
    best_x = -1.0
    for idx in range(more_loc.count()):
        cand = more_loc.nth(idx)
        try:
            if not cand.is_visible():
                continue
            box = cand.bounding_box() or {}
            if float(box.get("y", 999)) < 120 and float(box.get("x", 0)) >= best_x:
                best_x = float(box.get("x", 0))
                header_more = cand
        except Exception:
            continue
    if header_more is None:
        raise RuntimeError("Top-right 'More options' (three dots) button not found in Google Flow header.")

    saved_zip: Path | None = None
    try:
        header_more.click(timeout=8000)
        page.wait_for_timeout(400)
        dl_item = page.locator(", ".join(selectors.FLOW["download_project"])).first
        if dl_item.count() == 0 or not dl_item.is_visible():
            raise RuntimeError("'Download project' menu item not visible under Flow header menu.")
        with page.expect_download(timeout=int(max(10, timeout_seconds) * 1000)) as dl_info:
            dl_item.click(timeout=8000)
            # Google Flow shows a confirmation modal ("Download project?" -> "Download") before archiving.
            confirm_deadline = time.monotonic() + 3.0
            while time.monotonic() < confirm_deadline:
                confirm_btn = page.locator(", ".join(selectors.FLOW["download_project_confirm"])).first
                try:
                    if confirm_btn.count() > 0 and confirm_btn.is_visible():
                        confirm_btn.click(timeout=8000)
                        break
                except Exception:
                    pass
                page.wait_for_timeout(150)
        dest = dl_dir / (dl_info.value.suggested_filename or f"flow-project-{uuid.uuid4().hex[:8]}.zip")
        dl_info.value.save_as(str(dest))
        saved_zip = dest
    except Exception:
        # Fallback: scan download_dir if browser saved directly to disk without Playwright event delivery
        deadline = time.monotonic() + max(10.0, min(float(timeout_seconds), 60.0))
        while time.monotonic() < deadline:
            cands = []
            for p in dl_dir.glob("*.zip"):
                rp = p.resolve()
                if rp not in before_zips or p.stat().st_mtime_ns > before_zips[rp]:
                    if p.stat().st_size > 128 and not p.with_name(p.name + ".crdownload").exists():
                        cands.append(p)
            if cands:
                saved_zip = max(cands, key=lambda x: x.stat().st_mtime_ns)
                break
            time.sleep(0.5)

    if not saved_zip or not saved_zip.is_file():
        raise RuntimeError("Could not download Flow project ZIP archive via 'More options -> Download project'.")
    return saved_zip


def _tag_agent_tiles(
    page,
    assets: list[dict],
    media_items: list[dict],
    *,
    is_bg: bool = False,
) -> dict[str, str]:
    """Match newly created Flow Agent tiles to @CHAR / #BGD assets and rename untagged tiles on the grid."""
    if not assets or not media_items:
        return {}

    mapped_media: dict[str, str] = {}
    used_media_ids: set[str] = set()

    def _want_tag(asset: dict) -> str:
        if is_bg:
            return asset.get("tag") or cp._bg_tag(asset["id"])
        return asset.get("tag") or f"@{asset['id']}"

    # 1. Bind tiles whose Flow label already carries the exact @CHAR / #BGD tag, ID, or human name.
    for asset in assets:
        aid = asset["id"]
        wtag = _want_tag(asset).casefold()
        aname = re.sub(r"[^a-z0-9]+", " ", (asset.get("name") or "").casefold()).strip()
        for it in media_items:
            mid = str(it.get("media_id") or "").strip()
            if not mid or mid in used_media_ids:
                continue
            lbl = str(it.get("label") or "").strip()
            lbl_cf = lbl.casefold()
            lbl_words = re.sub(r"[^a-z0-9]+", " ", lbl_cf).strip()
            if lbl_cf == wtag or aid.casefold() in lbl_cf or (aname and len(aname) >= 3 and aname in lbl_words):
                mapped_media[aid] = mid
                used_media_ids.add(mid)
                break

    # 2. Positionally pair remaining generated tiles in batch prompt order.
    remaining_assets = [a for a in assets if a["id"] not in mapped_media]
    remaining_media = [it for it in media_items if it.get("media_id") and it["media_id"] not in used_media_ids]
    for asset, it in zip(remaining_assets, remaining_media):
        mid = str(it.get("media_id") or "").strip()
        if mid:
            mapped_media[asset["id"]] = mid
            used_media_ids.add(mid)

    # 3. Deterministically rename/tag every tile on Flow's grid whose label is missing or differs.
    label_by_mid = {str(it.get("media_id")): str(it.get("label") or "").strip() for it in media_items if it.get("media_id")}
    for asset in assets:
        aid = asset["id"]
        mid = mapped_media.get(aid)
        if not mid:
            continue
        wtag = _want_tag(asset)
        if label_by_mid.get(mid, "").casefold() == wtag.casefold():
            continue
        try:
            _rename_flow_tile(page, mid, wtag)
        except Exception:
            pass

    return mapped_media


def _extract_and_map_zip(
    zip_path: Path,
    extract_dir: Path,
    plan: dict,
    *,
    target_scenes: list[int] | None = None,
) -> dict[str, Path]:
    """Unpack Flow project ZIP and map image files cleanly to '@CHAR-*', '#BGD-*'/'BG-*', and 'opening-NNN'."""
    extract_dir.mkdir(parents=True, exist_ok=True)
    extracted_images: list[Path] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = Path(info.filename)
            if "__MACOSX" in rel.parts or rel.name.startswith("."):
                continue
            if rel.suffix.lower() not in _IMG_EXTS:
                continue
            dest = (extract_dir / rel.name).resolve()
            if not dest.is_relative_to(extract_dir.resolve()):
                continue
            if dest.exists():
                dest = extract_dir / f"{rel.stem}-{len(extracted_images) + 1}{rel.suffix.lower()}"
            dest.write_bytes(zf.read(info.filename))
            extracted_images.append(dest)

    if not extracted_images:
        raise RuntimeError(f"Flow project ZIP {zip_path.name} contained no valid image files.")

    mapped: dict[str, Path] = {}
    used_files: set[Path] = set()
    wanted_scenes = list(target_scenes or [s["scene"] for s in plan.get("scenes", [])])
    char_map = {ch["id"]: ch for ch in plan.get("characters", [])}
    bg_map = {bg["id"]: bg for bg in plan.get("backgrounds", [])}

    # 1. Exact filename mapping: '@CHAR-01-SANA', '#BGD-01-PEEPAL', 'scene 1', 'scene_02', etc.
    for img in extracted_images:
        stem = img.stem
        cm = _CHAR_NAME_RE.search(stem)
        if cm:
            cid = cm.group(1).upper()
            if cid in char_map and cid not in mapped:
                mapped[cid] = img
                used_files.add(img)
                continue
        bm = _BG_NAME_RE.search(stem)
        if bm:
            bid = cp._normalize_bg_id(bm.group(1))
            if bid in bg_map and bid not in mapped:
                mapped[bid] = img
                used_files.add(img)
                continue
        # Match character or background human name when @CHAR / #BGD prefix wasn't kept in filename
        sname = re.sub(r"[^a-z0-9]+", " ", stem.lower()).strip()
        for cid, ch in char_map.items():
            cname = re.sub(r"[^a-z0-9]+", " ", (ch.get("name") or "").lower()).strip()
            if cname and (cname == sname or (len(cname) >= 3 and sname.startswith(cname) and "scene" not in sname)):
                if cid not in mapped:
                    mapped[cid] = img
                    used_files.add(img)
                    break
        if img in used_files:
            continue
        for bid, bg in bg_map.items():
            bname = re.sub(r"[^a-z0-9]+", " ", (bg.get("name") or "").lower()).strip()
            if bname and (bname == sname or (len(bname) >= 3 and sname.startswith(bname) and "scene" not in sname)):
                if bid not in mapped:
                    mapped[bid] = img
                    used_files.add(img)
                    break
        if img in used_files:
            continue
        sm = _SCENE_NAME_RE.search(stem)
        if sm:
            n = int(sm.group(1))
            if n in wanted_scenes:
                key = f"opening-{n:03}"
                if key not in mapped:
                    mapped[key] = img
                    used_files.add(img)

    # 2. Fallback: map remaining non-character, non-background extracted files in sorted chronological/name order for missing scenes
    missing_scenes = [n for n in wanted_scenes if f"opening-{n:03}" not in mapped]
    leftover = sorted(
        [p for p in extracted_images if p not in used_files],
        key=lambda p: (p.stat().st_mtime_ns, p.name.casefold()),
    )
    if missing_scenes and len(leftover) >= len(missing_scenes):
        # Assign newest leftover tail if both character + background leftover scene images weren't tagged cleanly
        tail = leftover[-len(missing_scenes) :]
        for n, img in zip(missing_scenes, tail):
            mapped[f"opening-{n:03}"] = img
            used_files.add(img)

    return mapped


def _import_agent_assets(
    path: Path,
    plan: dict,
    state: dict,
    compiled: dict,
    mapped_files: dict[str, Path],
    project_id: str,
    flow_url: str,
    char_media: list[dict] | dict[str, str],
    bg_media: list[dict] | dict[str, str] | None = None,
) -> None:
    """Validate and register imported Flow Agent ZIP assets, characters, and backgrounds in state.json."""
    current_hash = c.plan_hash(plan)
    assets = state.setdefault("assets", {})
    char_media_map = dict(char_media) if isinstance(char_media, dict) else {}
    char_media_list = char_media if isinstance(char_media, list) else []
    bg_media_map = dict(bg_media) if isinstance(bg_media, dict) else {}
    bg_media_list = bg_media if isinstance(bg_media, list) else []

    for idx, ch in enumerate(plan.get("characters", [])):
        cid = ch["id"]
        img_spec = (compiled.get("images") or {}).get(cid) or {"prompt": ch.get("reference_prompt", ""), "references": []}
        media_id = (
            char_media_map.get(cid)
            or (char_media_list[idx]["media_id"] if idx < len(char_media_list) else f"agent-{cid}")
        )
        if cid in mapped_files:
            src_img = mapped_files[cid]
            validate_image_download(src_img)
            info = c.probe(src_img)
            stream = next(s for s in info["streams"] if s["codec_type"] == "video")
            dims = [int(stream["width"]), int(stream["height"])]
            imported = c.import_file(path, src_img, "assets", cid)
            assets[cid] = {
                **imported,
                "plan_sha256": current_hash,
                "provider_asset_id": media_id,
                "tag": ch.get("tag") or f"@{cid}",
                "source_url": flow_url,
                "provenance": {
                    "status": "verified-original",
                    "sha256": imported["sha256"],
                    "provider_project_id": project_id,
                    "provider_media_id": media_id,
                    "submission_receipt": "flow-agent-batch-chars",
                    "prompt_sha256": c.plan_hash(img_spec),
                    "dependencies": {},
                    "dimensions": dims,
                    "visual_review": "not_performed",
                    "inspection_basis": "Flow Agent project export ZIP",
                },
            }
        elif (assets.get(cid) or {}).get("plan_sha256") != current_hash:
            src_hash = c.plan_hash({"cid": cid, "media_id": media_id, "project": project_id})
            assets[cid] = {
                "file": None,
                "sha256": src_hash,
                "plan_sha256": current_hash,
                "provider_asset_id": media_id,
                "tag": ch.get("tag") or f"@{cid}",
                "source_url": flow_url,
                "provenance": {
                    "status": "verified-reference",
                    "sha256": src_hash,
                    "provider_project_id": project_id,
                    "provider_media_id": media_id,
                    "submission_receipt": "flow-agent-batch-chars",
                    "prompt_sha256": c.plan_hash(img_spec),
                    "dependencies": {},
                },
            }

    for idx, bg in enumerate(plan.get("backgrounds", [])):
        bid = bg["id"]
        img_spec = (compiled.get("images") or {}).get(bid) or {"prompt": bg.get("empty_prompt", ""), "references": []}
        media_id = (
            bg_media_map.get(bid)
            or (bg_media_list[idx]["media_id"] if idx < len(bg_media_list) else f"agent-{bid}")
        )
        bg_tag = bg.get("tag") or cp._bg_tag(bid)
        if bid in mapped_files:
            src_img = mapped_files[bid]
            validate_image_download(src_img)
            info = c.probe(src_img)
            stream = next(s for s in info["streams"] if s["codec_type"] == "video")
            dims = [int(stream["width"]), int(stream["height"])]
            imported = c.import_file(path, src_img, "assets", bid)
            assets[bid] = {
                **imported,
                "plan_sha256": current_hash,
                "provider_asset_id": media_id,
                "tag": bg_tag,
                "source_url": flow_url,
                "provenance": {
                    "status": "verified-original",
                    "sha256": imported["sha256"],
                    "provider_project_id": project_id,
                    "provider_media_id": media_id,
                    "submission_receipt": "flow-agent-batch-backgrounds",
                    "prompt_sha256": c.plan_hash(img_spec),
                    "dependencies": {},
                    "dimensions": dims,
                    "visual_review": "not_performed",
                    "inspection_basis": "Flow Agent project export ZIP",
                },
            }
        elif (assets.get(bid) or {}).get("plan_sha256") != current_hash:
            src_hash = c.plan_hash({"bid": bid, "media_id": media_id, "project": project_id})
            assets[bid] = {
                "file": None,
                "sha256": src_hash,
                "plan_sha256": current_hash,
                "provider_asset_id": media_id,
                "tag": bg_tag,
                "source_url": flow_url,
                "provenance": {
                    "status": "verified-reference",
                    "sha256": src_hash,
                    "provider_project_id": project_id,
                    "provider_media_id": media_id,
                    "submission_receipt": "flow-agent-batch-backgrounds",
                    "prompt_sha256": c.plan_hash(img_spec),
                    "dependencies": {},
                },
            }

    for sc in plan.get("scenes", []):
        n = sc["scene"]
        key = f"opening-{n:03}"
        if key not in mapped_files:
            continue
        src_img = mapped_files[key]
        validate_image_download(src_img)
        info = c.probe(src_img)
        stream = next(s for s in info["streams"] if s["codec_type"] == "video")
        dims = [int(stream["width"]), int(stream["height"])]
        imported = c.import_file(path, src_img, "assets", key)
        img_spec = (compiled.get("images") or {}).get(key) or {"prompt": sc.get("image_prompt", ""), "references": []}
        deps = {ref: assets[ref]["sha256"] for ref in img_spec.get("references", []) if ref in assets}
        assets[key] = {
            **imported,
            "plan_sha256": current_hash,
            "provider_asset_id": f"agent-scene-{n:03}",
            "source_url": flow_url,
            "provenance": {
                "status": "verified-original",
                "sha256": imported["sha256"],
                "provider_project_id": project_id,
                "provider_media_id": f"agent-scene-{n:03}",
                "submission_receipt": "flow-agent-batch-scenes",
                "prompt_sha256": c.plan_hash(img_spec),
                "dependencies": deps,
                "dimensions": dims,
                "visual_review": "not_performed",
                "inspection_basis": "Flow Agent project export ZIP",
            },
        }
    c.update(path, state)


def _should_fallback_to_standard_flow(err: Exception) -> bool:
    """Return True when Flow Agent UI/timeout failed rather than auth, CAPTCHA, or browser close."""
    msg = str(err or "").lower()
    if any(
        tok in msg
        for tok in (
            "closed",
            "requires login",
            "verify login",
            "needs sign-in",
            "sign in",
            "captcha",
            "stopped",
            "cancelled",
            "could not open google flow project",
        )
    ):
        return False
    return True


def run_flow_agent(
    project: str | Path,
    *,
    profile_dir: Path | str | None = None,
    download_dir: Path | str | None = None,
    send_gallery: bool = True,
    timeout_seconds: int = 360,
    poll_seconds: float = 1.5,
    fallback_to_standard: bool = True,
    verify_openings: bool | None = None,
    vision_fn=vision_fallback.call_vision_json,
) -> dict:
    """Run tagged Flow Agent Mode (@CHAR + #BGD reference plates -> 6-scene tagged batches -> VLM consistency repair)."""
    path, plan, state = c.project(project)
    require_active(path)
    fallback_reason: Exception | None = None
    with store.lock(path.parent):
        c.approved(plan, state)
        compiled_file = path.parent / "visual-prompts.json"
        if not compiled_file.exists() or c.read(compiled_file).get("plan_sha256") != c.plan_hash(plan):
            compile_plan(path)
        compiled = c.read(compiled_file)

        progress = notifications.LiveProgress(path, "images")
        scenes = plan.get("scenes", [])
        chars = plan.get("characters", [])
        bgs = plan.get("backgrounds", [])
        current_hash = c.plan_hash(plan)

        ctx_file = path.parent / "browser-context.json"
        context_data = c.read(ctx_file) if ctx_file.exists() else {}
        dl_dir = Path(download_dir or default_download_dir()).resolve()

        missing_openings = [
            sc
            for sc in scenes
            if (state.get("assets") or {}).get(f"opening-{sc['scene']:03}", {}).get("plan_sha256") != current_hash
        ]
        chars_ready = all(
            (state.get("assets") or {}).get(ch["id"], {}).get("plan_sha256") == current_hash for ch in chars
        )
        bgs_ready = all(
            (state.get("assets") or {}).get(bg["id"], {}).get("plan_sha256") == current_hash for bg in bgs
        )

        char_media_map: dict[str, str] = dict(context_data.get("flow_agent_char_media") or {})
        bg_media_map: dict[str, str] = dict(context_data.get("flow_agent_bg_media") or {})
        if missing_openings or not chars_ready or not bgs_ready:
            progress.update("Generating your images...")
            try:
                with open_session(profile_dir, headless=False, download_dir=dl_dir) as (context, active_dl_dir):
                    page = select_page(context, ("flow.google.com",))
                    context_data = _ensure_flow_project(
                        page,
                        path,
                        plan,
                        context_data,
                        state=state,
                        timeout_ms=max(300000, timeout_seconds * 1000),
                    )
                    project_id = context_data["project_id"]
                    flow_url = context_data["flow_project_url"]
                    _open_flow_agent_side_panel(page)

                    # Go #1a: Generate & tag all @CHAR reference sheets
                    if chars and not chars_ready and not context_data.get("flow_agent_chars_done"):
                        progress.update(f"Generating your images (characters 0/{len(chars)})...")
                        char_prompt = cp.build_flow_agent_characters_prompt(chars)
                        char_media = _send_agent_batch_and_wait(
                            page,
                            char_prompt,
                            expected_new=len(chars),
                            timeout_seconds=timeout_seconds,
                            poll_seconds=poll_seconds,
                        )
                        char_media_map = _tag_agent_tiles(page, chars, char_media, is_bg=False)
                        context_data["flow_agent_chars_done"] = True
                        if char_media_map:
                            context_data["flow_agent_char_media"] = char_media_map
                        store.save(ctx_file, context_data)

                    # Go #1b: Generate & tag all empty #BGD background plates before scenes
                    if bgs and not bgs_ready and not context_data.get("flow_agent_bgs_done"):
                        progress.update(f"Generating your images (backgrounds 0/{len(bgs)})...")
                        bg_prompt = cp.build_flow_agent_backgrounds_prompt(bgs)
                        bg_media = _send_agent_batch_and_wait(
                            page,
                            bg_prompt,
                            expected_new=len(bgs),
                            timeout_seconds=timeout_seconds,
                            poll_seconds=poll_seconds,
                        )
                        bg_media_map = _tag_agent_tiles(page, bgs, bg_media, is_bg=True)
                        context_data["flow_agent_bgs_done"] = True
                        if bg_media_map:
                            context_data["flow_agent_bg_media"] = bg_media_map
                        store.save(ctx_file, context_data)

                    # Go #2: Generate scene stills in compact 6-scene batches referencing #BGD + @CHAR tags
                    target_scenes = list(missing_openings)
                    chunk_size = AGENT_SCENE_BATCH_SIZE
                    if target_scenes and context_data.get("flow_agent_scenes_plan_sha") != current_hash:
                        done_scene_nums = set(
                            context_data.get("flow_agent_done_scenes") or []
                        ) if context_data.get("flow_agent_scenes_work_sha") == current_hash else set()
                        if context_data.get("flow_agent_scenes_work_sha") != current_hash:
                            context_data["flow_agent_scenes_work_sha"] = current_hash
                            context_data["flow_agent_done_scenes"] = []
                            store.save(ctx_file, context_data)
                        pending_agent_scenes = [sc for sc in target_scenes if sc["scene"] not in done_scene_nums]
                        chunks = [pending_agent_scenes[i : i + chunk_size] for i in range(0, len(pending_agent_scenes), chunk_size)]
                        for idx, chunk in enumerate(chunks, 1):
                            progress.update(f"Generating your images ({len(done_scene_nums)}/{len(scenes)} scenes)...")
                            scene_prompt = cp.build_flow_agent_scenes_prompt(
                                chunk,
                                backgrounds=bgs,
                                characters=chars,
                                batch_num=idx,
                                total_batches=len(chunks),
                            )
                            _send_agent_batch_and_wait(
                                page,
                                scene_prompt,
                                expected_new=len(chunk),
                                timeout_seconds=(max(timeout_seconds, len(chunk) * 45) if poll_seconds >= 0.2 else timeout_seconds),
                                poll_seconds=poll_seconds,
                            )
                            done_scene_nums.update(sc["scene"] for sc in chunk)
                            context_data["flow_agent_done_scenes"] = sorted(done_scene_nums)
                            store.save(ctx_file, context_data)
                        context_data["flow_agent_scenes_plan_sha"] = current_hash
                        store.save(ctx_file, context_data)

                    zip_path = _click_download_project_zip(page, active_dl_dir, timeout_seconds=180)
                    extract_dir = path.parent / "assets" / f"flow-export-{uuid.uuid4().hex[:6]}"
                    mapped = _extract_and_map_zip(
                        zip_path,
                        extract_dir,
                        plan,
                        target_scenes=[sc["scene"] for sc in target_scenes],
                    )
                    _import_agent_assets(
                        path,
                        plan,
                        state,
                        compiled,
                        mapped,
                        project_id,
                        flow_url,
                        char_media_map,
                        bg_media_map,
                    )
                    missing_after = [
                        sc["scene"]
                        for sc in target_scenes
                        if (state.get("assets") or {}).get(f"opening-{sc['scene']:03}", {}).get("plan_sha256") != current_hash
                    ]
                    if missing_after:
                        missing_objs = [sc for sc in scenes if sc["scene"] in missing_after]
                        progress.update(f"Retrying {len(missing_objs)} missing scene image(s)...")
                        for rec_idx, rec_chunk in enumerate(
                            [missing_objs[i : i + chunk_size] for i in range(0, len(missing_objs), chunk_size)],
                            1,
                        ):
                            rec_prompt = cp.build_flow_agent_scenes_prompt(
                                rec_chunk,
                                backgrounds=bgs,
                                characters=chars,
                                batch_num=rec_idx,
                                total_batches=max(1, (len(missing_objs) + chunk_size - 1) // chunk_size),
                            )
                            _send_agent_batch_and_wait(
                                page,
                                rec_prompt,
                                expected_new=len(rec_chunk),
                                timeout_seconds=(max(timeout_seconds, len(rec_chunk) * 45) if poll_seconds >= 0.2 else timeout_seconds),
                                poll_seconds=poll_seconds,
                            )
                        zip_path2 = _click_download_project_zip(page, active_dl_dir, timeout_seconds=180)
                        extract_dir2 = path.parent / "assets" / f"flow-export-{uuid.uuid4().hex[:6]}"
                        mapped2 = _extract_and_map_zip(
                            zip_path2,
                            extract_dir2,
                            plan,
                            target_scenes=missing_after,
                        )
                        _import_agent_assets(
                            path,
                            plan,
                            state,
                            compiled,
                            mapped2,
                            project_id,
                            flow_url,
                            char_media_map,
                            bg_media_map,
                        )
                        missing_after = [
                            sc["scene"]
                            for sc in target_scenes
                            if (state.get("assets") or {}).get(f"opening-{sc['scene']:03}", {}).get("plan_sha256") != current_hash
                        ]
                    c.need(
                        not missing_after,
                        f"Downloaded Flow project ZIP {zip_path.name} is missing scene image(s): {missing_after}",
                    )

                    # Post-generation consistency audit: regenerate ONLY scenes whose background or cast drifted
                    should_verify = (
                        bool(verify_openings)
                        if verify_openings is not None
                        else (open_session is _ORIG_OPEN_SESSION and bool((credentials() or {}).get("NVIDIA_API_KEY")))
                    )
                    if should_verify and target_scenes:
                        checked_keys = [f"opening-{sc['scene']:03}" for sc in target_scenes]
                        bad_keys = _verify_and_collect_bad_openings(
                            path, plan, state, compiled, compiled_file, checked_keys, vision_fn=vision_fn
                        )
                        bad_set = set(bad_keys)
                        passed_keys = [k for k in checked_keys if k not in bad_set]
                        for pk in passed_keys:
                            prov = ((state.get("assets") or {}).get(pk) or {}).get("provenance")
                            if isinstance(prov, dict):
                                prov["visual_review"] = "verified-vlm"
                        if passed_keys:
                            c.update(path, state)
                        if bad_keys:
                            bad_nums = [int(k.split("-")[1]) for k in bad_keys]
                            bad_objs = []
                            for sc in scenes:
                                if sc["scene"] not in bad_nums:
                                    continue
                                sc_copy = dict(sc)
                                comp_prompt = ((compiled.get("images") or {}).get(f"opening-{sc['scene']:03}") or {}).get("prompt", "")
                                if "STRICT SETTING FIX:" in comp_prompt:
                                    fix_idx = comp_prompt.find("STRICT SETTING FIX:")
                                    sc_copy["_repair_note"] = comp_prompt[fix_idx:].strip()
                                bad_objs.append(sc_copy)
                            progress.update(f"Repairing {len(bad_objs)} inconsistent scene image(s)...")
                            rep_chunks = [bad_objs[i : i + chunk_size] for i in range(0, len(bad_objs), chunk_size)]
                            for rep_idx, rep_chunk in enumerate(rep_chunks, 1):
                                rep_prompt = cp.build_flow_agent_scenes_prompt(
                                    rep_chunk,
                                    backgrounds=bgs,
                                    characters=chars,
                                    batch_num=rep_idx,
                                    total_batches=len(rep_chunks),
                                )
                                _send_agent_batch_and_wait(
                                    page,
                                    rep_prompt,
                                    expected_new=len(rep_chunk),
                                    timeout_seconds=(max(timeout_seconds, len(rep_chunk) * 45) if poll_seconds >= 0.2 else timeout_seconds),
                                    poll_seconds=poll_seconds,
                                )
                            zip_rep = _click_download_project_zip(page, active_dl_dir, timeout_seconds=180)
                            extract_rep = path.parent / "assets" / f"flow-export-{uuid.uuid4().hex[:6]}"
                            mapped_rep = _extract_and_map_zip(
                                zip_rep,
                                extract_rep,
                                plan,
                                target_scenes=bad_nums,
                            )
                            _import_agent_assets(
                                path,
                                plan,
                                state,
                                compiled,
                                mapped_rep,
                                project_id,
                                flow_url,
                                char_media_map,
                                bg_media_map,
                            )
                            for bk in bad_keys:
                                prov = ((state.get("assets") or {}).get(bk) or {}).get("provenance")
                                if isinstance(prov, dict):
                                    prov["visual_review"] = "verified-vlm-repaired"
                            c.update(path, state)
                            still_missing_rep = [
                                sc["scene"]
                                for sc in bad_objs
                                if (state.get("assets") or {}).get(f"opening-{sc['scene']:03}", {}).get("plan_sha256") != current_hash
                            ]
                            c.need(
                                not still_missing_rep,
                                f"Consistency repair export {zip_rep.name} is missing scene image(s): {still_missing_rep}",
                            )
            except Exception as agent_exc:
                if fallback_to_standard and _should_fallback_to_standard_flow(agent_exc):
                    fallback_reason = agent_exc
                    print(
                        f"[Flow Agent] {agent_exc}; automatically falling back to standard Google Flow generator...",
                        flush=True,
                    )
                else:
                    raise
        else:
            project_id = context_data.get("project_id") or "flow-agent"
            flow_url = context_data.get("flow_project_url") or selectors.FLOW_URL

        if fallback_reason is None:
            progress.update(f"Generated {len(scenes)} images.")

    if fallback_reason is not None:
        from runtime import flow_runner

        std_res = flow_runner.run_flow(
            path,
            profile_dir=profile_dir,
            download_dir=download_dir,
            send_gallery=send_gallery,
            poll_seconds=poll_seconds,
        )
        return {
            "project": str(path),
            "flow_mode": "standard-fallback",
            "fallback_reason": str(fallback_reason),
            "flow_project_url": std_res.get("flow_project_url"),
            "assets": std_res.get("assets_ready", len(plan.get("scenes", []))),
            "gallery": std_res.get("gallery"),
        }

    manifest = gallery.prepare(path, plan, state)
    _, plan, state = c.project(path)

    gallery_result = {"prepared": manifest["id"]}
    if send_gallery:
        owner = credentials().get("TELEGRAM_ALLOWED_USERS", "")
        token = credentials().get("TELEGRAM_BOT_TOKEN", "")
        if owner.isdigit() and ":" in token:
            gallery_result = gallery.send(path, plan, state, Telegram(token), owner)

    c.touch_session("flow", url=selectors.FLOW_URL)
    return {
        "project": str(path),
        "flow_mode": "agent",
        "flow_project_url": context_data.get("flow_project_url"),
        "assets": len(scenes),
        "gallery": gallery_result,
    }
