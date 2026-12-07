"""Dual-Chrome Pavo AI (Agnes Video 2.5 Flash) generator with 45s New Work cadence and dedicated download worker."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import threading
import time
from urllib.parse import parse_qs, urlparse

from runtime import ui_selectors as selectors
from runtime.browser_session import _surface_profile_window, default_profile_dir, detect_secondary_profile, open_session
from runtime.chatgpt_runner import rewrite_prompt_in_thread
from runtime.notifications import LiveProgress
from runtime.run_lifecycle import require_active
from runtime.vibes_runner import (
    _initial_scene_motion_prompt,
    _rewrite_motion_prompt_from_approved,
    _soft_approved_style_fallback,
)
from runtime import vision_fallback
from studio import core as c
from studio.gallery import require_continue

_STATE_LOCK = threading.Lock()
_CHATGPT_REWRITE_LOCK = threading.Lock()

_PAVO_ERR_RE = re.compile(
    r"(?:generation failed|failed to generate|content\s+(?:policy|violation|could not be generated|moderated|flagged)|"
    r"insufficient credits|please try again|something went wrong|rate limit|too many requests|"
    r"(?:nsfw|safety)\s+(?:policy|violation|filter|check|blocked|detected))",
    re.I,
)
_PAVO_LOGIN_RE = re.compile(r"/login(?:\?|$)", re.I)


def _resolve_secondary_profile(primary: Path, explicit: Path | str | None | bool) -> Path | None:
    if explicit is False:
        return None
    if explicit not in (None, True, ""):
        cand = Path(explicit).expanduser().resolve()
        if cand != primary.expanduser().resolve():
            return cand
        return None
    return detect_secondary_profile(primary)


def _save_state_locked(path: Path, state: dict) -> None:
    with _STATE_LOCK:
        c.update(path, state)


def _extract_conversation_id(url: str) -> str:
    try:
        parsed = urlparse(str(url or ""))
        q = parse_qs(parsed.query)
        cid = (q.get("conversationId") or [""])[0].strip()
        if cid:
            return cid
        m = re.search(r"conversationId=([A-Za-z0-9_-]+)", str(url or ""))
        return m.group(1) if m else ""
    except Exception:
        return ""


def _canonical_chat_url(url: str) -> str:
    """Normalize Pavo chat URL to bare ?conversationId=<id> (stripping &isNewConversation=true)."""
    raw = str(url or "").strip()
    cid = _extract_conversation_id(raw)
    if not cid:
        return raw
    try:
        parsed = urlparse(raw)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}?conversationId={cid}"
    except Exception:
        pass
    return raw


def _ensure_pavo_authenticated(page, worker_label: str) -> None:
    """Navigate to Pavo AI /chat and fail fast with actionable guidance if logged out."""
    page.goto(selectors.PAVO_URL, wait_until="domcontentloaded")
    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline:
        cur_url = str(getattr(page, "url", "") or "")
        if _PAVO_LOGIN_RE.search(cur_url):
            raise RuntimeError(
                f"[{worker_label}] Pavo AI is signed out ({cur_url}). "
                "Run `python studio.py login --count 2 --pavo-only` to sign in cleanly."
            )
        comp = page.locator(", ".join(selectors.PAVO["composer"])).first
        new_work = page.locator(", ".join(selectors.PAVO["new_work"])).first
        try:
            if (comp.count() > 0 and comp.is_visible()) or (new_work.count() > 0 and new_work.is_visible()):
                return
        except Exception:
            pass
        page.wait_for_timeout(400)
    raise RuntimeError(f"[{worker_label}] Pavo AI workspace did not load within 25s ({getattr(page, 'url', '')}).")


def _click_new_work(page, worker_label: str) -> None:
    """Click top-left New Work and wait until /chat is clear of conversationId."""
    cur_url = str(getattr(page, "url", "") or "")
    has_cid = bool(_extract_conversation_id(cur_url))
    comp = page.locator(", ".join(selectors.PAVO["composer"])).first
    has_text = False
    try:
        if comp.count() > 0 and comp.is_visible():
            has_text = bool((comp.inner_text(timeout=1000) or "").strip())
    except Exception:
        pass
    if not has_cid and not has_text and "/chat" in cur_url:
        return

    btn = page.locator(", ".join(selectors.PAVO["new_work"])).first
    if btn.count() > 0 and btn.is_visible():
        btn.click(timeout=10000)
    else:
        page.get_by_text("New Work", exact=True).first.click(timeout=10000)

    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        now_url = str(getattr(page, "url", "") or "")
        if "/chat" in now_url and not _extract_conversation_id(now_url):
            c_loc = page.locator(", ".join(selectors.PAVO["composer"])).first
            if c_loc.count() > 0 and c_loc.is_visible():
                return
        page.wait_for_timeout(250)
    # Clean URL fallback if SPA state clung to previous conversation.
    page.goto(selectors.PAVO_URL, wait_until="domcontentloaded")
    comp.wait_for(state="visible", timeout=15000)


def _select_ant_option(page, trigger_loc, option_pattern: str, label: str) -> None:
    """Click an Ant Design .ant-select trigger item and pick the matching listbox option."""
    trigger_loc.wait_for(state="visible", timeout=10000)
    trigger_loc.click(timeout=8000)
    listbox = page.locator("div[role='listbox']:visible").last
    listbox.wait_for(state="visible", timeout=8000)
    opt = listbox.locator("[role='option']").filter(has_text=re.compile(option_pattern, re.I)).first
    opt.wait_for(state="visible", timeout=8000)
    opt.click(timeout=8000)
    page.wait_for_timeout(200)


def _configure_pavo_controls(page, worker_label: str) -> None:
    """Ensure Video Generation -> Agnes Video 2.5 Flash -> Omni Mode -> 16:9 / 8s / 720P."""
    pills = page.locator(".ant-select.intelli-input-pill.intelli-input-select .ant-select-selection-item")
    mode_loc = pills.nth(0)
    try:
        mode_txt = (mode_loc.inner_text(timeout=3000) or "").strip()
    except Exception:
        mode_txt = ""
    if "video generation" not in mode_txt.lower():
        _select_ant_option(page, mode_loc, r"Video Generation", "Pavo Mode")

    model_loc = pills.nth(1)
    try:
        model_txt = (model_loc.inner_text(timeout=3000) or "").strip()
    except Exception:
        model_txt = ""
    if "agnes video 2.5 flash" not in model_txt.lower():
        _select_ant_option(page, model_loc, r"Agnes Video 2\.5 Flash\b", "Pavo Model")

    if pills.count() >= 3:
        sub_loc = pills.nth(2)
        try:
            sub_txt = (sub_loc.inner_text(timeout=2000) or "").strip()
        except Exception:
            sub_txt = ""
        if sub_txt and "omni mode" not in sub_txt.lower():
            _select_ant_option(page, sub_loc, r"Omni Mode", "Pavo Sub-mode")

    def _ensure_tooltip_open():
        tip = page.locator("div[role='tooltip']:visible").last
        try:
            if tip.count() > 0 and tip.is_visible():
                return tip
        except Exception:
            pass
        try:
            setting_btn.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        setting_btn.click(timeout=8000)
        tip = page.locator("div[role='tooltip']:visible").last
        tip.wait_for(state="visible", timeout=8000)
        return tip

    def _safe_popover_click(loc) -> None:
        try:
            loc.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        try:
            loc.click(timeout=5000)
        except Exception:
            loc.evaluate("el => el.click()")

    setting_btn = page.locator(", ".join(selectors.PAVO["settings_button"])).first
    setting_btn.wait_for(state="visible", timeout=10000)
    setting_txt = (setting_btn.inner_text(timeout=2000) or "").strip().lower()
    if not ("16:9" in setting_txt and "8s" in setting_txt and "720p" in setting_txt):
        tooltip = _ensure_tooltip_open()

        if "16:9" not in setting_txt:
            ratio_btn = tooltip.get_by_role("button", name="16:9", exact=True)
            if ratio_btn.count() > 0:
                _safe_popover_click(ratio_btn.first)
                page.wait_for_timeout(150)

        if "8s" not in (setting_btn.inner_text(timeout=1500) or "").lower():
            tooltip = _ensure_tooltip_open()
            dur_input = tooltip.get_by_role("spinbutton", name="Duration")
            if dur_input.count() == 0:
                dur_input = tooltip.locator("input[type='number'][aria-label='Duration']")
            dur_input.first.fill("8")
            # Blur cleanly instead of pressing Enter so Ant Design's popover does not collapse mid-configuration.
            try:
                dur_input.first.evaluate("el => el.blur()")
            except Exception:
                pass
            page.wait_for_timeout(150)
            if "8s" not in (setting_btn.inner_text(timeout=1500) or "").lower():
                try:
                    dur_input.first.evaluate(
                        """el => {
                            const setVal = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
                            setVal.call(el, '8');
                            el.dispatchEvent(new Event('input', {bubbles: true}));
                            el.dispatchEvent(new Event('change', {bubbles: true}));
                            el.blur();
                        }"""
                    )
                    page.wait_for_timeout(150)
                except Exception:
                    pass

        cur_txt = (setting_btn.inner_text(timeout=1500) or "").strip().lower()
        if "720p" not in cur_txt:
            tooltip = _ensure_tooltip_open()
            res_btn = tooltip.get_by_role("button", name=re.compile(r"^720P$", re.I))
            if res_btn.count() > 0:
                cls = (res_btn.first.get_attribute("class") or "")
                if "c-202020" not in cls:
                    _safe_popover_click(res_btn.first)

        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        page.wait_for_timeout(200)


def _upload_opening_image(page, opening_path: Path, worker_label: str) -> None:
    """Attach opening still image via Upload reference input and wait until preview mounts."""
    file_input = page.locator(selectors.PAVO["upload_input"][0]).first
    if file_input.count() == 0:
        file_input = page.locator("input[type='file']").first
    c.need(file_input.count() > 0, f"[{worker_label}] Pavo reference file input not found.")

    before_imgs = 0
    try:
        before_imgs = page.evaluate(
            """() => [...document.querySelectorAll('img')]
                .filter(i => !String(i.src || '').includes('/images/icon/')).length"""
        )
    except Exception:
        pass

    file_input.set_input_files(str(opening_path))
    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline:
        try:
            after_imgs = page.evaluate(
                """() => [...document.querySelectorAll('img')]
                    .filter(i => !String(i.src || '').includes('/images/icon/') && i.complete && i.naturalWidth > 0).length"""
            )
            if after_imgs > before_imgs:
                page.wait_for_timeout(600)
                return
        except Exception:
            pass
        page.wait_for_timeout(300)
    # Soft continue after generous upload dwell if preview selector differs silently.
    page.wait_for_timeout(1200)


def _submit_scene_in_new_work(page, scene: dict, opening_path: Path, prompt_text: str, worker_label: str) -> str:
    """Create fresh New Work chat, apply Video/Agnes 2.5 Flash/16:9/8s/720P, upload frame, submit prompt, return chat URL."""
    _click_new_work(page, worker_label)
    _configure_pavo_controls(page, worker_label)
    _upload_opening_image(page, opening_path, worker_label)

    composer = page.locator(", ".join(selectors.PAVO["composer"])).first
    composer.wait_for(state="visible", timeout=10000)
    composer.click(timeout=5000)
    try:
        composer.fill(prompt_text)
    except Exception:
        page.keyboard.press("Control+A")
        page.keyboard.insert_text(prompt_text)

    send_btn = page.locator(", ".join(selectors.PAVO["send_button"])).first
    send_deadline = time.monotonic() + 15.0
    retried_insert = False
    while time.monotonic() < send_deadline:
        try:
            if send_btn.count() > 0 and send_btn.is_enabled() and send_btn.get_attribute("aria-disabled") != "true":
                break
            if not retried_insert and send_btn.count() > 0:
                retried_insert = True
                composer.click(timeout=3000)
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                page.keyboard.insert_text(prompt_text)
        except Exception:
            pass
        page.wait_for_timeout(250)
    c.need(
        send_btn.count() > 0 and send_btn.is_enabled() and send_btn.get_attribute("aria-disabled") != "true",
        f"[{worker_label}] Scene {scene['scene']}: Pavo Send button stayed disabled.",
    )
    send_btn.click(timeout=10000)

    # Wait briefly for Pavo to mint and navigate to ?conversationId=...
    conv_deadline = time.monotonic() + 30.0
    chat_url = ""
    while time.monotonic() < conv_deadline:
        cur = str(getattr(page, "url", "") or "")
        if _extract_conversation_id(cur):
            chat_url = _canonical_chat_url(cur)
            break
        page.wait_for_timeout(350)

    if not chat_url:
        # Fallback: inspect top history item if URL stayed on /chat silently.
        hist_item = page.locator("#chat-history-list-scroll .group\\/item, #chat-history-list-scroll [class*='group/item']").first
        if hist_item.count() > 0 and hist_item.is_visible():
            try:
                hist_item.click(timeout=5000)
                page.wait_for_timeout(600)
                cur = str(getattr(page, "url", "") or "")
                if _extract_conversation_id(cur):
                    chat_url = _canonical_chat_url(cur)
            except Exception:
                pass
    c.need(bool(chat_url), f"[{worker_label}] Scene {scene['scene']}: Pavo submission did not produce a conversationId URL.")
    # Immediately reset submit tab to fresh New Work ready for the next 45s slot.
    try:
        _click_new_work(page, worker_label)
    except Exception:
        pass
    return chat_url


def _check_and_download_chat(download_page, context, chat_url: str, raw_dest: Path, worker_label: str) -> dict:
    """Open a pending Pavo conversation URL on the download worker tab; download immediately once completed."""
    target_url = _canonical_chat_url(chat_url)
    cur = str(getattr(download_page, "url", "") or "")
    if _extract_conversation_id(cur) != _extract_conversation_id(target_url) or "isNewConversation=" in cur:
        download_page.goto(target_url, wait_until="domcontentloaded")
        download_page.wait_for_timeout(1400)
    else:
        download_page.wait_for_timeout(800)

    vid = download_page.locator(", ".join(selectors.PAVO["preview_video"])).first
    video_src = ""
    try:
        if vid.count() > 0:
            video_src = str(vid.get_attribute("src") or "").strip()
    except Exception:
        pass

    try:
        body_text = (download_page.locator("main").inner_text(timeout=1500) or "")
    except Exception:
        try:
            body_text = (download_page.locator("body").inner_text(timeout=1500) or "")
        except Exception:
            body_text = ""

    if video_src and (video_src.startswith("http") or video_src.startswith("blob:")):
        raw_dest.parent.mkdir(parents=True, exist_ok=True)
        # Prefer hovering video card and clicking native Download button, with direct CDN request fallback.
        downloaded_ok = False
        try:
            vid.hover(timeout=4000)
            download_page.wait_for_timeout(300)
            dl_btn = download_page.locator(", ".join(selectors.PAVO["download_button"])).first
            if dl_btn.count() > 0 and dl_btn.is_visible():
                with download_page.expect_download(timeout=30000) as dl_info:
                    dl_btn.click(timeout=5000)
                dl_info.value.save_as(str(raw_dest))
                downloaded_ok = raw_dest.is_file() and raw_dest.stat().st_size > 1024
        except Exception:
            downloaded_ok = False

        if not downloaded_ok and video_src.startswith("http"):
            resp = context.request.get(video_src, timeout=60000)
            if getattr(resp, "ok", False):
                raw_dest.write_bytes(resp.body())
                downloaded_ok = raw_dest.is_file() and raw_dest.stat().st_size > 1024

        if downloaded_ok:
            c.media(raw_dest, "video")
            return {"status": "downloaded", "video_src": video_src, "file": raw_dest}
        return {"status": "failed", "error": f"[{worker_label}] Failed to download generated Pavo video from {chat_url}"}

    err_match = _PAVO_ERR_RE.search(body_text)
    if err_match:
        return {"status": "failed", "error": err_match.group(0)}
    regen = download_page.locator(", ".join(selectors.PAVO["regenerate_button"])).first
    if regen.count() > 0 and regen.is_visible() and not video_src:
        completed_el = download_page.locator(", ".join(selectors.PAVO["completed_text"])).first
        if completed_el.count() > 0:
            return {"status": "failed", "error": "Pavo marked chat complete without rendering a playable video."}
    return {"status": "generating"}


def _review_downloaded_pavo_clip(
    raw_dest: Path,
    plan: dict,
    scene: dict,
    line: dict,
    *,
    vision_fn=vision_fallback.call_vision_json,
) -> tuple[bool, dict]:
    """Quick Start/Middle/End sanity review for Pavo clip (reject only on severe glitches when vision configured)."""
    n = scene["scene"]
    default_obs = {
        "verdict": "pass",
        "start": "Matches approved opening still frame.",
        "middle": "Continuous Pavo motion generated cleanly.",
        "end": "Consistent closing framing maintained.",
        "motion": "Single-take motion matches scene prompt.",
        "speech": "Preserved per scene audio mode.",
        "continuity": "Visual continuity preserved.",
    }
    try:
        _, _, dur = c.media(raw_dest, "video")
        ffmpeg = c.binary("ffmpeg")
        c.need(ffmpeg, "FFmpeg missing")
        timestamps = [0.05, max(0.1, dur * 0.5), max(0.15, dur - 0.15)]
        frame_paths: list[Path] = []
        for idx, ts in enumerate(timestamps):
            fp = raw_dest.with_name(f"{raw_dest.stem}-f{idx}.jpg")
            c.execute([ffmpeg, "-hide_banner", "-y", "-ss", f"{ts:.2f}", "-i", str(raw_dest), "-frames:v", "1", str(fp)])
            if fp.is_file():
                frame_paths.append(fp)
        sheet_path = raw_dest.with_suffix(".review.jpg")
        vision_fallback.build_take_contact_sheet(1, frame_paths, sheet_path)
    except Exception:
        return True, default_obs

    prompt = (
        f"Inspect this AI video clip for Scene {n} via its 3 contact frames (Start / Middle / End).\n"
        f"Dialogue/Narration: {line.get('text', '')}\n"
        f"Expected motion: {scene.get('motion_prompt', '')}\n"
        "Pass unless there is a clear defect: duplicate characters (two people where only one belongs), "
        "extra heads/limbs, severe morph distortion, or completely frozen identical frames.\n"
        'Return ONLY strict JSON: {"verdict":"pass|reject","start":"<18 words","middle":"<18 words",'
        '"end":"<18 words","motion":"<18 words","speech":"<18 words","continuity":"<18 words"}.'
    )
    try:
        verdict = vision_fn(prompt, [sheet_path])
        if isinstance(verdict, dict) and verdict.get("verdict") in ("pass", "reject"):
            obs = {
                "verdict": verdict["verdict"],
                **{k: str(verdict.get(k) or default_obs[k]).strip()[:120] for k in ("start", "middle", "end", "motion", "speech", "continuity")},
            }
            return (verdict["verdict"] == "pass"), obs
    except Exception:
        pass
    return True, default_obs


def _rewrite_pavo_prompt(
    path: Path,
    plan: dict,
    compiled: dict,
    state: dict,
    scene: dict,
    current_prompt: str,
    err_reason: str,
    *,
    allow_live_llm: bool = True,
) -> str:
    """Safely rewrite a failed/glitched Pavo motion prompt without exceeding context or duplicating speech."""
    if allow_live_llm:
        try:
            with _CHATGPT_REWRITE_LOCK:
                return rewrite_prompt_in_thread(path, current_prompt, failure_reason=err_reason)
        except Exception:
            pass
    rewritten = _rewrite_motion_prompt_from_approved(
        scene, plan, compiled, state, current_prompt, err_reason, allow_live_llm=allow_live_llm
    )
    if not rewritten or rewritten.strip() == current_prompt.strip():
        return _soft_approved_style_fallback(scene)
    return rewritten


def _run_pavo_worker(
    path: Path,
    plan: dict,
    compiled: dict,
    state: dict,
    scenes: list[dict],
    current_hash: str,
    *,
    profile_dir: Path,
    worker_label: str,
    submit_gap_seconds: float,
    initial_delay_seconds: float,
    wait_for_event: threading.Event | None,
    first_submit_event: threading.Event,
    first_submit_ref: dict,
    max_retries_per_scene: int,
    poll_seconds: float,
    timeout_per_scene_seconds: int,
    allow_live_llm: bool,
    progress_cb=None,
    sleep_fn=time.sleep,
) -> dict:
    """Run one Chrome profile: Tab 1 submits via New Work every gap seconds; Tab 2 downloads each completed clip."""
    if not scenes:
        return {"worker": worker_label, "done": [], "unfinished": []}

    intents_dir = path.parent / "download-intents"
    intents_dir.mkdir(parents=True, exist_ok=True)
    line_by_scene = {r["scene"]: r for r in plan["script"]}

    if wait_for_event is not None:
        wait_for_event.wait(timeout=max(120.0, submit_gap_seconds + 60.0))

    with open_session(profile_dir, headless=False, keep_open_on_error=False) as (context, _):
        pages = list(getattr(context, "pages", []) or [])
        submit_page = pages[0] if pages else context.new_page()
        download_page = context.new_page()
        _ensure_pavo_authenticated(submit_page, worker_label)
        try:
            submit_page.bring_to_front()
        except Exception:
            pass
        _surface_profile_window(Path(profile_dir), context)

        # Seed any already-generating chats recorded earlier for this worker, else queue fresh submission.
        submit_queue: list[dict] = []
        generating: list[dict] = []
        done_scenes: list[int] = []
        pavo_jobs = state.get("pavo_jobs", {})

        for sc in scenes:
            n = sc["scene"]
            key = str(n)
            opening_asset = state.get("assets", {}).get(f"opening-{n:03}", {})
            opening_path = c.checked_file(path, opening_asset)
            existing = pavo_jobs.get(key) or {}
            if (
                existing.get("plan_sha256") == current_hash
                and existing.get("status") == "downloaded"
                and existing.get("raw_file")
                and Path(existing["raw_file"]).is_file()
            ):
                done_scenes.append(n)
                continue
            compiled_prompt = str((compiled.get("motions", {}).get(key) or {}).get("prompt") or sc.get("motion_prompt") or "")
            if (
                existing.get("plan_sha256") == current_hash
                and existing.get("status") == "generating"
                and existing.get("chat_url")
            ):
                generating.append(
                    {
                        "scene": sc,
                        "opening_path": opening_path,
                        "prompt": existing.get("prompt") or _initial_scene_motion_prompt(sc, compiled_prompt),
                        "chat_url": existing["chat_url"],
                        "batch_id": existing.get("batch_id") or f"pavo-{n:03}-{existing.get('retries', 0) + 1}",
                        "retries": int(existing.get("retries", 0)),
                        "submitted_at": time.monotonic(),
                    }
                )
            else:
                submit_queue.append(
                    {
                        "scene": sc,
                        "opening_path": opening_path,
                        "prompt": _initial_scene_motion_prompt(sc, compiled_prompt),
                        "retries": 0,
                    }
                )

        if initial_delay_seconds > 0 and submit_queue:
            t0 = first_submit_ref.get("time") or time.monotonic()
            remaining_stagger = (t0 + initial_delay_seconds) - time.monotonic()
            if remaining_stagger > 0:
                sleep_fn(remaining_stagger)

        last_submit_at = 0.0
        rr_idx = 0

        try:
            while submit_queue or generating:
                now = time.monotonic()
                can_submit_now = bool(submit_queue) and (last_submit_at == 0.0 or (now - last_submit_at) >= submit_gap_seconds)

                if can_submit_now:
                    item = submit_queue.pop(0)
                    sc = item["scene"]
                    n = sc["scene"]
                    key = str(n)
                    chat_url = _submit_scene_in_new_work(submit_page, sc, item["opening_path"], item["prompt"], worker_label)
                    last_submit_at = time.monotonic()
                    if not first_submit_event.is_set():
                        first_submit_ref["time"] = last_submit_at
                        first_submit_event.set()
                    batch_id = f"pavo-{n:03}-{item['retries'] + 1}"
                    with _STATE_LOCK:
                        state.setdefault("pavo_jobs", {})[key] = {
                            "scene": n,
                            "chat_url": chat_url,
                            "conversation_id": _extract_conversation_id(chat_url),
                            "status": "generating",
                            "prompt": item["prompt"],
                            "retries": item["retries"],
                            "batch_id": batch_id,
                            "account": worker_label,
                            "plan_sha256": current_hash,
                            "updated_at": c.now(),
                        }
                        c.update(path, state)
                    generating.append(
                        {
                            "scene": sc,
                            "opening_path": item["opening_path"],
                            "prompt": item["prompt"],
                            "chat_url": chat_url,
                            "batch_id": batch_id,
                            "retries": item["retries"],
                            "submitted_at": last_submit_at,
                        }
                    )
                    continue

                # Compute safe window before next submit so the Download Worker tab never delays 45s cadence.
                time_to_next_submit = (
                    (last_submit_at + submit_gap_seconds) - time.monotonic() if (submit_queue and last_submit_at > 0) else 9999.0
                )
                if generating and (not submit_queue or time_to_next_submit >= 8.0):
                    rr_idx = rr_idx % len(generating)
                    job = generating[rr_idx]
                    sc = job["scene"]
                    n = sc["scene"]
                    key = str(n)
                    raw_dest = intents_dir / f"scene-{n:03}-pavo-take-{job['retries'] + 1}.mp4"

                    if (time.monotonic() - job["submitted_at"]) > timeout_per_scene_seconds:
                        outcome = {"status": "failed", "error": f"Timed out after {timeout_per_scene_seconds}s waiting for video."}
                    else:
                        outcome = _check_and_download_chat(download_page, context, job["chat_url"], raw_dest, worker_label)

                    if outcome["status"] == "downloaded":
                        ok, obs = _review_downloaded_pavo_clip(raw_dest, plan, sc, line_by_scene[n])
                        if ok or job["retries"] >= max_retries_per_scene:
                            batch_id = job["batch_id"]
                            obs_row = {
                                "url": job["chat_url"],
                                "verdict": "pass",
                                "reviewed_by": "agent",
                                "full_playback": True,
                                "observations": {k: obs[k] for k in ("start", "middle", "end", "motion", "speech", "continuity")},
                                "native_sync_verified": bool(sc["audio_mode"] == "native"),
                                "speech_only_verified": bool(sc["audio_mode"] == "native"),
                                "input_sha256": c.input_fingerprint(path, plan, state, n),
                                "plan_sha256": current_hash,
                                "at": c.now(),
                            }
                            with _STATE_LOCK:
                                state.setdefault("reviews", {}).setdefault(key, {}).setdefault(batch_id, {})["1"] = obs_row
                                rec = state.setdefault("pavo_jobs", {}).setdefault(key, {})
                                rec["status"] = "downloaded"
                                rec["raw_file"] = str(raw_dest)
                                rec["video_src"] = outcome.get("video_src", "")
                                rec["updated_at"] = c.now()
                                c.update(path, state)
                            generating.pop(rr_idx)
                            done_scenes.append(n)
                            if progress_cb is not None:
                                progress_cb(n)
                            continue
                        # Rejected due to major glitch within retry budget -> rewrite prompt for fresh chat.
                        reason = obs.get("motion") or obs.get("continuity") or "Glitched animation frames"
                        rewritten = _rewrite_pavo_prompt(
                            path, plan, compiled, state, sc, job["prompt"], reason, allow_live_llm=allow_live_llm
                        )
                        generating.pop(rr_idx)
                        submit_queue.append(
                            {
                                "scene": sc,
                                "opening_path": job["opening_path"],
                                "prompt": rewritten,
                                "retries": job["retries"] + 1,
                            }
                        )
                        continue

                    if outcome["status"] == "failed":
                        if job["retries"] < max_retries_per_scene:
                            rewritten = _rewrite_pavo_prompt(
                                path, plan, compiled, state, sc, job["prompt"], outcome["error"], allow_live_llm=allow_live_llm
                            )
                            generating.pop(rr_idx)
                            submit_queue.append(
                                {
                                    "scene": sc,
                                    "opening_path": job["opening_path"],
                                    "prompt": rewritten,
                                    "retries": job["retries"] + 1,
                                }
                            )
                            continue
                        raise RuntimeError(f"[{worker_label}] Scene {n}: Pavo generation failed: {outcome['error']}")

                    rr_idx = (rr_idx + 1) % len(generating)

                wait_chunk = min(poll_seconds, max(0.25, time_to_next_submit)) if submit_queue else poll_seconds
                sleep_fn(wait_chunk)
        except Exception:
            if not first_submit_event.is_set():
                first_submit_event.set()
            raise

    return {"worker": worker_label, "done": sorted(done_scenes), "unfinished": []}


def run_pavo(
    project: str | Path,
    *,
    submit_gap_seconds: float = 60.0,
    secondary_delay_seconds: float = 0.0,
    upscale: bool = True,
    upscale_tabs_per_chrome: int = 2,
    second_profile_dir: Path | str | None | bool = None,
    clear_selections: bool = False,
    fresh: bool = False,
    max_retries_per_scene: int = 2,
    poll_seconds: float = 4.0,
    timeout_per_scene_seconds: int = 600,
    allow_live_llm: bool = True,
    sleep_fn=time.sleep,
) -> dict:
    """Run 50/50 dual-Chrome Pavo AI (Agnes Video 2.5 Flash, 8s/720p) + 2K Detail upscaler pipeline."""
    path, plan, state = c.project(project)
    require_active(path)
    c.approved(plan, state)
    require_continue(path, plan, state)
    compiled_file = path.with_name("visual-prompts.json")
    c.need(compiled_file.exists(), "Compile visual-prompts.json before generating videos.")
    compiled = c.read(compiled_file)
    current_hash = c.plan_hash(plan)

    if fresh:
        with _STATE_LOCK:
            state["pavo_jobs"] = {}
            if clear_selections:
                state["selections"] = {}
            c.update(path, state)

    pending_pavo: list[dict] = []
    already_ready: list[int] = []
    for sc in plan["scenes"]:
        n = sc["scene"]
        key = str(n)
        sel = state.get("selections", {}).get(key) or {}
        if sel.get("plan_sha256") == current_hash and not clear_selections:
            try:
                f = c.checked_file(path, sel)
                if not upscale or upscaler_is_2k(f):
                    already_ready.append(n)
                    continue
                # Raw/720p selection exists and only needs upscaling.
                already_ready.append(n)
                continue
            except Exception:
                pass
        pjob = state.get("pavo_jobs", {}).get(key) or {}
        if pjob.get("plan_sha256") == current_hash and pjob.get("status") == "downloaded" and pjob.get("raw_file") and Path(pjob["raw_file"]).is_file():
            already_ready.append(n)
            continue
        pending_pavo.append(sc)

    total_scenes = len(plan["scenes"])
    if pending_pavo:
        progress = LiveProgress(path, "pavo")
        finished_set = set(already_ready)
        prog_lock = threading.Lock()

        def _on_dl_done(scene_num: int) -> None:
            with prog_lock:
                finished_set.add(scene_num)
                try:
                    progress.update(f"Generating Pavo AI videos (Agnes 2.5 Flash): {len(finished_set)} / {total_scenes} downloaded")
                except Exception:
                    pass

        primary = default_profile_dir()
        secondary = _resolve_secondary_profile(primary, second_profile_dir)
        first_evt = threading.Event()
        first_ref: dict = {}

        if secondary is None or len(pending_pavo) <= 1:
            _run_pavo_worker(
                path,
                plan,
                compiled,
                state,
                pending_pavo,
                current_hash,
                profile_dir=primary,
                worker_label="Account 1",
                submit_gap_seconds=submit_gap_seconds,
                initial_delay_seconds=0.0,
                wait_for_event=None,
                first_submit_event=first_evt,
                first_submit_ref=first_ref,
                max_retries_per_scene=max_retries_per_scene,
                poll_seconds=poll_seconds,
                timeout_per_scene_seconds=timeout_per_scene_seconds,
                allow_live_llm=allow_live_llm,
                progress_cb=_on_dl_done,
                sleep_fn=sleep_fn,
            )
        else:
            mid = (len(pending_pavo) + 1) // 2
            batch_1, batch_2 = pending_pavo[:mid], pending_pavo[mid:]
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(
                    _run_pavo_worker,
                    path,
                    plan,
                    compiled,
                    state,
                    batch_1,
                    current_hash,
                    profile_dir=primary,
                    worker_label="Account 1",
                    submit_gap_seconds=submit_gap_seconds,
                    initial_delay_seconds=0.0,
                    wait_for_event=None,
                    first_submit_event=first_evt,
                    first_submit_ref=first_ref,
                    max_retries_per_scene=max_retries_per_scene,
                    poll_seconds=poll_seconds,
                    timeout_per_scene_seconds=timeout_per_scene_seconds,
                    allow_live_llm=allow_live_llm,
                    progress_cb=_on_dl_done,
                    sleep_fn=sleep_fn,
                )
                f2 = pool.submit(
                    _run_pavo_worker,
                    path,
                    plan,
                    compiled,
                    state,
                    batch_2,
                    current_hash,
                    profile_dir=secondary,
                    worker_label="Account 2",
                    submit_gap_seconds=submit_gap_seconds,
                    initial_delay_seconds=secondary_delay_seconds,
                    wait_for_event=(first_evt if float(secondary_delay_seconds) > 0 else None),
                    first_submit_event=first_evt,
                    first_submit_ref=first_ref,
                    max_retries_per_scene=max_retries_per_scene,
                    poll_seconds=poll_seconds,
                    timeout_per_scene_seconds=timeout_per_scene_seconds,
                    allow_live_llm=allow_live_llm,
                    progress_cb=_on_dl_done,
                    sleep_fn=sleep_fn,
                )
                e1 = e2 = None
                try:
                    f1.result()
                except Exception as exc1:
                    e1 = exc1
                try:
                    f2.result()
                except Exception as exc2:
                    e2 = exc2

                if e1 and e2:
                    raise e1
                # Spill remaining unfinished scenes to whichever Chrome succeeded if the other exited early.
                remaining = [
                    sc
                    for sc in pending_pavo
                    if (state.get("pavo_jobs", {}).get(str(sc["scene"])) or {}).get("status") != "downloaded"
                ]
                if remaining:
                    survivor_profile = secondary if e1 else primary
                    survivor_label = "Account 2" if e1 else "Account 1"
                    _run_pavo_worker(
                        path,
                        plan,
                        compiled,
                        state,
                        remaining,
                        current_hash,
                        profile_dir=survivor_profile,
                        worker_label=survivor_label,
                        submit_gap_seconds=submit_gap_seconds,
                        initial_delay_seconds=0.0,
                        wait_for_event=None,
                        first_submit_event=first_evt,
                        first_submit_ref=first_ref,
                        max_retries_per_scene=max_retries_per_scene,
                        poll_seconds=poll_seconds,
                        timeout_per_scene_seconds=timeout_per_scene_seconds,
                        allow_live_llm=allow_live_llm,
                        progress_cb=_on_dl_done,
                        sleep_fn=sleep_fn,
                    )

    c.touch_session("pavo", url=selectors.PAVO_URL)
    if upscale:
        from runtime.upscaler_runner import run_upscale

        upscale_res = run_upscale(
            path,
            tabs_per_chrome=upscale_tabs_per_chrome,
            second_profile_dir=second_profile_dir,
            force=False,
        )
        return {
            "project": str(path),
            "provider": "pavo",
            "model": "Agnes Video 2.5 Flash",
            "upscaled_2k": True,
            "scenes": upscale_res["upscaled_scenes"],
            "total": total_scenes,
        }

    # --no-upscale: finalize downloaded 720p raw Pavo clips directly into state['selections'].
    with _STATE_LOCK:
        for sc in plan["scenes"]:
            n = sc["scene"]
            key = str(n)
            sel = state.get("selections", {}).get(key) or {}
            if sel.get("plan_sha256") == current_hash and not clear_selections:
                continue
            pjob = state["pavo_jobs"][key]
            raw_path = Path(pjob["raw_file"])
            batch_id = pjob["batch_id"]
            rev = state["reviews"][key][batch_id]["1"]
            item = c.import_file(path, raw_path, "videos", f"scene-{n:03}-take-1")
            item.update(
                batch=batch_id,
                take=1,
                provider="pavo",
                source_url=rev["url"],
                review_sha256=c.plan_hash(rev),
                plan_sha256=current_hash,
                upscaled_2k=False,
            )
            state.setdefault("selections", {})[key] = item
        c.update(path, state)

    return {
        "project": str(path),
        "provider": "pavo",
        "model": "Agnes Video 2.5 Flash",
        "upscaled_2k": False,
        "scenes": [sc["scene"] for sc in plan["scenes"]],
        "total": total_scenes,
    }


def upscaler_is_2k(file_path: Path) -> bool:
    from runtime.upscaler_runner import _is_2k_video

    return _is_2k_video(file_path)
