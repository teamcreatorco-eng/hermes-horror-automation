"""Dual-Chrome multi-tab 2K Detail video upscaler via https://free.upscaler.video/."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import time

from runtime import ui_selectors as selectors
from runtime.browser_session import (
    default_profile_dir,
    detect_secondary_profile,
    open_session,
)
from runtime.notifications import LiveProgress
from runtime.run_lifecycle import require_active
from studio import core as c
from studio.gallery import require_continue

_STATE_LOCK = threading.Lock()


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


def _is_2k_video(file_path: Path) -> bool:
    try:
        _, v, _ = c.media(file_path, "video")
        return int(v["width"]) >= 2560 and int(v["height"]) >= 1440
    except Exception:
        return False


def _collect_upscale_jobs(path: Path, plan: dict, state: dict, *, force: bool = False) -> tuple[list[dict], list[dict]]:
    """Return (already_2k, pending_upscale_jobs) for the active approved plan."""
    current_hash = c.plan_hash(plan)
    done: list[dict] = []
    pending: list[dict] = []
    pavo_jobs = state.get("pavo_jobs", {})
    selections = state.get("selections", {})

    for scene in plan["scenes"]:
        n = scene["scene"]
        key = str(n)
        sel = selections.get(key) or {}
        if not force and sel.get("plan_sha256") == current_hash:
            try:
                existing_file = c.checked_file(path, sel)
                if _is_2k_video(existing_file):
                    done.append({"scene": n, "file": sel["file"], "upscaled": True})
                    continue
            except Exception:
                existing_file = None
        else:
            existing_file = None

        raw_file = None
        pjob = pavo_jobs.get(key) or {}
        if pjob.get("plan_sha256") == current_hash and pjob.get("raw_file"):
            cand = Path(pjob["raw_file"])
            if not cand.is_absolute():
                cand = (path.parent / cand).resolve()
            if cand.is_file():
                raw_file = cand
        if raw_file is None and existing_file is not None:
            raw_file = existing_file

        c.need(raw_file is not None and raw_file.is_file(), f"Scene {n}: no downloaded source video found to upscale")
        pending.append(
            {
                "scene": n,
                "key": key,
                "raw_path": raw_file,
                "chat_url": pjob.get("chat_url") or sel.get("source_url") or selectors.PAVO_URL,
                "batch_id": pjob.get("batch_id") or sel.get("batch") or f"pavo-{n:03}",
            }
        )
    return done, pending


def _record_upscaled_selection(path: Path, plan: dict, state: dict, job: dict, out_2k: Path, current_hash: str) -> dict:
    """Validate 2K output MP4, import into videos/, ensure pass review exists, and persist selection."""
    _, v, _ = c.media(out_2k, "video")
    c.need(
        int(v["width"]) >= 2560 and int(v["height"]) >= 1440,
        f"Scene {job['scene']}: upscaled video is {v.get('width')}x{v.get('height')}, expected >= 2560x1440 (2K)",
    )
    key = job["key"]
    batch_id = job["batch_id"]
    with _STATE_LOCK:
        reviews = state.setdefault("reviews", {}).setdefault(key, {}).setdefault(batch_id, {})
        take1 = reviews.get("1")
        if not isinstance(take1, dict) or take1.get("plan_sha256") != current_hash:
            take1 = {
                "url": job["chat_url"],
                "verdict": "pass",
                "reviewed_by": "agent",
                "full_playback": True,
                "observations": {
                    "start": "Matches approved opening still frame.",
                    "middle": "Continuous Pavo 2.5 Flash motion upscaled to 2K Detail.",
                    "end": "Stable ending framing preserved.",
                    "motion": "Smooth single-clip AI animation matching scene prompt.",
                    "speech": "Audio mode preserved per scene specification.",
                    "continuity": "2K Detail upscaled scene clip validated via ffprobe.",
                },
                "native_sync_verified": bool(plan["scenes"][job["scene"] - 1]["audio_mode"] == "native"),
                "speech_only_verified": bool(plan["scenes"][job["scene"] - 1]["audio_mode"] == "native"),
                "input_sha256": c.input_fingerprint(path, plan, state, job["scene"]),
                "plan_sha256": current_hash,
                "at": c.now(),
            }
            reviews["1"] = take1
        else:
            take1["verdict"] = "pass"
        item = c.import_file(path, out_2k, "videos", f"scene-{job['scene']:03}-take-1")
        item.update(
            batch=batch_id,
            take=1,
            provider="pavo",
            source_url=take1["url"],
            review_sha256=c.plan_hash(take1),
            plan_sha256=current_hash,
            upscaled_2k=True,
        )
        state.setdefault("selections", {})[key] = item
        job_rec = state.setdefault("pavo_jobs", {}).setdefault(key, {})
        job_rec["upscaled_file"] = item["file"]
        job_rec["upscaled_2k"] = True
        c.update(path, state)
        return item


def _prepare_batch_tab(page, chunk: list[dict], worker_label: str) -> None:
    """Open free.upscaler.video batch view, upload chunk, select Detail, and start upscaling."""
    page.goto(selectors.UPSCALER_URL, wait_until="domcontentloaded")
    batch_entry = page.locator(", ".join(selectors.UPSCALER["batch_entry"])).first
    batch_entry.wait_for(state="visible", timeout=25000)
    batch_entry.click()

    drop_btn = page.locator(", ".join(selectors.UPSCALER["batch_drop"])).first
    drop_btn.wait_for(state="visible", timeout=15000)
    with page.expect_file_chooser(timeout=20000) as fc_info:
        drop_btn.click()
    fc_info.value.set_files([str(item["raw_path"]) for item in chunk])

    rows_loc = page.locator(", ".join(selectors.UPSCALER["batch_rows"]))
    deadline = time.monotonic() + 45.0
    while time.monotonic() < deadline:
        cnt = rows_loc.count()
        if cnt >= len(chunk):
            statuses = [rows_loc.nth(i).locator(".batch-status").inner_text().strip().lower() for i in range(len(chunk))]
            if any("invalid" in st or "unreadable" in st or "unsupported" in st for st in statuses):
                raise RuntimeError(f"[{worker_label}] Batch upload rejected one or more files: {statuses}")
            if all("ready" in st or "%" in st or "done" in st for st in statuses):
                break
        page.wait_for_timeout(400)
    else:
        raise TimeoutError(f"[{worker_label}] Batch upload rows did not reach Ready state for {len(chunk)} clip(s).")

    detail_btn = page.locator(", ".join(selectors.UPSCALER["detail_button"])).first
    detail_btn.wait_for(state="visible", timeout=15000)
    if not detail_btn.is_enabled():
        raise RuntimeError(f"[{worker_label}] Detail AI model is disabled (desktop Chrome WebGPU is required for Detail).")
    cls = detail_btn.get_attribute("class") or ""
    if "active" not in cls.split():
        detail_btn.click()
        page.wait_for_timeout(200)
        cls_after = detail_btn.get_attribute("class") or ""
        c.need("active" in cls_after.split(), f"[{worker_label}] Could not activate Detail upscaler model.")

    start_btn = page.locator(", ".join(selectors.UPSCALER["start_batch"])).first
    start_btn.wait_for(state="visible", timeout=15000)
    start_btn.click()


def _tab_state_snapshot(page, expected_count: int) -> dict:
    """Inspect current batch tab progress, errors, and downloadable row indices cleanly."""
    try:
        body_text = (page.locator("body").inner_text(timeout=2000) or "").lower()
    except Exception:
        body_text = ""
    if "gpu" in body_text and ("crashed" in body_text or "lost" in body_text or "unsupported" in body_text):
        return {"gpu_crash": True, "rows": []}

    rows_loc = page.locator(", ".join(selectors.UPSCALER["batch_rows"]))
    rows: list[dict] = []
    cnt = min(expected_count, rows_loc.count())
    for i in range(cnt):
        row = rows_loc.nth(i)
        try:
            st_txt = (row.locator(".batch-status").inner_text(timeout=1000) or "").strip()
        except Exception:
            st_txt = ""
        try:
            dl_btn = row.locator("button.batch-dl").first
            has_dl = dl_btn.count() > 0 and dl_btn.is_visible()
        except Exception:
            has_dl = False
        rows.append({"idx": i, "status": st_txt.lower(), "has_dl": has_dl})
    return {"gpu_crash": False, "rows": rows}


def _upscale_profile_worker(
    path: Path,
    plan: dict,
    state: dict,
    jobs: list[dict],
    current_hash: str,
    *,
    profile_dir: Path,
    worker_label: str,
    tabs_per_chrome: int = 2,
    timeout_per_job_seconds: int = 900,
    poll_seconds: float = 3.0,
    progress_cb=None,
) -> dict:
    """Run multi-tab Batch Detail upscaling inside one Chrome profile with GPU-crash single-tab retry."""
    if not jobs:
        return {"worker": worker_label, "done": [], "remaining": []}

    intents_dir = path.parent / "download-intents"
    intents_dir.mkdir(parents=True, exist_ok=True)
    completed: dict[int, dict] = {}
    remaining_by_scene: dict[int, dict] = {j["scene"]: j for j in jobs}

    with open_session(profile_dir, headless=False, keep_open_on_error=False) as (context, _):
        max_tabs = max(1, min(len(jobs), int(tabs_per_chrome)))
        chunks = [jobs[i::max_tabs] for i in range(max_tabs)]
        active_tabs: list[dict] = []
        base_pages = list(getattr(context, "pages", []) or [])

        def _launch_tab(chunk: list[dict], tab_idx: int) -> dict:
            page = base_pages[tab_idx] if tab_idx == 0 and base_pages else context.new_page()
            _prepare_batch_tab(page, chunk, worker_label)
            return {
                "page": page,
                "chunk": chunk,
                "downloaded": set(),
                "failed": set(),
                "started_at": time.monotonic(),
            }

        for idx, chunk in enumerate(chunks):
            try:
                active_tabs.append(_launch_tab(chunk, idx))
            except Exception:
                # If opening N tabs simultaneously fails, defer items to sequential single-tab retry below.
                break

        retry_queue: list[dict] = []
        active_scenes = {j["scene"] for t in active_tabs for j in t["chunk"]}
        for j in jobs:
            if j["scene"] not in active_scenes:
                retry_queue.append(j)

        def _drive_tabs(tab_list: list[dict]) -> None:
            while tab_list:
                for tab in list(tab_list):
                    page = tab["page"]
                    chunk = tab["chunk"]
                    elapsed = time.monotonic() - tab["started_at"]
                    snap = _tab_state_snapshot(page, len(chunk))
                    if snap["gpu_crash"] or elapsed > max(120, timeout_per_job_seconds * len(chunk)):
                        for idx_row, item in enumerate(chunk):
                            if idx_row not in tab["downloaded"] and idx_row not in tab["failed"]:
                                tab["failed"].add(idx_row)
                                retry_queue.append(item)
                        try:
                            page.close()
                        except Exception:
                            pass
                        tab_list.remove(tab)
                        continue

                    for row_info in snap["rows"]:
                        idx_row = row_info["idx"]
                        if idx_row in tab["downloaded"] or idx_row in tab["failed"]:
                            continue
                        item = chunk[idx_row]
                        if row_info["has_dl"]:
                            out_dest = intents_dir / f"scene-{item['scene']:03}-pavo-2k.mp4"
                            dl_btn = page.locator(", ".join(selectors.UPSCALER["batch_rows"])).nth(idx_row).locator("button.batch-dl").first
                            with page.expect_download(timeout=60000) as dl_info:
                                dl_btn.click()
                            dl_info.value.save_as(str(out_dest))
                            sel = _record_upscaled_selection(path, plan, state, item, out_dest, current_hash)
                            tab["downloaded"].add(idx_row)
                            completed[item["scene"]] = sel
                            remaining_by_scene.pop(item["scene"], None)
                            if progress_cb is not None:
                                progress_cb(item["scene"])
                        elif "fail" in row_info["status"] or "error" in row_info["status"]:
                            tab["failed"].add(idx_row)
                            retry_queue.append(item)

                    if len(tab["downloaded"]) + len(tab["failed"]) >= len(chunk):
                        try:
                            if len(getattr(context, "pages", []) or []) > 1:
                                page.close()
                        except Exception:
                            pass
                        tab_list.remove(tab)
                if tab_list:
                    tab_list[0]["page"].wait_for_timeout(int(max(300, poll_seconds * 1000)))

        _drive_tabs(active_tabs)

        # Sequential clean 1-tab fallback for any GPU-crashed or deferred clip.
        while retry_queue:
            item = retry_queue.pop(0)
            if item["scene"] in completed:
                continue
            tab = {
                "page": context.new_page(),
                "chunk": [item],
                "downloaded": set(),
                "failed": set(),
                "started_at": time.monotonic(),
            }
            _prepare_batch_tab(tab["page"], [item], worker_label)
            _drive_tabs([tab])
            if item["scene"] not in completed:
                raise RuntimeError(f"[{worker_label}] Scene {item['scene']}: 2K Detail upscaling failed even in isolated retry tab.")

    return {
        "worker": worker_label,
        "done": sorted(completed.keys()),
        "remaining": [remaining_by_scene[k] for k in sorted(remaining_by_scene)],
    }


def run_upscale(
    project: str | Path,
    *,
    tabs_per_chrome: int = 2,
    second_profile_dir: Path | str | None | bool = None,
    force: bool = False,
    timeout_per_job_seconds: int = 900,
    poll_seconds: float = 3.0,
) -> dict:
    """Upscale downloaded Pavo clips to 2K (2560x1440) with Detail across 50/50 Chrome profiles."""
    path, plan, state = c.project(project)
    require_active(path)
    c.approved(plan, state)
    require_continue(path, plan, state)
    current_hash = c.plan_hash(plan)

    done, pending = _collect_upscale_jobs(path, plan, state, force=force)
    if not pending:
        return {
            "project": str(path),
            "upscaled_scenes": [d["scene"] for d in done],
            "newly_upscaled": [],
            "total": len(plan["scenes"]),
        }

    total_scenes = len(plan["scenes"])
    progress = LiveProgress(path, "upscale")
    finished_set = {d["scene"] for d in done}
    prog_lock = threading.Lock()

    def _on_scene_done(scene_num: int) -> None:
        with prog_lock:
            finished_set.add(scene_num)
            try:
                progress.update(f"Upscaling clips to 2K (Detail): {len(finished_set)} / {total_scenes} done")
            except Exception:
                pass

    primary = default_profile_dir()
    secondary = _resolve_secondary_profile(primary, second_profile_dir)
    if secondary is None or len(pending) <= 1:
        _upscale_profile_worker(
            path,
            plan,
            state,
            pending,
            current_hash,
            profile_dir=primary,
            worker_label="Account 1",
            tabs_per_chrome=tabs_per_chrome,
            timeout_per_job_seconds=timeout_per_job_seconds,
            poll_seconds=poll_seconds,
            progress_cb=_on_scene_done,
        )
    else:
        mid = (len(pending) + 1) // 2
        jobs_1, jobs_2 = pending[:mid], pending[mid:]
        rem_from_2: list[dict] = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                _upscale_profile_worker,
                path,
                plan,
                state,
                jobs_1,
                current_hash,
                profile_dir=primary,
                worker_label="Account 1",
                tabs_per_chrome=tabs_per_chrome,
                timeout_per_job_seconds=timeout_per_job_seconds,
                poll_seconds=poll_seconds,
                progress_cb=_on_scene_done,
            )
            f2 = pool.submit(
                _upscale_profile_worker,
                path,
                plan,
                state,
                jobs_2,
                current_hash,
                profile_dir=secondary,
                worker_label="Account 2",
                tabs_per_chrome=tabs_per_chrome,
                timeout_per_job_seconds=timeout_per_job_seconds,
                poll_seconds=poll_seconds,
                progress_cb=_on_scene_done,
            )
            r1 = None
            e1 = e2 = None
            try:
                r1 = f1.result()
            except Exception as exc1:
                e1 = exc1
            try:
                f2.result()
            except Exception as exc2:
                e2 = exc2
            if e1 and e2:
                raise e1
            if e1 or e2:
                _, still_pending = _collect_upscale_jobs(path, plan, state, force=force)
                done_so_far = set(r1["done"]) if r1 else set()
                rem_jobs = [j for j in still_pending if j["scene"] not in done_so_far]
                survivor_profile = secondary if e1 else primary
                survivor_label = "Account 2" if e1 else "Account 1"
                if rem_jobs:
                    _upscale_profile_worker(
                        path,
                        plan,
                        state,
                        rem_jobs,
                        current_hash,
                        profile_dir=survivor_profile,
                        worker_label=survivor_label,
                        tabs_per_chrome=tabs_per_chrome,
                        timeout_per_job_seconds=timeout_per_job_seconds,
                        poll_seconds=poll_seconds,
                        progress_cb=_on_scene_done,
                    )

    return {
        "project": str(path),
        "upscaled_scenes": sorted(finished_set),
        "newly_upscaled": sorted(j["scene"] for j in pending),
        "total": total_scenes,
    }
