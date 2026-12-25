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

    def test_wrong_start_frame_and_server_cooldown_and_fresh_vibes_reset(self):
        state = c.read(self.proj.with_name("state.json"))
        state["vibes_batches"] = {"1": {"active_batch_id": "b-wf", "batches": {"b-wf": {"id": "b-wf"}}}}
        attempts_used = {1: 0}
        scene = self.plan_data["scenes"][0]

        # 1. Wrong start frame error retries cleanly without consuming replacement_batches.
        wf_batch = {
            "id": "b-wf",
            "take_urls": [],
            "provider_error": "Vibes attached wrong start frame source(s): batch-01-content-3",
        }
        next_prompt = vibes_runner._prepare_retry_or_raise(
            self.proj, state, scene, "ORIG_PROMPT", wf_batch, attempts_used, max_replacements=1
        )
        self.assertEqual("ORIG_PROMPT", next_prompt)
        self.assertEqual(0, attempts_used[1])
        self.assertEqual([], state.get("replacement_batches", {}).get("1", []))
        self.assertEqual(1, state["vibes_batches"]["1"]["wrong_frame_retry_count"])

        # 2. Server cooldown errors match "All video generation submissions failed" and "Something went wrong".
        srv_batch = {"id": "b-srv", "take_urls": [], "provider_error": "All video generation submissions failed"}
        self.assertTrue(vibes_runner._is_vibes_transient_cooldown_error(srv_batch))
        self.assertEqual(75.0, vibes_runner._transient_cooldown_seconds(60.0, 1))
        self.assertEqual(150.0, vibes_runner._transient_cooldown_seconds(60.0, 2))
        self.assertAlmostEqual(0.45, vibes_runner._transient_cooldown_seconds(0.3, 1))

        # 3. reset_vibes_state clears old Vibes project URLs while keeping Flow assets intact.
        ctx_file = self.proj.with_name("browser-context.json")
        c.save(
            ctx_file,
            {
                "project_id": "flow-1",
                "flow_project_url": "https://flow.google.com/project/flow-1",
                "vibes_project_id": "vp-old-1",
                "vibes_project_url": "https://vibes.ai/projects/vp-old-1",
                "vibes_project_id_2": "vp-old-2",
                "vibes_project_url_2": "https://vibes.ai/projects/vp-old-2",
            },
        )
        state = c.read(self.proj.with_name("state.json"))
        state["selections"] = {"1": {"file": "videos/s1.mp4", "sha256": "abc", "plan_sha256": c.plan_hash(self.plan_data)}}
        c.update(self.proj, state)

        res_rem = vibes_runner.reset_vibes_state(self.proj, clear_selections=False, close_browsers=False)
        ctx_after = c.read(ctx_file)
        self.assertEqual("flow-1", ctx_after["project_id"])
        self.assertNotIn("vibes_project_url", ctx_after)
        self.assertNotIn("vibes_project_url_2", ctx_after)
        self.assertIn("1", c.read(self.proj.with_name("state.json"))["selections"])
        self.assertEqual(2, len(res_rem["cleared_vibes_urls"]))

        res_all = vibes_runner.reset_vibes_state(self.proj, clear_selections=True, close_browsers=False)
        self.assertTrue(res_all["cleared_all_scenes"])
        self.assertEqual({}, c.read(self.proj.with_name("state.json"))["selections"])

    def test_fallback_prompts_sanitize_camera_and_minimal_ambient_strips_character_nouns(self):
        scene = {
            "scene": 10,
            "action": "Pale ghost child stands beside hanging chain.",
            "motion_prompt": "Ghost child points toward bell beside hanging chain.",
            "camera": "Locked medium shot at eye level, slow pan right following Rohan placing the wrapped bell toward ghost child.",
        }
        safe_p = vibes_runner._safe_retry_motion_prompt(scene, "old")
        self.assertNotIn("ghost child", safe_p.lower())
        self.assertNotIn("pale pale", safe_p.lower())
        self.assertNotIn("hanging chain", safe_p.lower())
        self.assertNotIn(".:", safe_p)
        self.assertIn("pale floating figure", safe_p.lower())

        ambient_p = vibes_runner._minimal_ambient_motion_prompt(scene)
        self.assertIn("Locked medium shot at eye level, slow pan right", ambient_p)
        self.assertNotIn("Rohan", ambient_p)
        self.assertNotIn("wrapped bell", ambient_p)
        self.assertNotIn("ghost child", ambient_p.lower())
        self.assertNotIn("..", ambient_p)

        push_ambient = vibes_runner._minimal_ambient_motion_prompt(
            {"scene": 2, "camera": "Slow cinematic push-in toward @CHAR-02-MAA.", "audio_mode": "narration"}
        )
        self.assertIn("Slow cinematic push-in", push_ambient)
        self.assertNotIn("@CHAR", push_ambient)
        self.assertNotIn("MAA", push_ambient)

    def test_pipelined_defers_single_scene_camera_only_failure_until_remaining_scenes_finish(self):
        plan_obj = c.read(self.proj)
        plan_obj["scenes"] = plan_obj["scenes"][:2]
        plan_obj["script"] = plan_obj["script"][:2]
        c.accept_plan(plan_obj, self.state, "option-a")
        c.save(self.proj, plan_obj)
        c.save(self.proj.with_name("state.json"), self.state)
        visual_prompts.compile_plan(self.proj)
        compiled = c.read(self.proj.with_name("visual-prompts.json"))
        scene1_id = 1
        state = c.read(self.proj.with_name("state.json"))
        state["vibes_batches"] = {
            str(scene1_id): {
                "active_batch_id": "b-cam-1",
                "batches": {
                    "b-cam-1": {
                        "id": "b-cam-1",
                        "phase": "submitted",
                        "submitted_prompt": vibes_runner._camera_only_motion_prompt(),
                        "take_urls": [],
                    }
                },
            }
        }
        c.save(self.proj.with_name("state.json"), state)

        fake_page = MagicMock(url="https://vibes.ai/projects/vp-1")
        fake_page.is_closed.return_value = False
        review_page = MagicMock(url="https://vibes.ai/projects/vp-1")
        review_page.is_closed.return_value = False

        def fake_submit(page, path, scene_num, opening_file, motion_prompt, st, **kwargs):
            batch = {"id": f"b-{scene_num}-ok", "phase": "submitted", "submitted_prompt": motion_prompt, "take_urls": ["https://vibes.ai/content/2-0"]}
            st.setdefault("vibes_batches", {}).setdefault(str(scene_num), {"batches": {}})["batches"][batch["id"]] = batch
            st["vibes_batches"][str(scene_num)]["active_batch_id"] = batch["id"]
            return batch

        def fake_sync(page, path, st, in_flight, project_base, project_id, **kwargs):
            done = []
            for entry in list(in_flight):
                sc_num = entry["scene"]["scene"]
                batch = entry["batch"]
                if sc_num == scene1_id:
                    batch["phase"] = "generated"
                    batch["provider_error"] = "This content could not be generated. Please try a different prompt."
                    batch["take_urls"] = []
                else:
                    batch["phase"] = "generated"
                done.append(entry)
            return done

        def fake_dl(page, path, sc, batch, st, dl_dir, winner, take_urls, current_hash):
            st.setdefault("selections", {})[str(sc["scene"])] = {"take": winner, "plan_sha256": current_hash}
            vibes_runner._save_state(path, st)

        with patch("runtime.vibes_runner._open_review_page", return_value=(review_page, False)), \
             patch("runtime.vibes_runner._submit_vibes_batch", side_effect=fake_submit), \
             patch("runtime.vibes_runner._sync_batch_takes", side_effect=fake_sync), \
             patch("runtime.vibes_runner._capture_take_contact_sheets", return_value=({}, {})), \
             patch("runtime.vision_fallback.review_vibes_takes", return_value={"takes": {"1": {"verdict": "pass", "start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "N/A", "continuity": "ok"}}, "selected_take": 1}), \
             patch("runtime.vibes_runner._download_and_select_winner", side_effect=fake_dl):
            with self.assertRaisesRegex(RuntimeError, "Scene 1:.*camera-only"):
                vibes_runner._run_pipelined_vibes(
                    fake_page,
                    self.proj,
                    plan_obj,
                    plan_obj["scenes"],
                    compiled,
                    state,
                    "https://vibes.ai/projects/vp-1",
                    self.root / "dl",
                    lambda *a, **kw: {"takes": {"1": {"verdict": "pass"}}, "selected_take": 1},
                    max_replacements=1,
                    timeout_seconds=60,
                    submit_gap_seconds=0.0,
                    max_in_flight=2,
                    poll_seconds=0.05,
                )
        final_state = c.read(self.proj.with_name("state.json"))
        self.assertIn("2", final_state["selections"])

    def test_run_vibes_auto_recompiles_stale_compiler_version(self):
        vp_path = self.proj.with_name("visual-prompts.json")
        vp = c.read(vp_path)
        vp.pop("compiler_version", None)
        c.save(vp_path, vp)

        fake_ctx = MagicMock()
        fake_ctx.pages = [MagicMock(url="https://vibes.ai/projects/vp-1")]
        fake_ctx.pages[0].is_closed.return_value = False

        @contextmanager
        def fake_open(*args, **kwargs):
            yield fake_ctx, self.root / "dl"

        def mark_all(page, path, plan_obj, scene, batch, state, dl_dir, vision_fn, **kwargs):
            state.setdefault("selections", {})[str(scene["scene"])] = {"plan_sha256": c.plan_hash(plan_obj)}
            return True

        with patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.open_session", fake_open), \
             patch("runtime.vibes_runner._ensure_vibes_project", return_value={"vibes_project_url": "https://vibes.ai/projects/vp-1"}), \
             patch("runtime.vibes_runner.compile_plan", wraps=visual_prompts.compile_plan) as compile_spy, \
             patch("runtime.vibes_runner._configure_and_submit_batch", return_value={"id": "b1", "phase": "generated", "take_urls": ["https://vibes.ai/content/1"]}), \
             patch("runtime.vibes_runner._review_and_download_batch", side_effect=mark_all):
            vibes_runner.run_vibes(self.proj, secondary_profile_dir=False, submit_gap_seconds=0.0)
        compile_spy.assert_called_once_with(self.proj)
        self.assertEqual(visual_prompts.COMPILER_VERSION, c.read(vp_path).get("compiler_version"))

    def test_rewrite_motion_prompt_from_approved_uses_selected_examples_and_sanitizes(self):
        plan_obj = plan(shots=3)
        st_obj = dict(self.state)
        c.accept_plan(plan_obj, st_obj, "option-a")
        c.save(self.proj, plan_obj)
        c.save(self.proj.with_name("state.json"), st_obj)
        c.save(self.proj.with_name("semantic-review.json"), review(plan_obj))
        visual_prompts.compile_plan(self.proj)
        compiled = c.read(self.proj.with_name("visual-prompts.json"))
        current_hash = c.plan_hash(plan_obj)
        st_obj["selections"] = {
            "1": {"plan_sha256": current_hash},
            "2": {"plan_sha256": current_hash},
        }
        seen_prompts = []

        def fake_llm(prompt, **kwargs):
            seen_prompts.append(prompt)
            return {
                "prompt": (
                    "### HEADER\n"
                    "2D semi-realistic cel-shaded cartoon illustration, bold clean outlines, teal-amber lighting.\n"
                    "ACTION: A ghost child holds still gently beside a hanging chain.\n"
                    "CAMERA: Locked medium shot at eye level, slow dolly push-in.\n"
                    "PHYSICS & EFFECTS: Warm lamp flicker and drifting dust motes."
                )
            }

        rewritten = vibes_runner._rewrite_motion_prompt_from_approved(
            plan_obj["scenes"][2],
            plan_obj,
            compiled,
            st_obj,
            compiled["motions"]["3"]["prompt"],
            "All video generation submissions failed",
            llm_fn=fake_llm,
        )
        self.assertEqual(1, len(seen_prompts))
        self.assertIn(compiled["motions"]["1"]["prompt"], seen_prompts[0])
        self.assertIn(compiled["motions"]["2"]["prompt"], seen_prompts[0])
        self.assertNotIn("### HEADER", rewritten)
        self.assertNotIn("ghost child", rewritten.lower())
        self.assertNotIn("hanging chain", rewritten.lower())
        self.assertIn("pale floating figure", rewritten.lower())
        self.assertIn("suspended brass fixture", rewritten.lower())
        self.assertIn("mouths calmly closed", rewritten.lower())

    def test_dual_account_defers_failing_scene_and_single_scene_spills_to_account2(self):
        prof2 = self.root / ".local/chrome-profile-2"
        (prof2 / "Default").mkdir(parents=True, exist_ok=True)
        plan_obj = plan(shots=4)
        st_obj = c.read(self.proj.with_name("state.json"))
        c.accept_plan(plan_obj, st_obj, "option-a")
        c.save(self.proj, plan_obj)
        c.save(self.proj.with_name("semantic-review.json"), review(plan_obj))
        current_hash = c.plan_hash(plan_obj)
        for key in ("CHAR-01-MEERA", "BG-01-ROOM", "opening-001", "opening-002", "opening-003", "opening-004"):
            img = _png_file(self.proj.parent / f"{key}.png")
            item = c.import_file(self.proj, img, "assets", key)
            item.update(
                plan_sha256=current_hash,
                provider_asset_id=f"media-{key}",
                provenance={
                    "status": "verified-original",
                    "sha256": item["sha256"],
                    "provider_project_id": "p1",
                    "provider_media_id": f"media-{key}",
                    "submission_receipt": f"job-{key}",
                },
            )
            st_obj["assets"][key] = item
        c.save(self.proj.with_name("state.json"), st_obj)
        visual_prompts.compile_plan(self.proj)
        c.save(
            self.proj.with_name("browser-context.json"),
            {
                "vibes_project_url": "https://vibes.ai/projects/acct-1",
                "vibes_project_id": "acct-1",
                "vibes_project_url_2": "https://vibes.ai/projects/acct-2",
                "vibes_project_id_2": "acct-2",
            },
        )

        open_log = []
        submit_log = []
        log_lock = threading.Lock()
        pass_review = {
            "takes": {"1": {"verdict": "pass", "start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "N/A", "continuity": "ok"}},
            "selected_take": 1,
        }

        @contextmanager
        def fake_open(profile_dir=None, *, headless=False, download_dir=None):
            acct = "acct-2" if profile_dir is not None and Path(profile_dir).resolve() == prof2.resolve() else "acct-1"
            with log_lock:
                open_log.append(acct)
            ctx = MagicMock()
            pg = MagicMock(url=f"https://vibes.ai/projects/{acct}")
            pg.is_closed.return_value = False
            ctx.pages = [pg]
            ctx.new_page.return_value = pg
            yield ctx, Path(download_dir or self.root / "dl")

        def fake_ensure(page, path_arg, ctx_arg, *, url_key="vibes_project_url", id_key="vibes_project_id", profile_label=""):
            acct = "acct-2" if url_key == "vibes_project_url_2" else "acct-1"
            return {url_key: f"https://vibes.ai/projects/{acct}", id_key: acct}

        def fake_submit(page, path_arg, scene_num, opening_file, motion_prompt, st, **kwargs):
            acct = "acct-2" if "acct-2" in page.url else "acct-1"
            with log_lock:
                submit_log.append((acct, scene_num, motion_prompt))
                sub_idx = len(submit_log)
            bid = f"b-{acct}-{scene_num}-{sub_idx}"
            batch = {
                "id": bid,
                "phase": "submitted",
                "url": f"https://vibes.ai/projects/{acct}",
                "submitted_prompt": motion_prompt,
                "take_urls": [f"https://vibes.ai/projects/{acct}/content/{scene_num}-0"],
            }
            with vibes_runner._STATE_LOCK:
                node = st.setdefault("vibes_batches", {}).setdefault(str(scene_num), {"batches": {}})
                node.setdefault("batches", {})[bid] = batch
                node["active_batch_id"] = bid
            return batch

        def fake_sync(page, path_arg, st, in_flight, project_base, project_id, **kwargs):
            done = []
            for entry in list(in_flight):
                sc_num = entry["scene"]["scene"]
                batch = entry["batch"]
                if sc_num == 3 and project_id == "acct-2":
                    batch["phase"] = "generated"
                    batch["provider_error"] = "All video generation submissions failed"
                    batch["take_urls"] = []
                else:
                    batch["phase"] = "generated"
                done.append(entry)
            return done

        def fake_dl(page, path_arg, sc, batch, st, dl_dir, winner, take_urls, chash):
            with vibes_runner._STATE_LOCK:
                st.setdefault("selections", {})[str(sc["scene"])] = {"take": winner, "plan_sha256": chash}
                vibes_runner._save_state(path_arg, st)

        rewrite_calls = []

        def fake_rewrite(prompt, **kwargs):
            rewrite_calls.append(prompt)
            return {
                "prompt": (
                    "2D semi-realistic cel-shaded cartoon illustration, bold clean outlines, moody teal-amber lighting.\n"
                    "ACTION: Gentle natural posture beside the glowing warm lamp.\n"
                    "CAMERA: Locked medium shot at eye level, slow dolly push-in.\n"
                    "PHYSICS & EFFECTS: Subtle warm lamp flicker and drifting dust motes.\n"
                    "PERFORMANCE RULE: Keep framing steady and all characters' mouths calmly closed with no speech."
                )
            }

        with patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.open_session", fake_open), \
             patch("runtime.vibes_runner._ensure_vibes_project", side_effect=fake_ensure), \
             patch("runtime.vibes_runner._wait_for_vibes_composer", return_value=None), \
             patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._submit_vibes_batch", side_effect=fake_submit), \
             patch("runtime.vibes_runner._sync_batch_takes", side_effect=fake_sync), \
             patch("runtime.vibes_runner._capture_take_contact_sheets", return_value=({}, {})), \
             patch("runtime.vision_fallback.review_vibes_takes", return_value=pass_review), \
             patch("runtime.vibes_runner._download_and_select_winner", side_effect=fake_dl):
            res = vibes_runner.run_vibes(
                self.proj,
                download_dir=self.root / "dl",
                submit_gap_seconds=0.0,
                max_in_flight=2,
                poll_seconds=0.02,
                timeout_seconds=10,
                llm_rewrite_fn=fake_rewrite,
            )

        self.assertEqual(4, res["selected_scenes"])
        final_state = c.read(self.proj.with_name("state.json"))
        self.assertEqual({"1", "2", "3", "4"}, set(final_state["selections"].keys()))
        # Phase 1 opened acct-1 & acct-2; Phase 2 moved Scene 3 onto healthy acct-1 AFTER Scene 4 finished!
        self.assertEqual("acct-1", open_log[-1])
        self.assertEqual(("acct-1", 3), (submit_log[-1][0], submit_log[-1][1]))
        self.assertIn("Gentle natural posture beside the glowing warm lamp", submit_log[-1][2])
        self.assertTrue(any(sc == 4 for _, sc, _ in submit_log[:-1]))

        # Part B: single remaining pending scene fails on Account 1 and automatically spills to Account 2.
        st_b = c.read(self.proj.with_name("state.json"))
        st_b["selections"].pop("4", None)
        st_b["vibes_batches"].pop("4", None)
        c.save(self.proj.with_name("state.json"), st_b)
        open_log.clear()
        submit_log.clear()

        def fake_seq_submit(page, path_arg, scene_num, opening_file, motion_prompt, st, **kwargs):
            acct = "acct-2" if "acct-2" in page.url else "acct-1"
            submit_log.append((acct, scene_num, motion_prompt))
            bid = f"seq-{acct}-{len(submit_log)}"
            if acct == "acct-1":
                b = {"id": bid, "phase": "generated", "take_urls": [], "provider_error": "All video generation submissions failed", "submitted_prompt": motion_prompt}
            else:
                b = {"id": bid, "phase": "generated", "take_urls": [f"https://vibes.ai/projects/{acct}/content/{scene_num}-0"], "submitted_prompt": motion_prompt}
            node = st.setdefault("vibes_batches", {}).setdefault(str(scene_num), {"batches": {}})
            node.setdefault("batches", {})[bid] = b
            node["active_batch_id"] = bid
            return b

        def fake_seq_review(page, path_arg, plan_arg, sc, batch, st, dl_dir, vfn, **kwargs):
            if batch.get("take_urls"):
                st.setdefault("selections", {})[str(sc["scene"])] = {"take": 1, "plan_sha256": current_hash}
                vibes_runner._save_state(path_arg, st)
                return True
            return False

        with patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.open_session", fake_open), \
             patch("runtime.vibes_runner._ensure_vibes_project", side_effect=fake_ensure), \
             patch("runtime.vibes_runner._wait_for_vibes_composer", return_value=None), \
             patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._configure_and_submit_batch", side_effect=fake_seq_submit), \
             patch("runtime.vibes_runner._review_and_download_batch", side_effect=fake_seq_review):
            res2 = vibes_runner.run_vibes(
                self.proj,
                download_dir=self.root / "dl",
                submit_gap_seconds=0.0,
                max_in_flight=2,
                poll_seconds=0.02,
                timeout_seconds=10,
                llm_rewrite_fn=fake_rewrite,
            )

        self.assertEqual(4, res2["selected_scenes"])
        self.assertEqual(["acct-1", "acct-2"], open_log)
        self.assertEqual("acct-2", submit_log[-1][0])
        self.assertEqual(4, submit_log[-1][1])

    def test_prompt_error_triggers_chatgpt_thread_rewrite_and_preserves_handles(self):
        from runtime import chatgpt_runner

        proj = self._setup_multi_shot_project("vp-cg-rewrite", shots=2)
        state = c.read(proj.with_name("state.json"))
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        thread_url = "https://chatgpt.com/c/6b12d9bd-b160-83ee-a5dd-e93b3b7a56d3"
        c.save(proj.with_name("browser-context.json"), {"chatgpt_thread_url": thread_url})

        sent_payloads = []
        vibes_tab = MagicMock()
        chat_tab = MagicMock()
        chat_tab.url = thread_url
        fake_ctx = MagicMock()
        fake_ctx.new_page.return_value = chat_tab

        def fake_send(pg, text, **kwargs):
            sent_payloads.append(text)
            return (
                'Sure, here is a safer rewritten version:\n\n```text\n'
                '2D flat cel-shaded cartoon illustration. @CHAR-01-RADHIKA and @CHAR-03-DEAD-PATIENT '
                'hold calmly still as warm lamp light flickers across the room.\n```\n\n'
                'Let me know if you want changes.',
                thread_url,
            )

        with patch("runtime.chatgpt_runner._ensure_chatgpt_ready") as ensure_mock, \
             patch("runtime.chatgpt_runner._send_and_wait_reply", side_effect=fake_send):
            rewritten_direct = chatgpt_runner.rewrite_prompt_in_thread(
                proj,
                "Original scary prompt with @CHAR-03-DEAD-PATIENT",
                context=fake_ctx,
                page=vibes_tab,
                timeout_seconds=15,
            )

        ensure_mock.assert_called_once()
        self.assertIn("Original scary prompt with @CHAR-03-DEAD-PATIENT", sent_payloads[0])
        self.assertTrue(sent_payloads[0].endswith("Rewrite this prompt."))
        self.assertIn("@CHAR-03-DEAD-PATIENT", rewritten_direct)
        self.assertNotIn("Here is", rewritten_direct)
        self.assertNotIn("Let me know", rewritten_direct)
        chat_tab.close.assert_called_once()
        vibes_tab.bring_to_front.assert_called_once()

        # Verify _apply_moderation_rewrites preserves @CHAR-03-DEAD-PATIENT while sanitizing prose.
        sanitized = vibes_runner._apply_moderation_rewrites("@CHAR-03-DEAD-PATIENT lies dead beside blood.")
        self.assertIn("@CHAR-03-DEAD-PATIENT", sanitized)
        self.assertNotIn("beside blood", sanitized)

        # Verify _prepare_retry_or_raise routes moderation error through chatgpt_rewrite_fn (and skips on rate-limit).
        cg_calls = []
        state["vibes_batches"] = {"1": {"active_batch_id": "b-mod", "batches": {"b-mod": {"id": "b-mod"}}}}
        mod_prompt = vibes_runner._prepare_retry_or_raise(
            proj,
            state,
            plan_obj["scenes"][0],
            "Flagged horror prompt",
            {"id": "b-mod", "take_urls": [], "provider_error": "This content could not be generated. Please try a different prompt."},
            {1: 0},
            1,
            plan=plan_obj,
            compiled=compiled,
            chatgpt_rewrite_fn=lambda p: (cg_calls.append(p) or "Rewritten safe prompt from ChatGPT"),
        )
        self.assertEqual(["Flagged horror prompt"], cg_calls)
        self.assertEqual("Rewritten safe prompt from ChatGPT", mod_prompt)

        state["vibes_batches"]["1"]["active_batch_id"] = "b-rl"
        state["vibes_batches"]["1"]["batches"]["b-rl"] = {"id": "b-rl"}
        rl_prompt = vibes_runner._prepare_retry_or_raise(
            proj,
            state,
            plan_obj["scenes"][0],
            mod_prompt,
            {"id": "b-rl", "take_urls": [], "provider_error": "Too many requests. Please wait."},
            {1: 1},
            1,
            plan=plan_obj,
            compiled=compiled,
            chatgpt_rewrite_fn=lambda p: (cg_calls.append(p) or "Should not run on rate limit"),
        )
        self.assertEqual(mod_prompt, rl_prompt)
        self.assertEqual(1, len(cg_calls))

    def test_ensure_vibes_project_retries_transient_nav_and_uses_per_account_url_key(self):
        page = MagicMock()
        page.is_closed.return_value = False
        page.url = "about:blank"
        attempts = {"n": 0}

        def fake_goto(url, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("Page.goto: net::ERR_INVALID_AUTH_CREDENTIALS at https://vibes.ai/")
            page.url = "https://vibes.ai/projects/acct2-saved"

        page.goto.side_effect = fake_goto
        login_loc = MagicMock()
        login_loc.count.return_value = 0
        create_loc = MagicMock()
        create_loc.is_visible.return_value = False

        def fake_locator(sel):
            wrap = MagicMock()
            wrap.first = login_loc if "Log in" in sel else create_loc
            return wrap

        page.locator.side_effect = fake_locator
        proj = self._setup_multi_shot_project("vp-nav-retry", shots=1)
        ctx_data = {
            "vibes_project_url": "https://vibes.ai/projects/acct1-other",
            "vibes_project_id": "acct1-other",
            "vibes_project_url_2": "https://vibes.ai/projects/acct2-saved",
            "vibes_project_id_2": "acct2-saved",
        }
        updated = vibes_runner._ensure_vibes_project(
            page,
            proj,
            ctx_data,
            url_key="vibes_project_url_2",
            id_key="vibes_project_id_2",
            profile_label=".local/chrome-profile-2",
            timeout_ms=5000,
        )
        self.assertEqual(2, attempts["n"])
        self.assertEqual("https://vibes.ai/projects/acct2-saved", updated["vibes_project_url_2"])
        # Ensure Account 1's URL was never navigated to.
        for call in page.goto.call_args_list:
            self.assertNotIn("acct1-other", call.args[0])

    def test_dual_account_broker_and_worker_crash_recovery(self):
        prof2 = self.root / ".local/chrome-profile-2"
        (prof2 / "Default").mkdir(parents=True, exist_ok=True)
        plan_obj = plan(shots=4)
        st_obj = dict(self.state)
        c.accept_plan(plan_obj, st_obj, "option-a")
        c.save(self.proj, plan_obj)
        c.save(self.proj.with_name("semantic-review.json"), review(plan_obj))
        current_hash = c.plan_hash(plan_obj)
        for key in ("CHAR-01-MEERA", "BG-01-ROOM", "opening-001", "opening-002", "opening-003", "opening-004"):
            img = _png_file(self.proj.parent / f"{key}.png")
            item = c.import_file(self.proj, img, "assets", key)
            item.update(
                plan_sha256=current_hash,
                provider_asset_id=f"media-{key}",
                provenance={
                    "status": "verified-original",
                    "sha256": item["sha256"],
                    "provider_project_id": "p1",
                    "provider_media_id": f"media-{key}",
                    "submission_receipt": f"job-{key}",
                },
            )
            st_obj["assets"][key] = item
        c.save(self.proj.with_name("state.json"), st_obj)
        visual_prompts.compile_plan(self.proj)
        c.save(
            self.proj.with_name("browser-context.json"),
            {
                "chatgpt_thread_url": "https://chatgpt.com/c/6b12d9bd-b160-83ee-a5dd-e93b3b7a56d3",
                "vibes_project_url": "https://vibes.ai/projects/acct-1",
                "vibes_project_id": "acct-1",
                "vibes_project_url_2": "https://vibes.ai/projects/acct-2",
                "vibes_project_id_2": "acct-2",
            },
        )

        # Part A: Account 2 crashes during startup -> Account 1 recovers Scenes 3..4 cleanly without failing run_vibes.
        open_accts = []
        handled = []
        lock = threading.Lock()

        @contextmanager
        def fake_open_crash_acct2(profile_dir=None, *, headless=False, download_dir=None):
            is_sec = profile_dir is not None and Path(profile_dir).resolve() == prof2.resolve()
            with lock:
                open_accts.append("acct-2" if is_sec else "acct-1")
            if is_sec:
                raise RuntimeError("Page.goto: net::ERR_INVALID_AUTH_CREDENTIALS at https://vibes.ai/")
            ctx = MagicMock()
            pg = MagicMock(url="https://vibes.ai/projects/acct-1")
            pg.is_closed.return_value = False
            ctx.pages = [pg]
            ctx.new_page.return_value = pg
            yield ctx, Path(download_dir or self.root / "dl")

        def fake_ensure(page, path_arg, ctx_arg, *, url_key="vibes_project_url", id_key="vibes_project_id", profile_label=""):
            return {url_key: "https://vibes.ai/projects/acct-1", id_key: "acct-1"}

        def fake_submit(page, path_arg, scene_num, opening_file, motion_prompt, st, **kwargs):
            with lock:
                handled.append(scene_num)
            bid = f"b-rec-{scene_num}"
            b = {
                "id": bid,
                "phase": "submitted",
                "url": "https://vibes.ai/projects/acct-1",
                "submitted_prompt": motion_prompt,
                "take_urls": [f"https://vibes.ai/projects/acct-1/content/{scene_num}-0"],
            }
            with vibes_runner._STATE_LOCK:
                node = st.setdefault("vibes_batches", {}).setdefault(str(scene_num), {"batches": {}})
                node.setdefault("batches", {})[bid] = b
                node["active_batch_id"] = bid
            return b

        def fake_dl(page, path_arg, sc, batch, st, dl_dir, winner, take_urls, chash):
            with vibes_runner._STATE_LOCK:
                st.setdefault("selections", {})[str(sc["scene"])] = {"take": winner, "plan_sha256": chash}
                vibes_runner._save_state(path_arg, st)

        pass_review = {
            "takes": {"1": {"verdict": "pass", "start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "N/A", "continuity": "ok"}},
            "selected_take": 1,
        }

        def fake_sync(page_arg, pa, st, inf, *a, **k):
            done = []
            for entry in list(inf):
                entry["batch"]["phase"] = "generated"
                done.append(entry)
            return done

        with patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.open_session", fake_open_crash_acct2), \
             patch("runtime.vibes_runner._ensure_vibes_project", side_effect=fake_ensure), \
             patch("runtime.vibes_runner._wait_for_vibes_composer", return_value=None), \
             patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._submit_vibes_batch", side_effect=fake_submit), \
             patch("runtime.vibes_runner._sync_batch_takes", side_effect=fake_sync), \
             patch("runtime.vibes_runner._capture_take_contact_sheets", return_value=({}, {})), \
             patch("runtime.vision_fallback.review_vibes_takes", return_value=pass_review), \
             patch("runtime.vibes_runner._download_and_select_winner", side_effect=fake_dl):
            res_rec = vibes_runner.run_vibes(
                self.proj,
                download_dir=self.root / "dl",
                submit_gap_seconds=0.0,
                max_in_flight=2,
                poll_seconds=0.02,
                timeout_seconds=10,
            )

        self.assertEqual(4, res_rec["selected_scenes"])
        self.assertEqual({1, 2, 3, 4}, set(handled))

        # Part B: Verify _ChatGPTRewriteBroker services Thread 2 on Thread 1's active context promptly,
        # then falls back to standalone profile_dir once Account 1 closes.
        broker = vibes_runner._ChatGPTRewriteBroker(self.proj, self.root / ".local/chrome-profile", timeout_seconds=5, poll_seconds=0.05)
        fake_ctx = MagicMock()
        fake_pg = MagicMock()
        broker.attach_primary(fake_ctx, fake_pg)
        seen_calls = []

        def fake_thread_rewrite(proj_arg, prompt_arg, **kwargs):
            seen_calls.append((threading.get_ident(), kwargs.get("context"), kwargs.get("profile_dir"), prompt_arg))
            return "Clean ChatGPT rewrite via broker"

        t2_out = []
        with patch("runtime.chatgpt_runner.rewrite_prompt_in_thread", side_effect=fake_thread_rewrite):
            t2 = threading.Thread(target=lambda: t2_out.append(broker.rewrite("Bad prompt 1")))
            t2.start()
            import time as _time
            _time.sleep(0.05)
            broker.service_pending()
            t2.join(timeout=2.0)
            self.assertFalse(t2.is_alive())
            self.assertEqual(["Clean ChatGPT rewrite via broker"], t2_out)
            self.assertEqual(threading.get_ident(), seen_calls[0][0])
            self.assertIs(fake_ctx, seen_calls[0][1])

            broker.drain_and_detach_before_close()
            broker.mark_primary_closed()
            caller_tid = threading.get_ident()
            after_close = broker.rewrite("Bad prompt 2")
            self.assertEqual("Clean ChatGPT rewrite via broker", after_close)
            self.assertIsNone(seen_calls[1][1])
            self.assertNotEqual(caller_tid, seen_calls[1][0])

        # Part C: Verify 'SCENE' stub prompt defense, direct MP4 URL fallback download, largest-video pick, and pick_best VLM fallback.
        scene_meta = {"scene": 3, "action": "Mahesh walks toward the tree", "camera": "Slow push-in", "audio_mode": "narration"}
        repaired_init = vibes_runner._initial_scene_motion_prompt(scene_meta, "SCENE")
        self.assertGreater(len(repaired_init), 80)
        self.assertNotEqual("SCENE", repaired_init.strip())
        repaired_resume = vibes_runner._resume_scene_motion_prompt(
            scene_meta,
            {"active_batch_id": "b1", "batches": {"b1": {"submitted_prompt": "SCENE"}}},
            "SCENE",
            [],
        )
        self.assertGreater(len(repaired_resume), 80)

        # VLM malformed JSON under pick_best=True falls back cleanly to Take 1 instead of crashing worker.
        mini_frames = [_png_file(self.root / f"mini-{i}.png", (10 * i, 20, 40)) for i in range(3)]
        mini_sheets = {
            n: vision_fallback.build_take_contact_sheet(n, mini_frames, self.root / f"mini-s-{n}.jpg")
            for n in (1, 2)
        }
        fb_pick = vision_fallback.review_vibes_takes(
            {"opening": "Tree", "action": "Walks", "camera": "Slow push-in", "ending": "Stops"},
            mini_sheets,
            vision_fn=lambda p, imgs: {"bad": "shape"},
            pick_best=True,
        )
        self.assertEqual(1, fb_pick["selected_take"])
        self.assertEqual("pass", fb_pick["takes"]["1"]["verdict"])

        # Largest visible <video> selector skips small thumbnail video at index 0.
        thumb_v = MagicMock()
        thumb_v.is_visible.return_value = True
        thumb_v.bounding_box.return_value = {"width": 96, "height": 54}
        main_v = MagicMock()
        main_v.is_visible.return_value = True
        main_v.bounding_box.return_value = {"width": 800, "height": 450}
        v_col = MagicMock()
        v_col.count.return_value = 2
        v_col.nth.side_effect = lambda idx: thumb_v if idx == 0 else main_v
        mock_pg = MagicMock()
        mock_pg.locator.return_value = v_col
        self.assertIs(main_v, vibes_runner._select_primary_video_locator(mock_pg))

        # Direct videoUrl download fallback succeeds when Download button is missing.
        import subprocess
        mp4_src = self.root / "direct-fallback.mp4"
        subprocess.run(
            [c.binary("ffmpeg"), "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=navy:s=64x48:d=0.4", "-pix_fmt", "yuv420p", str(mp4_src)],
            check=True,
        )
        mp4_bytes = mp4_src.read_bytes()
        dl_pg = MagicMock()
        dl_pg.is_closed.return_value = False
        dl_pg.url = "https://vibes.ai/projects/p1/content/b1-content-0"
        dl_pg.context.request.get.return_value = MagicMock(ok=True, status=200, body=lambda: mp4_bytes)
        dl_dest = self.root / "dl-fallback.mp4"
        with patch("runtime.vibes_runner.find_first", side_effect=vision_fallback.SelectorNotFoundError("no download")), \
             patch("runtime.vibes_runner._find_take_video_url", return_value="https://cdn.example.com/take.mp4"):
            saved_dl = vibes_runner._download_selected_take(dl_pg, dl_pg.url, dl_dest, self.root / "dl")
        self.assertTrue(saved_dl.is_file())
        self.assertEqual(mp4_bytes, saved_dl.read_bytes())

    def test_four_take_best_pick_watches_all_takes_and_never_blocks_all_rejected(self):
        # 1. Simplified prompts with SCENE XX — Title and negated speech phrases stay intact without reverting to boilerplate.
        simple_prompt = "SCENE 01\nCLIP LENGTH: 7 seconds\nSCENE ACTION\nRadhika enters without speaking.\nCAMERA MOVEMENT\nSlow push-in."
        self.assertEqual(simple_prompt, vibes_runner._initial_scene_motion_prompt({"audio_mode": "narration"}, simple_prompt))
        titled_prompt = (
            "SCENE 01 — Aakhri Sanskar\n\nCLIP LENGTH: 7 seconds\n\n"
            "SCENE ACTION:\n@CHAR-01-RAGHUNATH adjusts his gamcha calmly. No character speaks.\n\n"
            "MOUTH / DIALOGUE RULE:\n@CHAR-01-RAGHUNATH keeps his mouth completely closed. No dialogue or lip movement.\n\n"
            "CAMERA MOVEMENT:\nSlow cinematic push-in toward @CHAR-01-RAGHUNATH."
        )
        self.assertFalse(vibes_runner._is_broken_stub_motion_prompt(titled_prompt))
        self.assertEqual(titled_prompt, vibes_runner._initial_scene_motion_prompt({"audio_mode": "narration"}, titled_prompt))
        self.assertTrue(vibes_runner._is_broken_stub_motion_prompt("SCENE 02 — Gayab Laashein"))

        # First failure on 'All video generation submissions failed' immediately recreates via ChatGPT instead of repeating the same prompt.
        state_tr = c.read(self.proj.with_name("state.json"))
        state_tr["vibes_batches"] = {"1": {"active_batch_id": "b-srv-skip", "batches": {"b-srv-skip": {"id": "b-srv-skip"}}}}
        cg_srv_calls = []
        retried = vibes_runner._prepare_retry_or_raise(
            self.proj,
            state_tr,
            self.plan_data["scenes"][0],
            titled_prompt,
            {"id": "b-srv-skip", "take_urls": [], "provider_error": "All video generation submissions failed"},
            {1: 0},
            1,
            plan=self.plan_data,
            compiled=c.read(self.proj.with_name("visual-prompts.json")),
            chatgpt_rewrite_fn=lambda p: (cg_srv_calls.append(p) or "SCENE ACTION: Calm lantern sway.\nCAMERA MOVEMENT: Slow pan."),
        )
        self.assertEqual([titled_prompt], cg_srv_calls)
        self.assertEqual("SCENE ACTION: Calm lantern sway.\nCAMERA MOVEMENT: Slow pan.", retried)

        # 2. Direct review_vibes_takes(..., pick_best=True) watches all 4 sheets and picks cleanest take even if VLM marks all reject.
        frames = [_png_file(self.root / f"pb-{i}.png", (20 * i, 30, 50)) for i in range(3)]
        sheets = {
            n: vision_fallback.build_take_contact_sheet(n, frames, self.root / f"pb-sheet-{n}.jpg")
            for n in (1, 2, 3, 4)
        }
        seen = {}

        def all_reject_vlm(prompt, images):
            seen["prompt"] = prompt
            seen["count"] = len(images)
            return {
                "takes": {
                    "1": {"verdict": "reject", "start": "Two people instead of one duplicate figure", "middle": "Two people", "end": "Duplicate person glitch", "motion": "Broken", "speech": "Closed", "continuity": "Glitch"},
                    "2": {"verdict": "reject", "start": "Static", "middle": "Frozen still", "end": "Wrong action", "motion": "Frozen", "speech": "Closed", "continuity": "Broken"},
                    "3": {"verdict": "reject", "start": "Matches opening", "middle": "Smooth accurate walk", "end": "Natural ending", "motion": "Smooth natural motion", "speech": "Closed", "continuity": "Preserved minor drift"},
                    "4": {"verdict": "reject", "start": "Ok", "middle": "Deformed hand glitch", "end": "Distorted", "motion": "Distorted", "speech": "Closed", "continuity": "Broken"},
                },
                "selected_take": None,
            }

        res_best = vision_fallback.review_vibes_takes(
            {"opening": "Alone in room", "action": "Walks forward", "camera": "Slow push-in", "ending": "Stops"},
            sheets,
            vision_fn=all_reject_vlm,
            pick_best=True,
        )
        self.assertEqual(4, seen["count"])
        self.assertIn("two people", seen["prompt"].lower())
        self.assertEqual(3, res_best["selected_take"])
        self.assertEqual("pass", res_best["takes"]["3"]["verdict"])

        # 3. End-to-end staggered 4-take Vibes run waits for all 4 takes, reviews all 4 in one pass, and downloads Take 3.
        proj, live_url, submissions, fake_open_session = self._run_staggered_take_server(
            shots=1,
            project_slug="vp-pick-best-4",
            ready_delays=[0.05, 0.08, 0.12, 0.16],
        )
        e2e_counts = []

        def vlm_four_takes(prompt, images):
            e2e_counts.append(len(images))
            return all_reject_vlm(prompt, images)

        with patch.object(selectors, "VIBES_URL", live_url), \
             patch("studio.gallery.manifest", return_value={"id": "gal-1"}), \
             patch("runtime.vibes_runner.credentials", return_value={"MAX_REPLACEMENT_BATCHES": "1"}), \
             patch("runtime.vibes_runner.open_session", fake_open_session):
            run_res = vibes_runner.run_vibes(
                proj,
                vision_fn=vlm_four_takes,
                timeout_seconds=12.0,
                submit_gap_seconds=0.1,
                max_in_flight=2,
                poll_seconds=0.05,
                min_takes_to_review=4,
                pick_best=True,
            )

        self.assertEqual(1, run_res["selected_scenes"])
        self.assertEqual([4], e2e_counts)
        self.assertEqual(1, len(submissions))
        saved_state = c.read(proj.with_name("state.json"))
        self.assertEqual(3, saved_state["selections"]["1"]["take"])
        self.assertTrue((proj.parent / saved_state["selections"]["1"]["file"]).is_file())

    def test_vibes_scene5_sanitization_partial_resume_rebalance_and_simultaneous_t0_dual_start(self):
        # 1. Complex bend/pickup + door creaks + boilerplate headers get cleaned cleanly to the passing Vibes pattern.
        s5_raw = (
            "SCENE 05 — Doosra Sandesh\n\nCLIP LENGTH: 7 seconds\n\n"
            "SCENE ACTION: @CHAR-01-RAGHAV slowly bends down and picks up the returned letter as his hands shake and the wooden door creaks gently.\n\n"
            "MOUTH / DIALOGUE RULE: All characters keep their mouths completely closed. No dialogue or lip movement.\n\n"
            "CAMERA MOVEMENT: Slow over-the-shoulder push toward the letter."
        )
        sanitized_cg = visual_prompts.sanitize_chatgpt_vibes_motion(s5_raw, "narration")
        self.assertNotIn("creaks", sanitized_cg.lower())
        self.assertNotIn("bends down", sanitized_cg.lower())
        self.assertIn("relaxed closed mouths", sanitized_cg.lower())

        safe_retry = vibes_runner._safe_retry_motion_prompt(
            {"scene": 5, "motion_prompt": s5_raw, "camera": "Slow over-the-shoulder push toward the letter.", "audio_mode": "narration"},
            s5_raw,
        )
        self.assertNotIn("CLIP LENGTH", safe_retry)
        self.assertNotIn("@CHAR-01-RAGHAV", safe_retry)
        self.assertIn("Raghav", safe_retry)
        self.assertNotIn("creaks", safe_retry.lower())

        # 2. Partial resume (e.g. scenes 6..9 done, scenes 1..5 pending) rebalances so BOTH Chromes run together!
        plan_9 = {"scenes": [{"scene": i} for i in range(1, 10)]}
        pending_5 = [{"scene": i} for i in range(1, 6)]
        p1, p2 = vibes_runner._partition_scenes_for_dual_accounts(
            plan_9, pending_5, {"vibes_batches": {}}, "acct-2"
        )
        self.assertEqual([1, 2, 3], [s["scene"] for s in p1])
        self.assertEqual([4, 5], [s["scene"] for s in p2])

        # 3. Dual-account run_vibes starts both accounts at initial_delay_seconds=0.0 with no staggered global gate.
        prof2 = self.root / ".local/chrome-profile-2"
        (prof2 / "Default").mkdir(parents=True, exist_ok=True)
        proj = self.root / "projects/dual-t0/plan.json"
        proj.parent.mkdir(parents=True, exist_ok=True)
        p_t0 = plan(shots=4)
        st_t0 = {}
        c.accept_plan(p_t0, st_t0, "option-a")
        for n in range(1, 5):
            png = proj.parent / f"assets/open-{n}.png"
            _png_file(png)
            st_t0.setdefault("assets", {})[f"opening-{n:03}"] = {"file": str(png), "sha256": c.digest(png), "plan_sha256": c.plan_hash(p_t0)}
        c.save(proj, p_t0)
        c.save(proj.with_name("state.json"), st_t0)
        visual_prompts.compile_plan(proj)
        observed_delays = []
        observed_gates = []

        @contextmanager
        def fake_sess(*args, **kwargs):
            pg = MagicMock(url="https://vibes.ai/projects/vp-x")
            pg.is_closed.return_value = False
            yield MagicMock(pages=[pg]), self.root / "dl"

        def capture_pipeline(*args, **kwargs):
            observed_delays.append(kwargs.get("initial_delay_seconds"))
            observed_gates.append(kwargs.get("global_submit_gate"))

        with patch("studio.gallery.require_continue"), \
             patch("runtime.vibes_runner.open_session", fake_sess), \
             patch(
                 "runtime.vibes_runner._ensure_vibes_project",
                 return_value={
                     "vibes_project_url": "https://vibes.ai/projects/vp-x",
                     "vibes_project_url_2": "https://vibes.ai/projects/vp-y",
                     "vibes_project_id": "vp-x",
                     "vibes_project_id_2": "vp-y",
                 },
             ), \
             patch("runtime.vibes_runner._run_pipelined_vibes", side_effect=capture_pipeline), \
             patch.object(c, "checked_file", side_effect=lambda _p, item: Path(item["file"])):
            vibes_runner.run_vibes(proj, submit_gap_seconds=95.0, max_in_flight=1)

        self.assertEqual([0.0, 0.0], observed_delays)
        self.assertEqual([None, None], observed_gates)

    def test_vibes_in_flight_default_settled_moderation_and_dual_escalation_ladder(self):
        from studio import cli

        vibes_args = cli.parser().parse_args(["vibes"])
        video_args = cli.parser().parse_args(["video"])
        self.assertEqual(4, vibes_args.in_flight)
        self.assertEqual(4, video_args.in_flight)

        # 1. _sync_batch_takes settles "All video generation submissions failed" -> real moderation error on re-fetch.
        proj = self._setup_multi_shot_project("vp-settle-mod", shots=1)
        st = c.read(proj.with_name("state.json"))
        b = {
            "id": "b-settle",
            "phase": "submitted",
            "take_urls": [],
            "provider_batch_id": "pbid-settle",
            "started_at": c.now(),
        }
        st["vibes_batches"] = {"1": {"active_batch_id": "b-settle", "batches": {"b-settle": b}}}
        entry = {
            "scene": self.plan_data["scenes"][0],
            "opening_file": Path("assets/opening-001.png"),
            "motion_prompt": "SCENE 01",
            "batch": b,
            "wait_started": 0.0,
            "session_started": 0.0,
        }
        api_polls = [
            [{"id": "pbid-settle", "type": "videos", "isComplete": True, "needsPolling": False, "hasError": True, "error": "All video generation submissions failed", "content": []}],
            [{"id": "pbid-settle", "type": "videos", "isComplete": True, "needsPolling": False, "hasError": True, "error": "This content could not be generated. Please try a different prompt.", "content": []}],
        ]
        fake_page = MagicMock()
        fake_page.url = "https://vibes.ai/projects/vp-1"
        with patch("runtime.vibes_runner._fetch_project_batches", side_effect=api_polls), \
             patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]):
            done = vibes_runner._sync_batch_takes(
                fake_page, proj, st, [entry], "https://vibes.ai/projects/vp-1", "vp-1", timeout_seconds=300
            )
        self.assertEqual(1, len(done))
        self.assertEqual("This content could not be generated. Please try a different prompt.", b["provider_error"])

        # 2. Dual-account spillover MUST try safe/ambient/camera-only prompts before spilling after 1 ChatGPT rewrite.
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        sc = plan_obj["scenes"][0]
        st["vibes_batches"] = {
            "1": {
                "active_batch_id": "b-cg",
                "llm_rewrite_tried": True,
                "chatgpt_rewrite_count": 1,
                "batches": {"b-cg": {"id": "b-cg"}},
            }
        }
        mod_batch = {"id": "b-cg", "take_urls": [], "provider_error": "This content could not be generated. Please try a different prompt."}
        p_safe = vibes_runner._prepare_retry_or_raise(
            proj,
            st,
            sc,
            "ChatGPT rewrite keeping bed action",
            mod_batch,
            {1: 1},
            1,
            plan=plan_obj,
            compiled=compiled,
            spillover_origin="primary",
            chatgpt_rewrite_fn=lambda p: p,
        )
        self.assertNotIn("CLIP LENGTH", p_safe)
        st["vibes_batches"]["1"]["active_batch_id"] = "b-safe"
        st["vibes_batches"]["1"]["batches"]["b-safe"] = {"id": "b-safe"}
        p_amb = vibes_runner._prepare_retry_or_raise(
            proj,
            st,
            sc,
            p_safe,
            {"id": "b-safe", **mod_batch},
            {1: 1},
            1,
            plan=plan_obj,
            compiled=compiled,
            spillover_origin="primary",
            chatgpt_rewrite_fn=lambda p: p,
        )
        self.assertIn("Gentle atmospheric lighting flicker", p_amb)

        # 3. Repeated 'All video generation submissions failed' (transient_retry_count >= 1) runs ChatGPT rewrite instead of looping same prompt.
        st_rep = c.read(proj.with_name("state.json"))
        st_rep["vibes_batches"] = {"1": {"active_batch_id": "b-t2", "transient_retry_count": 1, "batches": {"b-t2": {"id": "b-t2"}}}}
        cg_rep = []
        rewritten_t2 = vibes_runner._prepare_retry_or_raise(
            proj,
            st_rep,
            sc,
            "Stuck prompt",
            {"id": "b-t2", "take_urls": [], "provider_error": "All video generation submissions failed"},
            {1: 0},
            1,
            plan=plan_obj,
            compiled=compiled,
            chatgpt_rewrite_fn=lambda p: (cg_rep.append(p) or "Rewritten cleaner motion prompt"),
        )
        self.assertEqual(["Stuck prompt"], cg_rep)
        self.assertEqual("Rewritten cleaner motion prompt", rewritten_t2)

    def test_moderation_rewrite_guidance_sanitization_and_live_progress_helpers(self):
        from runtime import chatgpt_runner, notifications

        proj = self._setup_multi_shot_project("vp-mod-norm", shots=2)
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        sc = plan_obj["scenes"][0]

        # 1. ChatGPT thread rewrite prompt includes moderation-safe instructions AND ends with 'Rewrite this prompt.'
        rewrite_msg = chatgpt_runner._build_rewrite_thread_message("SCENE 02 Action")
        self.assertIn("content moderation", rewrite_msg.lower())
        self.assertIn("500 characters", rewrite_msg.lower())
        self.assertTrue(rewrite_msg.endswith("Rewrite this prompt."))

        # 2. Structured ChatGPT moderation rewrite gets cleaned of trigger words + 'no lip movement' before Vibes retry.
        st = c.read(proj.with_name("state.json"))
        st["vibes_batches"] = {"1": {"active_batch_id": "b-cg-norm", "batches": {"b-cg-norm": {"id": "b-cg-norm"}}}}
        dirty_cg_reply = (
            "SCENE 01 — Bedside\nCLIP LENGTH: 6 seconds\n"
            "SCENE ACTION: @CHAR-01-MEERA stands nervously looking worried beside the empty bed.\n"
            "MOUTH / DIALOGUE RULE: All characters keep their mouths closed with no lip movement. No dialogue.\n"
            "CAMERA MOVEMENT: Slow push-in."
        )
        cleaned_retry = vibes_runner._prepare_retry_or_raise(
            proj,
            st,
            sc,
            "SCENE 01 original",
            {"id": "b-cg-norm", "take_urls": [], "provider_error": "This content could not be generated. Please try a different prompt."},
            {1: 0},
            1,
            plan=plan_obj,
            compiled=compiled,
            chatgpt_rewrite_fn=lambda _p: dirty_cg_reply,
        )
        low_retry = cleaned_retry.lower()
        self.assertNotIn("nervously", low_retry)
        self.assertNotIn("worried", low_retry)
        self.assertNotIn("empty bed", low_retry)
        self.assertNotIn("no lip movement", low_retry)
        self.assertNotIn("no dialogue", low_retry)
        self.assertIn("Slow push-in.", cleaned_retry)

        # 3. _safe_retry_motion_prompt also sanitizes frozen/bed/emerge triggers when escalating.
        st["vibes_batches"]["1"]["active_batch_id"] = "b-safe-esc"
        st["vibes_batches"]["1"]["batches"]["b-safe-esc"] = {"id": "b-safe-esc"}
        sc_bed = {
            **sc,
            "action": "@CHAR-01-MEERA stands frozen beside the empty bed as mist ghost slowly emerges from darkness.",
            "camera": "Slow downward tilt toward @CHAR-01-MEERA",
        }
        p_safe = vibes_runner._safe_retry_motion_prompt(sc_bed, "old")
        self.assertNotIn("stands frozen", p_safe.lower())
        self.assertNotIn("empty bed", p_safe.lower())
        self.assertNotIn("emerges from darkness", p_safe.lower())
        self.assertIn("Slow downward tilt", p_safe)

        # 4. Compact progress formatting helpers & live worker status updates on single-line Telegram status.
        self.assertEqual("A1", vibes_runner._short_worker_tag("Account 1"))
        self.assertEqual("A2", vibes_runner._short_worker_tag("Account 2"))
        self.assertEqual("Spill", vibes_runner._short_worker_tag("Spillover"))
        self.assertEqual("Sc2,Sc4", vibes_runner._format_active_scenes([{"scene": {"scene": 4}}, {"scene": {"scene": 2}}]))
        self.assertEqual(
            "moderation",
            vibes_runner._retry_status_reason({"provider_error": "This content could not be generated. Please try a different prompt."}),
        )

        # Verify _run_pipelined_vibes reports running -> retry -> done via on_status_change without breaking callers.
        statuses = []
        fake_pg = MagicMock(url="https://vibes.ai/projects/vp-prog")
        fake_pg.is_closed.return_value = False
        sub_calls = {"n": 0}

        def fake_sub(pg, pth, snum, op, mp, st_d, **kw):
            sub_calls["n"] += 1
            return {"id": f"b-p-{sub_calls['n']}", "phase": "generated", "take_urls": ["https://vibes.ai/content/b-0"]}

        with patch("runtime.vibes_runner._submit_vibes_batch", side_effect=fake_sub), \
             patch("runtime.vibes_runner._sync_batch_takes", side_effect=lambda *a, **k: list(a[3])), \
             patch("runtime.vibes_runner._review_and_download_batch", return_value=True), \
             patch("runtime.vibes_runner._wait_for_vibes_composer"), \
             patch.object(notifications.LiveProgress, "update", return_value=True):
            vibes_runner._run_pipelined_vibes(
                fake_pg,
                proj,
                plan_obj,
                [sc],
                compiled,
                st,
                "https://vibes.ai/projects/vp-prog",
                self.root / "dl-prog",
                lambda *a, **k: {},
                max_replacements=1,
                timeout_seconds=10,
                submit_gap_seconds=0.05,
                max_in_flight=1,
                poll_seconds=0.05,
                on_status_change=statuses.append,
                worker_label="Account 1",
            )
        self.assertTrue(any("Sc1 running" in s for s in statuses))
        self.assertEqual("", statuses[-1])

    def test_cross_origin_take_uses_ffmpeg_full_res_frames_and_single_take_glitch_guard(self):
        import subprocess
        from functools import partial
        from http.server import SimpleHTTPRequestHandler
        from PIL import Image
        from runtime import chatgpt_prompts as cp

        # 1. Story template clarifies pure spoken word count while preserving render_story_prompt formatting.
        story_p = cp.render_story_prompt({"title": "Jhula", "hook": "Midnight", "monster": "Ghost"}, duration_seconds=60)
        self.assertIn("Word Count: 150 words", story_p)
        self.assertIn("pure spoken story words", story_p)

        # 2. _effective_batch_pick_best never force-passes a single glitched take when replacement retries remain.
        self.assertFalse(vibes_runner._effective_batch_pick_best(True, {1: Path("s1.jpg")}, attempts_count=0, max_replacements=1))
        self.assertTrue(vibes_runner._effective_batch_pick_best(True, {1: Path("s1.jpg")}, attempts_count=1, max_replacements=1))
        self.assertTrue(vibes_runner._effective_batch_pick_best(True, {1: Path("s1.jpg"), 2: Path("s2.jpg")}, attempts_count=0, max_replacements=1))

        # 3. Cross-origin / canvas-blocked take extracts full 1280x720 frames via FFmpeg instead of small Edit-video UI screenshots.
        mp4_path = self.root / "hd_take.mp4"
        subprocess.run(
            [c.binary("ffmpeg"), "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=teal:s=1280x720:d=1.2", "-pix_fmt", "yuv420p", str(mp4_path)],
            check=True,
        )
        (self.root / "hd_view.html").write_text(
            '<html><body><video src="/hd_take.mp4" controls width="315" height="178"></video>'
            '<a download="take.mp4" href="/hd_take.mp4">Download</a></body></html>',
            encoding="utf-8",
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(self.root)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        take_url = f"http://127.0.0.1:{port}/hd_view.html"

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                rev_dir = self.root / "rev_hd"
                rev_dir.mkdir()
                with patch("runtime.vibes_runner._capture_video_canvas_frame", return_value=False):
                    frames = vibes_runner._sample_single_take_frames(page, take_url, rev_dir, 1)
                self.assertIsInstance(frames, list)
                self.assertEqual(3, len(frames))
                for fp in frames:
                    with Image.open(fp) as im:
                        self.assertEqual((1280, 720), im.size)
                self.assertFalse((rev_dir / ".sample-1.mp4").exists())
            finally:
                context.close()
                browser.close()

    def test_api_video_url_map_and_adaptive_partial_timeout_caps(self):
        api_batch = {
            "id": "b-adapt",
            "type": "videos",
            "isComplete": False,
            "needsPolling": True,
            "content": [
                {"contentItemId": "c1", "orderIndex": 0, "videoUrl": "https://cdn.example.com/v1.mp4", "isLoading": False},
                {"contentItemId": "c2", "orderIndex": 1, "videoUrl": "https://cdn.example.com/v2.mp4", "isLoading": False},
                {"contentItemId": "c3", "orderIndex": 2, "videoUrl": "/rel.mp4", "isLoading": False},
                {"contentItemId": "c4", "orderIndex": 3, "videoUrl": "https://cdn.example.com/loading.mp4", "isLoading": True},
            ],
        }
        vmap = vibes_runner._extract_api_video_url_map(api_batch, "https://vibes.ai/projects/vp-1")
        self.assertEqual(
            {
                "https://vibes.ai/projects/vp-1/content/c1": "https://cdn.example.com/v1.mp4",
                "https://vibes.ai/projects/vp-1/content/c2": "https://cdn.example.com/v2.mp4",
            },
            vmap,
        )
        # Adaptive timeout tightens live 420s windows once 1-2 takes are ready while leaving short test windows untouched.
        self.assertEqual(60.0, vibes_runner._adaptive_partial_timeout_seconds(2, 60))
        self.assertEqual(420.0, vibes_runner._adaptive_partial_timeout_seconds(0, 420))
        self.assertEqual(300.0, vibes_runner._adaptive_partial_timeout_seconds(1, 420))
        self.assertEqual(240.0, vibes_runner._adaptive_partial_timeout_seconds(2, 420))

        # 2 ready takes under 420s live window finish early at >= 240s instead of stalling to 420s.
        import time
        proj = self._setup_multi_shot_project("vp-adapt", shots=1)
        st = c.read(proj.with_name("state.json"))
        batch = {"id": "b-adapt-local", "provider_batch_id": "b-adapt", "phase": "submitted", "baseline_urls": [], "baseline_batch_ids": []}
        st["vibes_batches"] = {"1": {"active_batch_id": "b-adapt-local", "batches": {"b-adapt-local": batch}}}
        entry = {
            "scene": c.read(proj)["scenes"][0],
            "batch": batch,
            "wait_started": time.monotonic() - 245.0,
            "session_started": time.monotonic() - 245.0,
            "motion_prompt": "Slow push-in",
        }
        pg = MagicMock(url="https://vibes.ai/projects/vp-adapt")
        with patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]), \
             patch("runtime.vibes_runner._fetch_project_batches", return_value=[api_batch]):
            done = vibes_runner._sync_batch_takes(
                pg, proj, st, [entry], "https://vibes.ai/projects/vp-adapt", "vp-adapt", timeout_seconds=420, min_takes_to_review=3
            )
        self.assertEqual(1, len(done))
        self.assertTrue(batch["partial_timeout"])
        self.assertEqual(
            {
                "https://vibes.ai/projects/vp-adapt/content/c1": "https://cdn.example.com/v1.mp4",
                "https://vibes.ai/projects/vp-adapt/content/c2": "https://cdn.example.com/v2.mp4",
            },
            batch["take_video_urls"],
        )

    def test_direct_http_capture_caches_and_reuses_winner_mp4_without_browser_review_nav(self):
        import subprocess
        from http.server import BaseHTTPRequestHandler

        mp4_src = self.root / "cdn_src.mp4"
        subprocess.run(
            [c.binary("ffmpeg"), "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=navy:s=1280x720:d=1.2", "-pix_fmt", "yuv420p", str(mp4_src)],
            check=True,
        )
        mp4_bytes = mp4_src.read_bytes()
        hits = {"t1": 0, "t2": 0}

        class _CdnHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                if self.path == "/take-1.mp4":
                    hits["t1"] += 1
                elif self.path == "/take-2.mp4":
                    hits["t2"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(mp4_bytes)))
                self.end_headers()
                self.wfile.write(mp4_bytes)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _CdnHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        proj = self._setup_multi_shot_project("vp-direct", shots=1)
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        state = c.read(proj.with_name("state.json"))
        sc = plan_obj["scenes"][0]
        batch_row = {
            "id": "b-dir-1",
            "provider_batch_id": "srv-dir-1",
            "phase": "submitted",
            "baseline_urls": [],
            "baseline_batch_ids": [],
            "started_at": c.now(),
        }
        state["vibes_batches"] = {"1": {"active_batch_id": "b-dir-1", "batches": {"b-dir-1": batch_row}}}
        vibes_runner._save_state(proj, state)

        api_batches = [
            {
                "id": "srv-dir-1",
                "type": "videos",
                "isComplete": True,
                "needsPolling": False,
                "content": [
                    {"contentItemId": "c-1", "orderIndex": 0, "videoUrl": f"http://127.0.0.1:{port}/take-1.mp4", "isLoading": False},
                    {"contentItemId": "c-2", "orderIndex": 1, "videoUrl": f"http://127.0.0.1:{port}/take-2.mp4", "isLoading": False},
                ],
            }
        ]
        submit_pg = MagicMock(url="https://vibes.ai/projects/vp-direct")
        submit_pg.is_closed.return_value = False
        submit_pg.context.new_page.side_effect = AssertionError("direct HTTP capture should never open a second review tab")

        with patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]), \
             patch("runtime.vibes_runner._fetch_project_batches", return_value=api_batches), \
             patch("runtime.vibes_runner._on_vibes_project_root", return_value=True):
            vibes_runner._run_pipelined_vibes(
                submit_pg,
                proj,
                plan_obj,
                [sc],
                compiled,
                state,
                "https://vibes.ai/projects/vp-direct",
                self.root / "dl-direct",
                lambda *a, **k: {
                    "takes": {
                        "1": {"verdict": "pass", "start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "N/A", "continuity": "ok"},
                        "2": {"verdict": "reject", "reason": "slight flicker", "start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "N/A", "continuity": "ok"},
                    },
                    "selected_take": 1,
                },
                max_replacements=1,
                timeout_seconds=10,
                submit_gap_seconds=0.05,
                max_in_flight=1,
                poll_seconds=0.05,
                min_takes_to_review=2,
            )

        # Winner MP4 downloaded once for capture and reused cleanly without re-fetching HTTP or navigating browser pages.
        self.assertEqual(1, hits["t1"])
        self.assertEqual(1, hits["t2"])
        submit_pg.goto.assert_not_called()
        final_state = c.read(proj.with_name("state.json"))
        self.assertEqual(1, final_state["selections"]["1"]["take"])
        rev_dir = proj.parent / "review" / "scene-001-b-dir-1"
        self.assertEqual([], list(rev_dir.glob(".cache-*.mp4*")))

    def test_prestage_prepares_next_scene_during_cooldown_while_preserving_submit_gap(self):
        import time
        proj = self._setup_multi_shot_project("vp-prestage", shots=2)
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        state = c.read(proj.with_name("state.json"))
        events: list[tuple[str, float, object]] = []

        fake_pg = MagicMock(url="https://vibes.ai/projects/vp-prestage")
        fake_pg.is_closed.return_value = False
        gen_btn = MagicMock()
        gen_btn.is_enabled.return_value = True
        gen_btn.click.side_effect = lambda **kw: events.append(("click", time.monotonic(), len(events)))

        def fake_prepare(pg, op, mp, **kw):
            events.append(("prepare", time.monotonic(), mp))
            return "https://vibes.ai/projects/vp-prestage", "vp-prestage", ""

        # Sync returns empty until both scenes clicked Generate, then completes them immediately.
        def fake_sync(pg, pth, st, entries, base, pid, **kw):
            done = []
            for e in entries:
                b = e["batch"]
                b["phase"] = "generated"
                b["take_urls"] = [f"{base}/content/{b['id']}-1"]
                done.append(e)
            return done

        def fake_dl(pg, pth, sc, b, st, dl_dir, winner, take_urls, current_hash, **kw):
            st.setdefault("selections", {})[str(sc["scene"])] = {"take": winner, "plan_sha256": current_hash}
            vibes_runner._save_state(pth, st)

        orig_open = vibes_runner._ORIG_OPEN_SESSION
        with patch("runtime.vibes_runner._prepare_vibes_composer_inputs", side_effect=fake_prepare) as prep_mock, \
             patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]), \
             patch("runtime.vibes_runner._fetch_project_batches", return_value=[]), \
             patch("runtime.vibes_runner._raise_if_composer_limited"), \
             patch("runtime.vibes_runner._wait_for_generate_enabled", return_value=gen_btn), \
             patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._sync_batch_takes", side_effect=fake_sync), \
             patch("runtime.vibes_runner._capture_take_contact_sheets", return_value=({}, {})), \
             patch("runtime.vision_fallback.review_vibes_takes", return_value={"takes": {"1": {"verdict": "pass", "start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "N/A", "continuity": "ok"}}, "selected_take": 1}), \
             patch("runtime.vibes_runner._download_and_select_winner_resilient", side_effect=fake_dl), \
             patch("runtime.vibes_runner._download_and_select_winner", side_effect=fake_dl):
            vibes_runner._run_pipelined_vibes(
                fake_pg,
                proj,
                plan_obj,
                plan_obj["scenes"],
                compiled,
                state,
                "https://vibes.ai/projects/vp-prestage",
                self.root / "dl-pre",
                lambda *a, **k: {
                    "takes": {"1": {"verdict": "pass", "start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "N/A", "continuity": "ok"}},
                    "selected_take": 1,
                },
                timeout_seconds=30,
                submit_gap_seconds=5.0,
                max_in_flight=4,
                poll_seconds=0.1,
                min_takes_to_review=1,
                max_replacements=1,
            )

        self.assertEqual(2, prep_mock.call_count)
        preps = [t for kind, t, _ in events if kind == "prepare"]
        clicks = [t for kind, t, _ in events if kind == "click"]
        self.assertEqual(2, len(clicks))
        # Scene 2 was pre-staged BEFORE Scene 2's Generate click, yet Generate gap stayed >= 5.0s!
        self.assertLess(preps[1], clicks[1])
        self.assertGreaterEqual(clicks[1] - clicks[0], 4.85)
        self.assertIsNotNone(orig_open)

    def test_run_vibes_live_defaults_effective_min_takes_to_three(self):
        proj = self._setup_multi_shot_project("vp-min3", shots=2)
        recorded_min: list[int] = []
        pg = MagicMock(url="https://vibes.ai/projects/vp-min3")
        pg.is_closed.return_value = False

        @contextmanager
        def live_ctx(*args, **kwargs):
            yield (MagicMock(pages=[pg]), self.root / "dl-min3")

        def capture_pipe(*args, **kwargs):
            recorded_min.append(kwargs.get("min_takes_to_review"))
            plan_obj = args[2]
            c_hash = c.plan_hash(plan_obj)
            st = args[5]
            for s in plan_obj["scenes"]:
                st["selections"][str(s["scene"])] = {"take": 1, "plan_sha256": c_hash}
            vibes_runner._save_state(proj, st)

        with patch("runtime.vibes_runner.open_session", new=live_ctx), \
             patch("runtime.vibes_runner._ORIG_OPEN_SESSION", new=live_ctx), \
             patch("runtime.vibes_runner.select_page", return_value=pg), \
             patch("runtime.vibes_runner._ensure_vibes_project", return_value={"vibes_project_url": "https://vibes.ai/projects/vp-min3"}), \
             patch("runtime.vibes_runner.gallery.require_continue"), \
             patch("runtime.vibes_runner.c.approved", return_value=True), \
             patch("runtime.vibes_runner._ChatGPTRewriteBroker"), \
             patch("runtime.vibes_runner.notifications.LiveProgress.update"), \
             patch("runtime.vibes_runner._run_pipelined_vibes", side_effect=capture_pipe):
            vibes_runner.run_vibes(
                proj,
                vision_fn=lambda *a, **k: {},
                submit_gap_seconds=95,
                min_takes_to_review=1,
                max_in_flight=2,
                secondary_profile_dir=False,
            )
        self.assertEqual([3], recorded_min)

    def test_aimd_cooldown_and_pre_submit_prompt_diagnosis_guard(self):
        # 1. Transient rate limits use shorter 120s initial recovery at fast gaps while preserving hit-2 (360s) & gen-limit (600s+).
        self.assertEqual(120.0, vibes_runner._rate_limit_cooldown_seconds(30.0, 1, generation_limit=False))
        self.assertEqual(360.0, vibes_runner._rate_limit_cooldown_seconds(30.0, 2, generation_limit=False))
        self.assertEqual(600.0, vibes_runner._rate_limit_cooldown_seconds(30.0, 1, generation_limit=True))

        # 2. _build_scene_request auto-heals unsafe/negative unsubmitted prompts before Vibes sees them.
        proj = self._setup_multi_shot_project("vp-diag", shots=1)
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        st = c.read(proj.with_name("state.json"))
        compiled["motions"]["1"]["prompt"] = (
            "SCENE 01 — Test\n\nCLIP LENGTH: 5 seconds\n"
            "SCENE ACTION: @CHAR-01-MEERA shivers and stumbles backward as whip pan closes in.\n"
            "MOUTH / DIALOGUE RULE: No lip movement.\n"
            "CAMERA MOVEMENT: Whip pan toward @CHAR-01-MEERA."
        )
        req = vibes_runner._build_scene_request(proj, plan_obj["scenes"][0], compiled, st)
        self.assertIn("@CHAR-01-MEERA", req["motion_prompt"])
        self.assertNotIn("shivers", req["motion_prompt"].lower())
        self.assertNotIn("stumbles backward", req["motion_prompt"].lower())
        self.assertNotIn("whip pan", req["motion_prompt"].lower())
        self.assertIn("All characters keep relaxed closed mouths in quiet silence.", req["motion_prompt"])

    def test_dual_account_workers_start_concurrently_and_surface_early_failure(self):
        import io
        import time as _time
        from contextlib import redirect_stdout

        prof2 = self.root / ".local/chrome-profile-2"
        (prof2 / "Default").mkdir(parents=True, exist_ok=True)
        proj = self._setup_multi_shot_project("vp-conc", shots=4)
        c.save(
            proj.with_name("browser-context.json"),
            {
                "vibes_project_url": "https://vibes.ai/projects/acct-1",
                "vibes_project_id": "acct-1",
                "vibes_project_url_2": "https://vibes.ai/projects/acct-2",
                "vibes_project_id_2": "acct-2",
            },
        )

        open_barrier = threading.Barrier(2, timeout=2.0)
        entry_times: dict[str, float] = {}
        entry_lock = threading.Lock()

        @contextmanager
        def simultaneous_open(profile_dir=None, *, headless=False, download_dir=None):
            acct = "acct-2" if profile_dir is not None and Path(profile_dir).resolve() == prof2.resolve() else "acct-1"
            with entry_lock:
                entry_times[acct] = _time.monotonic()
            open_barrier.wait()
            pg = MagicMock(url=f"https://vibes.ai/projects/{acct}")
            pg.is_closed.return_value = False
            yield MagicMock(pages=[pg]), Path(download_dir or self.root / "dl")

        def fake_pipeline(*args, **kwargs):
            plan_obj = args[2]
            c_hash = c.plan_hash(plan_obj)
            st = args[5]
            for s in args[3]:
                st.setdefault("selections", {})[str(s["scene"])] = {"take": 1, "plan_sha256": c_hash}
            vibes_runner._save_state(proj, st)

        ensure_vals = {
            "vibes_project_url": "https://vibes.ai/projects/acct-1",
            "vibes_project_id": "acct-1",
            "vibes_project_url_2": "https://vibes.ai/projects/acct-2",
            "vibes_project_id_2": "acct-2",
        }

        with patch("studio.gallery.require_continue"), \
             patch("runtime.vibes_runner.open_session", simultaneous_open), \
             patch("runtime.vibes_runner._ensure_vibes_project", return_value=ensure_vals), \
             patch("runtime.vibes_runner._run_pipelined_vibes", side_effect=fake_pipeline), \
             patch.object(c, "checked_file", side_effect=lambda _p, item: Path(item["file"])):
            res = vibes_runner.run_vibes(proj, submit_gap_seconds=0.0, max_in_flight=2)

        self.assertEqual(4, res["selected_scenes"])
        self.assertLess(abs(entry_times["acct-2"] - entry_times["acct-1"]), 0.45)

        # Part B: When Account 2 fails early while Account 1 is still running, as_completed reports the failure immediately.
        events: list[str] = []
        ev_lock = threading.Lock()
        st_b = c.read(proj.with_name("state.json"))
        st_b["selections"] = {}
        c.save(proj.with_name("state.json"), st_b)

        @contextmanager
        def fail_acct2_early(profile_dir=None, *, headless=False, download_dir=None):
            is_sec = profile_dir is not None and Path(profile_dir).resolve() == prof2.resolve()
            if is_sec:
                raise RuntimeError("Account 2 early boom")
            pg = MagicMock(url="https://vibes.ai/projects/acct-1")
            pg.is_closed.return_value = False
            yield MagicMock(pages=[pg]), Path(download_dir or self.root / "dl")

        orig_print = print
        failure_seen_before_acct1 = {"val": False}

        def spying_print(*pargs, **pkwargs):
            text = " ".join(str(a) for a in pargs)
            if "[Account 2] Worker failed:" in text:
                with ev_lock:
                    failure_seen_before_acct1["val"] = "acct1_initial_done" not in events
            return orig_print(*pargs, **pkwargs)

        def slow_acct1_pipeline(*args, **kwargs):
            sc_nums = [s["scene"] for s in args[3]]
            if sc_nums == [1, 2]:
                _time.sleep(0.25)
                with ev_lock:
                    events.append("acct1_initial_done")
            plan_obj = args[2]
            c_hash = c.plan_hash(plan_obj)
            st = args[5]
            for s in args[3]:
                st.setdefault("selections", {})[str(s["scene"])] = {"take": 1, "plan_sha256": c_hash}
            vibes_runner._save_state(proj, st)

        buf = io.StringIO()
        with patch("studio.gallery.require_continue"), \
             patch("runtime.vibes_runner.open_session", fail_acct2_early), \
             patch("runtime.vibes_runner._ensure_vibes_project", return_value={"vibes_project_url": "https://vibes.ai/projects/acct-1", "vibes_project_id": "acct-1"}), \
             patch("runtime.vibes_runner._run_pipelined_vibes", side_effect=slow_acct1_pipeline), \
             patch.object(c, "checked_file", side_effect=lambda _p, item: Path(item["file"])), \
             patch("builtins.print", side_effect=spying_print), \
             redirect_stdout(buf):
            res2 = vibes_runner.run_vibes(proj, submit_gap_seconds=0.0, max_in_flight=2)

        self.assertEqual(4, res2["selected_scenes"])
        self.assertTrue(failure_seen_before_acct1["val"])
        out_text = buf.getvalue()
        self.assertIn("[Account 2] Worker failed: Account 2 early boom", out_text)
        self.assertIn("[Recovery] secondary exited early", out_text)

    def test_transient_composer_ui_error_retries_without_killing_worker(self):
        from runtime.ui_actions import SelectorNotFoundError

        # 1. _wait_for_generate_enabled survives transient selector miss + disabled state before returning enabled button.
        btn_disabled = MagicMock()
        btn_disabled.is_enabled.return_value = False
        btn_ready = MagicMock()
        btn_ready.is_enabled.return_value = True
        mock_pg = MagicMock()
        mock_pg.evaluate.return_value = False
        find_calls = {"n": 0}

        def flaky_find(*args, **kwargs):
            find_calls["n"] += 1
            if find_calls["n"] == 1:
                raise SelectorNotFoundError("transient rerender")
            if find_calls["n"] == 2:
                return btn_disabled
            return btn_ready

        with patch("runtime.vibes_runner.find_first", side_effect=flaky_find), \
             patch("runtime.vibes_runner._dismiss_vibes_backdrop") as dismiss_mock:
            got_btn = vibes_runner._wait_for_generate_enabled(mock_pg, timeout_ms=3000)
        self.assertIs(got_btn, btn_ready)
        dismiss_mock.assert_called_once()

        # 2. Unmocked _submit_vibes_batch retries cleanly on transient post-upload UI error (phase='new') instead of crashing worker.
        proj = self._setup_multi_shot_project("vp-uiretry", shots=1)
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        st = c.read(proj.with_name("state.json"))
        pg = MagicMock(url="https://vibes.ai/projects/vp-uiretry")
        pg.is_closed.return_value = False
        pg.evaluate.return_value = False

        prep_calls = {"n": 0}

        def flaky_prepare(page_arg, opening_arg, motion_arg, **kwargs):
            prep_calls["n"] += 1
            if prep_calls["n"] == 1:
                raise RuntimeError("Describe a video... readback mismatch after fill.")
            return ("https://vibes.ai/projects/vp-uiretry", "vp-uiretry", "")

        gen_btn = MagicMock()
        gen_btn.is_enabled.return_value = True
        pass_review = {
            "takes": {"1": {"verdict": "pass", "start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "N/A", "continuity": "ok"}},
            "selected_take": 1,
        }

        def fake_sync(page_arg, pa, st_arg, inf, *a, **k):
            done = []
            for entry in list(inf):
                entry["batch"]["phase"] = "generated"
                entry["batch"]["take_urls"] = ["https://vibes.ai/projects/vp-uiretry/content/1-0"]
                done.append(entry)
            return done

        def fake_dl(page_arg, pa, sc, batch, st_arg, dl_dir, winner, take_urls, chash, **kwargs):
            with vibes_runner._STATE_LOCK:
                st_arg.setdefault("selections", {})[str(sc["scene"])] = {"take": winner, "plan_sha256": chash}
                vibes_runner._save_state(pa, st_arg)

        with patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._wait_for_vibes_composer", return_value=None), \
             patch("runtime.vibes_runner._prepare_vibes_composer_inputs", side_effect=flaky_prepare), \
             patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]), \
             patch("runtime.vibes_runner._fetch_project_batches", return_value=[]), \
             patch("runtime.vibes_runner._wait_for_generate_enabled", return_value=gen_btn), \
             patch("runtime.vibes_runner._sync_batch_takes", side_effect=fake_sync), \
             patch("runtime.vibes_runner._capture_take_contact_sheets", return_value=({}, {})), \
             patch("runtime.vision_fallback.review_vibes_takes", return_value=pass_review), \
             patch("runtime.vibes_runner._download_and_select_winner_resilient", side_effect=fake_dl):
            vibes_runner._run_pipelined_vibes(
                pg,
                proj,
                plan_obj,
                plan_obj["scenes"],
                compiled,
                st,
                "https://vibes.ai/projects/vp-uiretry",
                self.root / "dl-uiretry",
                vision_fn=lambda *a, **k: {},
                max_replacements=1,
                submit_gap_seconds=0.0,
                max_in_flight=1,
                poll_seconds=0.02,
                timeout_seconds=5,
                worker_label="Account 1",
            )

        self.assertEqual(2, prep_calls["n"])
        gen_btn.click.assert_called_once()
        self.assertEqual(1, st["selections"]["1"]["take"])
        self.assertEqual(1, len(st["vibes_batches"]["1"]["batches"]))

    def test_prompt_rejection_retries_immediately_without_gap_with_winning_examples_and_outdoor_safety(self):
        from runtime import chatgpt_runner

        # 1. Outdoor retry must not hallucinate indoor 'room' or truncate 'Slow tracking shot' -> 'Slow'.
        sc_tree = {
            "scene": 7,
            "action": "@CHAR-01-RAVI turns toward the peepal tree with exposed roots and her saree pallu moves gently.",
            "camera": "Slow tracking shot toward @CHAR-01-RAVI.",
            "audio_mode": "narration",
        }
        safe_tree = vibes_runner._safe_retry_motion_prompt(sc_tree, "old")
        self.assertNotIn("room", safe_tree.lower())
        self.assertNotIn("exposed", safe_tree.lower())
        self.assertNotIn("saree pallu", safe_tree.lower())
        self.assertIn("exact still scene setting", safe_tree.lower())

        amb_tree = vibes_runner._minimal_ambient_motion_prompt(sc_tree)
        self.assertIn("Slow tracking shot", amb_tree)
        self.assertNotIn("@CHAR", amb_tree)

        # 2. _approved_prompt_examples prefers proven passing submitted_prompt over failed scenes & passes into ChatGPT thread message.
        proj = self._setup_multi_shot_project("vp-zero-wait", shots=2)
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        st = c.read(proj.with_name("state.json"))
        st["selections"] = {"1": {"take": 1, "plan_sha256": c.plan_hash(plan_obj)}}
        st["vibes_batches"] = {
            "1": {
                "active_batch_id": "b-ok-1",
                "batches": {
                    "b-ok-1": {
                        "id": "b-ok-1",
                        "phase": "generated",
                        "take_urls": ["https://vibes.ai/projects/vp-zero-wait/content/1"],
                        "submitted_prompt": "SCENE 01 — Peepal Night\nSCENE ACTION: Ravi raises his lantern as mist drifts.\nMOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\nCAMERA MOVEMENT: Slow push-in.",
                    }
                },
            },
            "2": {"active_batch_id": "b-mod-2", "batches": {"b-mod-2": {"id": "b-mod-2"}}},
        }
        examples = vibes_runner._approved_prompt_examples(plan_obj, compiled, st, exclude_scene=2, limit=3)
        self.assertTrue(examples and "Ravi raises his lantern as mist drifts." in examples[0])

        cg_msg = chatgpt_runner._build_rewrite_thread_message(
            "SCENE 02 Action",
            winning_examples=examples,
            failure_reason="This content could not be generated. Please try a different prompt.",
        )
        self.assertIn("WINNING PROMPTS THAT ALREADY SUCCEEDED IN THIS VIDEO", cg_msg)
        self.assertIn("Ravi raises his lantern as mist drifts.", cg_msg)
        self.assertTrue(cg_msg.endswith("Rewrite this prompt."))

        seen_rewrite_kwargs: list[tuple[str, list[str], str]] = []

        def fake_cg_rewrite(prompt_text: str, *, winning_examples=None, failure_reason: str = "") -> str:
            seen_rewrite_kwargs.append((prompt_text, list(winning_examples or ()), failure_reason))
            return (
                "SCENE ACTION: Loose leaves sway softly beside the tree as mist drifts.\n"
                "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
                "CAMERA MOVEMENT: Slow tracking shot."
            )

        # 3. Prompt moderation rejection bypasses 95s submit_gap_seconds in _run_pipelined_vibes and retries immediately!
        pg = MagicMock(url="https://vibes.ai/projects/vp-zero-wait")
        pg.is_closed.return_value = False
        sub_prompts: list[str] = []
        clock_now = [1000.0]

        def fake_monotonic():
            clock_now[0] += 0.01
            return clock_now[0]

        def fake_submit(pg_arg, pth_arg, sc_num, op_arg, mp_arg, st_arg, **kwargs):
            sub_prompts.append(mp_arg)
            bid = f"b-sub-{len(sub_prompts)}"
            b_obj = {
                "id": bid,
                "phase": "generated",
                "submitted_prompt": mp_arg,
                "take_urls": [] if len(sub_prompts) == 1 else [f"https://vibes.ai/projects/vp-zero-wait/content/{bid}-1"],
                "provider_error": "This content could not be generated. Please try a different prompt." if len(sub_prompts) == 1 else "",
            }
            sc_node = st_arg.setdefault("vibes_batches", {}).setdefault(str(sc_num), {})
            sc_node["active_batch_id"] = bid
            sc_node.setdefault("batches", {})[bid] = b_obj
            return b_obj

        st_run = c.read(proj.with_name("state.json"))
        st_run["selections"] = {"1": {"take": 1, "plan_sha256": c.plan_hash(plan_obj)}}
        st_run["vibes_batches"] = {
            "1": st["vibes_batches"]["1"],
        }
        sleep_calls: list[float] = []

        with patch("runtime.vibes_runner.time.monotonic", side_effect=fake_monotonic), \
             patch("runtime.vibes_runner._sleep_with_page_check", side_effect=lambda _p, secs, _r, **kw: sleep_calls.append(float(secs))), \
             patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._wait_for_vibes_composer", return_value=None), \
             patch("runtime.vibes_runner._submit_vibes_batch", side_effect=fake_submit), \
             patch("runtime.vibes_runner._sync_batch_takes", side_effect=lambda *a, **k: list(a[3])), \
             patch("runtime.vibes_runner._review_and_download_batch", side_effect=lambda pg_a, pth_a, pl_a, sc_a, b_a, *r, **kw: bool(b_a.get("take_urls"))):
            vibes_runner._run_pipelined_vibes(
                pg,
                proj,
                plan_obj,
                [plan_obj["scenes"][1]],
                compiled,
                st_run,
                "https://vibes.ai/projects/vp-zero-wait",
                self.root / "dl-zero-wait",
                lambda *a, **k: {},
                timeout_seconds=30,
                submit_gap_seconds=95.0,
                max_in_flight=1,
                poll_seconds=0.1,
                chatgpt_rewrite_fn=fake_cg_rewrite,
                max_replacements=1,
                worker_label="Account 1",
            )

        self.assertEqual(2, len(sub_prompts))
        self.assertEqual(1, len(seen_rewrite_kwargs))
        self.assertIn("Ravi raises his lantern as mist drifts.", "\n".join(seen_rewrite_kwargs[0][1]))
        self.assertEqual("This content could not be generated. Please try a different prompt.", seen_rewrite_kwargs[0][2])
        # Crucial check: ZERO 95s gap sleeps or cooldown delays waited before retrying the rewritten prompt!
        self.assertFalse(sleep_calls)

        # 4. rewrite_prompt_in_thread forwards winning_examples + failure_reason end-to-end into the ChatGPT message.
        sent_thread_msgs: list[str] = []
        c.save(proj.with_name("browser-context.json"), {"chatgpt_thread_url": "https://chatgpt.com/c/6b12d9bd-b160-83ee-a5dd-e93b3b7a56d3"})
        vibes_tab = MagicMock()
        chat_tab = MagicMock(url="https://chatgpt.com/c/6b12d9bd-b160-83ee-a5dd-e93b3b7a56d3")
        fake_ctx = MagicMock()
        fake_ctx.new_page.return_value = chat_tab

        with patch("runtime.chatgpt_runner._ensure_chatgpt_ready"), \
             patch(
                 "runtime.chatgpt_runner._send_and_wait_reply",
                 side_effect=lambda _pg, txt, **kw: (sent_thread_msgs.append(txt) or ("SCENE ACTION: Leaves sway softly.\nCAMERA MOVEMENT: Slow pan.", _pg.url)),
             ):
            rewritten_thread = chatgpt_runner.rewrite_prompt_in_thread(
                proj,
                "Flagged prompt",
                context=fake_ctx,
                page=vibes_tab,
                timeout_seconds=15,
                winning_examples=["SCENE 01 — Peepal Night\nSCENE ACTION: Ravi raises his lantern."],
                failure_reason="This content could not be generated. Please try a different prompt.",
            )
        self.assertIn("WINNING PROMPTS THAT ALREADY SUCCEEDED IN THIS VIDEO", sent_thread_msgs[0])
        self.assertIn("Ravi raises his lantern.", sent_thread_msgs[0])
        self.assertIn("Leaves sway softly.", rewritten_thread)

    def test_scene24_rate_limit_switches_to_peer_chrome_and_rewrites_matching_winning_prompts(self):
        prof2 = self.root / ".local/chrome-profile-2"
        (prof2 / "Default").mkdir(parents=True, exist_ok=True)
        plan_obj = plan(shots=24)
        st_obj = c.read(self.proj.with_name("state.json"))
        c.accept_plan(plan_obj, st_obj, "option-a")
        c.save(self.proj, plan_obj)
        c.save(self.proj.with_name("semantic-review.json"), review(plan_obj))
        current_hash = c.plan_hash(plan_obj)
        for key in ("CHAR-01-MEERA", "BG-01-ROOM") + tuple(f"opening-{i:03}" for i in range(1, 25)):
            img = _png_file(self.proj.parent / f"{key}.png")
            item = c.import_file(self.proj, img, "assets", key)
            item.update(
                plan_sha256=current_hash,
                provider_asset_id=f"media-{key}",
                provenance={
                    "status": "verified-original",
                    "sha256": item["sha256"],
                    "provider_project_id": "p1",
                    "provider_media_id": f"media-{key}",
                    "submission_receipt": f"job-{key}",
                },
            )
            st_obj["assets"][key] = item
        for idx in range(1, 24):
            st_obj.setdefault("selections", {})[str(idx)] = {"take": 1, "plan_sha256": current_hash}
            st_obj.setdefault("vibes_batches", {})[str(idx)] = {
                "active_batch_id": f"b-ok-{idx}",
                "batches": {
                    f"b-ok-{idx}": {
                        "id": f"b-ok-{idx}",
                        "phase": "generated",
                        "take_urls": [f"https://vibes.ai/projects/acct-1/content/{idx}-0"],
                        "submitted_prompt": f"SCENE {idx:02d} — Proven Winner\nSCENE ACTION: Meera raises lantern smoothly as mist drifts.\nMOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\nCAMERA MOVEMENT: Slow push-in.",
                    }
                },
            }
        st_obj["gallery"] = {"id": "gal-24", "status": "continued"}
        c.save(self.proj.with_name("state.json"), st_obj)
        visual_prompts.compile_plan(self.proj)
        c.save(
            self.proj.with_name("browser-context.json"),
            {
                "vibes_project_url": "https://vibes.ai/projects/acct-1",
                "vibes_project_id": "acct-1",
                "vibes_project_url_2": "https://vibes.ai/projects/acct-2",
                "vibes_project_id_2": "acct-2",
            },
        )

        submit_log = []
        cg_calls = []

        @contextmanager
        def fake_open(profile_dir=None, *, headless=False, download_dir=None):
            acct = "acct-2" if profile_dir is not None and Path(profile_dir).resolve() == prof2.resolve() else "acct-1"
            ctx = MagicMock()
            pg = MagicMock(url=f"https://vibes.ai/projects/{acct}")
            pg.is_closed.return_value = False
            ctx.pages = [pg]
            ctx.new_page.return_value = pg
            yield ctx, Path(download_dir or self.root / "dl")

        def fake_ensure(page, path_arg, ctx_arg, *, url_key="vibes_project_url", id_key="vibes_project_id", profile_label=""):
            acct = "acct-2" if url_key == "vibes_project_url_2" else "acct-1"
            return {url_key: f"https://vibes.ai/projects/{acct}", id_key: acct}

        def fake_seq_submit(page, path_arg, scene_num, opening_file, motion_prompt, st, **kwargs):
            acct = "acct-2" if "acct-2" in page.url else "acct-1"
            submit_log.append((acct, scene_num, motion_prompt))
            if acct == "acct-1":
                raise vibes_runner._VibesRateLimited("Too many requests. Please wait before generating again.")
            bid = f"b-win-{acct}-{scene_num}"
            b = {
                "id": bid,
                "phase": "generated",
                "submitted_prompt": motion_prompt,
                "take_urls": [f"https://vibes.ai/projects/{acct}/content/{scene_num}-0"],
            }
            node = st.setdefault("vibes_batches", {}).setdefault(str(scene_num), {"batches": {}})
            node.setdefault("batches", {})[bid] = b
            node["active_batch_id"] = bid
            return b

        def fake_seq_review(page, path_arg, plan_arg, sc, batch, st, dl_dir, vfn, **kwargs):
            if batch.get("take_urls"):
                st.setdefault("selections", {})[str(sc["scene"])] = {"take": 1, "plan_sha256": current_hash}
                vibes_runner._save_state(path_arg, st)
                return True
            return False

        def fake_cg_rewrite(prompt_text: str, *, winning_examples=None, failure_reason: str = "") -> str:
            cg_calls.append((prompt_text, list(winning_examples or ()), failure_reason))
            return (
                "SCENE 24 — Calm Finale\n"
                "SCENE ACTION: Meera holds the lantern calmly as cool mist drifts across the threshold.\n"
                "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
                "CAMERA MOVEMENT: Slow gentle push-in."
            )

        with patch("studio.gallery.manifest", return_value={"id": "gal-24"}), \
             patch("runtime.vibes_runner.open_session", fake_open), \
             patch("runtime.vibes_runner._ensure_vibes_project", side_effect=fake_ensure), \
             patch("runtime.vibes_runner._wait_for_vibes_composer", return_value=None), \
             patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._configure_and_submit_batch", side_effect=fake_seq_submit), \
             patch("runtime.vibes_runner._review_and_download_batch", side_effect=fake_seq_review):
            res = vibes_runner.run_vibes(
                self.proj,
                download_dir=self.root / "dl",
                submit_gap_seconds=0.0,
                max_in_flight=2,
                poll_seconds=0.02,
                timeout_seconds=10,
                chatgpt_rewrite_fn=fake_cg_rewrite,
            )

        self.assertEqual(24, res["selected_scenes"])
        self.assertEqual("acct-2", submit_log[-1][0])
        self.assertEqual(24, submit_log[-1][1])
        self.assertEqual(1, len(cg_calls))
        self.assertTrue(any("Meera raises lantern smoothly as mist drifts." in ex for ex in cg_calls[0][1]))
        self.assertIn("Too many requests", cg_calls[0][2])
        self.assertIn("Calm Finale", submit_log[-1][2])

    def test_daily_limit_flushes_queued_scenes_without_wasting_rewrites_and_detects_both_exhausted(self):
        prof2 = self.root / ".local/chrome-profile-2"
        (prof2 / "Default").mkdir(parents=True, exist_ok=True)
        plan_obj = plan(shots=6)
        st_obj = c.read(self.proj.with_name("state.json"))
        c.accept_plan(plan_obj, st_obj, "option-a")
        c.save(self.proj, plan_obj)
        c.save(self.proj.with_name("semantic-review.json"), review(plan_obj))
        current_hash = c.plan_hash(plan_obj)
        for key in ("CHAR-01-MEERA", "BG-01-ROOM") + tuple(f"opening-{i:03}" for i in range(1, 7)):
            img = _png_file(self.proj.parent / f"{key}.png")
            item = c.import_file(self.proj, img, "assets", key)
            item.update(
                plan_sha256=current_hash,
                provider_asset_id=f"media-{key}",
                provenance={
                    "status": "verified-original",
                    "sha256": item["sha256"],
                    "provider_project_id": "p1",
                    "provider_media_id": f"media-{key}",
                    "submission_receipt": f"job-{key}",
                },
            )
            st_obj["assets"][key] = item
        st_obj["gallery"] = {"id": "gal-6", "status": "continued"}
        c.save(self.proj.with_name("state.json"), st_obj)
        visual_prompts.compile_plan(self.proj)
        c.save(
            self.proj.with_name("browser-context.json"),
            {
                "vibes_project_url": "https://vibes.ai/projects/acct-1",
                "vibes_project_id": "acct-1",
                "vibes_project_url_2": "https://vibes.ai/projects/acct-2",
                "vibes_project_id_2": "acct-2",
            },
        )

        # Verify new daily/credit limit banners are detected accurately.
        self.assertTrue(vibes_runner._is_vibes_generation_limit_error({"provider_error": "Daily limit reached"}))
        self.assertTrue(vibes_runner._is_vibes_rate_limit_error({"provider_error": "429 Slow down"}))

        submit_calls = []
        cg_rewrite_scenes = []
        lock = threading.Lock()

        @contextmanager
        def fake_open(profile_dir=None, *, headless=False, download_dir=None):
            acct = "acct-2" if profile_dir is not None and Path(profile_dir).resolve() == prof2.resolve() else "acct-1"
            ctx = MagicMock()
            pg = MagicMock(url=f"https://vibes.ai/projects/{acct}")
            pg.is_closed.return_value = False
            ctx.pages = [pg]
            ctx.new_page.return_value = pg
            yield ctx, Path(download_dir or self.root / "dl")

        def fake_ensure(page, path_arg, ctx_arg, *, url_key="vibes_project_url", id_key="vibes_project_id", profile_label=""):
            acct = "acct-2" if url_key == "vibes_project_url_2" else "acct-1"
            return {url_key: f"https://vibes.ai/projects/{acct}", id_key: acct}

        def fake_submit(page, path_arg, scene_num, opening_file, motion_prompt, st, **kwargs):
            acct = "acct-2" if "acct-2" in page.url else "acct-1"
            with lock:
                submit_calls.append((acct, scene_num))
            if acct == "acct-1":
                raise vibes_runner._VibesRateLimited("Daily limit reached for this account", generation_limit=True)
            bid = f"b-ok-{acct}-{scene_num}"
            batch = {
                "id": bid,
                "phase": "submitted",
                "url": f"https://vibes.ai/projects/{acct}",
                "submitted_prompt": motion_prompt,
                "take_urls": [f"https://vibes.ai/projects/{acct}/content/{scene_num}-0"],
            }
            with vibes_runner._STATE_LOCK:
                node = st.setdefault("vibes_batches", {}).setdefault(str(scene_num), {"batches": {}})
                node.setdefault("batches", {})[bid] = batch
                node["active_batch_id"] = bid
            return batch

        def fake_sync(page, path_arg, st, inf, *a, **k):
            done = []
            for e in list(inf):
                e["batch"]["phase"] = "generated"
                done.append(e)
            return done

        def fake_dl(page, path_arg, sc, batch, st, dl_dir, winner, take_urls, chash):
            with vibes_runner._STATE_LOCK:
                st.setdefault("selections", {})[str(sc["scene"])] = {"take": winner, "plan_sha256": chash}
                vibes_runner._save_state(path_arg, st)

        pass_rev = {
            "takes": {"1": {"verdict": "pass", "start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "N/A", "continuity": "ok"}},
            "selected_take": 1,
        }

        def fake_cg(prompt_text: str, **kw) -> str:
            cg_rewrite_scenes.append(prompt_text)
            return "SCENE ACTION: Gentle lantern glow and mist.\nCAMERA MOVEMENT: Slow push-in."

        with patch("studio.gallery.manifest", return_value={"id": "gal-6"}), \
             patch("runtime.vibes_runner.open_session", fake_open), \
             patch("runtime.vibes_runner._ensure_vibes_project", side_effect=fake_ensure), \
             patch("runtime.vibes_runner._wait_for_vibes_composer", return_value=None), \
             patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._submit_vibes_batch", side_effect=fake_submit), \
             patch("runtime.vibes_runner._sync_batch_takes", side_effect=fake_sync), \
             patch("runtime.vibes_runner._capture_take_contact_sheets", return_value=({}, {})), \
             patch("runtime.vision_fallback.review_vibes_takes", return_value=pass_rev), \
             patch("runtime.vibes_runner._download_and_select_winner", side_effect=fake_dl):
            res = vibes_runner.run_vibes(
                self.proj,
                download_dir=self.root / "dl",
                submit_gap_seconds=0.0,
                max_in_flight=2,
                poll_seconds=0.02,
                timeout_seconds=10,
                chatgpt_rewrite_fn=fake_cg,
            )

        self.assertEqual(6, res["selected_scenes"])
        # Account 1 hit daily limit ONCE on its first attempt and flushed its queued scenes cleanly without extra retries!
        acct1_calls = [sc for acct, sc in submit_calls if acct == "acct-1"]
        self.assertEqual(1, len(acct1_calls))
        # ChatGPT rewrite ran ONLY once for the actively blocked scene, NOT for untouched queued scenes 2..3!
        self.assertEqual(1, len(cg_rewrite_scenes))

    def test_vibes_first_fail_immediate_chatgpt_recreate_second_fail_waits_two_minutes_and_toast_detection(self):
        self.assertEqual(120.0, vibes_runner._second_failure_wait_seconds(60.0))
        self.assertEqual(120.0, vibes_runner._second_failure_wait_seconds(95.0))
        self.assertAlmostEqual(0.3, vibes_runner._second_failure_wait_seconds(0.2))

        proj = self._setup_multi_shot_project("vp-two-tier-retry", shots=2)
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        st = c.read(proj.with_name("state.json"))
        sc1 = plan_obj["scenes"][0]
        scene2_prompt = compiled["motions"]["2"]["prompt"]
        st["selections"] = {"2": {"plan_sha256": c.plan_hash(plan_obj), "file": "videos/s2.mp4"}}
        st["vibes_batches"] = {"1": {"active_batch_id": "b-1", "batches": {"b-1": {"id": "b-1"}}}}
        c.update(proj, st)

        seen_calls = []

        def fake_cg(prompt_text: str, **kw) -> str:
            seen_calls.append((prompt_text, list(kw.get("winning_examples") or []), kw.get("failure_reason", "")))
            return f"SCENE 01 — Lantern\nSCENE ACTION: Recreated calm version #{len(seen_calls)}.\nCAMERA MOVEMENT: Slow pan."

        attempts = {1: 0}
        # Failure #1: Something went wrong -> IMMEDIATELY recreates via ChatGPT using winning prompt, NO 2m wait flag!
        p1 = vibes_runner._prepare_retry_or_raise(
            proj,
            st,
            sc1,
            "Bad failed prompt",
            {"id": "b-1", "take_urls": [], "provider_error": "Something went wrong. An unexpected error occurred."},
            attempts,
            max_replacements=1,
            plan=plan_obj,
            compiled=compiled,
            chatgpt_rewrite_fn=fake_cg,
        )
        self.assertEqual(1, len(seen_calls))
        self.assertIn(scene2_prompt[:40], "\n".join(seen_calls[0][1]))
        self.assertEqual(1, st["vibes_batches"]["1"]["chatgpt_rewrite_count"])
        self.assertFalse(st["vibes_batches"]["1"]["second_failure_cooldown"])
        self.assertIn("Recreated calm version #1", p1)

        # Failure #2 on recreated prompt -> waits 2m cooldown flag AND asks ChatGPT to recreate a 2nd time!
        st["vibes_batches"]["1"]["active_batch_id"] = "b-2"
        st["vibes_batches"]["1"]["batches"]["b-2"] = {"id": "b-2"}
        p2 = vibes_runner._prepare_retry_or_raise(
            proj,
            st,
            sc1,
            p1,
            {"id": "b-2", "take_urls": [], "provider_error": "Generation failed on Vibes."},
            attempts,
            max_replacements=1,
            plan=plan_obj,
            compiled=compiled,
            chatgpt_rewrite_fn=fake_cg,
        )
        self.assertEqual(2, len(seen_calls))
        self.assertEqual(2, st["vibes_batches"]["1"]["chatgpt_rewrite_count"])
        self.assertTrue(st["vibes_batches"]["1"]["second_failure_cooldown"])
        self.assertIn("Recreated calm version #2", p2)

        # Post-Generate click immediate DOM toast ("Something went wrong" / "You've reached your generation limit") is caught cleanly.
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.set_content(
                    '<html><body>'
                    '<div data-sonner-toast>Something went wrong An unexpected error occurred. Please try again.</div>'
                    '<textarea placeholder="Describe a video...">prompt</textarea>'
                    '<button aria-label="Generate">Generate</button></body></html>'
                )
                with patch("runtime.vibes_runner._prepare_vibes_composer_inputs", return_value=("https://vibes.ai/projects/p1", "p1", "")), \
                     patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]), \
                     patch("runtime.vibes_runner._fetch_project_batches", return_value=[]), \
                     patch("runtime.vibes_runner._raise_if_composer_limited"):
                    toast_batch = vibes_runner._submit_vibes_batch(
                        page, proj, 1, self.root / "open.png", "Bad failed prompt", st, vibes_project_url="https://vibes.ai/projects/p1"
                    )
                self.assertEqual("generated", toast_batch["phase"])
                self.assertIn("Something went wrong", toast_batch["provider_error"])

                page.set_content(
                    '<html><body>'
                    '<textarea placeholder="Describe a video...">prompt</textarea>'
                    '<button aria-label="Generate" onclick="document.body.insertAdjacentHTML(\'beforeend\', \'<div>You\\x27ve reached your generation limit</div>\')">Generate</button>'
                    '</body></html>'
                )
                st["vibes_batches"]["1"]["active_batch_id"] = None
                with patch("runtime.vibes_runner._prepare_vibes_composer_inputs", return_value=("https://vibes.ai/projects/p1", "p1", "")), \
                     patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]), \
                     patch("runtime.vibes_runner._fetch_project_batches", return_value=[]):
                    with self.assertRaises(vibes_runner._VibesRateLimited) as rl_ctx:
                        vibes_runner._submit_vibes_batch(
                            page, proj, 1, self.root / "open.png", "Bad failed prompt", st, vibes_project_url="https://vibes.ai/projects/p1"
                        )
                    self.assertTrue(rl_ctx.exception.generation_limit)
            finally:
                context.close()
                browser.close()

    def test_vibes_login_check_waits_30s_and_only_alerts_when_genuinely_signed_out(self):
        import inspect
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        self.assertEqual(30.0, inspect.signature(vibes_runner._ensure_vibes_project).parameters["login_notify_delay_seconds"].default)
        self.assertEqual(30.0, inspect.signature(vibes_runner._wait_for_vibes_composer).parameters["login_notify_delay_seconds"].default)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/projects/vp-late-auth":
                    # Simulates transient "Log in" during React/SSO hydration before becoming signed in.
                    html = b"""<!doctype html><html><body>
                    <button id="login-btn" onclick="window._autoClicked=true">Log in</button>
                    <script>
                    setTimeout(() => {
                        const b = document.getElementById('login-btn');
                        if (b) b.remove();
                        const c = document.createElement('div');
                        c.innerHTML = '<textarea placeholder="Describe a video..."></textarea><button>Advanced</button>';
                        document.body.appendChild(c);
                    }, 700);
                    </script></body></html>"""
                elif self.path == "/projects/vp-stuck-out":
                    html = b"""<!doctype html><html><body>
                    <button id="login-btn" onclick="window._autoClicked=true">Log in</button>
                    </body></html>"""
                elif self.path == "/":
                    html = b"""<!doctype html><html><body>
                    <button id="login-btn">Log in</button>
                    <script>
                    setTimeout(() => {
                        const b = document.getElementById('login-btn');
                        if (b) b.remove();
                        const cr = document.createElement('button');
                        cr.textContent = 'Create new';
                        cr.onclick = () => { history.pushState({}, '', '/projects/vp-created'); document.body.innerHTML = '<textarea placeholder="Describe a video..."></textarea><button>Advanced</button>'; };
                        document.body.appendChild(cr);
                    }, 700);
                    </script></body></html>"""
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
                # 1. Transient "Log in" clears within confirmation window -> ZERO Telegram alert
                notices = []
                page.goto(f"{base}/projects/vp-late-auth", wait_until="domcontentloaded")
                with patch("runtime.vibes_runner.notify_owner_login", side_effect=lambda m: notices.append(m)):
                    vibes_runner._wait_for_vibes_composer(
                        page,
                        project_base=f"{base}/projects/vp-late-auth",
                        timeout_ms=4000,
                        reload_after_ms=3500,
                        wait_interval_ms=100,
                        profile_label=".local/chrome-profile-2",
                        login_notify_delay_seconds=1.5,
                    )
                self.assertEqual([], notices)

                # 2. _ensure_vibes_project transient "Log in" before Create new -> ZERO alert
                notices_home = []
                page.goto(f"{base}/", wait_until="domcontentloaded")
                with patch("runtime.vibes_runner.notify_owner_login", side_effect=lambda m: notices_home.append(m)), \
                     patch.object(vibes_runner.selectors, "VIBES_URL", f"{base}/"):
                    ctx_out = vibes_runner._ensure_vibes_project(
                        page,
                        self.proj,
                        {},
                        profile_label=".local/chrome-profile",
                        timeout_ms=4000,
                        login_notify_delay_seconds=1.5,
                    )
                self.assertEqual("vp-created", ctx_out["vibes_project_id"])
                self.assertEqual([], notices_home)

                # 3. Genuinely signed out past confirmation delay -> sends EXACT sign-in alert once with profile_label
                notices_out = []
                page.goto(f"{base}/projects/vp-stuck-out", wait_until="domcontentloaded")
                with patch("runtime.vibes_runner.notify_owner_login", side_effect=lambda m: notices_out.append(m)):
                    with self.assertRaisesRegex(RuntimeError, "Vibes session requires sign-in"):
                        vibes_runner._wait_for_vibes_composer(
                            page,
                            project_base=f"{base}/projects/vp-stuck-out",
                            timeout_ms=1000,
                            reload_after_ms=900,
                            wait_interval_ms=100,
                            profile_label=".local/chrome-profile-2",
                            login_notify_delay_seconds=0.3,
                        )
                self.assertEqual(1, len(notices_out))
                self.assertIn("Vibes needs sign-in", notices_out[0])
                self.assertIn(".local/chrome-profile-2", notices_out[0])
            finally:
                context.close()
                browser.close()

    def test_vibes_handle_sanitization_transient_no_bypass_and_generation_limit_fail_fast(self):
        # 1. Dangerous entity handles sanitize at Vibes submit time while keeping clean @CHAR handles & 'relaxed closed mouths'.
        clean_sub = vibes_runner._sanitize_vibes_handles_for_submit(
            "@CHAR-01-AMAN watches @CHAR-03-RAAKH-PISHACH and @CHAR-02-CHUDAIL beside @CHAR-03-DEAD-PATIENT."
        )
        self.assertIn("@CHAR-01-AMAN", clean_sub)
        self.assertNotIn("PISHACH", clean_sub)
        self.assertNotIn("CHUDAIL", clean_sub)
        self.assertNotIn("DEAD-PATIENT", clean_sub)
        mod_norm = vibes_runner._apply_moderation_rewrites(
            "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence."
        )
        self.assertIn("relaxed closed mouths in quiet silence", mod_norm)

        # 2. ChatGPT rewrite after "Something went wrong" is ALSO normalized by diagnose_vibes_prompt (size + triggers).
        proj = self._setup_multi_shot_project("vp-norm-all", shots=1)
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        st = c.read(proj.with_name("state.json"))
        sc = plan_obj["scenes"][0]
        st["vibes_batches"] = {"1": {"active_batch_id": "b-sw", "batches": {"b-sw": {"id": "b-sw"}}}}
        long_unsafe_cg = (
            "SCENE 01 — Meera Ke Aansu\n\nCLIP LENGTH: 5 seconds\n"
            "SCENE ACTION: @CHAR-01-MEERA stands with skeletal fingers near exposed roots while "
            + ("thin mist drifts gently across the quiet courtyard stones " * 8)
            + "\nMOUTH / DIALOGUE RULE: No dialogue.\nCAMERA MOVEMENT: Slow push-in toward @CHAR-01-MEERA's face."
        )
        recreated = vibes_runner._prepare_retry_or_raise(
            proj,
            st,
            sc,
            "old prompt",
            {"id": "b-sw", "take_urls": [], "provider_error": "Something went wrong. Try again."},
            {1: 0},
            1,
            plan=plan_obj,
            compiled=compiled,
            chatgpt_rewrite_fn=lambda _p, **kw: long_unsafe_cg,
        )
        self.assertLessEqual(len(recreated), 460)
        self.assertNotIn("skeletal", recreated.lower())
        self.assertNotIn("exposed", recreated.lower())
        self.assertNotIn("'s face", recreated.lower())
        self.assertNotIn("no dialogue", recreated.lower())

        # 3. Single-account generation_limit rechecks once (~0.15s in fast test mode) then raises clean progress error (not 2h loop).
        proj2 = self._setup_multi_shot_project("vp-single-gl", shots=2)
        plan2 = c.read(proj2)
        compiled2 = c.read(proj2.with_name("visual-prompts.json"))
        st2 = c.read(proj2.with_name("state.json"))
        st2["selections"] = {"1": {"take": 1, "plan_sha256": c.plan_hash(plan2)}}
        pg = MagicMock(url="https://vibes.ai/projects/vp-single-gl")
        pg.is_closed.return_value = False
        sub_calls = {"n": 0}
        sleep_calls: list[float] = []

        def always_gl(*args, **kwargs):
            sub_calls["n"] += 1
            raise vibes_runner._VibesRateLimited("You've reached your generation limit", generation_limit=True)

        with patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._wait_for_vibes_composer", return_value=None), \
             patch("runtime.vibes_runner._submit_vibes_batch", side_effect=always_gl), \
             patch("runtime.vibes_runner._sleep_with_page_check", side_effect=lambda _p, secs, _r, **kw: sleep_calls.append(float(secs))):
            with self.assertRaisesRegex(RuntimeError, r"reached its generation limit.*after completing 1 / 2 scenes"):
                vibes_runner._run_pipelined_vibes(
                    pg,
                    proj2,
                    plan2,
                    [plan2["scenes"][1]],
                    compiled2,
                    st2,
                    "https://vibes.ai/projects/vp-single-gl",
                    self.root / "dl-single-gl",
                    lambda *a, **k: {},
                    timeout_seconds=10,
                    submit_gap_seconds=0.1,
                    max_in_flight=2,
                    poll_seconds=0.02,
                    max_replacements=1,
                    worker_label="Account 1",
                )
        self.assertEqual(2, sub_calls["n"])
        self.assertTrue(sleep_calls and max(sleep_calls) <= 0.25)

        # 4. Prestage generation_limit spills immediately to healthy peer Chrome instead of cooling down locally.
        spill_list = []
        clock = [100.0]

        def mono():
            clock[0] += 0.01
            return clock[0]

        st3 = c.read(proj2.with_name("state.json"))
        st3["selections"] = {}
        with patch("runtime.vibes_runner.time.monotonic", side_effect=mono), \
             patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._wait_for_vibes_composer", return_value=None), \
             patch(
                 "runtime.vibes_runner._prepare_vibes_composer_inputs",
                 side_effect=vibes_runner._VibesRateLimited("Daily limit reached", generation_limit=True),
             ):
            vibes_runner._run_pipelined_vibes(
                pg,
                proj2,
                plan2,
                list(plan2["scenes"]),
                compiled2,
                st3,
                "https://vibes.ai/projects/vp-single-gl",
                self.root / "dl-pre-gl",
                lambda *a, **k: {},
                timeout_seconds=10,
                submit_gap_seconds=10.0,
                initial_delay_seconds=10.0,
                max_in_flight=2,
                poll_seconds=0.02,
                max_replacements=1,
                worker_label="Account 1",
                spillover_origin="primary",
                spillover_items=spill_list,
                account_gen_limited={"primary": False, "secondary": False},
            )
        self.assertEqual([1, 2], [sp.scene["scene"] for sp in spill_list])

        # 5. Simultaneous "You've reached your generation limit" banner + "Something went wrong" toast raises generation_limit=True.
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            tpg = context.new_page()
            try:
                tpg.set_content(
                    '<html><body>'
                    '<div>You\'ve reached your generation limit. Please try again later.</div>'
                    '<div data-sonner-toast>Something went wrong An unexpected error occurred. Please try again.</div>'
                    '<textarea placeholder="Describe a video...">prompt</textarea>'
                    '<button aria-label="Generate">Generate</button></body></html>'
                )
                st["vibes_batches"]["1"]["active_batch_id"] = None
                with patch("runtime.vibes_runner._prepare_vibes_composer_inputs", return_value=("https://vibes.ai/projects/p1", "p1", "")), \
                     patch("runtime.vibes_runner._collect_project_grid_items", return_value=[]), \
                     patch("runtime.vibes_runner._fetch_project_batches", return_value=[]), \
                     patch("runtime.vibes_runner._wait_for_generate_enabled", return_value=tpg.locator("button[aria-label='Generate']")), \
                     patch("runtime.vibes_runner._raise_if_composer_limited"):
                    with self.assertRaises(vibes_runner._VibesRateLimited) as ctx_gl:
                        vibes_runner._submit_vibes_batch(
                            tpg, proj, 1, self.root / "open.png", "prompt", st, vibes_project_url="https://vibes.ai/projects/p1"
                        )
                    self.assertTrue(ctx_gl.exception.generation_limit)
            finally:
                context.close()
                browser.close()

    def test_adaptive_in_flight_step_down_to_one_and_transient_error_respects_gap(self):
        # Verify "Something went wrong" applies cooldown (no immediate bypass) and steps live in-flight 4 -> 2 -> 1.
        proj = self._setup_multi_shot_project("vp-stepdown", shots=3)
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        st = c.read(proj.with_name("state.json"))
        pg = MagicMock(url="https://vibes.ai/projects/vp-stepdown")
        pg.is_closed.return_value = False

        now_clock = [1000.0]

        def fake_mono():
            now_clock[0] += 0.5
            return now_clock[0]

        def fake_sleep(_pg, secs, _reason, **kw):
            now_clock[0] += float(secs)

        sub_log = []
        active_pending = set()
        max_seen_after_hit2 = [0]
        cg_idx = [0]

        def fake_cg(_p, **kw):
            cg_idx[0] += 1
            return (
                f"SCENE 01 — Lantern #{cg_idx[0]}\n"
                f"SCENE ACTION: Gentle lantern glow and subtle mist #{cg_idx[0]}.\n"
                "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
                "CAMERA MOVEMENT: Slow pan."
            )

        def fake_submit(_pg, _p, sc_num, _op, mp, st_d, **kw):
            sub_log.append((sc_num, now_clock[0]))
            bid = f"b-step-{len(sub_log)}"
            if len(sub_log) in (1, 2):
                b = {
                    "id": bid,
                    "phase": "generated",
                    "submitted_prompt": mp,
                    "take_urls": [],
                    "provider_error": "Something went wrong. Try again.",
                }
            else:
                b = {
                    "id": bid,
                    "phase": "submitted",
                    "submitted_prompt": mp,
                    "take_urls": [f"https://vibes.ai/projects/vp-stepdown/content/{bid}-0"],
                }
            node = st_d.setdefault("vibes_batches", {}).setdefault(str(sc_num), {})
            node["active_batch_id"] = bid
            node.setdefault("batches", {})[bid] = b
            active_pending.add(bid)
            if len(sub_log) >= 3:
                max_seen_after_hit2[0] = max(max_seen_after_hit2[0], len(active_pending))
            return b

        def fake_sync(_pg, _p, _st, entries, *a, **k):
            done = []
            for e in list(entries):
                b = e["batch"]
                if b.get("provider_error") or b.get("phase") == "generated":
                    active_pending.discard(b["id"])
                    done.append(e)
                else:
                    # Stay in_flight for 1 poll cycle so any second concurrent submission would raise active_pending > 1.
                    if b.get("_polled_once"):
                        b["phase"] = "generated"
                        active_pending.discard(b["id"])
                        done.append(e)
                    else:
                        b["_polled_once"] = True
            return done

        def fake_review(_pg, _p, pl_a, sc_a, b_a, st_a, *r, **kw):
            if b_a.get("take_urls"):
                st_a.setdefault("selections", {})[str(sc_a["scene"])] = {
                    "take": 1,
                    "plan_sha256": c.plan_hash(pl_a),
                }
                return True
            return False

        with patch("runtime.vibes_runner.time.monotonic", side_effect=fake_mono), \
             patch("runtime.vibes_runner._sleep_with_page_check", side_effect=fake_sleep), \
             patch("runtime.vibes_runner._on_vibes_project_root", return_value=True), \
             patch("runtime.vibes_runner._wait_for_vibes_composer", return_value=None), \
             patch("runtime.vibes_runner._prepare_vibes_composer_inputs", return_value=("https://vibes.ai/projects/vp-stepdown", "vp-stepdown", "")), \
             patch("runtime.vibes_runner._submit_vibes_batch", side_effect=fake_submit), \
             patch("runtime.vibes_runner._sync_batch_takes", side_effect=fake_sync), \
             patch("runtime.vibes_runner._review_and_download_batch", side_effect=fake_review):
            vibes_runner._run_pipelined_vibes(
                pg,
                proj,
                plan_obj,
                list(plan_obj["scenes"]),
                compiled,
                st,
                "https://vibes.ai/projects/vp-stepdown",
                self.root / "dl-stepdown",
                lambda *a, **k: {},
                timeout_seconds=30,
                submit_gap_seconds=10.0,
                max_in_flight=4,
                poll_seconds=0.1,
                chatgpt_rewrite_fn=fake_cg,
                max_replacements=2,
                worker_label="Account 1",
            )

        # Transient hit #1 & #2 did NOT bypass cooldown/gap (delta >= 75s server cooldown each time!).
        self.assertGreaterEqual(len(sub_log), 5)
        self.assertGreaterEqual(sub_log[2][1] - sub_log[0][1], 75.0)
        self.assertEqual(1, max_seen_after_hit2[0])
        self.assertEqual([1, 2, 3], sorted(int(k) for k in st["selections"].keys()))

    def test_wave1_chatgpt_rewrite_preserves_multiline_format_filters_failed_examples_and_caps_transient_retries(self):
        from runtime import chatgpt_runner

        proj = self._setup_multi_shot_project("vp-wave1-cg-cap", shots=3)
        plan_obj = c.read(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        st = c.read(proj.with_name("state.json"))
        p_hash = c.plan_hash(plan_obj)

        win_multiline = (
            "SCENE 01 — Courtyard Lantern\n"
            "CLIP LENGTH: 5 seconds\n"
            "SCENE ACTION: @CHAR-01-MEERA raises brass lantern calmly.\n"
            "CAMERA MOVEMENT: Slow pan."
        )
        compiled["motions"]["1"]["prompt"] = win_multiline
        compiled["motions"]["2"]["prompt"] = "SCENE 02 — Failed Scene 2 prompt"
        compiled["motions"]["3"]["prompt"] = "SCENE 03 — Failed Scene 3 prompt"
        c.save(proj.with_name("visual-prompts.json"), compiled)

        # Scene 1 selected on Muse, Scene 2 failed with non-moderation error, Scene 3 has all takes rejected -> ONLY Scene 1 returned!
        st["selections"] = {"1": {"take": 1, "plan_sha256": p_hash}}
        st["muse_batches"] = {
            "1": {
                "active_batch_id": "m-1",
                "last_rewritten_prompt": win_multiline,
                "batches": {"m-1": {"phase": "selected", "prompt": "Animate this still: SCENE 01", "error": ""}},
            },
            "2": {
                "active_batch_id": "m-2",
                "batches": {"m-2": {"phase": "failed", "prompt": "Bad 2", "error": "Failed to generate video"}},
            },
        }
        st["vibes_batches"] = {
            "3": {
                "active_batch_id": "b-3",
                "batches": {
                    "b-3": {
                        "id": "b-3",
                        "take_urls": ["https://vibes.ai/t1"],
                        "rejected_reviews": {"https://vibes.ai/t1": "bad motion"},
                        "submitted_prompt": "Rejected scene 3",
                    }
                },
            }
        }
        c.update(proj, st)

        examples = vibes_runner._approved_prompt_examples(plan_obj, compiled, st, exclude_scene=2, limit=3)
        self.assertEqual([win_multiline], examples)

        msg = chatgpt_runner._build_rewrite_thread_message(
            "SCENE 02 — Failed",
            winning_examples=examples,
            failure_reason="Something went wrong",
        )
        self.assertIn(win_multiline, msg)
        self.assertIn("EXACT style, multiline format", msg)
        self.assertTrue(msg.endswith("Rewrite this prompt."))

        # After 2 ChatGPT recreations fail with transient errors, primary worker spills immediately instead of 10-retry quota drain.
        st["vibes_batches"]["2"] = {
            "active_batch_id": "b-2",
            "chatgpt_rewrite_count": 2,
            "llm_rewrite_tried": True,
            "transient_retry_count": 0,
            "batches": {"b-2": {"id": "b-2"}},
        }
        with self.assertRaises(vibes_runner._SpilloverScene):
            vibes_runner._prepare_retry_or_raise(
                proj,
                st,
                plan_obj["scenes"][1],
                "Already twice rewritten",
                {"id": "b-2", "take_urls": [], "provider_error": "Something went wrong. Try again."},
                {2: 1},
                1,
                plan=plan_obj,
                compiled=compiled,
                spillover_origin="primary",
                chatgpt_rewrite_fn=lambda p, **kw: p,
            )

        # Single-account mode (spillover_origin=None) allows at most 1 final transient retry after 2 ChatGPT rewrites, then stops instead of 10-retry spam.
        st["vibes_batches"]["2"]["active_batch_id"] = "b-2"
        st["vibes_batches"]["2"]["transient_retry_count"] = 0
        final_try = vibes_runner._prepare_retry_or_raise(
            proj,
            st,
            plan_obj["scenes"][1],
            "Already twice rewritten",
            {"id": "b-2", "take_urls": [], "provider_error": "Something went wrong. Try again."},
            {2: 1},
            1,
            plan=plan_obj,
            compiled=compiled,
            spillover_origin=None,
            chatgpt_rewrite_fn=lambda p, **kw: p,
        )
        self.assertEqual("Already twice rewritten", final_try)
        self.assertEqual(1, st["vibes_batches"]["2"]["transient_retry_count"])
        st["vibes_batches"]["2"]["active_batch_id"] = "b-2b"
        st["vibes_batches"]["2"]["batches"]["b-2b"] = {"id": "b-2b"}
        with self.assertRaises(RuntimeError):
            vibes_runner._prepare_retry_or_raise(
                proj,
                st,
                plan_obj["scenes"][1],
                "Already twice rewritten",
                {"id": "b-2b", "take_urls": [], "provider_error": "Something went wrong. Try again."},
                {2: 1},
                1,
                plan=plan_obj,
                compiled=compiled,
                spillover_origin=None,
                chatgpt_rewrite_fn=lambda p, **kw: p,
            )


if __name__ == "__main__":
    unittest.main()
