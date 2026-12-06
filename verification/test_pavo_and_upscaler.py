"""Verification tests for Pavo AI (Agnes Video 2.5 Flash) + free.upscaler.video 2K Detail pipeline."""
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from studio import cli, core as c, editor
from runtime import pavo_runner, run_lifecycle as lifecycle, ui_selectors as selectors, upscaler_runner
from runtime.production_tools import intercept
from verification.adaptive.fixtures import plan as make_plan
from verification.adaptive.test_asset_evidence import png


def _make_mp4(dest: Path, *, width: int = 1280, height: int = 720, duration: float = 0.25) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    editor.ff([
        "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=25",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
        "-t", f"{duration:.2f}",
        "-c:v", "libx264", "-profile:v", "high", "-level:v", "5.0",
        "-pix_fmt", "yuv420p", "-video_track_timescale", "57600",
        "-c:a", "aac", "-shortest", str(dest),
    ])
    return dest


class _FakeLoc:
    def __init__(self, page, kind: str, idx: int = 0):
        self.page = page
        self.kind = kind
        self.idx = idx

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    def nth(self, i: int):
        return _FakeLoc(self.page, self.kind, i)

    def filter(self, **kwargs):
        self.page._last_filter = kwargs
        return _FakeLoc(self.page, f"{self.kind}:opt", 0)

    def count(self) -> int:
        return self.page._loc_count(self.kind, self.idx)

    def is_visible(self) -> bool:
        return self.count() > 0

    def is_enabled(self) -> bool:
        if self.kind == "send_button":
            return bool(self.page.composer_text.strip())
        return True

    def get_attribute(self, name: str):
        if self.kind == "send_button" and name == "aria-disabled":
            return "false" if self.page.composer_text.strip() else "true"
        if self.kind == "preview_video" and name == "src":
            return self.page._video_src()
        if self.kind == "detail_button" and name == "class":
            return "output-seg-btn active" if self.page.detail_active else "output-seg-btn"
        return ""

    def inner_text(self, timeout=None) -> str:
        return self.page._loc_text(self.kind, self.idx)

    def wait_for(self, state=None, timeout=None):
        return None

    def click(self, timeout=None):
        self.page._handle_click(self.kind, self.idx)

    def hover(self, timeout=None):
        return None

    def fill(self, value: str):
        if self.kind == "composer":
            self.page.composer_text = value
        elif "duration" in self.kind.lower():
            self.page.duration = str(value)

    def press(self, key: str):
        return None

    def set_input_files(self, path: str):
        self.page.uploaded_files.append(path)

    def locator(self, sel: str):
        return _FakeLoc(self.page, f"{self.kind}>{sel}", self.idx)

    def get_by_role(self, role: str, name=None, exact=False):
        return _FakeLoc(self.page, f"{self.kind}:role:{role}:{name}", self.idx)


class _FakeDownload:
    def __init__(self, src: Path):
        self.src = src

    def save_as(self, dest: str):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.src, dest)


class _FakePavoOrUpscalerPage:
    def __init__(self, profile_name: str, sample_720: Path, sample_2k: Path, events_log: list):
        self.profile_name = profile_name
        self.sample_720 = sample_720
        self.sample_2k = sample_2k
        self.events_log = events_log
        self.url = selectors.PAVO_URL
        self.mode = "Video Generation"
        self.model = "Agnes Video 2.5 Flash"
        self.submode = "Omni Mode"
        self.ratio = "Auto"
        self.duration = "4"
        self.resolution = "720P"
        self.composer_text = ""
        self.uploaded_files: list[str] = []
        self.detail_active = False
        self.batch_files: list[str] = []
        self.batch_started = False
        self.batch_poll_ticks = 0
        self._pending_dl_kind = ""
        self.conv_counter = 0

    def goto(self, url: str, wait_until=None):
        self.url = url
        self.batch_started = False
        self.batch_poll_ticks = 0

    def wait_for_timeout(self, ms: int):
        if self.batch_started:
            self.batch_poll_ticks += 1

    def evaluate(self, script: str, *args):
        if "images/icon" in script:
            return len(self.uploaded_files)
        return 1

    def get_by_text(self, text: str, exact=False):
        return _FakeLoc(self, f"text:{text}")

    def expect_file_chooser(self, timeout=None):
        page = self

        @contextmanager
        def _ctx():
            yield NS(value=NS(set_files=lambda files: page._set_batch_files(files)))

        return _ctx()

    def _set_batch_files(self, files):
        self.batch_files = list(files)

    def expect_download(self, timeout=None):
        src = self.sample_2k if "upscaler" in self.url else self.sample_720

        @contextmanager
        def _ctx():
            yield NS(value=_FakeDownload(src))

        return _ctx()

    def close(self):
        return None

    def _video_src(self) -> str:
        if "conversationId=" in self.url:
            cid = self.url.split("conversationId=")[-1]
            return f"https://cos-aigc-default.agnes-ai.space/pavo/{cid}.mp4"
        return ""

    def _loc_count(self, kind: str, idx: int) -> int:
        if "upscaler" in self.url and kind == "batch_rows":
            return len(self.batch_files)
        if kind == "pills":
            return 3
        if kind == "batch_dl":
            return 1 if (self.batch_started and self.batch_poll_ticks >= 0) else 0
        return 1

    def _loc_text(self, kind: str, idx: int) -> str:
        if kind == "pills":
            return [self.mode, self.model, self.submode][idx]
        if kind == "settings_button":
            return f"{self.ratio}{self.duration}s{self.resolution.lower()}"
        if "batch-status" in kind:
            return "Ready" if not self.batch_started else "0.0 MB"
        return ""

    def _handle_click(self, kind: str, idx: int):
        if kind == "send_button":
            self.conv_counter += 1
            cid = f"{self.profile_name}-{self.conv_counter:03}"
            self.url = f"{selectors.PAVO_URL}?conversationId={cid}"
            self.events_log.append({
                "profile": self.profile_name,
                "action": "submit",
                "t": time.monotonic(),
                "ratio": self.ratio,
                "duration": self.duration,
                "resolution": self.resolution,
                "model": self.model,
                "prompt": self.composer_text,
                "uploads": list(self.uploaded_files),
                "chat_url": self.url,
            })
            self.composer_text = ""
        elif "newwork" in kind or kind == "text:New Work":
            self.events_log.append({"profile": self.profile_name, "action": "new_work"})
            self.url = selectors.PAVO_URL
            self.composer_text = ""
            self.ratio = "Auto"
            self.duration = "4"
        elif "16:9" in kind:
            self.ratio = "16:9"
        elif "720P" in kind:
            self.resolution = "720P"
        elif kind == "detail_button":
            self.detail_active = True
        elif kind == "start_batch":
            self.batch_started = True
            self.events_log.append({
                "profile": self.profile_name,
                "action": "upscale_start",
                "files": list(self.batch_files),
                "detail": self.detail_active,
            })

    def locator(self, sel: str):
        if sel == ".ant-select.intelli-input-pill.intelli-input-select .ant-select-selection-item":
            return _FakeLoc(self, "pills")
        if "#dle_setting" in sel:
            return _FakeLoc(self, "settings_button")
        if "Upload reference" in sel or sel == "input[type='file']":
            return _FakeLoc(self, "upload_input")
        if "Intelligent input area" in sel:
            return _FakeLoc(self, "composer")
        if "dle_send_button" in sel:
            return _FakeLoc(self, "send_button")
        if "preview-video" in sel:
            return _FakeLoc(self, "preview_video")
        if "Download" in sel or "batch-dl" in sel:
            return _FakeLoc(self, "download_button")
        if "newwork" in sel:
            return _FakeLoc(self, "newwork")
        if "Detail" in sel:
            return _FakeLoc(self, "detail_button")
        if "batch-primary" in sel:
            return _FakeLoc(self, "start_batch")
        if "batch-row" in sel:
            return _FakeLoc(self, "batch_rows")
        return _FakeLoc(self, sel)


class PavoAndUpscalerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.local = self.root / ".local"
        self.projects = self.root / "projects"
        for name, val in (("ROOT", self.root), ("LOCAL", self.local), ("PROJECTS", self.projects)):
            p = patch.object(c, name, val)
            p.start()
            self.addCleanup(p.stop)

        self.proj_dir = self.projects / "pavo-story"
        self.proj_dir.mkdir(parents=True)
        (self.local / "chrome-profile/Default").mkdir(parents=True, exist_ok=True)
        (self.local / "chrome-profile-2/Default").mkdir(parents=True, exist_ok=True)

        p = make_plan()
        p["video_provider"] = "pavo"
        p["workflow_mode"] = "chatgpt"
        p["backgrounds"] = []
        base_line = dict(p["script"][0])
        base_scene = dict(p["scenes"][0])
        p["script"] = [
            {**base_line, "scene": i, "speaker": "NONE", "text": f"(कमरे में धीमी आवाज़ {i})", "duration_hint_seconds": 8}
            for i in range(1, 5)
        ]
        p["script_options"][0]["text"] = " ".join(r["text"] for r in p["script"])
        p["scenes"] = [
            {
                **base_scene,
                "scene": i,
                "opening": f"Opening shot {i} inside dark room",
                "action": f"Action beat {i} as character steps forward",
                "ending": f"End frame {i} holding by doorway",
                "camera": "Slow push in",
                "audio_mode": "ambient",
                "background": "",
                "characters": ["CHAR-01-MEERA"],
                "opening_characters": ["CHAR-01-MEERA"],
                "motion_prompt": f"SCENE {i:02} — Room\n\nCLIP LENGTH: 8 seconds\nSCENE ACTION:\n@CHAR-01-MEERA steps quietly.",
            }
            for i in range(1, 5)
        ]
        state = {"created_at": c.now()}
        c.accept_plan(p, state, "option-a")
        current = c.plan_hash(p)
        c.save(self.proj_dir / "plan.json", p)
        c.save(self.proj_dir / "state.json", state)
        from runtime.visual_prompts import compile_plan
        compile_plan(self.proj_dir / "plan.json")
        compiled = c.read(self.proj_dir / "visual-prompts.json")

        for key in ("CHAR-01-MEERA", "opening-001", "opening-002", "opening-003", "opening-004"):
            img = self.proj_dir / f"{key}.png"
            img.write_bytes(png())
            item = c.import_file(self.proj_dir / "plan.json", img, "assets", key)
            packet = compiled["images"][key]
            deps = {ref: state["assets"][ref]["sha256"] for ref in packet.get("references", []) if ref in state.get("assets", {})}
            item.update(
                plan_sha256=current,
                source_url="https://flow.google.com/project/p1/edit/m1",
                provider_asset_id=f"media-{key}",
                provenance={
                    "status": "verified-original",
                    "sha256": item["sha256"],
                    "prompt_sha256": c.plan_hash(packet),
                    "dependencies": deps,
                    "provider_project_id": "p1",
                    "provider_media_id": f"media-{key}",
                    "submission_receipt": f"job-{key}",
                },
            )
            state.setdefault("assets", {})[key] = item
        state["gallery"] = {"id": "placeholder"}
        c.save(self.proj_dir / "state.json", state)
        # Bind real gallery continue id.
        from studio import gallery
        lifecycle.bind_new_project(self.proj_dir / "plan.json")
        _, _, loaded_state = c.project(self.proj_dir / "plan.json")
        man = gallery.manifest(self.proj_dir / "plan.json", c.read(self.proj_dir / "plan.json"), loaded_state)
        loaded_state["gallery"] = {"id": man["id"], "status": "continued", "deliveries": {}, "at": c.now()}
        c.save(self.proj_dir / "state.json", loaded_state)

        c.save(
            self.local / "config.json",
            {
                "current_project": "projects/pavo-story/plan.json",
                "preferences": {"skip_intro": True},
                "browser": {
                    "flow": {"observed_at": c.now()},
                    "pavo": {"observed_at": c.now()},
                    "google-ai-studio": {"observed_at": c.now()},
                },
                "voices": {"google-ai-studio": {"observed_at": c.now()}},
            },
        )
        self.plan_path = self.proj_dir / "plan.json"
        self.sample_720 = _make_mp4(self.root / "fixtures/clip_720.mp4", width=1280, height=720)
        self.sample_2k = _make_mp4(self.root / "fixtures/clip_2k.mp4", width=2560, height=1440)

    def test_pavo_50_50_dual_chrome_stagger_new_work_download_and_2k_detail_upscale_to_edit(self):
        events = []
        dl_dir = self.local / "downloads"
        dl_dir.mkdir(parents=True, exist_ok=True)

        @contextmanager
        def fake_open_session(profile_dir=None, **kwargs):
            prof_name = Path(profile_dir).name
            pages: list[_FakePavoOrUpscalerPage] = []

            def make_page():
                pg = _FakePavoOrUpscalerPage(prof_name, self.sample_720, self.sample_2k, events)
                pages.append(pg)
                return pg

            make_page()
            ctx = NS(
                pages=pages,
                new_page=make_page,
                request=NS(get=lambda url, timeout=None: NS(ok=True, body=lambda: self.sample_720.read_bytes())),
            )
            yield ctx, dl_dir

        sleeps: list[float] = []

        with patch("runtime.pavo_runner.open_session", fake_open_session), \
             patch("runtime.upscaler_runner.open_session", fake_open_session), \
             patch("runtime.pavo_runner._review_downloaded_pavo_clip", return_value=(True, {
                 "verdict": "pass", "start": "ok", "middle": "ok", "end": "ok",
                 "motion": "ok", "speech": "ok", "continuity": "ok",
             })):
            res = pavo_runner.run_pavo(
                self.plan_path,
                submit_gap_seconds=0.05,
                secondary_delay_seconds=0.04,
                upscale=True,
                upscale_tabs_per_chrome=2,
                poll_seconds=0.01,
                allow_live_llm=False,
                sleep_fn=lambda sec: (sleeps.append(sec), time.sleep(min(0.05, sec))),
            )

        self.assertEqual("pavo", res["provider"])
        self.assertTrue(res["upscaled_2k"])
        self.assertEqual([1, 2, 3, 4], res["scenes"])

        submits = [e for e in events if e["action"] == "submit"]
        self.assertEqual(4, len(submits))
        p1_subs = [e for e in submits if e["profile"] == "chrome-profile"]
        p2_subs = [e for e in submits if e["profile"] == "chrome-profile-2"]
        # 50/50 split across Chrome 1 and Chrome 2!
        self.assertEqual(2, len(p1_subs))
        self.assertEqual(2, len(p2_subs))
        # Settings: 16:9, 8s, 720P and Agnes Video 2.5 Flash!
        for sub in submits:
            self.assertEqual("16:9", sub["ratio"])
            self.assertEqual("8", sub["duration"])
            self.assertEqual("720P", sub["resolution"])
            self.assertEqual("Agnes Video 2.5 Flash", sub["model"])
            self.assertTrue(sub["uploads"])
        # Secondary staggered after Chrome 1's first submit.
        self.assertGreaterEqual(p2_subs[0]["t"], p1_subs[0]["t"])

        # Both Chromes ran multi-tab Detail upscaling on free.upscaler.video.
        upscale_starts = [e for e in events if e["action"] == "upscale_start"]
        self.assertGreaterEqual(len(upscale_starts), 2)
        self.assertTrue(all(u["detail"] for u in upscale_starts))

        # Final project readiness & edit render succeed seamlessly with 2K (2560x1440) clips!
        _, plan, state = c.project(self.plan_path)
        c.ready(self.plan_path, plan, state)
        delivery = editor.render(self.plan_path, plan, state)
        _, out_v, _ = c.media(Path(delivery["video_path"]), "video")
        self.assertEqual((2560, 1440), (int(out_v["width"]), int(out_v["height"])))

    def test_studio_video_dispatches_to_pavo_and_production_tools_allowlist(self):
        # Verify production_tools allows pavo & upscale, still blocks muse.
        with patch("runtime.production_tools.subprocess.run", return_value=NS(returncode=0, stdout="OK", stderr="")) as mrun:
            for cmd in ("pavo", "upscale"):
                res = json.loads(intercept("terminal", {"command": f"python studio.py {cmd} --project projects/pavo-story/plan.json"}))
                self.assertEqual("OK", res["output"])
                self.assertEqual(7200, mrun.call_args.kwargs.get("timeout"))
        self.assertIn("error", json.loads(intercept("terminal", {"command": "python studio.py muse --project projects/pavo-story/plan.json"})))

        # Verify `studio.py video` routes dynamically to run_pavo for video_provider='pavo'.
        with patch("runtime.pavo_runner.run_pavo", return_value={"provider": "pavo", "scenes": [1, 2, 3, 4]}) as rp, \
             patch("sys.argv", ["studio.py", "video", "--project", str(self.plan_path)]):
            cli.main()
        rp.assert_called_once()
        self.assertEqual(60.0, rp.call_args.kwargs["submit_gap_seconds"])
        self.assertEqual(0.0, rp.call_args.kwargs["secondary_delay_seconds"])
        self.assertTrue(rp.call_args.kwargs["upscale"])

    def test_pavo_and_upscaler_secondary_failure_recovers_on_primary(self):
        events = []
        dl_dir = self.local / "downloads"
        dl_dir.mkdir(parents=True, exist_ok=True)
        calls = {"secondary": 0}

        @contextmanager
        def fake_open_fail_secondary(profile_dir=None, **kwargs):
            prof_name = Path(profile_dir).name
            if prof_name == "chrome-profile-2":
                calls["secondary"] += 1
                raise RuntimeError("Simulated secondary Chrome signed-out session")
            pages: list[_FakePavoOrUpscalerPage] = []

            def make_page():
                pg = _FakePavoOrUpscalerPage(prof_name, self.sample_720, self.sample_2k, events)
                pages.append(pg)
                return pg

            make_page()
            yield NS(
                pages=pages,
                new_page=make_page,
                request=NS(get=lambda url, timeout=None: NS(ok=True, body=lambda: self.sample_720.read_bytes())),
            ), dl_dir

        with patch("runtime.pavo_runner.open_session", fake_open_fail_secondary), \
             patch("runtime.upscaler_runner.open_session", fake_open_fail_secondary), \
             patch("runtime.pavo_runner._review_downloaded_pavo_clip", return_value=(True, {
                 "verdict": "pass", "start": "ok", "middle": "ok", "end": "ok",
                 "motion": "ok", "speech": "ok", "continuity": "ok",
             })):
            res = pavo_runner.run_pavo(
                self.plan_path,
                submit_gap_seconds=0.02,
                secondary_delay_seconds=0.01,
                upscale=True,
                upscale_tabs_per_chrome=2,
                poll_seconds=0.01,
                allow_live_llm=False,
                sleep_fn=lambda sec: time.sleep(min(0.02, sec)),
            )

        self.assertEqual([1, 2, 3, 4], res["scenes"])
        self.assertGreaterEqual(calls["secondary"], 1)
        submits = [e for e in events if e["action"] == "submit"]
        self.assertEqual(4, len(submits))
        self.assertTrue(all(s["profile"] == "chrome-profile" for s in submits))

    def test_configure_pavo_controls_avoids_enter_collapse_and_recovers_720p_viewport_click(self):
        # Simulate Pavo popover closing if Enter is pressed on Duration, plus viewport TimeoutError on 720P click.
        state = {"res": "1080p", "dur": "4", "ratio": "Auto", "tooltip_open": False, "enter_pressed": False, "js_clicks": 0}

        class _BtnLoc:
            def __init__(self, key):
                self.key = key

            @property
            def first(self):
                return self

            @property
            def last(self):
                return self

            def count(self):
                return 1

            def is_visible(self):
                return True if self.key == "setting" else state["tooltip_open"]

            def inner_text(self, timeout=None):
                return f"{state['ratio']}{state['dur']}s{state['res']}"

            def wait_for(self, state=None, timeout=None):
                return None

            def scroll_into_view_if_needed(self, timeout=None):
                return None

            def get_attribute(self, name):
                return "flex"

            def fill(self, val):
                state["dur"] = str(val)

            def press(self, key):
                if self.key == "dur" and key == "Enter":
                    state["enter_pressed"] = True
                    state["tooltip_open"] = False

            def click(self, timeout=None):
                if self.key == "setting":
                    state["tooltip_open"] = True
                elif self.key == "16:9":
                    state["ratio"] = "16:9"
                elif self.key == "720p":
                    raise RuntimeError("Locator.click: element is outside of the viewport")

            def evaluate(self, script):
                if "el.click()" in script and self.key == "720p":
                    state["js_clicks"] += 1
                    state["res"] = "720p"

            def locator(self, sel):
                return self

            def get_by_role(self, role, name=None, exact=False):
                if role == "button" and str(name) == "16:9":
                    return _BtnLoc("16:9")
                if role == "spinbutton":
                    return _BtnLoc("dur")
                return _BtnLoc("720p")

        class _Pills:
            def nth(self, i):
                return NS(inner_text=lambda timeout=None: ["Video Generation", "Agnes Video 2.5 Flash", "Omni Mode"][i])

            def count(self):
                return 3

        fake_pg = NS(
            locator=lambda sel: _Pills() if "ant-select" in sel else (_BtnLoc("setting") if "dle_setting" in sel else _BtnLoc("tip")),
            keyboard=NS(press=lambda k: state.__setitem__("tooltip_open", False) if k == "Escape" else None),
            wait_for_timeout=lambda ms: None,
        )
        pavo_runner._configure_pavo_controls(fake_pg, "Account 1")
        self.assertFalse(state["enter_pressed"])
        self.assertEqual("16:9", state["ratio"])
        self.assertEqual("8", state["dur"])
        self.assertEqual("720p", state["res"])
        self.assertEqual(1, state["js_clicks"])

        self.assertEqual(
            "https://pavo.agnes-ai.com/chat?conversationId=abc123",
            pavo_runner._canonical_chat_url("https://pavo.agnes-ai.com/chat?conversationId=abc123&isNewConversation=true"),
        )
        self.assertIsNone(pavo_runner._PAVO_ERR_RE.search("She walked home for her safety while wind blew."))
        self.assertIsNotNone(pavo_runner._PAVO_ERR_RE.search("Content policy violation detected"))

    def test_pavo_defaults_simultaneous_dual_browsers_and_60s_chat_wait(self):
        import inspect
        from studio import cli

        sig = inspect.signature(pavo_runner.run_pavo)
        self.assertEqual(60.0, sig.parameters["submit_gap_seconds"].default)
        self.assertEqual(0.0, sig.parameters["secondary_delay_seconds"].default)

        pargs = cli.parser().parse_args(["pavo"])
        self.assertEqual(60.0, pargs.gap)
        self.assertEqual(0.0, pargs.stagger)
