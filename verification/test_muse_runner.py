"""Offline unit & integration tests for Muse.ai multi-Chrome 4-fresh-tab runner, hybrid edit, CLI, and Vibes->Muse switching."""
from contextlib import contextmanager, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image

from studio import cli, core as c, editor
from runtime import browser_session, muse_runner, run_lifecycle as lifecycle, ui_selectors as selectors, visual_prompts
from verification.adaptive.fixtures import plan as fixture_plan, review as fixture_review


def _make_png(path: Path, color=(30, 50, 70)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 36), color).save(path, format="PNG")
    return path


def _make_mp4(path: Path, *, size="1280x720", fps="24", dur="0.30", profile="high", level="3.1") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    editor.ff([
        "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-t", dur, "-c:v", "libx264", "-profile:v", profile, "-level:v", level,
        "-pix_fmt", "yuv420p", "-c:a", "aac", path,
    ])
    return path


class _FakeLocator:
    def __init__(self, page, selector: str):
        self.page = page
        self.selector = selector
        self.first = self

    def count(self) -> int:
        if "file" in self.selector and "input" in self.selector:
            return 1
        if "Remove attachment" in self.selector:
            return 1 if self.page.attached_file else 0
        if "Stop" in self.selector:
            return 1 if self.page.generating else 0
        if "Log in" in self.selector or "Sign up" in self.selector or "Meta Account" in self.selector:
            return 1 if self.page.login_required else 0
        if "textarea" in self.selector or "Message" in self.selector or "Send" in self.selector:
            return 0 if self.page.login_required else 1
        if "Download" in self.selector or "download" in self.selector:
            return 1 if self.page.download_ready else 0
        return 0

    def is_visible(self) -> bool:
        return self.count() > 0

    def is_disabled(self) -> bool:
        if "Send" in self.selector or "submit" in self.selector:
            return not bool(self.page.prompt_text.strip())
        return False

    def nth(self, idx: int):
        return self

    def evaluate(self, script: str, *args):
        if "tagName" in script:
            return "TEXTAREA"
        return ""

    def input_value(self) -> str:
        return self.page.prompt_text

    def inner_text(self) -> str:
        return self.page.prompt_text

    def set_input_files(self, path_str: str) -> None:
        self.page.attached_file = str(path_str)

    def fill(self, text: str, timeout: int = 0) -> None:
        self.page.prompt_text = text

    def click(self, timeout: int = 0) -> None:
        if "Remove attachment" in self.selector:
            self.page.attached_file = None
            return
        if "Send" in self.selector or "submit" in self.selector:
            self.page.on_send()
            return
        if "Download" in self.selector or "download" in self.selector:
            self.page.context.trigger_download(self.page)

    def get_attribute(self, name: str) -> str:
        if name == "href" and self.page.download_href:
            return self.page.download_href
        return ""


class _FakeDownload:
    def __init__(self, source_mp4: Path):
        self.source_mp4 = source_mp4

    def save_as(self, dest: str) -> None:
        shutil.copy2(self.source_mp4, dest)


class _DownloadCM:
    def __init__(self, context):
        self.context = context
        self.value = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeMusePage:
    def __init__(self, context):
        self.context = context
        self.url = selectors.MUSE_NEW_CHAT_URL
        self.login_required = bool(context.login_required)
        self.attached_file: str | None = None
        self.prompt_text: str = ""
        self.generating: bool = False
        self.download_ready: bool = False
        self.download_href: str = ""
        self.video_src: str = ""
        self.region_blocked: bool = False
        self.error_text: str = ""
        self._poll_hits: int = 0
        self._closed: bool = False
        self._pending_dl: _DownloadCM | None = None

    def is_closed(self) -> bool:
        return self._closed

    def wait_for_timeout(self, ms: int) -> None:
        import time

        time.sleep(min(0.02, max(0.001, ms / 1000.0)))

    def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.url = url
        self.login_required = bool(self.context.login_required)
        if url == selectors.MUSE_NEW_CHAT_URL:
            self.attached_file = None
            self.prompt_text = ""
            self.generating = False
            self.download_ready = False
            self.video_src = ""
            self.error_text = ""
            self.region_blocked = False
            self._poll_hits = 0
        elif "/thread/" in url and url in self.context.threads:
            info = self.context.threads[url]
            self.generating = bool(info.get("generating"))
            self.download_ready = bool(info.get("download_ready"))
            self.video_src = info.get("video_src", "")
            self.download_href = info.get("download_href", "")

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    def evaluate(self, script: str, *args):
        if "stopVisible" in script:
            if self.url in self.context.threads:
                info = self.context.threads[self.url]
                info["polls"] = info.get("polls", 0) + 1
                if self.context.region_blocked:
                    return {
                        "stopVisible": False,
                        "videos": [],
                        "downloadHref": "",
                        "hasDownloadBtn": False,
                        "bodyText": "Video generation isn't available for this account in your country or region.",
                    }
                if info["polls"] >= 1:
                    info["generating"] = False
                    info["download_ready"] = True
                    info["video_src"] = f"https://cdn.muse.ai/video/{info['thread_id']}.mp4"
                    self.generating = False
                    self.download_ready = True
                    self.video_src = info["video_src"]
            body = ""
            if self.region_blocked or self.context.region_blocked:
                body = "Failed to generate video — not available in your region"
            elif self.error_text:
                body = self.error_text
            videos = [{"src": self.video_src, "ready": 4, "duration": 0.3, "w": 1280, "h": 720}] if self.video_src else []
            return {
                "stopVisible": self.generating,
                "videos": videos,
                "downloadHref": self.download_href,
                "hasDownloadBtn": self.download_ready,
                "bodyText": body,
            }
        if "document.querySelectorAll('img')" in script:
            return bool(self.attached_file)
        return False

    def expect_download(self, timeout: int = 120000):
        self._pending_dl = _DownloadCM(self.context)
        return self._pending_dl

    def on_send(self) -> None:
        tid = self.context.next_thread_id()
        thread_url = f"https://muse.ai/thread/{tid}"
        self.url = thread_url
        self.generating = True
        self.download_ready = False
        self.context.submissions.append({
            "thread_url": thread_url,
            "attached_file": self.attached_file,
            "prompt": self.prompt_text,
            "page": self,
        })
        self.context.threads[thread_url] = {
            "thread_id": tid,
            "generating": True,
            "download_ready": False,
            "polls": 0,
            "video_src": "",
            "download_href": "",
        }


class _FakeRequest:
    def __init__(self, mp4_bytes: bytes):
        self.mp4_bytes = mp4_bytes

    def get(self, url: str, timeout: int = 120000):
        return type("Resp", (), {"ok": True, "body": lambda _self=None: self.mp4_bytes})()


class _FakeMuseContext:
    _global_seq = 0
    _seq_lock = threading.Lock()

    def __init__(self, label: str, sample_mp4: Path, *, login_required: bool = False, region_blocked: bool = False):
        self.label = label
        self.sample_mp4 = sample_mp4
        self.login_required = login_required
        self.region_blocked = region_blocked
        self.pages: list[_FakeMusePage] = []
        self.submissions: list[dict] = []
        self.threads: dict[str, dict] = {}
        self.downloads_on_tabs: list[str] = []
        self.request = _FakeRequest(sample_mp4.read_bytes())

    def next_thread_id(self) -> str:
        with _FakeMuseContext._seq_lock:
            _FakeMuseContext._global_seq += 1
            return f"{self.label}-thread-{_FakeMuseContext._global_seq:04d}"

    def new_page(self) -> _FakeMusePage:
        page = _FakeMusePage(self)
        self.pages.append(page)
        return page

    def trigger_download(self, page: _FakeMusePage) -> None:
        self.downloads_on_tabs.append(page.url)
        if page._pending_dl is not None:
            page._pending_dl.value = _FakeDownload(self.sample_mp4)


class _WaitlistPage(_FakeMusePage):
    def __init__(self, context):
        super().__init__(context)
        self.url = "https://muse.ai/access"
        self.login_required = True  # no prompt_input on /access

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000) -> None:
        self.url = "https://muse.ai/access"

    def locator(self, selector: str):
        if "Join waitlist" in selector or "waitlist" in selector:
            return type(
                "_AccessLoc",
                (),
                {
                    "first": property(lambda s: s),
                    "count": lambda s: 1,
                    "is_visible": lambda s: True,
                },
            )()
        if "Log in" in selector or "Sign up" in selector or "Meta Account" in selector or "textarea" in selector or "Message" in selector:
            return type(
                "_MissingLoc",
                (),
                {"first": property(lambda s: s), "count": lambda s: 0, "is_visible": lambda s: False},
            )()
        return super().locator(selector)

    def evaluate(self, script: str, *args):
        if "innerText" in script:
            return "Join the waitlist for Muse\nWe'll let you know when you can get started on the web."
        return super().evaluate(script, *args)


class MuseRunnerAndHybridTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name, val in [
            ("ROOT", self.root),
            ("LOCAL", self.root / ".local"),
            ("PROJECTS", self.root / "projects"),
        ]:
            p = patch.object(c, name, val)
            p.start()
            self.addCleanup(p.stop)
        (self.root / ".local").mkdir(parents=True, exist_ok=True)
        cfg = {
            "preferences": {"skip_intro": True, "skip_logo": True},
            "browser": {s: {"observed_at": c.now()} for s in ("flow", "vibes", "muse", "google-ai-studio")},
            "voices": {"google-ai-studio": {"observed_at": c.now()}},
        }
        c.save(self.root / ".local/config.json", cfg)
        self.sample_720 = _make_mp4(self.root / "sample-720.mp4", size="1280x720", fps="24")

    def _setup_project(self, *, shots: int = 12, video_provider: str = "vibes", name: str = "demo", scene0_updates: dict | None = None) -> Path:
        from studio import gallery

        proj_dir = self.root / "projects" / name
        proj_dir.mkdir(parents=True, exist_ok=True)
        plan_path = proj_dir / "plan.json"
        plan_doc = fixture_plan(seconds=60, shots=shots)
        if scene0_updates:
            plan_doc["scenes"][0].update(scene0_updates)
        plan_doc["video_provider"] = video_provider
        state = {"created_at": c.now(), "assets": {}, "selections": {}, "reviews": {}, "audio": {}, "gallery": {}}
        c.accept_plan(plan_doc, state, "option-a")
        current_hash = c.plan_hash(plan_doc)
        c.save(proj_dir / "semantic-review.json", fixture_review(plan_doc))
        c.save(plan_path, plan_doc)
        c.save(proj_dir / "state.json", state)
        with patch("runtime.run_lifecycle.require_active"):
            visual_prompts.compile_plan(plan_path)
        compiled = c.read(proj_dir / "visual-prompts.json")
        ordered_ids = [a["id"] for a in plan_doc["characters"] + plan_doc["backgrounds"]] + [f"opening-{s['scene']:03}" for s in plan_doc["scenes"]]
        for asset_id in ordered_ids:
            src = _make_png(self.root / f"{asset_id}.png")
            imported = c.import_file(plan_path, src, "assets", asset_id)
            img_spec = compiled["images"][asset_id]
            state["assets"][asset_id] = {
                **imported,
                "plan_sha256": current_hash,
                "provider_asset_id": f"media-{asset_id}",
                "source_url": "https://flow.google.com/img/test",
                "provenance": {
                    "status": "verified-original",
                    "sha256": imported["sha256"],
                    "provider_project_id": "p1",
                    "provider_media_id": f"media-{asset_id}",
                    "submission_receipt": f"job-{asset_id}",
                    "prompt_sha256": c.plan_hash(img_spec),
                    "dependencies": {r: state["assets"][r]["sha256"] for r in (img_spec.get("references") or [])},
                },
            }
        c.save(proj_dir / "state.json", state)
        with patch("runtime.run_lifecycle.require_active"):
            man = gallery.prepare(plan_path, plan_doc, state)
        _, _, state = c.project(plan_path)
        state["gallery"] = {"id": man["id"], "status": "continued", "continued_at": c.now()}
        c.save(proj_dir / "state.json", state)
        return plan_path

    def test_dual_chrome_four_tabs_and_fresh_threads(self):
        plan_path = self._setup_project(shots=12, video_provider="muse", name="muse-12")
        p1 = self.root / ".local/chrome-profile"
        p2 = self.root / ".local/chrome-profile-2"
        p1.mkdir(parents=True, exist_ok=True)
        p2.mkdir(parents=True, exist_ok=True)
        (p2 / "Default").mkdir(parents=True, exist_ok=True)

        contexts: dict[str, _FakeMuseContext] = {}

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            prof = Path(profile_dir or p1).resolve()
            label = "acct2" if prof == p2.resolve() else "acct1"
            ctx = _FakeMuseContext(label, self.sample_720)
            ctx.new_page()
            contexts[label] = ctx
            dl = Path(download_dir or self.root / f"dl-{label}")
            dl.mkdir(parents=True, exist_ok=True)
            yield ctx, dl

        vision_mock = lambda prompt, imgs: {
            "verdict": "pass",
            "start": "Static opening matches frame",
            "middle": "Smooth character motion",
            "end": "Coherent ending frame",
            "motion": "Natural camera and subject movement",
            "speech": "Narration mode clear",
            "continuity": "Continuous from start image",
        }

        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            res = muse_runner.run_muse(
                plan_path,
                profile_dir=p1,
                secondary_profile_dir=p2,
                submit_gap_seconds=0.0,
                poll_seconds=0.01,
                vision_fn=vision_mock,
            )

        self.assertEqual(list(range(1, 13)), res["selected"])
        self.assertEqual(2, res["accounts"])
        self.assertEqual(4, res["tabs_per_account"])
        # Each Chrome opens strictly 4 fresh generator chat tabs (zero extra eager downloader tab).
        self.assertEqual(4, len(contexts["acct1"].pages))
        self.assertEqual(4, len(contexts["acct2"].pages))
        # Every submission used a strictly unique conversation thread URL.
        urls1 = [s["thread_url"] for s in contexts["acct1"].submissions]
        urls2 = [s["thread_url"] for s in contexts["acct2"].submissions]
        self.assertEqual(6, len(set(urls1)))
        self.assertEqual(6, len(set(urls2)))

        _, plan_doc, final_state = c.project(plan_path)
        for n in range(1, 13):
            sel = final_state["selections"][str(n)]
            self.assertEqual("muse", sel["provider"])
            self.assertEqual(1, sel["take"])
            c.valid_url(sel["source_url"], "muse")

    def test_muse_resumes_submitted_thread_without_resending(self):
        plan_path = self._setup_project(shots=2, video_provider="muse", name="muse-resume")
        _, plan_doc, state = c.project(plan_path)
        p_hash = c.plan_hash(plan_doc)
        inp1 = c.input_fingerprint(plan_path, plan_doc, state, 1)
        state["muse_batches"] = {
            "1": {
                "active_batch_id": "muse-001-existing",
                "batches": {
                    "muse-001-existing": {
                        "scene": 1,
                        "plan_sha256": p_hash,
                        "input_sha256": inp1,
                        "prompt": "Animate scene 1",
                        "account": "primary",
                        "tab_slot": 0,
                        "phase": "submitted",
                        "conversation_url": "https://muse.ai/thread/saved9999",
                        "video_url": "",
                        "submitted_at": c.now(),
                    }
                },
            }
        }
        c.save(plan_path.with_name("state.json"), state)

        ctx_holder: list[_FakeMuseContext] = []

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            ctx = _FakeMuseContext("resume", self.sample_720)
            ctx.threads["https://muse.ai/thread/saved9999"] = {
                "thread_id": "saved9999",
                "generating": True,
                "download_ready": False,
                "polls": 0,
                "video_src": "",
                "download_href": "",
            }
            ctx.new_page()
            ctx_holder.append(ctx)
            dl = Path(download_dir or self.root / "dl")
            dl.mkdir(parents=True, exist_ok=True)
            yield ctx, dl

        vision_mock = lambda p, i: {"verdict": "pass", "start": "s", "middle": "m", "end": "e", "motion": "ok", "speech": "ok", "continuity": "ok"}
        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            res = muse_runner.run_muse(
                plan_path,
                secondary_profile_dir=False,
                submit_gap_seconds=0.0,
                poll_seconds=0.01,
                vision_fn=vision_mock,
            )

        self.assertEqual([1, 2], res["selected"])
        # Only scene 2 was newly submitted; scene 1 reattached to saved9999 without re-submitting.
        self.assertEqual(1, len(ctx_holder[0].submissions))
        _, _, updated_state = c.project(plan_path)
        self.assertEqual("https://muse.ai/thread/saved9999", updated_state["selections"]["1"]["source_url"])

    def test_region_block_fails_over_to_healthy_second_account_and_ignores_square_avatar_video(self):
        # Verify square 480x480 .rounded-full avatar video is filtered out while 1280x720 output is captured.
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 720})
                page.set_content(
                    """
                    <main>
                      <div class="rounded-full" style="width:48px;height:48px;overflow:hidden;">
                        <video width="480" height="480" style="width:480px;height:480px" src="blob:https://muse.ai/avatar-480"></video>
                      </div>
                      <article>
                        <video width="1280" height="720" style="width:640px;height:360px" src="https://cdn.muse.ai/real-scene.mp4"></video>
                      </article>
                    </main>
                    """
                )
                snap = muse_runner._inspect_muse_tab_state(page, "https://muse.ai/thread/test1234")
                self.assertEqual("https://cdn.muse.ai/real-scene.mp4", snap["video_src"])
            finally:
                browser.close()

        # Now verify Account 1 region block spills over cleanly to healthy Account 2.
        plan_path = self._setup_project(shots=4, video_provider="muse", name="muse-failover")
        p1 = self.root / ".local/chrome-profile"
        p2 = self.root / ".local/chrome-profile-2"
        p1.mkdir(parents=True, exist_ok=True)
        (p2 / "Default").mkdir(parents=True, exist_ok=True)

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            prof = Path(profile_dir or p1).resolve()
            is_sec = prof == p2.resolve()
            ctx = _FakeMuseContext("sec" if is_sec else "prim", self.sample_720, region_blocked=(not is_sec))
            ctx.new_page()
            dl = Path(download_dir or self.root / f"dl-{ctx.label}")
            dl.mkdir(parents=True, exist_ok=True)
            yield ctx, dl

        vision_mock = lambda p, i: {"verdict": "pass", "start": "s", "middle": "m", "end": "e", "motion": "ok", "speech": "ok", "continuity": "ok"}
        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            res = muse_runner.run_muse(
                plan_path,
                profile_dir=p1,
                secondary_profile_dir=p2,
                submit_gap_seconds=0.0,
                poll_seconds=0.01,
                vision_fn=vision_mock,
            )
        self.assertEqual([1, 2, 3, 4], res["selected"])

    def test_hybrid_vibes_plus_muse_ready_and_selective_editor_normalization(self):
        plan_path = self._setup_project(shots=2, video_provider="vibes", name="hybrid-edit")
        _, plan_doc, state = c.project(plan_path)
        p_hash = c.plan_hash(plan_doc)
        proj_dir = plan_path.parent

        # Scene 1: Vibes 1280x720@24fps
        v_04 = _make_mp4(self.root / "vibes-040.mp4", size="1280x720", fps="24", dur="0.45")
        vibes_imp = c.import_file(plan_path, v_04, "videos", "scene-001-vibes")
        inp1 = c.input_fingerprint(plan_path, plan_doc, state, 1)
        rev1 = {
            str(slot): {
                "verdict": "pass" if slot == 1 else "reject",
                "url": f"https://vibes.ai/projects/p1/content/t{slot}",
                "plan_sha256": p_hash,
                "input_sha256": inp1,
                "start": "s", "middle": "m", "end": "e", "motion": "ok", "speech": "ok", "continuity": "ok",
            }
            for slot in range(1, 5)
        }
        state["reviews"]["1"] = {"vbatch": rev1}
        state["selections"]["1"] = {
            **vibes_imp,
            "plan_sha256": p_hash,
            "source_url": rev1["1"]["url"],
            "batch": "vbatch",
            "take": 1,
            "provider": "vibes",
            "review_sha256": c.plan_hash(rev1["1"]),
        }

        # Scene 2: Muse 1920x1080@30fps (different size & fps from Vibes Scene 1)
        m_04 = _make_mp4(self.root / "muse-1080-040.mp4", size="1920x1080", fps="30", dur="0.45")
        muse_imp = c.import_file(plan_path, m_04, "videos", "scene-002-muse")
        inp2 = c.input_fingerprint(plan_path, plan_doc, state, 2)
        mrev = {
            "verdict": "pass",
            "url": "https://muse.ai/thread/hybrid0002",
            "plan_sha256": p_hash,
            "input_sha256": inp2,
            "start": "s", "middle": "m", "end": "e", "motion": "ok", "speech": "ok", "continuity": "ok",
        }
        state["reviews"]["2"] = {"mbatch": {"1": mrev}}
        state["selections"]["2"] = {
            **muse_imp,
            "plan_sha256": p_hash,
            "source_url": "https://muse.ai/thread/hybrid0002",
            "batch": "mbatch",
            "take": 1,
            "provider": "muse",
            "review_sha256": c.plan_hash(mrev),
        }

        nar_voice = {"provider": "google-ai-studio", "voice_id": "Riko", "plan_sha256": p_hash}
        state["voices"] = {"NARRATOR": nar_voice}
        for sc, line_row in enumerate(plan_doc["script"], 1):
            wav_tmp = self.root / f"nar-{sc}.wav"
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000", "-t", "0.28", "-ac", "2", wav_tmp])
            audio_imp = c.import_file(plan_path, wav_tmp, "audio", f"line-{sc:03}")
            state["audio"][str(sc)] = {
                **audio_imp,
                "plan_sha256": p_hash,
                "voice": nar_voice,
                "text_sha256": hashlib.sha256(line_row["text"].encode()).hexdigest(),
            }

        c.save(proj_dir / "state.json", state)
        c.ready(plan_path, plan_doc, state)

        # Render preserves Scene 1 Vibes hashes while selectively normalizing Scene 2 Muse.
        result = editor.render(plan_path, plan_doc, state, add_music=False, add_sfx=False)
        self.assertTrue(Path(result["video_path"]).is_file())
        vibes_hashes = editor.frame_hashes(proj_dir / vibes_imp["file"])
        self.assertEqual(vibes_hashes, editor.frame_hashes(result["video_path"])[:len(vibes_hashes)])

        # Verify pure Vibes mismatch STILL fails loudly.
        state_pure_vibes = json.loads(json.dumps(state))
        state_pure_vibes["selections"]["2"]["provider"] = "vibes"
        with self.assertRaises(ValueError):
            editor.render(plan_path, plan_doc, state_pure_vibes, add_music=False, add_sfx=False)

    def test_switched_vibes_plan_passes_ready_with_muse_clips(self):
        # Owner creates a Vibes plan, finishes Flow, then says "instead of Vibes.ai, use Muse AI" -> studio.py muse.
        plan_path = self._setup_project(shots=2, video_provider="vibes", name="switched-to-muse")
        _, plan_doc, state = c.project(plan_path)
        p_hash = c.plan_hash(plan_doc)
        proj_dir = plan_path.parent
        # Even if browser config only has Muse verified (no vibes session needed), all Muse clips validate cleanly.
        cfg = c.config()
        cfg["browser"].pop("vibes", None)
        c.save(self.root / ".local/config.json", cfg)

        nar_voice = {"provider": "google-ai-studio", "voice_id": "Riko", "plan_sha256": p_hash}
        state["voices"] = {"NARRATOR": nar_voice}
        for sc, line_row in enumerate(plan_doc["script"], 1):
            clip = _make_mp4(self.root / f"sw-muse-{sc}.mp4", size="1280x720", fps="24", dur="0.45")
            imp = c.import_file(plan_path, clip, "videos", f"scene-{sc:03}-muse")
            inp = c.input_fingerprint(plan_path, plan_doc, state, sc)
            mrev = {
                "verdict": "pass",
                "url": f"https://muse.ai/thread/switch{sc:04}",
                "plan_sha256": p_hash,
                "input_sha256": inp,
                "start": "s", "middle": "m", "end": "e", "motion": "ok", "speech": "ok", "continuity": "ok",
            }
            state["reviews"][str(sc)] = {f"mb{sc}": {"1": mrev}}
            state["selections"][str(sc)] = {
                **imp,
                "plan_sha256": p_hash,
                "source_url": mrev["url"],
                "batch": f"mb{sc}",
                "take": 1,
                "provider": "muse",
                "review_sha256": c.plan_hash(mrev),
            }
            wav_tmp = self.root / f"sw-nar-{sc}.wav"
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000", "-t", "0.28", "-ac", "2", wav_tmp])
            audio_imp = c.import_file(plan_path, wav_tmp, "audio", f"line-{sc:03}")
            state["audio"][str(sc)] = {
                **audio_imp,
                "plan_sha256": p_hash,
                "voice": nar_voice,
                "text_sha256": hashlib.sha256(line_row["text"].encode()).hexdigest(),
            }
        c.save(proj_dir / "state.json", state)
        self.assertTrue(c.ready(plan_path, plan_doc, state))

    def test_cli_new_video_provider_and_unified_video_dispatch(self):
        plan_muse = self._setup_project(shots=2, video_provider="muse", name="cli-video-muse")
        buf2 = io.StringIO()
        with patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.muse_runner.run_muse", return_value={"provider": "muse", "selected": [1, 2]}) as rmuse, \
             patch("sys.argv", ["studio.py", "video", "--project", str(plan_muse), "--no-second-profile"]), \
             redirect_stdout(buf2):
            cli.main()
        self.assertEqual(1, rmuse.call_count)
        self.assertEqual(4, rmuse.call_args.kwargs["tabs_per_account"])
        self.assertEqual(2.0, rmuse.call_args.kwargs["submit_gap_seconds"])
        self.assertIs(False, rmuse.call_args.kwargs["secondary_profile_dir"])

        # Switching a Vibes plan cleanly to Muse via `studio.py video --provider muse` also routes to run_muse.
        plan_vibes = self._setup_project(shots=2, video_provider="vibes", name="cli-video-switch")
        with patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.muse_runner.run_muse", return_value={"provider": "muse", "selected": [1, 2]}) as rmuse_sw, \
             patch("sys.argv", ["studio.py", "video", "--project", str(plan_vibes), "--provider", "muse", "--no-second-profile"]), \
             redirect_stdout(io.StringIO()):
            cli.main()
        self.assertEqual(1, rmuse_sw.call_count)

        buf = io.StringIO()
        with patch("sys.argv", ["studio.py", "new", "--title", "Muse Story", "--source", "scratch", "--duration", "60", "--video-provider", "muse"]), \
             redirect_stdout(buf):
            cli.main()
        created = json.loads(buf.getvalue())
        p_path = Path(created["project"])
        self.assertEqual("muse", c.read(p_path)["video_provider"])

        # Check --muse-only login targets open Muse.ai across both Chromes.
        specs = browser_session.login_targets(count=2, muse_only=True)
        self.assertEqual(2, len(specs))
        self.assertEqual([selectors.MUSE_URL], specs[0]["urls"])
        self.assertEqual([selectors.MUSE_URL], specs[1]["urls"])

        # Provider resolution from source URLs works cleanly across Vibes and Muse selections.
        self.assertEqual(
            "vibes",
            c.selection_provider(
                {"video_provider": "muse"},
                {"source_url": "https://vibes.ai/projects/p1/content/t1"},
            ),
        )
        self.assertEqual(
            "muse",
            c.selection_provider(
                {"video_provider": "vibes"},
                {"source_url": "https://muse.ai/thread/abc1234"},
            ),
        )

    def test_muse_retry_rewrites_prompt_and_passes_full_scene_spec_to_review(self):
        plan_path = self._setup_project(
            shots=1,
            video_provider="muse",
            name="muse-rewrite",
            scene0_updates={
                "opening": "Meera grips brass door handle inside dim hall.",
                "action": "Meera pulls brass handle steadily while lamp flickers.",
                "camera": "Locked medium close-up, slow pan left.",
                "ending": "Brass handle settles as doorway shadows lengthen.",
                "audio_mode": "narration",
            },
        )
        seen_specs = []
        submitted_prompts = []

        def fake_vision(prompt, images):
            seen_specs.append(prompt)
            return {
                "verdict": "pass" if len(seen_specs) >= 2 else "reject",
                "start": "Start frame clear.",
                "middle": "Motion continuous.",
                "end": "Clean end.",
                "motion": "Smooth hand pull.",
                "speech": "Mouth closed.",
                "continuity": "Matches scene.",
            }

        def fake_submit(page, tab_idx, acct, path, p_hash, st, req, used_urls, **kwargs):
            submitted_prompts.append(req["motion_prompt"])
            bid = f"muse-test-{len(submitted_prompts)}"
            node = st.setdefault("muse_batches", {}).setdefault("1", {"active_batch_id": None, "batches": {}})
            node["active_batch_id"] = bid
            node["batches"][bid] = {
                "scene": 1,
                "account": acct,
                "phase": "generated",
                "conversation_url": f"https://muse.ai/thread/t{len(submitted_prompts)}",
                "video_url": str(self.sample_720),
            }
            return {
                "req": req,
                "batch_id": bid,
                "conversation_url": f"https://muse.ai/thread/t{len(submitted_prompts)}",
                "submitted_mono": 0.0,
            }

        def fake_inspect(page, conv_url=""):
            return {
                "closed": False, "login": False, "generating": False,
                "region_error": "", "error": "", "video_src": str(self.sample_720),
                "download_href": str(self.sample_720), "has_download_btn": True,
                "conversation_url": conv_url,
            }

        def fake_dl(dl_tab, conv_url, video_url, local_tmp, **kwargs):
            local_tmp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.sample_720, local_tmp)
            return local_tmp, c.media(local_tmp, "video")[2]

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            ctx = _FakeMuseContext("acct1", self.sample_720)
            ctx.new_page()
            dl = Path(download_dir or self.root / "dl-acct1")
            dl.mkdir(parents=True, exist_ok=True)
            yield ctx, dl

        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.muse_runner.select_page", side_effect=lambda ctx, _doms: ctx.new_page()), \
             patch("runtime.muse_runner._is_login_required", return_value=False), \
             patch("runtime.muse_runner._submit_muse_scene", side_effect=fake_submit), \
             patch("runtime.muse_runner._inspect_muse_tab_state", side_effect=fake_inspect), \
             patch("runtime.muse_runner._download_muse_clip", side_effect=fake_dl), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            res = muse_runner.run_muse(
                plan_path,
                secondary_profile_dir=False,
                submit_gap_seconds=0.0,
                poll_seconds=0.02,
                vision_fn=fake_vision,
            )

        self.assertEqual([1], res["selected"])
        self.assertEqual(2, len(submitted_prompts))
        self.assertNotEqual(submitted_prompts[0], submitted_prompts[1])
        self.assertIn("Locked medium close-up", seen_specs[0])
        self.assertIn("Meera grips brass door handle", seen_specs[0])
        self.assertIn("Brass handle settles", seen_specs[0])

    def test_video_wrapper_lightbox_blob_capture_and_sidebar_isolation(self):
        from playwright.sync_api import sync_playwright

        mp4_b64 = __import__("base64").b64encode(self.sample_720.read_bytes()).decode("ascii")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 720})
                page.set_content(
                    f"""
                    <main>
                      <div class="rounded-full" style="width:48px;height:48px;overflow:hidden;">
                        <video width="480" height="480" style="width:480px;height:480px" src="blob:https://muse.ai/avatar-480"></video>
                      </div>
                      <article style="width:760px;">
                        <div data-hatch-video-wrapper="true" role="button" tabindex="0"
                             aria-label="Open animated video scene-01-river-evening.mp4"
                             data-hatch-video-ready="false"
                             style="width:280px;height:157px;">
                          <span>Video duration: 0:05</span>
                        </div>
                      </article>
                      <button style="position:fixed;left:960px;top:380px;width:300px;height:60px;">
                        Dec 14 Generate video of boy walking Video generation unavailable; offered image instead
                      </button>
                    </main>
                    <script>
                      document.querySelector('[data-hatch-video-wrapper]').addEventListener('click', () => {{
                        const raw = Uint8Array.from(atob('{mp4_b64}'), c => c.charCodeAt(0));
                        const blobUrl = URL.createObjectURL(new Blob([raw], {{type: 'video/mp4'}}));
                        const dlg = document.createElement('div');
                        const vid = document.createElement('video');
                        vid.id = 'lb';
                        vid.width = 1280;
                        vid.height = 720;
                        vid.style.width = '640px';
                        vid.style.height = '360px';
                        vid.src = blobUrl;
                        dlg.appendChild(vid);
                        document.body.appendChild(dlg);
                      }});
                    </script>
                    """
                )
                snap = muse_runner._inspect_muse_tab_state(page, "https://muse.ai/thread/wrap0001")
                self.assertEqual("", snap["video_src"])
                self.assertTrue(snap["has_video_wrapper"])
                self.assertEqual("", snap["error"])

                dest = self.root / "captured-wrapper.mp4"
                src, saved = muse_runner._reveal_and_capture_muse_video(
                    page, dest, conversation_url="https://muse.ai/thread/wrap0001", poll_seconds=0.1
                )
                self.assertTrue(src.startswith("blob:"))
                self.assertEqual(dest, saved)
                self.assertEqual(self.sample_720.read_bytes(), dest.read_bytes())
            finally:
                browser.close()

    def test_waitlist_access_gate_fails_fast_and_excludes_broken_peer_from_failover(self):
        plan_path = self._setup_project(shots=4, video_provider="muse", name="muse-waitlist")
        p1 = self.root / ".local/chrome-profile"
        p2 = self.root / ".local/chrome-profile-2"
        p1.mkdir(parents=True, exist_ok=True)
        (p2 / "Default").mkdir(parents=True, exist_ok=True)

        contexts_seen: dict[str, list[_FakeMuseContext]] = {}

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            prof = Path(profile_dir or p1).resolve()
            is_sec = prof == p2.resolve()
            ctx = _FakeMuseContext("sec" if is_sec else "prim", self.sample_720)
            if is_sec:
                ctx.new_page = lambda: _WaitlistPage(ctx)
            ctx.new_page()
            contexts_seen.setdefault(ctx.label, []).append(ctx)
            dl = Path(download_dir or self.root / f"dl-{ctx.label}")
            dl.mkdir(parents=True, exist_ok=True)
            yield ctx, dl

        vision_mock = lambda p, i: {"verdict": "pass", "start": "s", "middle": "m", "end": "e", "motion": "ok", "speech": "ok", "continuity": "ok"}
        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            res = muse_runner.run_muse(
                plan_path,
                profile_dir=p1,
                secondary_profile_dir=p2,
                submit_gap_seconds=0.0,
                poll_seconds=0.01,
                vision_fn=vision_mock,
            )

        self.assertEqual([1, 2, 3, 4], res["selected"])
        self.assertEqual(4, sum(len(c_item.submissions) for c_item in contexts_seen["prim"]))
        self.assertEqual(0, sum(len(c_item.submissions) for c_item in contexts_seen["sec"]))

    def test_dl_tab_recreation_and_failover_thread_recovery(self):
        plan_path = self._setup_project(shots=2, video_provider="muse", name="muse-recover")
        _, plan_doc, state = c.project(plan_path)
        p_hash = c.plan_hash(plan_doc)
        inp1 = c.input_fingerprint(plan_path, plan_doc, state, 1)
        state["muse_batches"] = {
            "1": {
                "active_batch_id": "muse-001-interrupted",
                "batches": {
                    "muse-001-interrupted": {
                        "scene": 1,
                        "plan_sha256": p_hash,
                        "input_sha256": inp1,
                        "prompt": "Animate scene 1",
                        "account": "primary",
                        "tab_slot": 0,
                        "phase": "failed",
                        "conversation_url": "https://muse.ai/thread/recover001",
                        "video_url": "",
                        "submitted_at": c.now(),
                        "error": "Account failover from primary",
                    }
                },
            }
        }
        c.save(plan_path.with_name("state.json"), state)

        ctx_holder: list[_FakeMuseContext] = []

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            ctx = _FakeMuseContext("rec", self.sample_720)
            ctx.request = None  # Force lazy downloader tab fallback and verify closed-tab recreation cleanly.
            ctx.threads["https://muse.ai/thread/recover001"] = {
                "thread_id": "recover001",
                "generating": False,
                "download_ready": True,
                "polls": 1,
                "video_src": "https://cdn.muse.ai/video/recover001.mp4",
                "download_href": "",
            }
            orig_new_page = ctx.new_page

            def tracked_new_page():
                pg = orig_new_page()
                if len(ctx.pages) == 4:
                    # Simulate transient closure of the lazy fallback downloader tab without closing generator tabs.
                    pg._closed = True
                return pg

            ctx.new_page = tracked_new_page
            ctx.new_page()
            ctx_holder.append(ctx)
            dl = Path(download_dir or self.root / "dl-rec")
            dl.mkdir(parents=True, exist_ok=True)
            yield ctx, dl

        vision_mock = lambda p, i: {"verdict": "pass", "start": "s", "middle": "m", "end": "e", "motion": "ok", "speech": "ok", "continuity": "ok"}
        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            res = muse_runner.run_muse(
                plan_path,
                secondary_profile_dir=False,
                submit_gap_seconds=0.0,
                poll_seconds=0.01,
                vision_fn=vision_mock,
            )

        self.assertEqual([1, 2], res["selected"])
        self.assertEqual(1, len(ctx_holder[0].submissions))
        _, _, updated_state = c.project(plan_path)
        self.assertEqual("https://muse.ai/thread/recover001", updated_state["selections"]["1"]["source_url"])

    def test_resume_context_includes_pending_gallery_continue_hint(self):
        import asyncio
        from types import SimpleNamespace as NS
        from runtime import run_lifecycle as lc

        plan_path = self._setup_project(shots=1, video_provider="muse", name="gallery-hint")
        _, _, st = c.project(plan_path)
        st["gallery"]["status"] = "awaiting_decision"
        st["gallery"]["submitted_decision"] = "Continue"
        st["gallery"]["owner"] = "5360727547"
        c.save(plan_path.with_name("state.json"), st)

        ctrl = self.root / ".local/run-control.json"
        ctrl.write_text(json.dumps({"id": "run-1", "status": "active", "active_project": str(plan_path)}), encoding="utf-8")
        event = NS(
            text="continue",
            source=NS(chat_id="5360727547", user_id="5360727547", platform="telegram", chat_type="dm"),
            message_id="99",
        )
        with patch.object(c, "LOCAL", self.root / ".local"), \
             patch.object(lc, "_effective_credentials", return_value={"TELEGRAM_ALLOWED_USERS": "5360727547"}):
            handled = asyncio.run(lc.route(NS(), event))
        self.assertFalse(handled)
        self.assertIn("gallery-decision", event.text)
        self.assertIn("--chat-id 5360727547", event.text)

    def test_vlm_service_error_preserves_generated_clip_without_requeue_rewrite(self):
        plan_path = self._setup_project(shots=2, video_provider="muse", name="vlm-503")
        shared_ctx = _FakeMuseContext("vlm", self.sample_720)

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            dl = Path(download_dir or self.root / "dl-vlm")
            dl.mkdir(parents=True, exist_ok=True)
            yield shared_ctx, dl

        def failing_vlm(_prompt, _images):
            raise RuntimeError("NVIDIA vision request failed (HTTP 503).")

        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            with self.assertRaises(RuntimeError) as err:
                muse_runner.run_muse(
                    plan_path,
                    secondary_profile_dir=False,
                    submit_gap_seconds=0.0,
                    poll_seconds=0.01,
                    max_attempts=3,
                    vision_fn=failing_vlm,
                )
        self.assertIn("HTTP 503", str(err.exception))
        # Both scenes generated ONCE without wasting retries or rewriting prompts on VLM error.
        self.assertEqual(2, len(shared_ctx.submissions))

        _, _, st = c.project(plan_path)
        self.assertEqual({}, st.get("selections") or {})
        for sc in ("1", "2"):
            node = st["muse_batches"][sc]
            b = node["batches"][node["active_batch_id"]]
            self.assertEqual("generated", b["phase"])
            self.assertIn("HTTP 503", b.get("error", ""))
            self.assertTrue(Path(b["downloaded_path"]).is_file())
            self.assertTrue(Path(b["sheet_path"]).is_file())

        # Subsequent recovery run reuses saved MP4s + contact sheets with zero new submissions.
        shared_ctx.submissions.clear()
        passing_vlm = lambda p, i: {
            "verdict": "pass",
            "start": "s",
            "middle": "m",
            "end": "e",
            "motion": "clean",
            "speech": "n/a",
            "continuity": "good",
        }
        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            res = muse_runner.run_muse(
                plan_path,
                secondary_profile_dir=False,
                submit_gap_seconds=0.0,
                poll_seconds=0.01,
                vision_fn=passing_vlm,
            )
        self.assertEqual([1, 2], res["selected"])
        self.assertEqual(0, len(shared_ctx.submissions))

    def test_dual_account_vlm_error_still_fails_over_broken_secondary_scenes_to_primary(self):
        plan_path = self._setup_project(shots=4, video_provider="muse", name="vlm-failover")
        p1 = self.root / ".local/chrome-profile"
        p2 = self.root / ".local/chrome-profile-2"
        p1.mkdir(parents=True, exist_ok=True)
        (p2 / "Default").mkdir(parents=True, exist_ok=True)

        prim_submissions: list[str] = []

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            prof = Path(profile_dir or p1).resolve()
            is_sec = prof == p2.resolve()
            ctx = _FakeMuseContext("sec" if is_sec else "prim", self.sample_720)
            if is_sec:
                ctx.new_page = lambda: _WaitlistPage(ctx)
            ctx.new_page()
            dl = Path(download_dir or self.root / f"dl-{ctx.label}")
            dl.mkdir(parents=True, exist_ok=True)
            try:
                yield ctx, dl
            finally:
                if not is_sec:
                    prim_submissions.extend(ctx.submissions)

        def failing_vlm(_prompt, _images):
            raise RuntimeError("NVIDIA vision request failed (HTTP 503).")

        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            with self.assertRaises(RuntimeError) as err:
                muse_runner.run_muse(
                    plan_path,
                    profile_dir=p1,
                    secondary_profile_dir=p2,
                    submit_gap_seconds=0.0,
                    poll_seconds=0.01,
                    max_attempts=3,
                    vision_fn=failing_vlm,
                )
        self.assertIn("HTTP 503", str(err.exception))
        # Primary generated 1-2 first, then failed over broken secondary's 3-4 -> all 4 generated ONCE each.
        self.assertEqual(4, len(prim_submissions))
        _, _, st = c.project(plan_path)
        for sc in ("1", "2", "3", "4"):
            node = st["muse_batches"][sc]
            b = node["batches"][node["active_batch_id"]]
            self.assertEqual("generated", b["phase"])
            self.assertTrue(Path(b["downloaded_path"]).is_file())
            self.assertTrue(Path(b["sheet_path"]).is_file())

    def test_three_chromes_four_tabs_each_and_rate_limit_failover(self):
        plan_path = self._setup_project(shots=12, video_provider="muse", name="muse-3chromes")
        p1 = self.root / ".local/chrome-profile"
        p2 = self.root / ".local/chrome-profile-2"
        p3 = self.root / ".local/chrome-profile-3"
        for prof in (p1, p2, p3):
            (prof / "Default").mkdir(parents=True, exist_ok=True)

        seen_pages_by_acct: dict[str, list[int]] = {}
        submissions_by_acct: dict[str, list[str]] = {}

        class _RateLimitPage(_FakeMusePage):
            def evaluate(self, script: str, *args):
                if "stopVisible" in script and self.url in self.context.threads:
                    return {
                        "stopVisible": False,
                        "videos": [],
                        "downloadHref": "",
                        "hasDownloadBtn": False,
                        "bodyText": "Too many requests — rate limit reached. Please try again later.",
                    }
                return super().evaluate(script, *args)

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            prof = Path(profile_dir or p1).resolve()
            label = "acct3" if prof == p3.resolve() else ("acct2" if prof == p2.resolve() else "acct1")
            ctx = _FakeMuseContext(label, self.sample_720)
            if label == "acct2":
                ctx.new_page = lambda: _RateLimitPage(ctx)
            ctx.new_page()
            dl = Path(download_dir or self.root / f"dl-{label}")
            dl.mkdir(parents=True, exist_ok=True)
            try:
                yield ctx, dl
            finally:
                seen_pages_by_acct.setdefault(label, []).append(len(ctx.pages))
                submissions_by_acct.setdefault(label, []).extend(s["thread_url"] for s in ctx.submissions)

        vision_mock = lambda p, i: {"verdict": "pass", "start": "s", "middle": "m", "end": "e", "motion": "ok", "speech": "ok", "continuity": "ok"}
        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            res = muse_runner.run_muse(
                plan_path,
                profile_dir=p1,
                submit_gap_seconds=0.0,
                poll_seconds=0.01,
                vision_fn=vision_mock,
            )

        self.assertEqual(list(range(1, 13)), res["selected"])
        self.assertEqual(3, res["accounts"])
        self.assertEqual(4, res["tabs_per_account"])
        # Healthy Chrome 1 and Chrome 3 each opened 4 tabs per run (4 scenes at once, zero extra tabs) and absorbed Chrome 2's scenes!
        self.assertTrue(all(cnt <= 4 for cnt in seen_pages_by_acct["acct1"]))
        self.assertTrue(all(cnt <= 4 for cnt in seen_pages_by_acct["acct3"]))
        self.assertEqual(12, len(set(submissions_by_acct["acct1"] + submissions_by_acct["acct3"])))

    def test_muse_wave1_failure_calls_chatgpt_with_winning_multiline_example(self):
        plan_path = self._setup_project(shots=2, video_provider="muse", name="muse-wave1-cg")
        st = c.read(plan_path.with_name("state.json"))
        plan_obj = c.read(plan_path)
        compiled = c.read(plan_path.with_name("visual-prompts.json"))
        win_multiline = (
            "SCENE 01 — Brass Lamp\n"
            "CLIP LENGTH: 5 seconds\n"
            "SCENE ACTION: @CHAR-01-MEERA lowers the brass lamp slowly while dust floats.\n"
            "CAMERA MOVEMENT: Slow pan."
        )
        compiled["motions"]["1"]["prompt"] = win_multiline
        c.save(plan_path.with_name("visual-prompts.json"), compiled)
        st["selections"] = {"1": {"take": 1, "plan_sha256": c.plan_hash(plan_obj), "file": "videos/s1.mp4"}}
        st["muse_batches"] = {
            "1": {
                "active_batch_id": "m-win-1",
                "last_rewritten_prompt": win_multiline,
                "batches": {"m-win-1": {"phase": "selected", "prompt": "Animate this still: SCENE 01", "error": ""}},
            }
        }
        c.update(plan_path, st)

        cg_calls = []
        submits = []

        def fake_cg(prompt_text: str, **kw) -> str:
            cg_calls.append((prompt_text, list(kw.get("winning_examples") or []), kw.get("failure_reason", "")))
            return (
                "SCENE 02 — Quiet Hallway\n"
                "CLIP LENGTH: 5 seconds\n"
                "SCENE ACTION: @CHAR-01-MEERA tilts head gently in dim lantern light.\n"
                "CAMERA MOVEMENT: Slow push-in."
            )

        def fake_submit(page, tab_idx, acct, path, p_hash, st_d, req, used_urls, **kwargs):
            submits.append(req["motion_prompt"])
            if len(submits) == 1:
                raise RuntimeError("Failed to generate video on Wave 1")
            bid = f"muse-ok-{len(submits)}"
            node = st_d.setdefault("muse_batches", {}).setdefault("2", {"active_batch_id": None, "batches": {}})
            node["active_batch_id"] = bid
            node["batches"][bid] = {
                "scene": 2,
                "account": acct,
                "phase": "generated",
                "conversation_url": f"https://muse.ai/thread/ok-{len(submits)}",
                "video_url": str(self.sample_720),
            }
            return {
                "req": req,
                "batch_id": bid,
                "conversation_url": f"https://muse.ai/thread/ok-{len(submits)}",
                "submitted_mono": 0.0,
            }

        def fake_inspect(page, conv_url=""):
            return {
                "closed": False, "login": False, "generating": False,
                "region_error": "", "error": "", "video_src": str(self.sample_720),
                "download_href": str(self.sample_720), "has_download_btn": True,
                "conversation_url": conv_url,
            }

        def fake_dl(dl_tab, conv_url, video_url, local_tmp, **kwargs):
            local_tmp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.sample_720, local_tmp)
            return local_tmp, c.media(local_tmp, "video")[2]

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            ctx = _FakeMuseContext("acct1", self.sample_720)
            ctx.new_page()
            dl = Path(download_dir or self.root / "dl-acct1")
            dl.mkdir(parents=True, exist_ok=True)
            yield ctx, dl

        vision_pass = lambda *a, **k: {"verdict": "pass", "start": "s", "middle": "m", "end": "e", "motion": "ok", "speech": "ok", "continuity": "ok"}
        with patch("runtime.muse_runner.open_session", fake_open_session), \
             patch("runtime.muse_runner.select_page", side_effect=lambda ctx, _doms: ctx.new_page()), \
             patch("runtime.muse_runner._is_login_required", return_value=False), \
             patch("runtime.muse_runner._submit_muse_scene", side_effect=fake_submit), \
             patch("runtime.muse_runner._inspect_muse_tab_state", side_effect=fake_inspect), \
             patch("runtime.muse_runner._download_muse_clip", side_effect=fake_dl), \
             patch("runtime.run_lifecycle.require_active"), \
             patch("runtime.notifications.LiveProgress.update"):
            res = muse_runner.run_muse(
                plan_path,
                secondary_profile_dir=False,
                submit_gap_seconds=0.0,
                poll_seconds=0.01,
                vision_fn=vision_pass,
                chatgpt_rewrite_fn=fake_cg,
            )

        self.assertEqual([2], res["selected"])
        self.assertEqual(2, len(submits))
        self.assertEqual(1, len(cg_calls))
        self.assertEqual([win_multiline], cg_calls[0][1])
        self.assertIn("Failed to generate video on Wave 1", cg_calls[0][2])
        self.assertIn("Quiet Hallway", submits[1])
        final_st = c.read(plan_path.with_name("state.json"))
        self.assertEqual(1, final_st["muse_batches"]["2"]["chatgpt_rewrite_count"])
        self.assertIn("CAMERA MOVEMENT: Slow push-in.", final_st["muse_batches"]["2"]["last_rewritten_prompt"])
