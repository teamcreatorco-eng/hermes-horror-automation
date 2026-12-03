"""Offline tests for Vibes 4-take contact-sheet review, 429 backoff, Gemini fallback, and Playwright runner."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image
from playwright.sync_api import sync_playwright

from studio import core as c
from runtime import ui_selectors as selectors, vibes_runner, vision_fallback, visual_prompts
from verification.adaptive.fixtures import plan, review


def _png_file(path: Path, color=(20, 40, 60)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 36), color).save(path, format="PNG")
    return path


class VisionBackoffAndContactSheetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_nvidia_429_retries_with_backoff_and_succeeds(self):
        shot = _png_file(self.root / "shot.png")
        r429 = MagicMock(status_code=429, ok=False, headers={"Retry-After": "1"})
        ok_resp = MagicMock(status_code=200, ok=True, headers={})
        ok_resp.json.return_value = {"choices": [{"message": {"content": '{"found": true, "x": 10, "y": 20}'}}]}
        sleeps = []

        with patch("runtime.vision_fallback.credentials", return_value={"NVIDIA_API_KEY": "nvapi-secret"}), \
             patch("requests.post", side_effect=[r429, r429, ok_resp]) as post:
            result = vision_fallback.call_vision_json("Locate button", [shot], sleep_fn=sleeps.append)

        self.assertEqual({"found": True, "x": 10, "y": 20}, result)
        self.assertEqual(3, post.call_count)
        self.assertEqual([1.0, 1.0], sleeps)
        self.assertIn("integrate.api.nvidia.com/v1/chat/completions", post.call_args[0][0])

    def test_nvidia_exhaustion_falls_back_to_gemini_api_key_without_leaking_keys(self):
        shot = _png_file(self.root / "shot.png")
        r429 = MagicMock(status_code=429, ok=False, headers={})
        gem_ok = MagicMock(status_code=200, ok=True, headers={})
        gem_ok.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": '{"selected_take": 2, "takes": {}}'}]}}]
        }

        with patch(
            "runtime.vision_fallback.credentials",
            return_value={"NVIDIA_API_KEY": "nvapi-secret", "GEMINI_API_KEY": "AIza-secret-key"},
        ), patch("requests.post", side_effect=[r429, r429, gem_ok]) as post:
            result = vision_fallback.call_vision_json("Review takes", [shot], max_retries=1, sleep_fn=lambda _: None)

        self.assertEqual(2, result["selected_take"])
        gem_call = post.call_args
        self.assertNotIn("AIza-secret-key", gem_call[0][0])
        self.assertEqual("AIza-secret-key", gem_call.kwargs["headers"]["x-goog-api-key"])

    def test_vision_post_passes_configured_ca_bundle_for_tls_verification(self):
        shot = _png_file(self.root / "shot-tls.png")
        pem = self.root / "custom-ca.pem"
        pem.write_text("-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n", encoding="utf-8")
        ok_resp = MagicMock(status_code=200, ok=True, headers={})
        ok_resp.json.return_value = {"choices": [{"message": {"content": '{"found": true}'}}]}

        with patch.dict("os.environ", {"SSL_CERT_FILE": str(pem)}), \
             patch("runtime.vision_fallback.credentials", return_value={"NVIDIA_API_KEY": "nvapi-secret"}), \
             patch("requests.post", return_value=ok_resp) as post:
            vision_fallback.call_vision_json("Check", [shot])

        self.assertEqual(str(pem), post.call_args.kwargs["verify"])

    def test_contact_sheet_and_single_pass_four_take_review(self):
        frames = [_png_file(self.root / f"f{i}.png", (i * 40, 20, 30)) for i in range(3)]
        sheets = {
            1: vision_fallback.build_take_contact_sheet(1, frames, self.root / "s1.jpg"),
            2: vision_fallback.build_take_contact_sheet(2, frames, self.root / "s2.jpg"),
            3: vision_fallback.build_take_contact_sheet(3, frames, self.root / "s3.jpg"),
        }
        self.assertTrue(sheets[1].is_file())
        calls = []

        def fake_vision(prompt, images):
            calls.append(len(images))
            return {
                "takes": {
                    str(k): {
                        "verdict": "pass" if k == 2 else "reject",
                        "start": "Hand above desk",
                        "middle": "Reaches key",
                        "end": "Key held cleanly",
                        "motion": "Smooth motion",
                        "speech": "Mouths closed",
                        "continuity": "Matches plate",
                    }
                    for k in (1, 2, 3)
                },
                "selected_take": 2,
            }

        verdict = vision_fallback.review_vibes_takes(
            {"opening": "Hand empty", "action": "Grabs key", "camera": "Locked", "ending": "Holds key"},
            sheets,
            unavailable_takes={4: "Unable to play media"},
            vision_fn=fake_vision,
        )
        self.assertEqual([3], calls)  # Single pass across playable contact sheets.
        self.assertEqual(2, verdict["selected_take"])
        self.assertEqual("reject", verdict["takes"]["4"]["verdict"])
        self.assertIn("Unable to play media", verdict["takes"]["4"]["start"])

    def test_nvidia_length_none_and_truncated_json_retries_with_higher_max_tokens(self):
        shot = _png_file(self.root / "shot-trunc.png")
        r_none = MagicMock(status_code=200, ok=True, headers={})
        r_none.json.return_value = {"choices": [{"finish_reason": "length", "message": {"content": None}}]}
        r_trunc = MagicMock(status_code=200, ok=True, headers={})
        r_trunc.json.return_value = {"choices": [{"finish_reason": "length", "message": {"content": '{"takes":{"1":{"verdict":'}}]}
        r_ok = MagicMock(status_code=200, ok=True, headers={})
        r_ok.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": '{"found": true, "selected_take": 2}'}}]}

        budgets = []

        def fake_post(*args, **kwargs):
            budgets.append(kwargs["json"]["max_tokens"])
            return [r_none, r_trunc, r_ok][len(budgets) - 1]

        with patch("runtime.vision_fallback.credentials", return_value={"NVIDIA_API_KEY": "nvapi-secret"}), \
             patch("requests.post", side_effect=fake_post):
            result = vision_fallback.call_vision_json("Review takes", [shot], sleep_fn=lambda _: None)

        self.assertEqual([4096, 8192, 8192], budgets)
        self.assertEqual({"found": True, "selected_take": 2}, result)

    def test_nvidia_vision_retries_transient_request_timeout(self):
        import requests

        shot = _png_file(self.root / "shot-timeout.png")
        r_ok = MagicMock(status_code=200, ok=True, headers={})
        r_ok.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": '{"selected_take": 1}'}}]}
        calls = 0

        def fake_post(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise requests.exceptions.ReadTimeout("HTTPSConnectionPool timed out")
            return r_ok

        with patch("runtime.vision_fallback.credentials", return_value={"NVIDIA_API_KEY": "nvapi-secret"}), \
             patch("requests.post", side_effect=fake_post):
            result = vision_fallback.call_vision_json("Review takes", [shot], sleep_fn=lambda _: None)

        self.assertEqual(2, calls)
        self.assertEqual({"selected_take": 1}, result)

    def test_extract_json_object_skips_prose_braces(self):
        raw = 'Notes: {take 1 ok}\n```json\n{"takes": {"1": {"verdict": "pass"}}, "selected_take": 1}\n```'
        parsed = vision_fallback._extract_json_object(raw)
        self.assertEqual(1, parsed["selected_take"])
        raw2 = 'Checking {x} first {"found": true, "x": 10, "y": 20} trailing note {bad'
        self.assertEqual({"found": True, "x": 10, "y": 20}, vision_fallback._extract_json_object(raw2))

    def test_extract_json_object_tolerates_trailing_commas_and_unescaped_newlines(self):
        raw = '{"takes": {"1": {"verdict": "pass", "motion": "line1\nline2",},}, "selected_take": 1,}'
        parsed = vision_fallback._extract_json_object(raw)
        self.assertEqual(1, parsed["selected_take"])
        self.assertEqual("pass", parsed["takes"]["1"]["verdict"])

    def test_nvidia_vision_retries_prose_only_response_with_strict_json_reminder(self):
        shot = _png_file(self.root / "shot-prose.png")
        r_prose = MagicMock(status_code=200, ok=True, headers={})
        r_prose.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": "I cannot decide right now."}}]}
        r_ok = MagicMock(status_code=200, ok=True, headers={})
        r_ok.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": '{"selected_take": 1}'}}]}
        prompts_sent = []

        def fake_post(*args, **kwargs):
            prompts_sent.append(kwargs["json"]["messages"][0]["content"][0]["text"])
            return [r_prose, r_ok][len(prompts_sent) - 1]

        with patch("runtime.vision_fallback.credentials", return_value={"NVIDIA_API_KEY": "nvapi-secret"}), \
             patch("requests.post", side_effect=fake_post):
            result = vision_fallback.call_vision_json("Review takes", [shot], sleep_fn=lambda _: None)

        self.assertEqual({"selected_take": 1}, result)
        self.assertEqual(2, len(prompts_sent))
        self.assertIn("strict JSON object", prompts_sent[1])


class VibesRunnerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for attr, val in (("ROOT", self.root), ("LOCAL", self.root / ".local"), ("PROJECTS", self.root / "projects")):
            p = patch.object(c, attr, val)
            p.start()
            self.addCleanup(p.stop)
        self.proj = self.root / "projects/story/plan.json"
        self.proj.parent.mkdir(parents=True)
        self.plan_data = plan()
        self.state = {}
        c.accept_plan(self.plan_data, self.state, "option-a")
        c.save(self.proj, self.plan_data)
        c.save(self.proj.with_name("state.json"), self.state)
        c.save(self.proj.with_name("semantic-review.json"), review(self.plan_data))
        visual_prompts.compile_plan(self.proj)
        compiled = c.read(self.proj.with_name("visual-prompts.json"))

        # Register Flow opening + references and mark Telegram gallery Continue.
        for key in ("CHAR-01-MEERA", "BG-01-ROOM", "opening-001", "opening-002"):
            img = _png_file(self.proj.parent / f"{key}.png")
            item = c.import_file(self.proj, img, "assets", key)
            item.update(
                plan_sha256=c.plan_hash(self.plan_data),
                provider_asset_id=f"media-{key}",
                provenance={
                    "status": "verified-original",
                    "sha256": item["sha256"],
                    "provider_project_id": "p1",
                    "provider_media_id": f"media-{key}",
                    "submission_receipt": f"job-{key}",
                    "prompt_sha256": c.plan_hash(compiled["images"][key]),
                    "dependencies": (
                        {r: self.state["assets"][r]["sha256"] for r in compiled["images"][key]["references"]}
                        if compiled["images"][key].get("references")
                        else {}
                    ),
                },
            )
            self.state.setdefault("assets", {})[key] = item
        self.state["gallery"] = {"id": "gal-1", "status": "continued"}
        c.update(self.proj, self.state)

    def test_vibes_requires_gallery_continue_first(self):
        self.state["gallery"]["status"] = "awaiting_decision"
        c.update(self.proj, self.state)
        with self.assertRaisesRegex(ValueError, "gallery Continue"):
            vibes_runner.run_vibes(self.proj)

    def test_vibes_720p_start_frame_upload_four_takes_and_single_pass_winner_download(self):
        # Build one tiny real MP4 fixture using ffmpeg so c.media() succeeds without mocking!
        mp4 = self.root / "sample.mp4"
        c.execute(
            [
                c.binary("ffmpeg"),
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=1280x720:d=0.4:r=24",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(mp4),
            ]
        )
        mp4_bytes = mp4.read_bytes()
        generates = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/":
                    html = """<!doctype html><html><body>
                    <button onclick="location.href='/projects/vp-1'">Create new</button>
                    </body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path == "/projects/vp-1":
                    html = """<!doctype html><html><body>
                    <button onclick="document.getElementById('adv').style.display='block'">Advanced</button>
                    <div id="adv" style="display:none"><div role="option" onclick="window.res='720p'">720p</div></div>
                    <button onclick="document.getElementById('sf').style.display='block'">Start, end frame</button>
                    <div id="sf" style="display:none">
                        <button onclick="document.getElementById('up').style.display='block'">Add start frame</button>
                        <div id="up" style="display:none">
                            <button>Upload</button>
                            <input type="file" onchange="document.getElementById('addv').style.display='inline-block'" />
                            <button id="addv" style="display:none" onclick="window.startSet=true">Add to video</button>
                        </div>
                    </div>
                    <textarea placeholder="Describe a video..."></textarea>
                    <button onclick="gen()">Generate</button>
                    <div id="takes"></div>
                    <script>
                    function gen() {
                        fetch('/api/gen', {method:'POST'});
                        const t = document.getElementById('takes');
                        for (let i = 0; i < 4; i++) {
                            const a = document.createElement('a');
                            a.href = '/content/batch-1-content-' + i;
                            a.textContent = 'Take ' + i;
                            t.appendChild(a);
                        }
                    }
                    </script></body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/content/batch-1-content-"):
                    idx = self.path.rsplit("-", 1)[-1]
                    if idx == "2":
                        html = "<!doctype html><html><body><p>Unable to play media</p></body></html>"
                    else:
                        html = f"""<!doctype html><html><body>
                        <video src="/media.mp4" controls preload="metadata"></video>
                        <a download="take-{idx}.mp4" href="/media.mp4?dl=1">Download</a>
                        </body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/media.mp4"):
                    headers = {"Content-Disposition": 'attachment; filename="take.mp4"'} if "dl=1" in self.path else {}
                    self._send(200, "video/mp4", mp4_bytes, headers)
                else:
                    self._send(404, "text/plain", b"404")

            def do_POST(self):
                if self.path == "/api/gen":
                    generates.append(1)
                self._send(200, "application/json", b'{"ok":true}')

            def _send(self, code, mime, data, headers=None):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{server.server_port}/"

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.root / "dl")
                finally:
                    context.close()
                    browser.close()

        vlm_calls = []

        def fake_vlm(prompt, images):
            vlm_calls.append(len(images))
            return {
                "takes": {
                    str(k): {
                        "verdict": "pass" if k == 2 else "reject",
                        "start": "Matches opening",
                        "middle": "Hand grasps key",
                        "end": "Key raised",
                        "motion": "Smooth",
                        "speech": "Mouth closed",
                        "continuity": "Preserved",
                    }
                    for k in (1, 2, 4)
                },
                "selected_take": 2,
            }

        # Test with scene 1 pending and scene 2 already selected so 1 batch runs end-to-end,
        # and also verify replacement batch budget enforcement separately.
        self.state["selections"] = {"2": {"plan_sha256": c.plan_hash(self.plan_data), "file": "videos/scene2.mp4"}}
        c.update(self.proj, self.state)

        with patch.object(selectors, "VIBES_URL", base_url), \
             patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.open_session", fake_open_session):
            res = vibes_runner.run_vibes(self.proj, vision_fn=fake_vlm)

        self.assertEqual(1, len(generates))
        self.assertEqual([3], vlm_calls)  # Takes 1, 2, 4 played; Take 3 had Unable to play media.
        self.assertEqual(2, res["selected_scenes"])
        saved_state = c.read(self.proj.with_name("state.json"))
        self.assertEqual(2, saved_state["selections"]["1"]["take"])
        self.assertTrue((self.proj.parent / saved_state["selections"]["1"]["file"]).is_file())

    def test_vibes_stops_honestly_when_replacement_budget_exhausted(self):
        fake_batch = {"id": "b1", "phase": "generated", "take_urls": [f"https://vibes.ai/content/c-{i}" for i in range(4)]}
        fake_review = {
            "takes": {
                str(i): {
                    "verdict": "reject",
                    "start": "Broken",
                    "middle": "Frozen",
                    "end": "Wrong",
                    "motion": "Frozen",
                    "speech": "N/A",
                    "continuity": "Broken",
                }
                for i in (1, 2, 3, 4)
            },
            "selected_take": None,
        }
        fake_ctx = MagicMock()
        fake_ctx.pages = [MagicMock(url="https://vibes.ai/projects/vp-1")]

        @contextmanager
        def fake_open(*args, **kwargs):
            yield fake_ctx, self.root / "dl"

        with patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.credentials", return_value={"MAX_REPLACEMENT_BATCHES": "0"}), \
             patch("runtime.vibes_runner.open_session", fake_open), \
             patch("runtime.vibes_runner._ensure_vibes_project", return_value={"vibes_project_url": "https://vibes.ai/projects/vp-1"}), \
             patch("runtime.vibes_runner._configure_and_submit_batch", return_value=fake_batch), \
             patch("runtime.vibes_runner._capture_take_contact_sheets", return_value=({}, {})), \
             patch("runtime.vision_fallback.review_vibes_takes", return_value=fake_review):
            with self.assertRaisesRegex(RuntimeError, "0 replacement batch"):
                vibes_runner.run_vibes(self.proj)

    def test_vibes_dismisses_backdrop_handles_nested_upload_modal_and_aria_generate(self):
        mp4 = self.root / "sample-live-dom.mp4"
        c.execute(
            [
                c.binary("ffmpeg"),
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=1280x720:d=0.4:r=24",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(mp4),
            ]
        )
        mp4_bytes = mp4.read_bytes()
        png_bytes = (self.proj.parent / "opening-001.png").read_bytes()
        opening_name = c.checked_file(self.proj, self.state["assets"]["opening-001"]).name
        events = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/projects/vp-live":
                    html = f"""<!doctype html><html><body>
                    <button onclick="document.getElementById('adv').style.display='block'">Advanced</button>
                    <div id="adv" style="display:none">
                        <div role="option" onclick="document.getElementById('bd').style.display='block'">720p</div>
                    </div>
                    <div id="bd" style="display:none; position: fixed; inset: 0px; z-index: 36; pointer-events: auto;"
                         onclick="this.style.display='none'"></div>
                    <button onclick="fetch('/api/wrong_tab', {{method:'POST'}})">Generate</button>
                    <button onclick="fetch('/api/wrong_bg_upload', {{method:'POST'}})">Upload media</button>
                    <button onclick="document.getElementById('sfmenu').style.display='block'">Start, end frame</button>
                    <div id="sfmenu" style="display:none">
                        <button onclick="document.getElementById('picker').style.display='block'">Add start frame</button>
                    </div>
                    <div id="picker" role="dialog" style="display:none; position:fixed; inset:40px; z-index:40; background:#fff">
                        <span>Select start frame</span>
                        <button onclick="document.getElementById('updlg').style.display='block'">Upload</button>
                        <div id="thumbs"></div>
                        <button id="addv" disabled onclick="document.getElementById('picker').style.display='none'">Add to video</button>
                    </div>
                    <div id="updlg" role="dialog" style="display:none; position:fixed; inset:80px; z-index:50; background:#eee">
                        <span>Upload images</span>
                        <input type="file" onchange="document.getElementById('confirm_up').disabled=false" />
                        <button id="confirm_up" disabled onclick="finishUpload()">Upload</button>
                    </div>
                    <textarea placeholder="Describe a video..."></textarea>
                    <button aria-label="Generate" onclick="gen()"></button>
                    <div id="takes"></div>
                    <script>
                    function finishUpload() {{
                        document.getElementById('updlg').style.display = 'none';
                        const img = document.createElement('img');
                        img.src = '/thumb.png';
                        img.alt = {json.dumps(opening_name)};
                        img.width = 120;
                        img.height = 180;
                        img.onclick = () => {{ document.getElementById('addv').disabled = false; }};
                        document.getElementById('thumbs').appendChild(img);
                    }}
                    function gen() {{
                        fetch('/api/gen_live', {{method:'POST'}});
                        const t = document.getElementById('takes');
                        for (let i = 0; i < 4; i++) {{
                            const a = document.createElement('a');
                            a.href = '/content/batch-live-content-' + i;
                            a.textContent = 'Take ' + i;
                            t.appendChild(a);
                        }}
                    }}
                    </script></body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path == "/thumb.png":
                    self._send(200, "image/png", png_bytes)
                elif self.path.startswith("/content/batch-live-content-"):
                    idx = self.path.rsplit("-", 1)[-1]
                    html = f"""<!doctype html><html><body>
                    <video src="/media.mp4" controls preload="metadata"></video>
                    <a download="take-{idx}.mp4" href="/media.mp4?dl=1">Download</a>
                    </body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/media.mp4"):
                    headers = {"Content-Disposition": 'attachment; filename="take.mp4"'} if "dl=1" in self.path else {}
                    self._send(200, "video/mp4", mp4_bytes, headers)
                else:
                    self._send(404, "text/plain", b"404")

            def do_POST(self):
                events.append(self.path)
                self._send(200, "application/json", b'{"ok":true}')

            def _send(self, code, mime, data, headers=None):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        live_url = f"http://127.0.0.1:{server.server_port}/projects/vp-live"

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.root / "dl")
                finally:
                    context.close()
                    browser.close()

        def fake_vlm(prompt, images):
            return {
                "takes": {
                    str(k): {
                        "verdict": "pass" if k == 1 else "reject",
                        "start": "Ok",
                        "middle": "Ok",
                        "end": "Ok",
                        "motion": "Smooth",
                        "speech": "Closed",
                        "continuity": "Preserved",
                    }
                    for k in (1, 2, 3, 4)
                },
                "selected_take": 1,
            }

        self.state["selections"] = {"2": {"plan_sha256": c.plan_hash(self.plan_data), "file": "videos/scene2.mp4"}}
        c.update(self.proj, self.state)
        c.save(self.proj.with_name("browser-context.json"), {"vibes_project_url": live_url, "vibes_project_id": "vp-live"})

        with patch.object(selectors, "VIBES_URL", live_url), \
             patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.open_session", fake_open_session):
            res = vibes_runner.run_vibes(self.proj, vision_fn=fake_vlm)

        self.assertEqual(["/api/gen_live"], events)
        self.assertEqual(2, res["selected_scenes"])

    def test_vibes_modern_dom_cards_partial_3_of_4_at_window_and_ready_check(self):
        mp4 = self.root / "sample-partial.mp4"
        c.execute(
            [
                c.binary("ffmpeg"),
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=1280x720:d=0.4:r=24",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(mp4),
            ]
        )
        mp4_bytes = mp4.read_bytes()
        compiled = c.read(self.proj.with_name("visual-prompts.json"))
        prompt1 = compiled["motions"]["1"]["prompt"]
        generates = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/projects/vp-mod":
                    cards = ""
                    if generates:
                        # 3 cards have loaded <video>; 4th card stays loading/blurred with NO <video src>.
                        for i in (0, 1, 2):
                            cards += (
                                f'<div role="button" data-analytics-media-id="batch-mod-1-content-{i}">'
                                f'<video src="/media.mp4"></video><span>{prompt1[:40]}</span></div>'
                            )
                        cards += (
                            '<div role="button" data-analytics-media-id="batch-mod-1-content-3">'
                            '<img src="/still.png" /><span>Loading...</span></div>'
                        )
                    html = f"""<!doctype html><html><body>
                    <button onclick="document.getElementById('adv').style.display='block'">Advanced</button>
                    <div id="adv" style="display:none"><div role="option">720p</div></div>
                    <button onclick="document.getElementById('sf').style.display='block'">Start, end frame</button>
                    <div id="sf" style="display:none">
                        <button onclick="document.getElementById('up').style.display='block'">Add start frame</button>
                        <div id="up" role="dialog" style="display:none">
                            <span>Select start frame</span>
                            <button>Upload</button>
                            <input type="file" onchange="document.getElementById('addv').disabled=false" />
                            <button id="addv" disabled>Add to video</button>
                        </div>
                    </div>
                    <textarea placeholder="Describe a video..."></textarea>
                    <button aria-label="Generate" onclick="fetch('/api/gen', {{method:'POST'}});"></button>
                    <div id="grid">{cards}</div>
                    </body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/api/projects/vp-mod/batches"):
                    batches = []
                    if generates:
                        batches.append(
                            {
                                "id": "batch-mod-1",
                                "type": "videos",
                                "prompt": prompt1,
                                "isComplete": False,
                                "needsPolling": True,
                                "content": [
                                    {"contentItemId": f"batch-mod-1-content-{i}", "orderIndex": i, "videoUrl": "/media.mp4", "isLoading": False, "error": None}
                                    for i in (0, 1, 2)
                                ]
                                + [{"contentItemId": "batch-mod-1-content-3", "orderIndex": 3, "videoUrl": None, "isLoading": True, "error": None}],
                            }
                        )
                    self._send(200, "application/json", json.dumps({"batches": batches}).encode())
                elif self.path.startswith("/projects/vp-mod/content/batch-mod-1-content-"):
                    idx = self.path.rsplit("-", 1)[-1]
                    html = f"""<!doctype html><html><body>
                    <video src="/media.mp4" controls preload="metadata"></video>
                    <button aria-label="Download" onclick="location.href='/media.mp4?dl={idx}'"></button>
                    </body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/media.mp4"):
                    headers = {"Content-Disposition": 'attachment; filename="take.mp4"'} if "dl=" in self.path else {}
                    self._send(200, "video/mp4", mp4_bytes, headers)
                else:
                    self._send(404, "text/plain", b"404")

            def do_POST(self):
                if self.path == "/api/gen":
                    generates.append(1)
                self._send(200, "application/json", b'{"ok":true}')

            def _send(self, code, mime, data, headers=None):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        live_url = f"http://127.0.0.1:{server.server_port}/projects/vp-mod"

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.root / "dl")
                finally:
                    context.close()
                    browser.close()

        vlm_calls = []

        def fake_vlm(prompt, images):
            vlm_calls.append(len(images))
            return {
                "takes": {
                    str(k): {
                        "verdict": "pass" if k == 3 else "reject",
                        "start": "Ok",
                        "middle": "Ok",
                        "end": "Ok",
                        "motion": "Smooth",
                        "speech": "Closed",
                        "continuity": "Preserved",
                    }
                    for k in (1, 2, 3)
                },
                "selected_take": 3,
            }

        self.state["selections"] = {"2": {"plan_sha256": c.plan_hash(self.plan_data), "file": "videos/scene2.mp4"}}
        c.update(self.proj, self.state)
        c.save(self.proj.with_name("browser-context.json"), {"vibes_project_url": live_url, "vibes_project_id": "vp-mod"})

        with patch.object(selectors, "VIBES_URL", live_url), \
             patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.open_session", fake_open_session):
            res = vibes_runner.run_vibes(self.proj, vision_fn=fake_vlm, timeout_seconds=1, poll_seconds=0.1)

        self.assertEqual([3], vlm_calls)  # Only 3 completed takes reviewed after window elapsed.
        self.assertEqual(2, res["selected_scenes"])
        saved_state = c.read(self.proj.with_name("state.json"))
        sel1 = saved_state["selections"]["1"]
        self.assertEqual(3, sel1["take"])
        reviews1 = saved_state["reviews"]["1"][sel1["batch"]]
        self.assertEqual("reject", reviews1["4"]["verdict"])
        self.assertEqual("", reviews1["4"]["url"])
        inputs1 = c.input_fingerprint(self.proj, self.plan_data, saved_state, 1)
        urls = c.validate_vibes_batch_reviews("1", reviews1, c.plan_hash(self.plan_data), inputs1)
        self.assertEqual(3, len(urls))

    def test_vibes_pipelined_multi_scene_spacing_and_api_batch_binding(self):
        import time as _time

        mp4 = self.root / "sample-pipe.mp4"
        c.execute(
            [
                c.binary("ffmpeg"),
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=1280x720:d=0.4:r=24",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(mp4),
            ]
        )
        mp4_bytes = mp4.read_bytes()
        submissions = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/projects/vp-pipe":
                    html = """<!doctype html><html><body>
                    <button onclick="document.getElementById('adv').style.display='block'">Advanced</button>
                    <div id="adv" style="display:none"><div role="option">720p</div></div>
                    <button onclick="const s=document.getElementById('sf'); s.style.display=s.style.display==='none'?'block':'none'">Start, end frame</button>
                    <div id="sf" style="display:none">
                        <button id="addsf" onclick="document.getElementById('up').style.display='block'">Add start frame</button>
                        <button id="remsf" style="display:none" aria-label="Remove start frame" onclick="clearStart()">x</button>
                        <button>Add end frame</button>
                        <div id="up" role="dialog" style="display:none">
                            <span>Select start frame</span>
                            <button>Upload</button>
                            <input type="file" onchange="document.getElementById('addv').disabled=false" />
                            <button id="addv" disabled onclick="attachStart()">Add to video</button>
                        </div>
                    </div>
                    <textarea placeholder="Describe a video..."></textarea>
                    <button aria-label="Generate" onclick="sub()"></button>
                    <script>
                    window.hasStartFrame = false;
                    function attachStart() {
                        window.hasStartFrame = true;
                        document.getElementById('up').style.display = 'none';
                        document.getElementById('addsf').style.display = 'none';
                        document.getElementById('remsf').style.display = 'inline-block';
                        document.getElementById('addv').disabled = true;
                    }
                    function clearStart() {
                        window.hasStartFrame = false;
                        document.getElementById('remsf').style.display = 'none';
                        document.getElementById('addsf').style.display = 'inline-block';
                    }
                    function sub() {
                        if (!window.hasStartFrame) return;
                        const txt = document.querySelector('textarea').value;
                        fetch('/api/gen', {method:'POST', body: JSON.stringify({prompt: txt})});
                        document.querySelector('textarea').value = '';
                        // Keep sf open & Start frame attached across submissions to match live Vibes UI!
                    }
                    </script></body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/api/projects/vp-pipe/batches"):
                    now = _time.monotonic()
                    batches = []
                    for idx, sub in enumerate(submissions, 1):
                        elapsed = now - sub["at"]
                        # Delay takes until 3.5s after submit so both scenes submit concurrently before takes finish.
                        ready_cnt = 0 if elapsed < 3.5 else (4 if idx == 1 else 3)
                        content = []
                        for ci in range(4):
                            is_ready = ci < ready_cnt
                            content.append(
                                {
                                    "contentItemId": f"b-pipe-{idx}-content-{ci}",
                                    "orderIndex": ci,
                                    "videoUrl": "/media.mp4" if is_ready else None,
                                    "isLoading": not is_ready,
                                    "error": None,
                                }
                            )
                        batches.append(
                            {
                                "id": f"b-pipe-{idx}",
                                "type": "videos",
                                "prompt": sub["prompt"],
                                "isComplete": ready_cnt == 4,
                                "needsPolling": ready_cnt < 4,
                                "content": content,
                            }
                        )
                    self._send(200, "application/json", json.dumps({"batches": batches}).encode())
                elif self.path.startswith("/projects/vp-pipe/content/b-pipe-"):
                    html = """<!doctype html><html><body>
                    <video src="/media.mp4" controls preload="metadata"></video>
                    <button aria-label="Download" onclick="location.href='/media.mp4?dl=1'"></button>
                    </body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/media.mp4"):
                    headers = {"Content-Disposition": 'attachment; filename="take.mp4"'} if "dl=1" in self.path else {}
                    self._send(200, "video/mp4", mp4_bytes, headers)
                else:
                    self._send(404, "text/plain", b"404")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length else "{}"
                if self.path == "/api/gen":
                    prompt_val = json.loads(raw).get("prompt", "")
                    submissions.append({"prompt": prompt_val, "at": _time.monotonic()})
                self._send(200, "application/json", b'{"ok":true}')

            def _send(self, code, mime, data, headers=None):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        live_url = f"http://127.0.0.1:{server.server_port}/projects/vp-pipe"

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.root / "dl")
                finally:
                    context.close()
                    browser.close()

        def fake_vlm(prompt, images):
            return {
                "takes": {
                    str(k): {
                        "verdict": "pass" if k == 1 else "reject",
                        "start": "Ok",
                        "middle": "Ok",
                        "end": "Ok",
                        "motion": "Smooth",
                        "speech": "Closed",
                        "continuity": "Preserved",
                    }
                    for k in range(1, len(images) + 1)
                },
                "selected_take": 1,
            }

        c.save(self.proj.with_name("browser-context.json"), {"vibes_project_url": live_url, "vibes_project_id": "vp-pipe"})
        with patch.object(selectors, "VIBES_URL", live_url), \
             patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.open_session", fake_open_session):
            res = vibes_runner.run_vibes(
                self.proj,
                vision_fn=fake_vlm,
                timeout_seconds=4.5,
                submit_gap_seconds=0.3,
                max_in_flight=4,
                poll_seconds=0.1,
            )

        self.assertEqual(2, res["selected_scenes"])
        self.assertEqual(2, len(submissions))
        gap = submissions[1]["at"] - submissions[0]["at"]
        self.assertGreaterEqual(gap, 0.25)
        self.assertLess(gap, 3.5)  # Scene 2 submitted while Scene 1 was still in-flight (not serialized!)
        saved_state = c.read(self.proj.with_name("state.json"))
        self.assertEqual("b-pipe-1", saved_state["vibes_batches"]["1"]["batches"][saved_state["vibes_batches"]["1"]["active_batch_id"]]["provider_batch_id"])
        self.assertEqual("b-pipe-2", saved_state["vibes_batches"]["2"]["batches"][saved_state["vibes_batches"]["2"]["active_batch_id"]]["provider_batch_id"])
        self.assertTrue((self.proj.parent / saved_state["selections"]["1"]["file"]).is_file())
        self.assertTrue((self.proj.parent / saved_state["selections"]["2"]["file"]).is_file())

    def test_vibes_thumbnail_selection_skips_stale_thumbnails(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.set_content(
                    """<div role="dialog">
                        <img alt="2D prompt..." src="http://x/vid1.png" onclick="window.picked='vid1'">
                        <img alt="opening-001.png" src="http://x/open1.png" onclick="window.picked='open1'">
                        <img alt="opening-002.png" src="http://x/open2.png" onclick="window.picked='open2'">
                    </div>"""
                )
                dlg = page.locator("[role='dialog']").first
                ok = vibes_runner._select_uploaded_frame_thumbnail(
                    dlg,
                    "opening-002.png",
                    before_srcs={"http://x/vid1.png", "http://x/open1.png"},
                    allow_fallback=True,
                )
                self.assertTrue(ok)
                self.assertEqual("open2", page.evaluate("() => window.picked"))

                # If opening-003 has not appeared yet, fallback must NOT pick vid1 or open1.
                page.evaluate("() => { window.picked = null; }")
                not_yet = vibes_runner._select_uploaded_frame_thumbnail(
                    dlg,
                    "opening-003.png",
                    before_srcs={"http://x/vid1.png", "http://x/open1.png", "http://x/open2.png"},
                    allow_fallback=True,
                )
                self.assertFalse(not_yet)
                self.assertIsNone(page.evaluate("() => window.picked"))

                # Even if before_srcs missed a lazy-loaded video prompt or another opening-* image, fallback must reject them.
                page.evaluate("() => { window.picked = null; }")
                blocked = vibes_runner._select_uploaded_frame_thumbnail(
                    dlg,
                    "opening-003.png",
                    before_srcs=set(),
                    allow_fallback=True,
                )
                self.assertFalse(blocked)
                self.assertIsNone(page.evaluate("() => window.picked"))
            finally:
                context.close()
                browser.close()

    def test_vibes_attach_frame_waits_for_async_picker_and_verifies_preview(self):
        png_path = self.proj.parent / "opening-005-abc123def456.png"
        png_path.write_bytes((self.proj.parent / "opening-001.png").read_bytes())

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/projects/vp-async":
                    html = """<!doctype html><html><body>
                    <button onclick="document.getElementById('sf').style.display='block'">Start, end frame</button>
                    <div id="sf" style="display:none"><button onclick="openPicker()">Add start frame</button></div>
                    <div id="picker" role="dialog" style="display:none">
                        <span>Select media</span>
                        <button>This project</button>
                        <button onclick="document.getElementById('updlg').style.display='block'">Upload</button>
                        <div id="thumbs"></div>
                        <button id="addv" disabled onclick="applyChoice()">Add to video</button>
                    </div>
                    <div id="updlg" role="dialog" style="display:none">
                        <span>Upload images</span>
                        <input type="file" onchange="document.getElementById('cf').disabled=false" />
                        <button id="cf" disabled onclick="finishUpload()">Upload</button>
                    </div>
                    <div id="grid"><div role="button" data-analytics-media-id="b0-content-0"><video src="/v.mp4"></video></div></div>
                    <script>
                    window.chosen = null;
                    function openPicker() {
                        document.getElementById('picker').style.display = 'block';
                        setTimeout(() => {
                            const t = document.getElementById('thumbs');
                            t.innerHTML = '<img alt="2D prompt..." src="/_next/image?url=https%3A%2F%2Fcdn%2Fvid.jpg&w=384" onclick="pick(this)">'
                                + '<img alt="opening-001-old.png" src="/_next/image?url=https%3A%2F%2Fcdn%2Fopen1.png&w=384" onclick="pick(this)">';
                        }, 250);
                    }
                    function pick(el) {
                        window.chosen = { alt: el.alt, src: el.getAttribute('src') };
                        document.getElementById('addv').disabled = false;
                    }
                    function finishUpload() {
                        document.getElementById('updlg').style.display = 'none';
                        setTimeout(() => {
                            const img = document.createElement('img');
                            img.alt = 'opening-005-abc123def456.png';
                            img.src = '/_next/image?url=https%3A%2F%2Fcdn%2Fopen5.png&w=384';
                            img.onclick = function() { pick(img); };
                            document.getElementById('thumbs').prepend(img);
                        }, 300);
                    }
                    function applyChoice() {
                        document.getElementById('picker').style.display = 'none';
                        const prev = document.createElement('img');
                        prev.alt = window.forceWrongPreview ? 'Start frame' : 'Start frame';
                        prev.src = window.forceWrongPreview
                            ? 'https://vibes.ai/_next/image?url=https%3A%2F%2Fcdn%2Fopen1.png&w=256'
                            : 'https://vibes.ai/_next/image?url=https%3A%2F%2Fcdn%2Fopen5.png&w=256';
                        document.body.appendChild(prev);
                    }
                    </script></body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/api/projects/vp-async/batches"):
                    self._send(
                        200,
                        "application/json",
                        json.dumps(
                            {
                                "batches": [
                                    {
                                        "id": "b0",
                                        "type": "videos",
                                        "content": [{"contentItemId": "b0-content-0", "videoUrl": "/v.mp4", "isLoading": False}],
                                    }
                                ]
                            }
                        ).encode(),
                    )
                else:
                    self._send(200, "text/plain", b"ok")

            def _send(self, code, mime, data):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        live_url = f"http://127.0.0.1:{server.server_port}/projects/vp-async"

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.goto(live_url, wait_until="domcontentloaded")
                vibes_runner._attach_vibes_frame(
                    page,
                    "Add start frame",
                    selectors.VIBES["add_start_frame"],
                    png_path,
                    remove_selectors=selectors.VIBES["remove_start_frame"],
                    project_id="vp-async",
                )
                self.assertEqual("opening-005-abc123def456.png", page.evaluate("() => window.chosen.alt"))

                page.goto(live_url, wait_until="domcontentloaded")
                page.evaluate("() => { window.forceWrongPreview = true; }")
                with self.assertRaisesRegex(RuntimeError, "does not match uploaded opening-005-abc123def456.png"):
                    vibes_runner._attach_vibes_frame(
                        page,
                        "Add start frame",
                        selectors.VIBES["add_start_frame"],
                        png_path,
                        remove_selectors=selectors.VIBES["remove_start_frame"],
                        project_id="vp-async",
                    )
            finally:
                context.close()
                browser.close()

    def test_vibes_api_batch_level_error_completes_fast_and_surfaces_provider_error(self):
        compiled = c.read(self.proj.with_name("visual-prompts.json"))
        prompt1 = compiled["motions"]["1"]["prompt"]
        api_batch = {
            "id": "b-err-1",
            "type": "videos",
            "prompt": prompt1,
            "isComplete": True,
            "needsPolling": False,
            "hasError": True,
            "error": "Something went wrong. Try again.",
            "content": [
                {"contentItemId": f"b-err-1-content-{i}", "orderIndex": i, "videoUrl": None, "isLoading": True, "error": None}
                for i in range(4)
            ],
        }
        ready_urls, errored_count, is_complete = vibes_runner._extract_api_ready_urls(api_batch, "https://vibes.ai/projects/vp-1")
        self.assertEqual([], ready_urls)
        self.assertEqual(4, errored_count)
        self.assertTrue(is_complete)

        self.state["selections"] = {"2": {"plan_sha256": c.plan_hash(self.plan_data), "file": "videos/scene2.mp4"}}
        self.state["vibes_batches"] = {
            "1": {
                "active_batch_id": "batch-001-err",
                "batches": {
                    "batch-001-err": {
                        "id": "batch-001-err",
                        "phase": "submitted",
                        "provider_batch_id": "b-err-1",
                        "take_urls": [],
                        "baseline_urls": [],
                        "baseline_batch_ids": [],
                        "started_at": "2026-12-02T10:33:44+00:00",
                    }
                },
            }
        }
        c.update(self.proj, self.state)

        fake_page = MagicMock(url="https://vibes.ai/projects/vp-1")
        fake_page.is_closed.return_value = False
        fake_ctx = MagicMock()
        fake_ctx.pages = [fake_page]

        @contextmanager
        def fake_open(*args, **kwargs):
            yield fake_ctx, self.root / "dl"

        with patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.credentials", return_value={"MAX_REPLACEMENT_BATCHES": "0"}), \
             patch("runtime.vibes_runner.open_session", fake_open), \
             patch("runtime.vibes_runner._ensure_vibes_project", return_value={"vibes_project_url": "https://vibes.ai/projects/vp-1", "vibes_project_id": "vp-1"}), \
             patch("runtime.vibes_runner._fetch_project_batches", return_value=[api_batch]), \
             patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, r"Something went wrong\. Try again\."):
                vibes_runner.run_vibes(self.proj, max_in_flight=1, timeout_seconds=300)

        saved_state = c.read(self.proj.with_name("state.json"))
        reviews = saved_state["reviews"]["1"]["batch-001-err"]
        self.assertEqual("Vibes error: Something went wrong. Try again.", reviews["1"]["observations"]["start"])

    def test_vibes_legacy_generated_empty_backfills_provider_error_and_sanitizes_retry_prompt(self):
        api_batch = {
            "id": "b-mod-legacy",
            "type": "videos",
            "isComplete": True,
            "needsPolling": False,
            "hasError": True,
            "error": "This content could not be generated. Please try a different prompt.",
            "content": [
                {
                    "contentItemId": f"b-mod-legacy-content-{i}",
                    "orderIndex": i,
                    "videoUrl": None,
                    "isLoading": False,
                    "error": "This content could not be generated. Please try a different prompt.",
                }
                for i in range(4)
            ],
        }
        legacy_batch = {
            "id": "batch-001-oldgen",
            "phase": "generated",
            "provider_batch_id": "b-mod-legacy",
            "take_urls": [],
            "baseline_urls": [],
            "baseline_batch_ids": [],
        }
        self.state["vibes_batches"] = {
            "1": {"active_batch_id": "batch-001-oldgen", "batches": {"batch-001-oldgen": legacy_batch}}
        }
        c.update(self.proj, self.state)

        fake_page = MagicMock(url="https://vibes.ai/projects/vp-1")
        with patch("runtime.vibes_runner._fetch_project_batches", return_value=[api_batch]), \
             patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]):
            finished = vibes_runner._sync_batch_takes(
                fake_page,
                self.proj,
                self.state,
                [{"scene": self.plan_data["scenes"][0], "batch": legacy_batch, "motion_prompt": "orig", "wait_started": 0.0, "session_started": 0.0}],
                "https://vibes.ai/projects/vp-1",
                "vp-1",
                timeout_seconds=300,
            )
        self.assertEqual(1, len(finished))
        self.assertEqual(
            "This content could not be generated. Please try a different prompt.",
            legacy_batch["provider_error"],
        )

        # Prompt-moderation failure should produce a clean softened prompt without sensitive trigger terms.
        scene_risky = {
            "scene": 5,
            "camera": "Wide shot",
            "action": "Master stands still, body tense, mouth hidden while curse fades and diya dies.",
            "motion_prompt": "Master stands still, body tense, mouth hidden, no speech, no cuts.",
        }
        safe_prompt = vibes_runner._next_retry_motion_prompt(scene_risky, "FULL_ORIG_PROMPT", legacy_batch)
        self.assertIn("2D flat cel-shaded cartoon illustration", safe_prompt)
        self.assertNotIn("body tense", safe_prompt.lower())
        self.assertNotIn("mouth hidden", safe_prompt.lower())
        self.assertNotIn("FULL_ORIG_PROMPT", safe_prompt)

        # Second-stage escalation should produce ultra-benign ambient prompt without character/pose words.
        ambient_prompt = vibes_runner._next_retry_motion_prompt(scene_risky, safe_prompt, legacy_batch)
        self.assertIn("Gentle atmospheric lighting flicker", ambient_prompt)
        self.assertNotIn("master", ambient_prompt.lower())

        # Third-stage escalation should advance to camera-only prompt without oscillating backward.
        camera_only = vibes_runner._next_retry_motion_prompt(scene_risky, ambient_prompt, legacy_batch)
        self.assertEqual(vibes_runner._camera_only_motion_prompt(), camera_only)
        self.assertEqual(camera_only, vibes_runner._next_retry_motion_prompt(scene_risky, camera_only, legacy_batch))

        # Resuming a fresh 'new' batch with empty submitted_prompt must advance from prior failed replacement batch.
        resumed_prompt = vibes_runner._resume_scene_motion_prompt(
            scene_risky,
            {
                "active_batch_id": "batch-001-new",
                "batches": {
                    "batch-001-amb": {
                        "id": "batch-001-amb",
                        "phase": "generated",
                        "submitted_prompt": ambient_prompt,
                        "provider_error": "This content could not be generated. Please try a different prompt.",
                    },
                    "batch-001-new": {"id": "batch-001-new", "phase": "new", "take_urls": []},
                },
            },
            "FULL_ORIG_PROMPT",
            ["batch-001-amb"],
        )
        self.assertEqual(camera_only, resumed_prompt)

        # Transient server failure should keep the existing prompt unchanged.
        transient = {"provider_error": "Something went wrong. Try again."}
        self.assertEqual("FULL_ORIG_PROMPT", vibes_runner._next_retry_motion_prompt(scene_risky, "FULL_ORIG_PROMPT", transient))

        # _sync_batch_takes should immediately reject batches bound to a -content- video ID.
        bad_src_batch = {
            "id": "batch-001-badsrc",
            "phase": "submitted",
            "provider_batch_id": "b-bad-src",
            "take_urls": [],
            "baseline_urls": [],
            "baseline_batch_ids": [],
        }
        bad_api = {
            "id": "b-bad-src",
            "type": "videos",
            "isComplete": False,
            "needsPolling": True,
            "config": {"sourceContentItemIds": [{"id": "b-prev-content-2", "source": "start_frame"}]},
            "content": [],
        }
        with patch("runtime.vibes_runner._fetch_project_batches", return_value=[bad_api]), \
             patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]):
            bad_finished = vibes_runner._sync_batch_takes(
                fake_page,
                self.proj,
                self.state,
                [{"scene": self.plan_data["scenes"][0], "opening_file": Path("opening-001.png"), "batch": bad_src_batch, "motion_prompt": "orig", "wait_started": 0.0, "session_started": 0.0}],
                "https://vibes.ai/projects/vp-1",
                "vp-1",
                timeout_seconds=300,
            )
        self.assertEqual(1, len(bad_finished))
        self.assertEqual([], bad_src_batch["take_urls"])
        self.assertIn("wrong start frame source", bad_src_batch["provider_error"])

    def test_vibes_attach_frame_accepts_existing_same_filename_api_key_when_modal_uses_prior_upload(self):
        png_path = self.proj.parent / "opening-005-abc123def456.png"
        png_path.write_bytes((self.proj.parent / "opening-001.png").read_bytes())

        class Handler(BaseHTTPRequestHandler):
            uploaded = False

            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/projects/vp-existing":
                    html = """<!doctype html><html><body>
                    <button onclick="document.getElementById('sf').style.display='block'">Start, end frame</button>
                    <div id="sf" style="display:none"><button onclick="document.getElementById('picker').style.display='block'">Add start frame</button></div>
                    <div id="picker" role="dialog" style="display:none">
                        <span>Select media</span>
                        <button>This project</button>
                        <button onclick="document.getElementById('updlg').style.display='block'">Upload</button>
                        <div id="thumbs">
                            <img alt="opening-005-abc123def456.png" src="/_next/image?url=https%3A%2F%2Fcdn%2Fopen5-old.png&w=384" onclick="pick(this)">
                        </div>
                        <button id="addv" disabled onclick="applyChoice()">Add to video</button>
                    </div>
                    <div id="updlg" role="dialog" style="display:none">
                        <span>Upload images</span>
                        <input type="file" onchange="document.getElementById('cf').disabled=false" />
                        <button id="cf" disabled onclick="finishUpload()">Upload</button>
                    </div>
                    <script>
                    window.chosen = null;
                    function pick(el) {
                        window.chosen = { alt: el.alt, src: el.getAttribute('src') };
                        document.getElementById('addv').disabled = false;
                    }
                    function finishUpload() {
                        fetch('/api/upload', {method:'POST'});
                        document.getElementById('updlg').style.display = 'none';
                        // Modal grid keeps previously rendered matching image without inserting new upload.
                    }
                    function applyChoice() {
                        document.getElementById('picker').style.display = 'none';
                        const prev = document.createElement('img');
                        prev.alt = 'Start frame';
                        prev.src = window.forceWrongPreview
                            ? 'https://vibes.ai/_next/image?url=https%3A%2F%2Fcdn%2Fopen1-wrong.png&w=256'
                            : 'https://vibes.ai/_next/image?url=https%3A%2F%2Fcdn%2Fopen5-old.png&w=256';
                        document.body.appendChild(prev);
                    }
                    </script></body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/api/projects/vp-existing/batches"):
                    batches = [
                        {
                            "id": "img-old",
                            "type": "images",
                            "content": [{"id": "c-old", "prompt": "opening-005-abc123def456.png", "imageUrl": "https://cdn/open5-old.png"}],
                        },
                        {
                            "id": "img-other",
                            "type": "images",
                            "content": [{"id": "c-other", "prompt": "opening-001.png", "imageUrl": "https://cdn/open1-wrong.png"}],
                        },
                    ]
                    if Handler.uploaded:
                        batches.insert(
                            0,
                            {
                                "id": "img-new",
                                "type": "images",
                                "content": [{"id": "c-new", "prompt": "opening-005-abc123def456.png", "imageUrl": "https://cdn/open5-new.png"}],
                            },
                        )
                    self._send(200, "application/json", json.dumps({"batches": batches}).encode())
                else:
                    self._send(200, "text/plain", b"ok")

            def do_POST(self):
                if self.path == "/api/upload":
                    Handler.uploaded = True
                self._send(200, "application/json", b'{"ok":true}')

            def _send(self, code, mime, data):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        live_url = f"http://127.0.0.1:{server.server_port}/projects/vp-existing"

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.goto(live_url, wait_until="domcontentloaded")
                vibes_runner._attach_vibes_frame(
                    page,
                    "Add start frame",
                    selectors.VIBES["add_start_frame"],
                    png_path,
                    remove_selectors=selectors.VIBES["remove_start_frame"],
                    project_id="vp-existing",
                )
                self.assertEqual("opening-005-abc123def456.png", page.evaluate("() => window.chosen.alt"))

                Handler.uploaded = False
                page.goto(live_url, wait_until="domcontentloaded")
                page.evaluate("() => { window.forceWrongPreview = true; }")
                with self.assertRaisesRegex(RuntimeError, "does not match uploaded opening-005-abc123def456.png"):
                    vibes_runner._attach_vibes_frame(
                        page,
                        "Add start frame",
                        selectors.VIBES["add_start_frame"],
                        png_path,
                        remove_selectors=selectors.VIBES["remove_start_frame"],
                        project_id="vp-existing",
                    )
            finally:
                context.close()
                browser.close()

    def test_vibes_defaults_to_30s_submission_gap_and_upgrades_legacy_motion_prompt(self):
        import inspect

        sig = inspect.signature(vibes_runner.run_vibes)
        self.assertEqual(30.0, sig.parameters["submit_gap_seconds"].default)

        legacy = (
            "2D semi-realistic cartoon illustration, ..., --ar 16:9\n"
            "Animate the exact attached complete opening image.\n"
            "ACTION AFTER OPENING: Master stands still.\nCAMERA: Wide shot\n"
            "CONTINUITY: Buried murder secret.\nSOUND CUES: []\n"
            "LOCKED MOTION/AUDIO DIRECTIONS: mouth hidden.\n"
        )
        upgraded = vibes_runner._initial_scene_motion_prompt(self.plan_data["scenes"][0], legacy)
        self.assertNotIn("SOUND CUES:", upgraded)
        self.assertNotIn("CONTINUITY:", upgraded)
        self.assertNotIn("--ar 16:9", upgraded)
        self.assertIn("CAMERA: Locked medium shot.", upgraded)

        contradictory_scene = dict(self.plan_data["scenes"][0], audio_mode="offscreen", action="Priya speaks in a chudail voice, her mouth opening wide.")
        cleaned = vibes_runner._initial_scene_motion_prompt(
            contradictory_scene,
            "ACTION: Priya speaks in a chudail voice, her mouth opening wide.\nAnd all characters' mouths calmly closed with no speech.",
        )
        self.assertNotIn("speaks", cleaned.lower())
        self.assertNotIn("mouth opening", cleaned.lower())
        self.assertIn("mouths calmly closed", cleaned.lower())

    def test_wait_for_vibes_composer_handles_delayed_hydration_dialog_and_reload(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        class Handler(BaseHTTPRequestHandler):
            loads = 0

            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/projects/vp-delayed":
                    html = b"""<!doctype html><html><body>
                    <div class="skeleton">Loading cards...</div>
                    <div id="dlg" role="dialog" style="display:block">Stale modal</div>
                    <script>
                    document.addEventListener('keydown', (e) => {
                        if (e.key === 'Escape') {
                            document.getElementById('dlg').style.display = 'none';
                        }
                    });
                    setTimeout(() => {
                        const c = document.createElement('div');
                        c.innerHTML = '<textarea placeholder="Describe a video..."></textarea><button>Advanced</button>';
                        document.body.appendChild(c);
                    }, 900);
                    </script></body></html>"""
                elif self.path == "/projects/vp-reload":
                    Handler.loads += 1
                    if Handler.loads == 1:
                        html = b"<!doctype html><html><body><div>Skeleton only</div></body></html>"
                    else:
                        html = b'<!doctype html><html><body><textarea placeholder="Describe a video..."></textarea><button>Advanced</button></body></html>'
                else:
                    html = b"ok"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.goto(f"{base}/projects/vp-delayed", wait_until="domcontentloaded")
                vibes_runner._wait_for_vibes_composer(
                    page,
                    project_base=f"{base}/projects/vp-delayed",
                    timeout_ms=5000,
                    reload_after_ms=4000,
                    wait_interval_ms=100,
                )
                self.assertFalse(page.locator("#dlg").is_visible())
                self.assertTrue(page.locator("button:has-text('Advanced')").first.is_visible())

                page.goto(f"{base}/projects/vp-reload", wait_until="domcontentloaded")
                vibes_runner._wait_for_vibes_composer(
                    page,
                    project_base=f"{base}/projects/vp-reload",
                    timeout_ms=5000,
                    reload_after_ms=400,
                    wait_interval_ms=100,
                )
                self.assertEqual(2, Handler.loads)
                self.assertTrue(page.locator("button:has-text('Advanced')").first.is_visible())
            finally:
                context.close()
                browser.close()

    def test_transient_vibes_error_does_not_burn_replacement_budget_and_camera_only_fails_fast(self):
        state = c.read(self.proj.with_name("state.json"))
        state["vibes_batches"] = {"1": {"active_batch_id": "b-trans", "batches": {"b-trans": {"id": "b-trans"}}}}
        attempts_used = {1: 0}
        scene = self.plan_data["scenes"][0]

        # 1. Transient Vibes stream error retries in-place without consuming replacement_batches.
        transient_batch = {
            "id": "b-trans",
            "take_urls": [],
            "provider_error": "Stream encountered an error",
        }
        next_prompt = vibes_runner._prepare_retry_or_raise(
            self.proj, state, scene, "Original prompt", transient_batch, attempts_used, max_replacements=1
        )
        self.assertEqual("Original prompt", next_prompt)
        self.assertEqual(0, attempts_used[1])
        self.assertEqual([], state.get("replacement_batches", {}).get("1", []))
        self.assertEqual(1, state["vibes_batches"]["1"]["transient_retry_count"])

        # 2. If camera-only prompt itself still hits Vibes moderation, fail fast for Flow regen instead of looping.
        cam_batch = {
            "id": "b-cam",
            "take_urls": [],
            "provider_error": "This content could not be generated. Please try a different prompt.",
        }
        with self.assertRaisesRegex(RuntimeError, "neutral camera-only prompt"):
            vibes_runner._prepare_retry_or_raise(
                self.proj,
                state,
                scene,
                vibes_runner._camera_only_motion_prompt(),
                cam_batch,
                attempts_used,
                max_replacements=5,
            )
        self.assertEqual(0, attempts_used[1])

    def test_ensure_vibes_project_navigates_away_from_different_vibes_project(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                def handle_route(route):
                    url = route.request.url
                    if url.endswith("/projects/other-vp"):
                        route.fulfill(
                            status=200,
                            content_type="text/html",
                            body='<!doctype html><html><body><textarea placeholder="Describe a video..."></textarea><button>Advanced</button></body></html>',
                        )
                    elif url.endswith("/projects/target-vp"):
                        route.fulfill(
                            status=200,
                            content_type="text/html",
                            body='<!doctype html><html><body><textarea placeholder="Describe a video..."></textarea><button>Advanced</button></body></html>',
                        )
                    else:
                        route.fulfill(status=404, body="not found")

                page.route("http://vibes-recover.local/**", handle_route)
                page.goto("http://vibes-recover.local/projects/other-vp", wait_until="domcontentloaded")
                updated = vibes_runner._ensure_vibes_project(
                    page,
                    self.proj,
                    {"vibes_project_url": "http://vibes-recover.local/projects/target-vp"},
                    timeout_ms=5000,
                )
                self.assertEqual("target-vp", updated["vibes_project_id"])
                self.assertTrue(page.url.endswith("/projects/target-vp"))
            finally:
                context.close()
                browser.close()

    def test_review_and_download_batch_reuses_existing_passing_review_without_calling_vlm(self):
        plan_h = c.plan_hash(self.plan_data)
        state = c.read(self.proj.with_name("state.json"))
        scene = self.plan_data["scenes"][0]
        for key in (scene["background"], *scene["characters"], "opening-001"):
            img = self.proj.parent / "assets" / f"{key}.png"
            img.parent.mkdir(parents=True, exist_ok=True)
            img.write_bytes(b"png")
            state.setdefault("assets", {})[key] = {
                "file": f"assets/{key}.png",
                "sha256": c.digest(img),
                "plan_sha256": plan_h,
            }
        inputs_fp = c.input_fingerprint(self.proj, self.plan_data, state, 1)
        take_urls = [f"https://vibes.ai/projects/vp-1/content/b1-content-{i}" for i in range(4)]
        state["reviews"] = {
            "1": {
                "batch-001-cached": {
                    str(i + 1): {
                        "url": take_urls[i],
                        "verdict": "pass" if i == 1 else "reject",
                        "reviewed_by": "agent",
                        "full_playback": True,
                        "observations": {k: "ok" for k in ("start", "middle", "end", "motion", "speech", "continuity")},
                        "native_sync_verified": False,
                        "speech_only_verified": False,
                        "input_sha256": inputs_fp,
                        "plan_sha256": plan_h,
                        "at": "2026-12-03T00:00:00+00:00",
                    }
                    for i in range(4)
                }
            }
        }
        batch = {"id": "batch-001-cached", "phase": "generated", "take_urls": take_urls}
        dl_video = self.root / "cached-take.mp4"
        dl_video.write_bytes(b"mp4-ok")

        def fake_dl(_page, _url, dest, _dl_dir):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"mp4-ok")
            return dest

        with patch("runtime.vibes_runner._capture_take_contact_sheets", side_effect=AssertionError("should not capture")), \
             patch("runtime.vibes_runner._download_selected_take", side_effect=fake_dl) as dl_mock:
            ok = vibes_runner._review_and_download_batch(
                MagicMock(),
                self.proj,
                self.plan_data,
                scene,
                batch,
                state,
                self.root / "dl",
                vision_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call VLM")),
            )
        self.assertTrue(ok)
        dl_mock.assert_called_once()
        self.assertEqual(2, state["selections"]["1"]["take"])

    def _setup_multi_shot_project(self, name: str, shots: int = 3) -> Path:
        from verification.adaptive.fixtures import plan, review

        proj = self.root / "projects" / name / "plan.json"
        proj.parent.mkdir(parents=True, exist_ok=True)
        plan_data = plan(shots=shots)
        state: dict = {}
        c.accept_plan(plan_data, state, "option-a")
        c.save(proj, plan_data)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("semantic-review.json"), review(plan_data))
        visual_prompts.compile_plan(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        keys = ["CHAR-01-MEERA", "BG-01-ROOM", *[f"opening-{i:03}" for i in range(1, shots + 1)]]
        for key in keys:
            img = _png_file(proj.parent / f"{key}.png")
            item = c.import_file(proj, img, "assets", key)
            item.update(
                plan_sha256=c.plan_hash(plan_data),
                provider_asset_id=f"media-{key}",
                provenance={
                    "status": "verified-original",
                    "sha256": item["sha256"],
                    "provider_project_id": "p1",
                    "provider_media_id": f"media-{key}",
                    "submission_receipt": f"job-{key}",
                    "prompt_sha256": c.plan_hash(compiled["images"][key]),
                    "dependencies": (
                        {r: state["assets"][r]["sha256"] for r in compiled["images"][key]["references"]}
                        if compiled["images"][key].get("references")
                        else {}
                    ),
                },
            )
            state.setdefault("assets", {})[key] = item
        state["gallery"] = {"id": "gal-1", "status": "continued"}
        c.update(proj, state)
        return proj

    def test_vibes_submissions_never_pause_during_vlm_or_capture_and_keep_composer_loaded(self):
        import time as _time

        proj = self._setup_multi_shot_project("nonblock", shots=3)
        mp4 = self.root / "sample-nonblock.mp4"
        c.execute(
            [
                c.binary("ffmpeg"), "-y", "-v", "error", "-f", "lavfi",
                "-i", "color=c=black:s=1280x720:d=0.4:r=24",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4),
            ]
        )
        mp4_bytes = mp4.read_bytes()
        submissions: list[dict] = []
        composer_loads = 0

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                nonlocal composer_loads
                if self.path == "/projects/vp-nonblock":
                    composer_loads += 1
                    html = """<!doctype html><html><body>
                    <button onclick="document.getElementById('adv').style.display='block'">Advanced</button>
                    <div id="adv" style="display:none"><div role="option">720p</div></div>
                    <button onclick="const s=document.getElementById('sf'); s.style.display=s.style.display==='none'?'block':'none'">Start, end frame</button>
                    <div id="sf" style="display:none">
                        <button id="addsf" onclick="document.getElementById('up').style.display='block'">Add start frame</button>
                        <button id="remsf" style="display:none" aria-label="Remove start frame" onclick="clearStart()">x</button>
                        <button>Add end frame</button>
                        <div id="up" role="dialog" style="display:none">
                            <span>Select start frame</span>
                            <button>Upload</button>
                            <input type="file" onchange="document.getElementById('addv').disabled=false" />
                            <button id="addv" disabled onclick="attachStart()">Add to video</button>
                        </div>
                    </div>
                    <textarea placeholder="Describe a video..."></textarea>
                    <button aria-label="Generate" onclick="sub()"></button>
                    <script>
                    window.hasStartFrame = false;
                    function attachStart() {
                        window.hasStartFrame = true;
                        document.getElementById('up').style.display = 'none';
                        document.getElementById('addsf').style.display = 'none';
                        document.getElementById('remsf').style.display = 'inline-block';
                        document.getElementById('addv').disabled = true;
                    }
                    function clearStart() {
                        window.hasStartFrame = false;
                        document.getElementById('remsf').style.display = 'none';
                        document.getElementById('addsf').style.display = 'inline-block';
                    }
                    function sub() {
                        if (!window.hasStartFrame) return;
                        const txt = document.querySelector('textarea').value;
                        fetch('/api/gen', {method:'POST', body: JSON.stringify({prompt: txt})});
                        document.querySelector('textarea').value = '';
                    }
                    </script></body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/api/projects/vp-nonblock/batches"):
                    now = _time.monotonic()
                    batches = []
                    for idx, sub in enumerate(submissions, 1):
                        ready = (now - sub["at"]) >= 0.8
                        content = [
                            {
                                "contentItemId": f"b-nb-{idx}-content-{ci}",
                                "orderIndex": ci,
                                "videoUrl": "/media.mp4" if ready else None,
                                "isLoading": not ready,
                                "error": None,
                            }
                            for ci in range(4)
                        ]
                        batches.append(
                            {
                                "id": f"b-nb-{idx}",
                                "type": "videos",
                                "prompt": sub["prompt"],
                                "isComplete": ready,
                                "needsPolling": not ready,
                                "content": content,
                            }
                        )
                    self._send(200, "application/json", json.dumps({"batches": batches}).encode())
                elif self.path.startswith("/projects/vp-nonblock/content/b-nb-"):
                    html = """<!doctype html><html><body>
                    <video src="/media.mp4" controls preload="metadata"></video>
                    <button aria-label="Download" onclick="location.href='/media.mp4?dl=1'"></button>
                    </body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/media.mp4"):
                    headers = {"Content-Disposition": 'attachment; filename="take.mp4"'} if "dl=" in self.path else {}
                    self._send(200, "video/mp4", mp4_bytes, headers)
                else:
                    self._send(404, "text/plain", b"404")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length else "{}"
                if self.path == "/api/gen":
                    submissions.append({"prompt": json.loads(raw).get("prompt", ""), "at": _time.monotonic()})
                self._send(200, "application/json", b'{"ok":true}')

            def _send(self, code, mime, data, headers=None):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        live_url = f"http://127.0.0.1:{server.server_port}/projects/vp-nonblock"

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.root / "dl")
                finally:
                    context.close()
                    browser.close()

        vlm_done_at: list[float] = []

        def slow_vlm(prompt, images):
            _time.sleep(1.4)
            vlm_done_at.append(_time.monotonic())
            return {
                "takes": {
                    str(k): {
                        "verdict": "pass" if k == 1 else "reject",
                        "start": "Ok", "middle": "Ok", "end": "Ok",
                        "motion": "Smooth", "speech": "Closed", "continuity": "Preserved",
                    }
                    for k in range(1, len(images) + 1)
                },
                "selected_take": 1,
            }

        c.save(proj.with_name("browser-context.json"), {"vibes_project_url": live_url, "vibes_project_id": "vp-nonblock"})
        with patch.object(selectors, "VIBES_URL", live_url), \
             patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.open_session", fake_open_session):
            res = vibes_runner.run_vibes(
                proj,
                vision_fn=slow_vlm,
                timeout_seconds=6.0,
                submit_gap_seconds=0.2,
                max_in_flight=2,
                poll_seconds=0.05,
            )

        self.assertEqual(3, res["selected_scenes"])
        self.assertEqual(3, len(submissions))
        self.assertEqual(1, composer_loads)  # submit_page never left or reloaded the Vibes composer
        self.assertTrue(vlm_done_at)
        # Scene 3 was submitted as soon as Scene 1's render slot freed, BEFORE Scene 1's 1.4s VLM review completed!
        self.assertLess(submissions[2]["at"], vlm_done_at[0])
        saved_state = c.read(proj.with_name("state.json"))
        for idx in ("1", "2", "3"):
            self.assertTrue((proj.parent / saved_state["selections"][idx]["file"]).is_file())

    def test_vibes_async_vlm_rejection_requeues_replacement_without_blocking_other_scenes(self):
        import time as _time

        proj = self._setup_multi_shot_project("async-retry", shots=2)
        mp4 = self.root / "sample-retry.mp4"
        c.execute(
            [
                c.binary("ffmpeg"), "-y", "-v", "error", "-f", "lavfi",
                "-i", "color=c=black:s=1280x720:d=0.4:r=24",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4),
            ]
        )
        mp4_bytes = mp4.read_bytes()
        submissions: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/projects/vp-retry":
                    html = """<!doctype html><html><body>
                    <button onclick="document.getElementById('adv').style.display='block'">Advanced</button>
                    <div id="adv" style="display:none"><div role="option">720p</div></div>
                    <button onclick="const s=document.getElementById('sf'); s.style.display=s.style.display==='none'?'block':'none'">Start, end frame</button>
                    <div id="sf" style="display:none">
                        <button id="addsf" onclick="document.getElementById('up').style.display='block'">Add start frame</button>
                        <button id="remsf" style="display:none" aria-label="Remove start frame" onclick="clearStart()">x</button>
                        <button>Add end frame</button>
                        <div id="up" role="dialog" style="display:none">
                            <span>Select start frame</span>
                            <button>Upload</button>
                            <input type="file" onchange="document.getElementById('addv').disabled=false" />
                            <button id="addv" disabled onclick="attachStart()">Add to video</button>
                        </div>
                    </div>
                    <textarea placeholder="Describe a video..."></textarea>
                    <button aria-label="Generate" onclick="sub()"></button>
                    <script>
                    window.hasStartFrame = false;
                    function attachStart() {
                        window.hasStartFrame = true;
                        document.getElementById('up').style.display = 'none';
                        document.getElementById('addsf').style.display = 'none';
                        document.getElementById('remsf').style.display = 'inline-block';
                        document.getElementById('addv').disabled = true;
                    }
                    function clearStart() {
                        window.hasStartFrame = false;
                        document.getElementById('remsf').style.display = 'none';
                        document.getElementById('addsf').style.display = 'inline-block';
                    }
                    function sub() {
                        if (!window.hasStartFrame) return;
                        const txt = document.querySelector('textarea').value;
                        fetch('/api/gen', {method:'POST', body: JSON.stringify({prompt: txt})});
                        document.querySelector('textarea').value = '';
                    }
                    </script></body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/api/projects/vp-retry/batches"):
                    now = _time.monotonic()
                    batches = []
                    for idx, sub in enumerate(submissions, 1):
                        ready = (now - sub["at"]) >= 0.4
                        content = [
                            {
                                "contentItemId": f"b-rt-{idx}-content-{ci}",
                                "orderIndex": ci,
                                "videoUrl": "/media.mp4" if ready else None,
                                "isLoading": not ready,
                                "error": None,
                            }
                            for ci in range(4)
                        ]
                        batches.append(
                            {
                                "id": f"b-rt-{idx}",
                                "type": "videos",
                                "prompt": sub["prompt"],
                                "isComplete": ready,
                                "needsPolling": not ready,
                                "content": content,
                            }
                        )
                    self._send(200, "application/json", json.dumps({"batches": batches}).encode())
                elif self.path.startswith("/projects/vp-retry/content/b-rt-"):
                    html = """<!doctype html><html><body>
                    <video src="/media.mp4" controls preload="metadata"></video>
                    <button aria-label="Download" onclick="location.href='/media.mp4?dl=1'"></button>
                    </body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/media.mp4"):
                    headers = {"Content-Disposition": 'attachment; filename="take.mp4"'} if "dl=" in self.path else {}
                    self._send(200, "video/mp4", mp4_bytes, headers)
                else:
                    self._send(404, "text/plain", b"404")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length else "{}"
                if self.path == "/api/gen":
                    submissions.append({"prompt": json.loads(raw).get("prompt", ""), "at": _time.monotonic()})
                self._send(200, "application/json", b'{"ok":true}')

            def _send(self, code, mime, data, headers=None):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        live_url = f"http://127.0.0.1:{server.server_port}/projects/vp-retry"

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.root / "dl")
                finally:
                    context.close()
                    browser.close()

        lock = threading.Lock()
        call_num = 0

        def retry_vlm(prompt, images):
            nonlocal call_num
            with lock:
                call_num += 1
                n = call_num
            if n == 1:
                return {
                    "takes": {
                        str(k): {
                            "verdict": "reject",
                            "start": "Ok", "middle": "Frozen", "end": "Wrong",
                            "motion": "Static", "speech": "Closed", "continuity": "Broken",
                        }
                        for k in range(1, len(images) + 1)
                    },
                    "selected_take": None,
                }
            return {
                "takes": {
                    str(k): {
                        "verdict": "pass" if k == 2 else "reject",
                        "start": "Ok", "middle": "Ok", "end": "Ok",
                        "motion": "Smooth", "speech": "Closed", "continuity": "Preserved",
                    }
                    for k in range(1, len(images) + 1)
                },
                "selected_take": 2,
            }

        c.save(proj.with_name("browser-context.json"), {"vibes_project_url": live_url, "vibes_project_id": "vp-retry"})
        with patch.object(selectors, "VIBES_URL", live_url), \
             patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.credentials", return_value={"MAX_REPLACEMENT_BATCHES": "1"}), \
             patch("runtime.vibes_runner.open_session", fake_open_session):
            res = vibes_runner.run_vibes(
                proj,
                vision_fn=retry_vlm,
                timeout_seconds=6.0,
                submit_gap_seconds=0.15,
                max_in_flight=2,
                poll_seconds=0.05,
            )

        self.assertEqual(2, res["selected_scenes"])
        self.assertEqual(3, len(submissions))
        saved_state = c.read(proj.with_name("state.json"))
        self.assertEqual(1, len(saved_state["replacement_batches"]["1"]))
        self.assertTrue((proj.parent / saved_state["selections"]["1"]["file"]).is_file())
        self.assertTrue((proj.parent / saved_state["selections"]["2"]["file"]).is_file())

    def _run_staggered_take_server(self, *, shots: int, project_slug: str, ready_delays: list[float]):
        import inspect
        import threading
        import time as _time
        from contextlib import contextmanager
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        sig = inspect.signature(vibes_runner.run_vibes)
        self.assertEqual(1, sig.parameters["min_takes_to_review"].default)

        proj = self._setup_multi_shot_project(project_slug, shots=shots)
        mp4 = self.root / f"sample-{project_slug}.mp4"
        c.execute(
            [
                c.binary("ffmpeg"), "-y", "-v", "error", "-f", "lavfi",
                "-i", "color=c=black:s=1280x720:d=0.4:r=24",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4),
            ]
        )
        mp4_bytes = mp4.read_bytes()
        submissions: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == f"/projects/{project_slug}":
                    html = """<!doctype html><html><body>
                    <button onclick="document.getElementById('adv').style.display='block'">Advanced</button>
                    <div id="adv" style="display:none"><div role="option">720p</div></div>
                    <button onclick="const s=document.getElementById('sf'); s.style.display=s.style.display==='none'?'block':'none'">Start, end frame</button>
                    <div id="sf" style="display:none">
                        <button id="addsf" onclick="document.getElementById('up').style.display='block'">Add start frame</button>
                        <button id="remsf" style="display:none" aria-label="Remove start frame" onclick="clearStart()">x</button>
                        <button>Add end frame</button>
                        <div id="up" role="dialog" style="display:none">
                            <span>Select start frame</span>
                            <button>Upload</button>
                            <input type="file" onchange="document.getElementById('addv').disabled=false" />
                            <button id="addv" disabled onclick="attachStart()">Add to video</button>
                        </div>
                    </div>
                    <textarea placeholder="Describe a video..."></textarea>
                    <button aria-label="Generate" onclick="sub()"></button>
                    <script>
                    window.hasStartFrame = false;
                    function attachStart() {
                        window.hasStartFrame = true;
                        document.getElementById('up').style.display = 'none';
                        document.getElementById('addsf').style.display = 'none';
                        document.getElementById('remsf').style.display = 'inline-block';
                        document.getElementById('addv').disabled = true;
                    }
                    function clearStart() {
                        window.hasStartFrame = false;
                        document.getElementById('remsf').style.display = 'none';
                        document.getElementById('addsf').style.display = 'inline-block';
                    }
                    function sub() {
                        if (!window.hasStartFrame) return;
                        const txt = document.querySelector('textarea').value;
                        fetch('/api/gen', {method:'POST', body: JSON.stringify({prompt: txt})});
                        document.querySelector('textarea').value = '';
                    }
                    </script></body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith(f"/api/projects/{project_slug}/batches"):
                    now = _time.monotonic()
                    batches = []
                    for idx, sub in enumerate(submissions, 1):
                        elapsed = now - sub["at"]
                        content = []
                        all_done = True
                        for ci, delay in enumerate(ready_delays):
                            is_ready = elapsed >= delay
                            if not is_ready:
                                all_done = False
                            content.append(
                                {
                                    "contentItemId": f"b-{project_slug}-{idx}-content-{ci}",
                                    "orderIndex": ci,
                                    "videoUrl": "/media.mp4" if is_ready else None,
                                    "isLoading": not is_ready,
                                    "error": None,
                                }
                            )
                        batches.append(
                            {
                                "id": f"b-{project_slug}-{idx}",
                                "type": "videos",
                                "prompt": sub["prompt"],
                                "isComplete": all_done,
                                "needsPolling": not all_done,
                                "content": content,
                            }
                        )
                    self._send(200, "application/json", json.dumps({"batches": batches}).encode())
                elif self.path.startswith(f"/projects/{project_slug}/content/"):
                    html = """<!doctype html><html><body>
                    <video src="/media.mp4" controls preload="metadata"></video>
                    <button aria-label="Download" onclick="location.href='/media.mp4?dl=1'"></button>
                    </body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/media.mp4"):
                    headers = {"Content-Disposition": 'attachment; filename="take.mp4"'} if "dl=" in self.path else {}
                    self._send(200, "video/mp4", mp4_bytes, headers)
                else:
                    self._send(404, "text/plain", b"404")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length else "{}"
                if self.path == "/api/gen":
                    submissions.append({"prompt": json.loads(raw).get("prompt", ""), "at": _time.monotonic()})
                self._send(200, "application/json", b'{"ok":true}')

            def _send(self, code, mime, data, headers=None):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        live_url = f"http://127.0.0.1:{server.server_port}/projects/{project_slug}"

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.root / "dl")
                finally:
                    context.close()
                    browser.close()

        c.save(proj.with_name("browser-context.json"), {"vibes_project_url": live_url, "vibes_project_id": project_slug})
        return proj, live_url, submissions, fake_open_session

    def test_vibes_early_first_take_pass_completes_without_waiting_for_remaining_takes(self):
        import time as _time

        proj, live_url, submissions, fake_open_session = self._run_staggered_take_server(
            shots=2,
            project_slug="vp-early-pass",
            ready_delays=[0.2, 120.0, 120.0, 120.0],
        )
        vlm_image_counts: list[int] = []

        def first_take_vlm(prompt, images):
            vlm_image_counts.append(len(images))
            return {
                "takes": {
                    str(k): {
                        "verdict": "pass" if k == 1 else "reject",
                        "start": "Ok", "middle": "Ok", "end": "Ok",
                        "motion": "Smooth", "speech": "Closed", "continuity": "Preserved",
                    }
                    for k in range(1, len(images) + 1)
                },
                "selected_take": 1,
            }

        t0 = _time.monotonic()
        with patch.object(selectors, "VIBES_URL", live_url), \
             patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.credentials", return_value={"MAX_REPLACEMENT_BATCHES": "1"}), \
             patch("runtime.vibes_runner.open_session", fake_open_session):
            res = vibes_runner.run_vibes(
                proj,
                vision_fn=first_take_vlm,
                timeout_seconds=90.0,
                submit_gap_seconds=0.1,
                max_in_flight=2,
                poll_seconds=0.05,
            )
        elapsed = _time.monotonic() - t0

        self.assertEqual(2, res["selected_scenes"])
        self.assertLess(elapsed, 65.0)  # Finished long before the 120s remaining takes or 90s batch timeout!
        self.assertEqual(2, len(submissions))
        self.assertEqual([1, 1], vlm_image_counts)
        saved_plan = c.read(proj)
        saved_state = c.read(proj.with_name("state.json"))
        current_hash = c.plan_hash(saved_plan)
        for s in (1, 2):
            sel = saved_state["selections"][str(s)]
            self.assertEqual(1, sel["take"])
            self.assertTrue((proj.parent / sel["file"]).is_file())
            urls = c.validate_vibes_batch_reviews(
                str(s),
                saved_state["reviews"][str(s)][sel["batch"]],
                current_hash,
                c.input_fingerprint(proj, saved_plan, saved_state, s),
            )
            self.assertEqual(1, len(urls))

    def test_vibes_early_take_reject_falls_back_to_second_take_of_same_batch_without_replacement(self):
        import threading

        proj, live_url, submissions, fake_open_session = self._run_staggered_take_server(
            shots=1,
            project_slug="vp-early-fallback",
            ready_delays=[0.2, 1.0, 60.0, 60.0],
        )
        lock = threading.Lock()
        vlm_image_counts: list[int] = []

        def reject_first_pass_second(prompt, images):
            with lock:
                vlm_image_counts.append(len(images))
                call_idx = len(vlm_image_counts)
            verdict = "reject" if call_idx == 1 else "pass"
            return {
                "takes": {
                    str(k): {
                        "verdict": verdict,
                        "start": "Ok",
                        "middle": "Frozen" if verdict == "reject" else "Smooth",
                        "end": "Ok",
                        "motion": "Static" if verdict == "reject" else "Continuous",
                        "speech": "Closed",
                        "continuity": "Preserved",
                    }
                    for k in range(1, len(images) + 1)
                },
                "selected_take": 1 if verdict == "pass" else None,
            }

        with patch.object(selectors, "VIBES_URL", live_url), \
             patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.credentials", return_value={"MAX_REPLACEMENT_BATCHES": "1"}), \
             patch("runtime.vibes_runner.open_session", fake_open_session):
            res = vibes_runner.run_vibes(
                proj,
                vision_fn=reject_first_pass_second,
                timeout_seconds=12.0,
                submit_gap_seconds=0.1,
                max_in_flight=2,
                poll_seconds=0.05,
            )

        self.assertEqual(1, res["selected_scenes"])
        self.assertEqual(1, len(submissions))  # Second take came from the SAME paid batch, not a replacement!
        self.assertEqual([1, 1], vlm_image_counts)
        saved_plan = c.read(proj)
        saved_state = c.read(proj.with_name("state.json"))
        self.assertFalse(saved_state.get("replacement_batches"))
        sel = saved_state["selections"]["1"]
        self.assertEqual(2, sel["take"])
        self.assertTrue((proj.parent / sel["file"]).is_file())
        slot_reviews = saved_state["reviews"]["1"][sel["batch"]]
        self.assertEqual("reject", slot_reviews["1"]["verdict"])
        self.assertEqual("pass", slot_reviews["2"]["verdict"])
        urls = c.validate_vibes_batch_reviews(
            "1", slot_reviews, c.plan_hash(saved_plan), c.input_fingerprint(proj, saved_plan, saved_state, 1)
        )
        self.assertEqual(2, len(urls))

    def test_vibes_rate_limit_does_not_burn_replacement_or_orphan_prepared_marker(self):
        state = c.read(self.proj.with_name("state.json"))
        state["vibes_batches"] = {"1": {"active_batch_id": "b-rl", "batches": {"b-rl": {"id": "b-rl"}}}}
        attempts_used = {1: 0}
        scene = self.plan_data["scenes"][0]

        rl_batch = {
            "id": "b-rl",
            "take_urls": [],
            "provider_error": "Too many requests. Please wait a moment and try again.",
        }
        next_prompt = vibes_runner._prepare_retry_or_raise(
            self.proj, state, scene, "Original prompt", rl_batch, attempts_used, max_replacements=1
        )
        self.assertEqual("Original prompt", next_prompt)
        self.assertEqual(0, attempts_used[1])
        self.assertEqual([], state.get("replacement_batches", {}).get("1", []))
        self.assertTrue(vibes_runner._is_vibes_rate_limit_error(rl_batch))

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.set_content(
                    '<html><body><div>Too many requests</div><div>Please wait before generating again.</div>'
                    '<button>Advanced</button>'
                    '<textarea placeholder="Describe a video...">prompt</textarea>'
                    '<button aria-label="Generate" disabled>Generate</button></body></html>'
                )
                with self.assertRaises(vibes_runner._VibesRateLimited):
                    vibes_runner._submit_vibes_batch(
                        page, self.proj, 1, self.root / "open.png", "prompt", state, vibes_project_url=""
                    )
                fresh_state = c.read(self.proj.with_name("state.json"))
                aid = fresh_state["vibes_batches"]["1"]["active_batch_id"]
                self.assertNotEqual("prepared", fresh_state["vibes_batches"]["1"]["batches"][aid]["phase"])
            finally:
                context.close()
                browser.close()

    def test_vibes_transient_server_error_retries_without_burning_replacement(self):
        state = c.read(self.proj.with_name("state.json"))
        state["vibes_batches"] = {"1": {"active_batch_id": "b-srv", "batches": {"b-srv": {"id": "b-srv"}}}}
        scene = self.plan_data["scenes"][0]
        for err_text in ("Something went wrong. Try again.", "All video generation submissions failed"):
            attempts_used = {1: 0}
            state["vibes_batches"]["1"]["transient_retry_count"] = 0
            err_batch = {"id": "b-srv", "take_urls": [], "provider_error": err_text}
            self.assertTrue(vibes_runner._is_transient_vibes_error(err_batch))
            next_prompt = vibes_runner._prepare_retry_or_raise(
                self.proj, state, scene, "Original prompt", err_batch, attempts_used, max_replacements=1
            )
            self.assertEqual("Original prompt", next_prompt)
            self.assertEqual(0, attempts_used[1])
            self.assertEqual([], state.get("replacement_batches", {}).get("1", []))

    def test_capture_take_contact_sheets_hides_video_controls_temporarily(self):
        import subprocess
        from functools import partial
        from http.server import SimpleHTTPRequestHandler

        mp4_path = self.root / "tiny.mp4"
        subprocess.run(
            [c.binary("ffmpeg"), "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=navy:s=64x48:d=0.6", "-pix_fmt", "yuv420p", str(mp4_path)],
            check=True,
        )
        (self.root / "take.html").write_text(
            '<html><body><div style="position:relative;width:160px;height:120px">'
            '<video src="/tiny.mp4" controls width="160" height="120"></video>'
            '<button id="ov" class="overlay-btn" style="position:absolute;left:10px;top:10px;width:30px;height:20px">Play</button>'
            '</div>'
            '<script>window._controlsHistory=[];const v=document.querySelector("video");'
            'new MutationObserver(()=>window._controlsHistory.push(v.hasAttribute("controls"))).observe(v,{attributes:true,attributeFilter:["controls"]});'
            '</script></body></html>',
            encoding="utf-8",
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(self.root)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                with patch("runtime.vision_fallback.build_take_contact_sheet", side_effect=lambda i, frames, out: out):
                    sheets, unavail = vibes_runner._capture_take_contact_sheets(
                        page, self.root, 1, "b-ctrl", [f"http://127.0.0.1:{port}/take.html"]
                    )
                self.assertEqual({}, unavail)
                self.assertIn(1, sheets)
                self.assertEqual([False, True], page.evaluate("window._controlsHistory"))
                self.assertTrue(page.eval_on_selector("video", "v => v.controls && v.hasAttribute('controls')"))
                self.assertEqual("", page.eval_on_selector("#ov", "el => el.style.visibility"))
            finally:
                context.close()
                browser.close()

    def test_generation_limit_banner_raises_vibes_rate_limited_and_has_15_retry_budget(self):
        self.assertEqual(600.0, vibes_runner._rate_limit_cooldown_seconds(60.0, 1, generation_limit=True))
        self.assertEqual(1200.0, vibes_runner._rate_limit_cooldown_seconds(60.0, 2, generation_limit=True))
        self.assertEqual(360.0, vibes_runner._rate_limit_cooldown_seconds(60.0, 2, generation_limit=False))
        self.assertEqual(0.5, vibes_runner._rate_limit_cooldown_seconds(0.2, 3, generation_limit=True))

        state = c.read(self.proj.with_name("state.json"))
        state["vibes_batches"] = {
            "1": {
                "active_batch_id": "b-gl",
                "transient_retry_count": 3,
                "batches": {"b-gl": {"id": "b-gl"}},
            }
        }
        attempts_used = {1: 0}
        scene = self.plan_data["scenes"][0]
        gl_batch = {
            "id": "b-gl",
            "take_urls": [],
            "provider_error": "You've reached your generation limit. Please try again later.",
        }
        self.assertTrue(vibes_runner._is_vibes_generation_limit_error(gl_batch))
        self.assertTrue(vibes_runner._is_vibes_rate_limit_error(gl_batch))
        for expected_count in range(1, 5):
            state["vibes_batches"]["1"]["active_batch_id"] = "b-gl"
            next_prompt = vibes_runner._prepare_retry_or_raise(
                self.proj, state, scene, "Original prompt", gl_batch, attempts_used, max_replacements=1
            )
            self.assertEqual("Original prompt", next_prompt)
            self.assertEqual(expected_count, state["vibes_batches"]["1"]["rate_limit_retry_count"])
        self.assertEqual(0, attempts_used[1])
        self.assertEqual([], state.get("replacement_batches", {}).get("1", []))

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.set_content(
                    "<html><body><div>You've reached your generation limit</div><div>Please try again later.</div>"
                    '<button>Advanced</button>'
                    '<textarea placeholder="Describe a video...">prompt</textarea>'
                    '<button aria-label="Generate" disabled>Generate</button></body></html>'
                )
                with self.assertRaises(vibes_runner._VibesRateLimited) as ctx:
                    vibes_runner._submit_vibes_batch(
                        page, self.proj, 1, self.root / "open.png", "prompt", state, vibes_project_url=""
                    )
                self.assertTrue(ctx.exception.generation_limit)
            finally:
                context.close()
                browser.close()

    def _run_dual_account_server(self, *, project_slug: str, shots: int, limit_acct_1: bool = False):
        import re as _re
        import time as _time

        proj = self._setup_multi_shot_project(project_slug, shots=shots)
        mp4 = self.root / f"sample-{project_slug}.mp4"
        c.execute(
            [
                c.binary("ffmpeg"), "-y", "-v", "error", "-f", "lavfi",
                "-i", "color=c=black:s=1280x720:d=0.4:r=24",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4),
            ]
        )
        mp4_bytes = mp4.read_bytes()
        sub_lock = threading.Lock()
        sub_map = {"acct-1": [], "acct-2": []}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                m_proj = _re.match(r"^/projects/(acct-[12])$", self.path)
                if m_proj:
                    acct = m_proj.group(1)
                    if acct == "acct-1" and limit_acct_1:
                        html = """<!doctype html><html><body>
                        <div>You've reached your generation limit</div>
                        <div>Please try again later.</div>
                        <button>Advanced</button>
                        <textarea placeholder="Describe a video..."></textarea>
                        <button aria-label="Generate" disabled>Generate</button>
                        </body></html>"""
                    else:
                        html = f"""<!doctype html><html><body>
                        <button onclick="document.getElementById('adv').style.display='block'">Advanced</button>
                        <div id="adv" style="display:none"><div role="option">720p</div></div>
                        <button onclick="const s=document.getElementById('sf'); s.style.display=s.style.display==='none'?'block':'none'">Start, end frame</button>
                        <div id="sf" style="display:none">
                            <button id="addsf" onclick="document.getElementById('up').style.display='block'">Add start frame</button>
                            <button id="remsf" style="display:none" aria-label="Remove start frame" onclick="clearStart()">x</button>
                            <button>Add end frame</button>
                            <div id="up" role="dialog" style="display:none">
                                <span>Select start frame</span>
                                <button>Upload</button>
                                <input type="file" onchange="document.getElementById('addv').disabled=false" />
                                <button id="addv" disabled onclick="attachStart()">Add to video</button>
                            </div>
                        </div>
                        <textarea placeholder="Describe a video..."></textarea>
                        <button aria-label="Generate" onclick="sub()"></button>
                        <script>
                        window.hasStartFrame = false;
                        function attachStart() {{
                            window.hasStartFrame = true;
                            document.getElementById('up').style.display = 'none';
                            document.getElementById('addsf').style.display = 'none';
                            document.getElementById('remsf').style.display = 'inline-block';
                            document.getElementById('addv').disabled = true;
                        }}
                        function clearStart() {{
                            window.hasStartFrame = false;
                            document.getElementById('remsf').style.display = 'none';
                            document.getElementById('addsf').style.display = 'inline-block';
                        }}
                        function sub() {{
                            if (!window.hasStartFrame) return;
                            const txt = document.querySelector('textarea').value;
                            fetch('/api/gen/{acct}', {{method:'POST', body: JSON.stringify({{prompt: txt}})}});
                            document.querySelector('textarea').value = '';
                        }}
                        </script></body></html>"""
                    self._send(200, "text/html", html.encode())
                    return

                m_api = _re.match(r"^/api/projects/(acct-[12])/batches", self.path)
                if m_api:
                    acct = m_api.group(1)
                    now = _time.monotonic()
                    with sub_lock:
                        subs = list(sub_map[acct])
                    batches = []
                    for idx, sub in enumerate(subs, 1):
                        ready = (now - sub["at"]) >= 0.2
                        batches.append(
                            {
                                "id": f"b-{acct}-{idx}",
                                "type": "videos",
                                "prompt": sub["prompt"],
                                "isComplete": ready,
                                "needsPolling": not ready,
                                "content": [
                                    {
                                        "contentItemId": f"b-{acct}-{idx}-content-0",
                                        "orderIndex": 0,
                                        "videoUrl": "/media.mp4" if ready else None,
                                        "isLoading": not ready,
                                        "error": None,
                                    }
                                ],
                            }
                        )
                    self._send(200, "application/json", json.dumps({"batches": batches}).encode())
                    return

                if _re.match(r"^/projects/acct-[12]/content/", self.path):
                    html = """<!doctype html><html><body>
                    <video src="/media.mp4" controls preload="metadata"></video>
                    <button aria-label="Download" onclick="location.href='/media.mp4?dl=1'"></button>
                    </body></html>"""
                    self._send(200, "text/html", html.encode())
                elif self.path.startswith("/media.mp4"):
                    headers = {"Content-Disposition": 'attachment; filename="take.mp4"'} if "dl=" in self.path else {}
                    self._send(200, "video/mp4", mp4_bytes, headers)
                else:
                    self._send(404, "text/plain", b"404")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length else "{}"
                m_gen = _re.match(r"^/api/gen/(acct-[12])$", self.path)
                if m_gen:
                    acct = m_gen.group(1)
                    with sub_lock:
                        sub_map[acct].append({"prompt": json.loads(raw).get("prompt", ""), "at": _time.monotonic()})
                self._send(200, "application/json", b'{"ok":true}')

            def _send(self, code, mime, data, headers=None):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url1 = f"http://127.0.0.1:{server.server_port}/projects/acct-1"
        url2 = f"http://127.0.0.1:{server.server_port}/projects/acct-2"
        c.save(
            proj.with_name("browser-context.json"),
            {
                "vibes_project_url": url1,
                "vibes_project_id": "acct-1",
                "vibes_project_url_2": url2,
                "vibes_project_id_2": "acct-2",
            },
        )
        open_calls: list[tuple] = []
        open_lock = threading.Lock()

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            with open_lock:
                open_calls.append((profile_dir, download_dir))
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.root / "dl")
                finally:
                    context.close()
                    browser.close()

        return proj, url1, url2, sub_map, open_calls, fake_open_session

    def test_vibes_dual_account_parallel_split_and_selection_integrity(self):
        prof2 = self.root / ".local/chrome-profile-2"
        (prof2 / "Default").mkdir(parents=True, exist_ok=True)

        # Verify 120-scene midpoint split assigns strict 1..60 and 61..120 with zero overlap.
        plan_120 = {"scenes": [{"scene": i} for i in range(1, 121)]}
        p1_list, p2_list = vibes_runner._partition_scenes_for_dual_accounts(
            plan_120, plan_120["scenes"], {"vibes_batches": {}}, "acct-2"
        )
        self.assertEqual(list(range(1, 61)), [s["scene"] for s in p1_list])
        self.assertEqual(list(range(61, 121)), [s["scene"] for s in p2_list])
        self.assertEqual(set(), {s["scene"] for s in p1_list} & {s["scene"] for s in p2_list})

        proj, url1, url2, sub_map, open_calls, fake_open_session = self._run_dual_account_server(
            project_slug="vp-dual", shots=4
        )
        compiled_prompts = c.read(proj.with_name("visual-prompts.json"))["motions"]
        sheets_by_scene = {1: self.root / "s1.png", 2: self.root / "s2.png", 3: self.root / "s3.png", 4: self.root / "s4.png"}
        for p in sheets_by_scene.values():
            _png_file(p)

        def fake_vlm(prompt, images):
            return {
                "takes": {
                    "1": {"verdict": "pass", "start": "ok", "middle": "ok", "end": "ok", "motion": "smooth", "speech": "n/a", "continuity": "exact"},
                    "2": {"verdict": "reject", "start": "n/a", "middle": "n/a", "end": "n/a", "motion": "n/a", "speech": "n/a", "continuity": "n/a"},
                    "3": {"verdict": "reject", "start": "n/a", "middle": "n/a", "end": "n/a", "motion": "n/a", "speech": "n/a", "continuity": "n/a"},
                    "4": {"verdict": "reject", "start": "n/a", "middle": "n/a", "end": "n/a", "motion": "n/a", "speech": "n/a", "continuity": "n/a"},
                },
                "selected_take": 1,
            }

        with patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner._capture_take_contact_sheets", return_value=({1: sheets_by_scene[1]}, {})), \
             patch("runtime.vibes_runner.open_session", fake_open_session):
            res = vibes_runner.run_vibes(
                proj,
                download_dir=self.root / "dl",
                vision_fn=fake_vlm,
                submit_gap_seconds=0.2,
                max_in_flight=2,
                poll_seconds=0.05,
                timeout_seconds=10,
            )

        self.assertTrue(res["dual_accounts"])
        self.assertEqual(url1, res["vibes_project_url"])
        self.assertEqual(url2, res["vibes_project_url_2"])
        self.assertEqual(4, res["selected_scenes"])
        self.assertEqual(2, len(open_calls))
        profiles = [c_prof for c_prof, _ in open_calls]
        dl_dirs = [Path(c_dl) for _, c_dl in open_calls]
        self.assertIn(None, profiles)
        self.assertIn(prof2.resolve(), profiles)
        self.assertIn((self.root / "dl").resolve(), dl_dirs)
        self.assertIn((self.root / "dl/account-2").resolve(), dl_dirs)
        # Strict non-overlapping split: acct-1 runs Scenes 1..2, acct-2 runs Scenes 3..4.
        self.assertEqual(2, len(sub_map["acct-1"]))
        self.assertEqual(2, len(sub_map["acct-2"]))
        a1_prompts = {row["prompt"] for row in sub_map["acct-1"]}
        a2_prompts = {row["prompt"] for row in sub_map["acct-2"]}
        self.assertIn(compiled_prompts["1"]["prompt"].splitlines()[1], "\n".join(a1_prompts))
        self.assertIn(compiled_prompts["3"]["prompt"].splitlines()[1], "\n".join(a2_prompts))

        final_state = c.read(proj.with_name("state.json"))
        for idx in range(1, 5):
            sel = final_state["selections"][str(idx)]
            self.assertTrue(c.checked_file(proj, sel).is_file())

    def test_vibes_dual_account_pinned_resume_and_capture_detach_recovery(self):
        # 1. Verify pinned batches stay owned by their Vibes project while remaining scenes split strictly.
        plan_4 = {"scenes": [{"scene": i} for i in range(1, 5)]}
        resumed_state = {
            "vibes_batches": {
                "2": {
                    "active_batch_id": "b-pin-2",
                    "batches": {
                        "b-pin-2": {"id": "b-pin-2", "phase": "submitted", "url": "https://vibes.ai/projects/acct-2"}
                    },
                }
            }
        }
        p1, p2 = vibes_runner._partition_scenes_for_dual_accounts(
            plan_4, plan_4["scenes"], resumed_state, "acct-2"
        )
        self.assertEqual([1], [s["scene"] for s in p1])
        self.assertEqual([2, 3, 4], [s["scene"] for s in p2])

        # 2. Verify _capture_take_contact_sheets recovers gracefully when <video> detaches mid-seek.
        (self.root / "detach.html").write_text(
            '<html><body><video id="v" controls width="160" height="120"></video>'
            '<script>setTimeout(()=>{const el=document.getElementById("v"); if(el) el.remove();}, 50);</script>'
            '</body></html>',
            encoding="utf-8",
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), __import__("functools").partial(__import__("http.server").server.SimpleHTTPRequestHandler, directory=str(self.root)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                def fake_eval(js, *args, **kwargs):
                    if "readyState" in js:
                        return {"ready": 4, "duration": 5.0}
                    if "removeAttribute" in js:
                        return True
                    if "seeked" in js:
                        raise TimeoutError("detached video element")
                    return True

                fake_video = MagicMock()
                fake_video.is_visible.return_value = True
                fake_video.evaluate.side_effect = fake_eval
                with patch.object(page, "locator", return_value=MagicMock(first=fake_video)):
                    sheets, unavail = vibes_runner._capture_take_contact_sheets(
                        page, self.root, 5, "b-detach", [f"http://127.0.0.1:{server.server_port}/detach.html"]
                    )
                self.assertEqual({}, sheets)
                self.assertIn(1, unavail)
                self.assertIn("detached", unavail[1].lower())
            finally:
                context.close()
                browser.close()

    def test_pipelined_reloads_composer_after_cooldown_and_respects_initial_delay(self):
        import time as _time

        proj = self._setup_multi_shot_project("vp-cooldown-reload", shots=1)
        state = c.read(proj.with_name("state.json"))
        plan_data = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        base_url = "https://vibes.ai/projects/vp-cr"

        page = MagicMock()
        page.is_closed.return_value = False
        page.url = base_url
        page.context = MagicMock()
        page.wait_for_timeout.side_effect = lambda ms: _time.sleep(ms / 1000.0)

        submit_times = []

        def fake_submit(*args, **kwargs):
            submit_times.append(_time.monotonic())
            if len(submit_times) == 1:
                raise vibes_runner._VibesRateLimited("Generation limit banner active", generation_limit=True)
            return {
                "id": "b-cr-1",
                "phase": "generated",
                "take_urls": [f"{base_url}/content/b-cr-1-content-0"],
            }

        t0 = _time.monotonic()
        with patch("runtime.vibes_runner._submit_vibes_batch", side_effect=fake_submit), \
             patch("runtime.vibes_runner._sync_batch_takes", side_effect=lambda *a, **k: [a[3][0]] if a[3] else []), \
             patch("runtime.vibes_runner._review_and_download_batch", return_value=True), \
             patch("runtime.vibes_runner._wait_for_vibes_composer"):
            vibes_runner._run_pipelined_vibes(
                page,
                proj,
                plan_data,
                plan_data["scenes"],
                compiled,
                state,
                base_url,
                self.root / "dl-cr",
                lambda *a, **k: {},
                max_replacements=0,
                timeout_seconds=10,
                submit_gap_seconds=0.15,
                max_in_flight=1,
                poll_seconds=0.05,
                initial_delay_seconds=0.25,
            )

        self.assertEqual(2, len(submit_times))
        self.assertGreaterEqual(submit_times[0] - t0, 0.22)
        # Expect one goto(base_url) on catching _VibesRateLimited AND a second fresh goto(base_url) on wake-up.
        goto_urls = [call.args[0] for call in page.goto.call_args_list]
        self.assertEqual([base_url, base_url], goto_urls)


if __name__ == "__main__":
    unittest.main()
