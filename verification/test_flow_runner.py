"""Offline Playwright tests for Google Flow 3-wave workflow, baseline diffing, 1K download, and duplicate guards."""
from contextlib import contextmanager
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image
from playwright.sync_api import sync_playwright

from studio import core as c
from runtime import flow_runner, ui_selectors as selectors, vision_fallback, visual_prompts
from verification.adaptive.fixtures import plan, review


def make_png_bytes(width: int = 16, height: int = 9, color=(30, 60, 90)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


class FlowHarness:
    """Local HTTP simulator matching observed Flow DOM: New project, tiles, Asset list, /edit/, 1K Original size."""

    def __init__(
        self,
        download_dir: Path,
        *,
        timeout_download_event: bool = False,
        render_delays_ms: dict[int, int] | None = None,
        virtualized_hidden_ids: set[str] | None = None,
        download_delay_ms: int = 0,
    ):
        self.download_dir = download_dir
        self.timeout_download_event = timeout_download_event
        self.render_delays_ms = render_delays_ms or {}
        self.virtualized_hidden_ids = set(virtualized_hidden_ids or set())
        self.download_delay_ms = int(download_delay_ms)
        self.png_bytes = make_png_bytes(16, 9)
        self.submits = 0
        self.submit_times = []
        self.downloads = []
        self.download_times = []
        self.new_project_clicks = 0
        self.tiles = [
            {
                "media_id": "old-media-000",
                "prompt": "Old historical tile",
                "label": "Old tile",
            }
        ]
        self.last_prompt = ""
        self.last_chips = []
        self.server = None

    def start(self):
        harness = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/":
                    html = """<!doctype html><html><body>
                    <h1>Google Flow</h1>
                    <button onclick="window._newClick()">New project</button>
                    <script>
                    window._newClick = async () => {
                        await fetch('/api/new', {method:'POST'});
                        location.href = '/project/proj-flow-1';
                    };
                    </script></body></html>"""
                    self._send(200, "text/html; charset=utf-8", html.encode())
                elif self.path == "/project/proj-flow-1":
                    tiles_html = "".join(
                        f'<FLOW-GRID-TILE-CONTAINER role="group" aria-label="{t["label"]}">'
                        f'<img alt="Tile displaying a user\'s image" data-media-id="{t["media_id"]}" src="/img/{t["media_id"]}.png">'
                        f"</FLOW-GRID-TILE-CONTAINER>"
                        for t in harness.tiles
                        if t["media_id"] not in harness.virtualized_hidden_ids
                    )
                    html = f"""<!doctype html><html><body>
                    <input aria-label="Editable text" value="Dec 01 - 23:19" />
                    <button aria-label="Settings trigger">Nano Banana 2.1 crop_16_9 x1</button>
                    <div id="chips"></div>
                    <div role="textbox" contenteditable="true" aria-label="What do you want to create?"></div>
                    <button aria-label="Add ingredients to the prompt box" onclick="openPicker()">Add ingredients to the prompt box</button>
                    <button aria-label="Start generation" onclick="submitGen()">Start generation</button>
                    <div id="picker" style="display:none" aria-label="Asset list" role="listbox">
                        <div role="option" data-ref="CHAR-01-MEERA" onclick="addChip('Meera CHAR-01-MEERA')">Meera (CHAR-01-MEERA)</div>
                        <div role="option" data-ref="BG-01-ROOM" onclick="addChip('Room BG-01-ROOM')">Room (BG-01-ROOM)</div>
                    </div>
                    <div id="grid">{tiles_html}</div>
                    <script>
                    const grid = document.getElementById('grid');
                    const picker = document.getElementById('picker');
                    const chips = document.getElementById('chips');
                    const box = document.querySelector('[aria-label="What do you want to create?"]');
                    function openPicker() {{ picker.style.display = 'block'; }}
                    function addChip(name) {{
                        const btn = document.createElement('button');
                        btn.setAttribute('aria-label', 'Ingredient');
                        btn.textContent = name;
                        btn.onclick = () => btn.remove();
                        chips.appendChild(btn);
                        picker.style.display = 'none';
                    }}
                    grid.addEventListener('dblclick', (e) => {{
                        const img = e.target.closest('FLOW-GRID-TILE-CONTAINER, img[data-media-id]')?.querySelector('img[data-media-id]') || e.target.closest('img[data-media-id]');
                        if (img) location.href = '/project/proj-flow-1/edit/' + img.getAttribute('data-media-id');
                    }});
                    async function submitGen() {{
                        const attached = Array.from(chips.querySelectorAll('[aria-label="Ingredient"]')).map(x => x.textContent);
                        const resp = await fetch('/api/submit', {{
                            method: 'POST',
                            headers: {{'Content-Type':'application/json'}},
                            body: JSON.stringify({{prompt: box.innerText, chips: attached}})
                        }});
                        const data = await resp.json();
                        const tile = document.createElement('FLOW-GRID-TILE-CONTAINER');
                        tile.setAttribute('role', 'group');
                        tile.setAttribute('aria-label', data.prompt);
                        tile.textContent = 'image 0% ' + data.prompt;
                        grid.prepend(tile);
                        box.innerText = '';
                        const mount = () => {{
                            tile.textContent = '';
                            tile.setAttribute('aria-label', data.label);
                            const img = document.createElement('img');
                            img.setAttribute('alt', "Tile displaying a user's image");
                            img.setAttribute('data-media-id', data.media_id);
                            img.src = '/img/' + data.media_id + '.png';
                            tile.appendChild(img);
                        }};
                        if (data.delay_ms > 0) setTimeout(mount, data.delay_ms);
                        else mount();
                    }}
                    </script></body></html>"""
                    self._send(200, "text/html; charset=utf-8", html.encode())
                elif self.path.startswith("/project/proj-flow-1/edit/"):
                    mid = self.path.rsplit("/", 1)[-1]
                    tile = next((t for t in harness.tiles if t["media_id"] == mid), None)
                    prompt_text = tile["prompt"] if tile else ""
                    html = f"""<!doctype html><html><body>
                    <button aria-label="Download media" onclick="document.getElementById('dlmenu').style.display='block'">Download media</button>
                    <div id="dlmenu" style="display:none">
                        <div role="menuitem" onclick="triggerDownload()">1K Original size</div>
                    </div>
                    <button aria-label="Finished editing" onclick="location.href='/project/proj-flow-1'">Done</button>
                    <img alt="Read-only image view" src="/img/{mid}.png" />
                    <div role="region" aria-label="History"><p id="hist"></p></div>
                    <script>
                    document.getElementById('hist').textContent = {json.dumps(prompt_text)};
                    async function triggerDownload() {{
                        await fetch('/api/download/{mid}', {{method:'POST'}});
                        {"return;" if harness.timeout_download_event else f"setTimeout(() => {{ const a=document.createElement('a');a.href='/img/{mid}.png?dl=1';a.download='{mid}.png';a.click(); }}, {harness.download_delay_ms});" if harness.download_delay_ms > 0 else "const a=document.createElement('a');a.href='/img/" + mid + ".png?dl=1';a.download='" + mid + ".png';a.click();"}
                    }}
                    </script></body></html>"""
                    self._send(200, "text/html; charset=utf-8", html.encode())
                elif self.path.startswith("/img/"):
                    extra_headers = {}
                    if "dl=1" in self.path:
                        extra_headers["Content-Disposition"] = 'attachment; filename="original.png"'
                    self._send(200, "image/png", harness.png_bytes, extra_headers)
                else:
                    self._send(404, "text/plain", b"Not found")

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length) if length else b"{}"
                if self.path == "/api/new":
                    harness.new_project_clicks += 1
                    self._send(200, "application/json", b'{"ok":true}')
                elif self.path == "/api/submit":
                    payload = json.loads(body.decode("utf-8"))
                    harness.submits += 1
                    harness.submit_times.append(time.monotonic())
                    harness.last_prompt = payload["prompt"]
                    harness.last_chips = payload["chips"]
                    mid = f"media-gen-{harness.submits:03}"
                    delay_ms = harness.render_delays_ms.get(harness.submits, 0)
                    harness.tiles.append({"media_id": mid, "prompt": payload["prompt"], "label": f"Tile {harness.submits}"})
                    self._send(
                        200,
                        "application/json",
                        json.dumps({"media_id": mid, "label": f"Tile {harness.submits}", "prompt": payload["prompt"], "delay_ms": delay_ms}).encode(),
                    )
                elif self.path.startswith("/api/download/"):
                    mid = self.path.rsplit("/", 1)[-1]
                    harness.downloads.append(mid)
                    harness.download_times.append(time.monotonic())
                    if harness.timeout_download_event:
                        (harness.download_dir / f"Flow_{mid[:8]}.png").write_bytes(harness.png_bytes)
                    self._send(200, "application/json", b'{"ok":true}')
                else:
                    self._send(404, "text/plain", b"Not found")

            def _send(self, code, mime, data, headers=None):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_port}/"

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


class FlowRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for attr, val in (("ROOT", self.root), ("LOCAL", self.root / ".local"), ("PROJECTS", self.root / "projects")):
            p = patch.object(c, attr, val)
            p.start()
            self.addCleanup(p.stop)
        self.dl_dir = self.root / "downloads"
        self.dl_dir.mkdir(parents=True)
        self.proj = self.root / "projects/story/plan.json"
        self.proj.parent.mkdir(parents=True)
        self.plan_data = plan()
        self.state = {}
        c.accept_plan(self.plan_data, self.state, "option-a")
        c.save(self.proj, self.plan_data)
        c.save(self.proj.with_name("state.json"), self.state)
        c.save(self.proj.with_name("semantic-review.json"), review(self.plan_data))
        visual_prompts.compile_plan(self.proj)

    def _run_with_harness(
        self,
        harness: FlowHarness,
        *,
        send_gallery: bool = False,
        download_event_timeout_ms: int = 2000,
        submit_gap_seconds: float = 0.02,
        max_in_flight: int = 3,
        poll_seconds: float = 0.05,
        proj_path: Path | None = None,
    ):
        base_url = harness.start()
        self.addCleanup(harness.stop)

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.dl_dir)
                finally:
                    context.close()
                    browser.close()

        with patch.object(selectors, "FLOW_URL", base_url), \
             patch("runtime.flow_runner.open_session", fake_open_session), \
             patch("runtime.vision_fallback.call_vision_json", side_effect=AssertionError("VLM must not be called on normal Flow clicks")):
            return flow_runner.run_flow(
                proj_path or self.proj,
                download_dir=self.dl_dir,
                send_gallery=send_gallery,
                download_event_timeout_ms=download_event_timeout_ms,
                submit_gap_seconds=submit_gap_seconds,
                max_in_flight=max_in_flight,
                poll_seconds=poll_seconds,
            )

    def test_full_3_wave_flow_baseline_diff_ingredients_and_1k_download(self):
        from studio import gallery as g
        harness = FlowHarness(self.dl_dir, timeout_download_event=False)
        result = self._run_with_harness(harness)
        self.assertEqual(4, result["assets_ready"])
        self.assertEqual(1, harness.new_project_clicks)
        self.assertEqual(4, harness.submits)
        # Wave 3 openings attached both saved ingredients before submitting.
        self.assertEqual(["Room BG-01-ROOM", "Meera CHAR-01-MEERA"], harness.last_chips)
        # References stay in Flow without downloading PNGs; only scene openings download 1K originals.
        self.assertEqual(["media-gen-003", "media-gen-004"], harness.downloads)
        saved_state = c.read(self.proj.with_name("state.json"))
        for ref_key in ("CHAR-01-MEERA", "BG-01-ROOM"):
            self.assertEqual("verified-reference", saved_state["assets"][ref_key]["provenance"]["status"])
            self.assertNotIn("file", saved_state["assets"][ref_key])
        for scene_key in ("opening-001", "opening-002"):
            self.assertEqual("verified-original", saved_state["assets"][scene_key]["provenance"]["status"])
            self.assertTrue((self.proj.parent / saved_state["assets"][scene_key]["file"]).is_file())
        manifest = g.manifest(self.proj, self.plan_data, saved_state)
        self.assertEqual(2, len(manifest["scenes"]))
        ledger = c.read(self.proj.with_name("submission-queue.json"))
        self.assertEqual("media-gen-001", ledger["jobs"]["CHAR-01-MEERA"]["provider_media_id"])
        self.assertEqual("media-gen-004", ledger["jobs"]["opening-002"]["provider_media_id"])
        for job in ledger["jobs"].values():
            self.assertIn("old-media-000", job["baseline_ids"])
            self.assertNotEqual("old-media-000", job["provider_media_id"])

    def test_download_event_timeout_recovers_via_download_delivery_directory_capture(self):
        harness = FlowHarness(self.dl_dir, timeout_download_event=True)
        result = self._run_with_harness(harness, download_event_timeout_ms=800)
        self.assertEqual(4, result["assets_ready"])
        saved_state = c.read(self.proj.with_name("state.json"))
        self.assertEqual([16, 9], saved_state["assets"]["opening-001"]["provenance"]["dimensions"])
        self.assertEqual([16, 9], saved_state["assets"]["opening-002"]["provenance"]["dimensions"])

    def test_prepared_submission_marker_refuses_duplicate_generation(self):
        c.save(
            self.proj.with_name("submission-queue.json"),
            {
                "jobs": {
                    "CHAR-01-MEERA": {
                        "status": "submitting",
                        "phase": "prepared",
                        "baseline_ids": ["old-media-000"],
                    }
                },
                "last_submit": 0,
            },
        )
        harness = FlowHarness(self.dl_dir)
        with self.assertRaisesRegex(RuntimeError, "duplicate credits"):
            self._run_with_harness(harness)
        self.assertEqual(0, harness.submits)

    def test_missing_ingredient_chips_blocks_opening_submission(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(
                    """
                    <button aria-label="Add ingredients to the prompt box">Add</button>
                    <div aria-label="Asset list" role="listbox">
                        <div role="option">Meera (CHAR-01-MEERA)</div>
                        <div role="option">Room (BG-01-ROOM)</div>
                    </div>
                    """
                )
                state = {
                    "assets": {
                        "CHAR-01-MEERA": {"provider_asset_id": "m1"},
                        "BG-01-ROOM": {"provider_asset_id": "m2"},
                    }
                }
                with self.assertRaisesRegex(RuntimeError, "Ingredient chips"):
                    flow_runner._attach_ingredients(page, ["BG-01-ROOM", "CHAR-01-MEERA"], self.plan_data, state, chip_timeout_seconds=0.3)
            finally:
                browser.close()

    def test_settings_trigger_switches_x2_to_x1_and_blocks_if_stuck(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(
                    """
                    <button aria-label="Settings trigger">Nano Banana 2.1 crop_16_9 x2</button>
                    <div id="pop" style="display:none">
                        <button role="radio" aria-checked="true">image Image</button>
                        <button role="radio" aria-checked="true">crop_16_9 16:9</button>
                        <button role="radio" aria-checked="false" onclick="pick('x1')">x1</button>
                        <button role="radio" aria-checked="true" onclick="pick('x2')">x2</button>
                    </div>
                    <script>
                    const trig = document.querySelector('[aria-label="Settings trigger"]');
                    const pop = document.getElementById('pop');
                    trig.onclick = () => { pop.style.display = 'block'; };
                    function pick(val) {
                        trig.textContent = 'Nano Banana 2.1 crop_16_9 ' + val;
                    }
                    document.addEventListener('keydown', (e) => {
                        if (e.key === 'Escape') pop.style.display = 'none';
                    });
                    </script>
                    """
                )
                flow_runner._verify_image_settings(page)
                self.assertIn("x1", page.locator("button[aria-label='Settings trigger']").inner_text())

                # Verify fail-closed guard if x1 selection does not update trigger summary.
                page.set_content(
                    """
                    <button aria-label="Settings trigger">Nano Banana 2.1 crop_16_9 x2</button>
                    <div id="pop" style="display:none"><button role="radio">x1</button></div>
                    <script>
                    document.querySelector('[aria-label="Settings trigger"]').onclick = () => {
                        document.getElementById('pop').style.display = 'block';
                    };
                    </script>
                    """
                )
                with self.assertRaisesRegex(RuntimeError, "instead of x1"):
                    flow_runner._verify_image_settings(page)
            finally:
                browser.close()

    def test_tile_rename_search_src_key_and_grid_fallback(self):
        with sync_playwright() as pw, \
             patch("runtime.vision_fallback.call_vision_json", side_effect=AssertionError("VLM must not be called")):
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(
                    """
                    <input id="header-title" aria-label="Editable text" value="Dec 02 - 01:40" />
                    <div id="chips"></div>
                    <button aria-label="Add ingredients to the prompt box" onclick="openPicker()">Add ingredients</button>
                    <div id="picker" style="display:none" aria-label="Asset list" role="listbox">
                        <input aria-label="Search assets" placeholder="Search assets" oninput="filterOpts(this.value)" />
                        <div role="option" data-key="other" style="display:block" onclick="addChip('Other')">Man sitting on veranda</div>
                        <div role="option" data-key="bg" style="display:none" onclick="addChip('#BGD-01-ROOM')">
                            <img src="https://cdn.example/tok_bg=s1600-rw" />
                            <span>Rainy Indian porch</span>
                        </div>
                    </div>
                    <div id="grid">
                        <FLOW-GRID-TILE-CONTAINER role="group" aria-label="Man standing">
                            <img data-media-id="media-char-1" src="https://cdn.example/tok_char=w400-rw" />
                            <button aria-label="More options" onclick="openMenu('media-char-1')">more_vert</button>
                            <input class="tile-rename" aria-label="Editable text" style="display:none" value="Man standing" />
                        </FLOW-GRID-TILE-CONTAINER>
                        <FLOW-GRID-TILE-CONTAINER role="group" aria-label="Old porch caption">
                            <img data-media-id="media-bg-1" src="https://cdn.example/tok_bg=w400-rw" />
                            <button aria-label="More options" onclick="openMenu('media-bg-1')">more_vert</button>
                            <input class="tile-rename" aria-label="Editable text" style="display:none" value="Old porch caption" />
                        </FLOW-GRID-TILE-CONTAINER>
                    </div>
                    <div id="tile-menu" style="display:none">
                        <button role="menuitem" onclick="triggerRename()">edit Rename</button>
                        <button role="menuitem" onclick="triggerAddToPrompt()">add_2 Add to prompt</button>
                    </div>
                    <script>
                    let activeMediaId = null;
                    function openMenu(mid) {
                        activeMediaId = mid;
                        document.getElementById('tile-menu').style.display = 'block';
                    }
                    function triggerRename() {
                        document.getElementById('tile-menu').style.display = 'none';
                        const img = document.querySelector(`img[data-media-id="${activeMediaId}"]`);
                        const tile = img.closest('FLOW-GRID-TILE-CONTAINER');
                        const inp = tile.querySelector('.tile-rename');
                        inp.style.display = 'inline-block';
                        inp.focus();
                        inp.onkeydown = (e) => {
                            if (e.key === 'Enter') {
                                tile.setAttribute('aria-label', inp.value);
                                inp.style.display = 'none';
                            }
                        };
                    }
                    function triggerAddToPrompt() {
                        document.getElementById('tile-menu').style.display = 'none';
                        const img = document.querySelector(`img[data-media-id="${activeMediaId}"]`);
                        const tile = img.closest('FLOW-GRID-TILE-CONTAINER');
                        addChip(tile.getAttribute('aria-label'));
                    }
                    function openPicker() {
                        document.getElementById('picker').style.display = 'block';
                    }
                    function filterOpts(q) {
                        const ql = (q || '').toLowerCase();
                        document.querySelector('[data-key="other"]').style.display = ql ? 'none' : 'block';
                        document.querySelector('[data-key="bg"]').style.display = ql.includes('bgd-01-room') || ql.includes('bg-01-room') ? 'block' : 'none';
                    }
                    function addChip(label) {
                        const btn = document.createElement('button');
                        btn.setAttribute('aria-label', 'Ingredient');
                        btn.textContent = label;
                        document.getElementById('chips').appendChild(btn);
                        document.getElementById('picker').style.display = 'none';
                    }
                    </script>
                    """
                )
                grid = flow_runner.collect_media_state(page)
                self.assertEqual("https://cdn.example/tok_bg", next(x["src_key"] for x in grid if x["media_id"] == "media-bg-1"))

                self.assertTrue(flow_runner._rename_flow_tile(page, "media-char-1", "@CHAR-01-MEERA"))
                self.assertTrue(flow_runner._rename_flow_tile(page, "media-bg-1", "#BGD-01-ROOM"))
                self.assertEqual("Dec 02 - 01:40", page.locator("#header-title").input_value())
                self.assertEqual("@CHAR-01-MEERA", page.locator("FLOW-GRID-TILE-CONTAINER:has(img[data-media-id='media-char-1'])").get_attribute("aria-label"))
                self.assertEqual("#BGD-01-ROOM", page.locator("FLOW-GRID-TILE-CONTAINER:has(img[data-media-id='media-bg-1'])").get_attribute("aria-label"))

                state = {
                    "assets": {
                        "BG-01-ROOM": {"provider_asset_id": "media-bg-1", "provider_src_key": "https://cdn.example/tok_bg"},
                        "CHAR-01-MEERA": {"provider_asset_id": "media-char-1", "provider_src_key": "https://cdn.example/tok_char"},
                    }
                }
                # BG matches via Search assets + src_key despite AI caption; CHAR is missing from Asset list so falls back to tile Add to prompt.
                flow_runner._attach_ingredients(page, ["BG-01-ROOM", "CHAR-01-MEERA"], self.plan_data, state, chip_timeout_seconds=1.5)
                attached_chips = page.locator("button[aria-label='Ingredient']").all_inner_texts()
                self.assertEqual(["#BGD-01-ROOM", "@CHAR-01-MEERA"], attached_chips)
            finally:
                browser.close()

    def test_validate_blocks_devanagari_in_visual_prompts_and_allows_hindi_script(self):
        valid = copy.deepcopy(self.plan_data)
        valid["title"] = "बरसात की काली रात"
        valid["script"][0]["text"] = "उस अंधेरी रात बाबूजी बरामदे में बैठे थे।"
        c.validate(valid)

        bad_char = copy.deepcopy(valid)
        bad_char["characters"][0]["reference_prompt"] += " बूढ़ा आदमी चारपाई पर"
        with self.assertRaisesRegex(ValueError, "English"):
            c.validate(bad_char)

        bad_bg = copy.deepcopy(valid)
        bad_bg["backgrounds"][0]["empty_prompt"] = "पुराना गाँव का बरामदा"
        with self.assertRaisesRegex(ValueError, "English"):
            c.validate(bad_bg)

        bad_scene = copy.deepcopy(valid)
        bad_scene["scenes"][0]["image_prompt"] = "कमरे में लालटेन"
        with self.assertRaisesRegex(ValueError, "English"):
            c.validate(bad_scene)

    def test_swallowed_picker_click_falls_back_to_tile_add_to_prompt(self):
        with sync_playwright() as pw, \
             patch("runtime.vision_fallback.call_vision_json", side_effect=AssertionError("VLM must not be called")):
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(
                    """
                    <div id="chips"></div>
                    <button aria-label="Add ingredients to the prompt box" onclick="openPicker()">Add ingredients</button>
                    <div id="picker" style="display:none" aria-label="Asset list" role="listbox">
                        <div role="option" onclick="/* swallowed click! */">#BGD-01-ROOM Image</div>
                    </div>
                    <FLOW-GRID-TILE-CONTAINER role="group" aria-label="#BGD-01-ROOM">
                        <img data-media-id="media-bg-1" src="https://cdn.example/tok_bg=w400-rw" />
                        <button aria-label="More options" onclick="document.getElementById('menu').style.display='block'">more_vert</button>
                    </FLOW-GRID-TILE-CONTAINER>
                    <div id="menu" style="display:none">
                        <button role="menuitem" onclick="addFromTile()">add_2 Add to prompt</button>
                    </div>
                    <script>
                    function openPicker() { document.getElementById('picker').style.display = 'block'; }
                    function addFromTile() {
                        document.getElementById('menu').style.display = 'none';
                        const btn = document.createElement('button');
                        btn.setAttribute('aria-label', 'Ingredient');
                        btn.textContent = '#BGD-01-ROOM';
                        document.getElementById('chips').appendChild(btn);
                    }
                    </script>
                    """
                )
                state = {"assets": {"BG-01-ROOM": {"provider_asset_id": "media-bg-1", "provider_src_key": "https://cdn.example/tok_bg"}}}
                flow_runner._attach_ingredients(page, ["BG-01-ROOM"], self.plan_data, state, chip_timeout_seconds=0.8)
                self.assertEqual(["#BGD-01-ROOM"], page.locator("button[aria-label='Ingredient']").all_inner_texts())
            finally:
                browser.close()

    def test_pipelined_wave_submits_with_gap_and_concurrent_completion_skips_ref_downloads(self):
        # Two characters in Wave 1 + one background in Wave 2 + two scene openings in Wave 3.
        p = copy.deepcopy(self.plan_data)
        p["characters"].append({
            **p["characters"][0],
            "id": "CHAR-02-OTHER",
            "name": "Other",
            "reference_prompt": "Middle aged watchman standing on neutral grey background",
        })
        st = {}
        c.accept_plan(p, st, "option-a")
        c.save(self.proj, p)
        c.save(self.proj.with_name("state.json"), st)
        c.save(self.proj.with_name("semantic-review.json"), review(p))
        visual_prompts.compile_plan(self.proj)

        # Prompt 1 (CHAR-01) takes 900ms; Prompt 2 (CHAR-02) takes 150ms (finishes BEFORE CHAR-01).
        # Prompt 4 (opening-001) takes 700ms; Prompt 5 (opening-002) takes 150ms (finishes BEFORE opening-001).
        harness = FlowHarness(
            self.dl_dir,
            timeout_download_event=False,
            render_delays_ms={1: 900, 2: 150, 3: 150, 4: 700, 5: 150},
        )
        result = self._run_with_harness(
            harness,
            submit_gap_seconds=0.45,
            max_in_flight=3,
            poll_seconds=0.05,
        )
        self.assertEqual(5, result["assets_ready"])
        self.assertEqual(1, harness.new_project_clicks)
        self.assertEqual(5, harness.submits)
        # CHAR-02 submitted after ~0.45s gap BEFORE CHAR-01 finished at 0.9s.
        self.assertGreaterEqual(harness.submit_times[1] - harness.submit_times[0], 0.35)
        self.assertLess(harness.submit_times[1] - harness.submit_times[0], 0.85)
        # Only scene openings were downloaded; CHAR-* and BG-* never opened /edit/ for downloads.
        self.assertEqual(["media-gen-004", "media-gen-005"], harness.downloads)

        saved_state = c.read(self.proj.with_name("state.json"))
        self.assertEqual("media-gen-001", saved_state["assets"]["CHAR-01-MEERA"]["provider_asset_id"])
        self.assertEqual("media-gen-002", saved_state["assets"]["CHAR-02-OTHER"]["provider_asset_id"])
        self.assertEqual("media-gen-003", saved_state["assets"]["BG-01-ROOM"]["provider_asset_id"])
        self.assertEqual("media-gen-004", saved_state["assets"]["opening-001"]["provider_asset_id"])
        self.assertEqual("media-gen-005", saved_state["assets"]["opening-002"]["provider_asset_id"])
        for ref_key in ("CHAR-01-MEERA", "CHAR-02-OTHER", "BG-01-ROOM"):
            self.assertEqual("verified-reference", saved_state["assets"][ref_key]["provenance"]["status"])
        for scene_key in ("opening-001", "opening-002"):
            self.assertEqual("verified-original", saved_state["assets"][scene_key]["provenance"]["status"])

    def test_prompt_match_token_and_late_rpc_sync(self):
        lock = "2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading"
        p_bg1 = f"{lock}\nEMPTY BACKGROUND PLATE: Roadside Wide. Empty two-lane village road at night."
        p_bg2 = f"{lock}\nEMPTY BACKGROUND PLATE: Peepal Tree Close. Massive gnarled trunk under rain."
        t1 = flow_runner._prompt_match_token(p_bg1)
        t2 = flow_runner._prompt_match_token(p_bg2)
        self.assertTrue(t1.startswith("empty background plate: roadside wide"))
        self.assertTrue(t2.startswith("empty background plate: peepal tree close"))
        self.assertNotEqual(t1, t2)

        entry_bg2 = {"media_id": "mid-bg2", "texts": [p_bg2]}
        self.assertFalse(flow_runner._rpc_entry_matches_prompt(entry_bg2, p_bg1))
        self.assertTrue(flow_runner._rpc_entry_matches_prompt(entry_bg2, p_bg2))

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(
                    """
                    <FLOW-GRID-TILE-CONTAINER role="group">
                        <img data-media-id="mid-bg2" src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==" />
                    </FLOW-GRID-TILE-CONTAINER>
                    """
                )
                compiled = {"images": {"BG-01-ROOM": {"prompt": p_bg1}, "BG-02-PORCH": {"prompt": p_bg2}}}
                jobs = {
                    "BG-01-ROOM": {"status": "accepted", "baseline_ids": []},
                    "BG-02-PORCH": {"status": "accepted", "baseline_ids": []},
                }
                in_flight = ["BG-01-ROOM", "BG-02-PORCH"]
                ready = []
                # Simulate late arrival of ogiZ0b payload into rpc_bindings after submit finished.
                rpc_bindings = [entry_bg2]
                ledger_file = self.proj.with_name("submission-queue.json")
                flow_runner._sync_in_flight_jobs(
                    page, in_flight, ready, compiled, jobs, rpc_bindings, ledger_file, {"jobs": jobs}, self.proj
                )
                self.assertEqual(["BG-01-ROOM"], in_flight)
                self.assertEqual(["BG-02-PORCH"], ready)
                self.assertEqual("mid-bg2", jobs["BG-02-PORCH"]["provider_media_id"])
            finally:
                browser.close()

    def test_resumed_accepted_jobs_reconcile_multi_tiles_via_history_and_ignore_stale_monotonic(self):
        p = copy.deepcopy(self.plan_data)
        p["backgrounds"].append({
            **p["backgrounds"][0],
            "id": "BG-02-PORCH",
            "name": "Porch",
            "empty_prompt": "Empty rain-soaked wooden porch with extinguished brass lantern",
        })
        st = {}
        c.accept_plan(p, st, "option-a")
        # Mark CHAR-01-MEERA already verified so Flow resumes straight into orphaned Wave 2 BGs.
        compiled_tmp_path = self.proj
        c.save(compiled_tmp_path, p)
        c.save(self.proj.with_name("state.json"), st)
        c.save(self.proj.with_name("semantic-review.json"), review(p))
        visual_prompts.compile_plan(self.proj)
        comp = c.read(self.proj.with_name("visual-prompts.json"))
        st["assets"] = {
            "CHAR-01-MEERA": {
                "sha256": "a" * 64,
                "plan_sha256": c.plan_hash(p),
                "provider_asset_id": "media-char-existing",
                "provider_src_key": "",
                "provenance": {
                    "status": "verified-reference",
                    "sha256": "a" * 64,
                    "provider_project_id": "proj-flow-1",
                    "provider_media_id": "media-char-existing",
                    "submission_receipt": "rcpt-c1",
                    "prompt_sha256": c.plan_hash(comp["images"]["CHAR-01-MEERA"]),
                    "dependencies": {},
                },
            }
        }
        c.save(self.proj.with_name("state.json"), st)

        harness = FlowHarness(self.dl_dir, timeout_download_event=False)
        base_url = harness.start()
        self.addCleanup(harness.stop)
        # Flow already holds generated BG tiles from an interrupted previous run without data-hf-key.
        harness.tiles.extend([
            {"media_id": "media-bg-1", "prompt": comp["images"]["BG-01-ROOM"]["prompt"], "label": "Caption 1"},
            {"media_id": "media-bg-2", "prompt": comp["images"]["BG-02-PORCH"]["prompt"], "label": "Caption 2"},
        ])
        c.save(
            self.proj.with_name("browser-context.json"),
            {"project_id": "proj-flow-1", "flow_project_url": f"{base_url}project/proj-flow-1", "revision": 1},
        )
        c.save(
            self.proj.with_name("submission-queue.json"),
            {
                "jobs": {
                    "BG-01-ROOM": {
                        "status": "accepted",
                        "phase": "submitted",
                        "receipt": "rcpt-bg1",
                        "baseline_ids": ["old-media-000"],
                        "submitted_mono": 1.0,  # Stale cross-process monotonic timestamp must be ignored!
                        "prompt_sha256": c.plan_hash(comp["images"]["BG-01-ROOM"]),
                    },
                    "BG-02-PORCH": {
                        "status": "accepted",
                        "phase": "submitted",
                        "receipt": "rcpt-bg2",
                        "baseline_ids": ["old-media-000"],
                        "submitted_mono": 2.0,
                        "prompt_sha256": c.plan_hash(comp["images"]["BG-02-PORCH"]),
                    },
                },
                "last_submit": 0,
            },
        )

        result = self._run_with_harness(harness, send_gallery=False, download_event_timeout_ms=2000)
        self.assertEqual(5, result["assets_ready"])
        # Neither BG-01 nor BG-02 was re-submitted; only opening-001 and opening-002 submitted!
        self.assertEqual(2, harness.submits)
        self.assertEqual(["media-gen-001", "media-gen-002"], harness.downloads)
        final_state = c.read(self.proj.with_name("state.json"))
        self.assertEqual("media-bg-1", final_state["assets"]["BG-01-ROOM"]["provider_asset_id"])
        self.assertEqual("media-bg-2", final_state["assets"]["BG-02-PORCH"]["provider_asset_id"])

    def test_no_assets_found_keeps_picker_open_and_delayed_out_of_tile_rename_succeeds(self):
        with sync_playwright() as pw, \
             patch("runtime.vision_fallback.call_vision_json", side_effect=AssertionError("VLM must not be called")):
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(
                    """<!doctype html><html><body>
                    <div id="chips"></div>
                    <div id="bd" class="cdk-overlay-backdrop cdk-overlay-dark-backdrop"
                         style="display:none; position:fixed; inset:0; z-index:900; pointer-events:auto"></div>
                    <button id="add-ing" aria-label="Add ingredients to the prompt box" aria-expanded="false"
                            onclick="openPicker()">Add ingredients</button>
                    <div id="picker" style="display:none; position:relative; z-index:950">
                        <input id="search" aria-label="Search assets" placeholder="Search assets" oninput="renderList(this.value)" />
                        <div id="list-wrap"></div>
                    </div>
                    <FLOW-GRID-TILE-CONTAINER role="group" aria-label="Old character caption">
                        <img data-media-id="media-char-1" src="https://cdn.example/tok_char=w400-rw" />
                        <button aria-label="More options" onclick="openMenu()">more_vert</button>
                    </FLOW-GRID-TILE-CONTAINER>
                    <div id="menu" style="display:none; position:relative; z-index:950">
                        <button role="menuitem" onclick="triggerDelayedRename()">edit Rename</button>
                    </div>
                    <div id="overlay-rename" style="display:none; position:relative; z-index:950">
                        <input id="rename-box" aria-label="Editable text" value="Old character caption" />
                    </div>
                    <script>
                    function openPicker() {
                        document.getElementById('bd').style.display = 'block';
                        document.getElementById('bd').classList.add('cdk-overlay-backdrop-showing');
                        document.getElementById('add-ing').setAttribute('aria-expanded', 'true');
                        document.getElementById('picker').style.display = 'block';
                        renderList(document.getElementById('search').value || '');
                    }
                    function renderList(q) {
                        const ql = (q || '').toLowerCase();
                        const wrap = document.getElementById('list-wrap');
                        if (ql.includes('char-01-meera') || ql.includes('no_match')) {
                            // Exact Flow DOM: Asset list removed when Search shows No assets found, while Search + backdrop stay open!
                            wrap.innerHTML = '<div>No assets found</div>';
                            return;
                        }
                        const items = [
                            {label: '#BGD-01-ROOM Image', img: 'https://cdn.example/tok_bg=s1600-rw', chip: '#BGD-01-ROOM'},
                            {label: 'Unrenamed hero standing Image', img: 'https://cdn.example/tok_char=s1600-rw', chip: '@CHAR-01-MEERA'}
                        ].filter(x => !ql || x.label.toLowerCase().includes(ql));
                        wrap.innerHTML = '<div aria-label="Asset list" role="listbox">' + items.map((x, idx) =>
                            `<div role="option" onclick="pickChip('${x.chip}')"><img src="${x.img}" /><span>${x.label}</span></div>`
                        ).join('') + '</div>';
                    }
                    function pickChip(chip) {
                        const b = document.createElement('button');
                        b.setAttribute('aria-label', 'Ingredient');
                        b.textContent = chip;
                        document.getElementById('chips').appendChild(b);
                        document.getElementById('picker').style.display = 'none';
                        document.getElementById('bd').style.display = 'none';
                        document.getElementById('bd').classList.remove('cdk-overlay-backdrop-showing');
                        document.getElementById('add-ing').setAttribute('aria-expanded', 'false');
                    }
                    function openMenu() { document.getElementById('menu').style.display = 'block'; }
                    function triggerDelayedRename() {
                        document.getElementById('menu').style.display = 'none';
                        // Simulate Angular focusing out-of-tile input 180ms after click.
                        setTimeout(() => {
                            const box = document.getElementById('rename-box');
                            document.getElementById('overlay-rename').style.display = 'block';
                            box.focus();
                            box.onkeydown = (e) => {
                                if (e.key === 'Enter') {
                                    document.querySelector("FLOW-GRID-TILE-CONTAINER").setAttribute('aria-label', box.value);
                                    document.getElementById('overlay-rename').style.display = 'none';
                                }
                            };
                        }, 180);
                    }
                    </script></body></html>"""
                )
                state = {
                    "assets": {
                        "BG-01-ROOM": {"provider_asset_id": "media-bg-1", "provider_src_key": "https://cdn.example/tok_bg"},
                        "CHAR-01-MEERA": {"provider_asset_id": "media-char-1", "provider_src_key": "https://cdn.example/tok_char"},
                    }
                }
                # 1. Attach #BGD-01-ROOM + unrenamed CHAR-01-MEERA: Search misses -> No assets found -> Strategy 2 clears search -> attaches via src_key!
                flow_runner._attach_ingredients(page, ["BG-01-ROOM", "CHAR-01-MEERA"], self.plan_data, state, chip_timeout_seconds=1.5)
                self.assertEqual(["#BGD-01-ROOM", "@CHAR-01-MEERA"], page.locator("button[aria-label='Ingredient']").all_inner_texts())

                # 2. Delayed out-of-tile rename succeeds cleanly.
                self.assertTrue(flow_runner._rename_flow_tile(page, "media-char-1", "@CHAR-01-MEERA"))
                self.assertEqual("@CHAR-01-MEERA", page.locator("FLOW-GRID-TILE-CONTAINER").get_attribute("aria-label"))
            finally:
                browser.close()


    def test_virtualized_unmounted_tile_collects_via_direct_edit_navigation_and_history(self):
        comp = c.read(self.proj.with_name("visual-prompts.json"))
        st = c.read(self.proj.with_name("state.json"))
        st["assets"] = {
            "CHAR-01-MEERA": {
                "sha256": "a" * 64,
                "plan_sha256": c.plan_hash(self.plan_data),
                "provider_asset_id": "media-char-1",
                "provider_src_key": "",
                "provenance": {"status": "verified-reference", "sha256": "a" * 64},
            },
            "BG-01-ROOM": {
                "sha256": "b" * 64,
                "plan_sha256": c.plan_hash(self.plan_data),
                "provider_asset_id": "media-bg-1",
                "provider_src_key": "",
                "provenance": {"status": "verified-reference", "sha256": "b" * 64},
            },
        }
        c.save(self.proj.with_name("state.json"), st)

        harness = FlowHarness(self.dl_dir, timeout_download_event=False, virtualized_hidden_ids={"media-scene-1"})
        harness.tiles.extend(
            [
                {
                    "media_id": "media-scene-1",
                    "prompt": comp["images"]["opening-001"]["prompt"],
                    "label": "Virtualized Scene 1",
                },
                {
                    "media_id": "media-scene-2",
                    "prompt": comp["images"]["opening-002"]["prompt"],
                    "label": "Mounted Scene 2",
                },
            ]
        )
        base_url = harness.start()
        self.addCleanup(harness.stop)

        context_data = {
            "project_id": "proj-flow-1",
            "flow_project_url": f"{base_url}project/proj-flow-1",
            "revision": 1,
        }
        ledger_file = self.proj.with_name("submission-queue.json")
        ledger = {
            "jobs": {
                "opening-001": {
                    "receipt": "rcpt-s1",
                    "prompt_sha256": c.plan_hash(comp["images"]["opening-001"]),
                    "provider_media_id": "media-scene-1",
                    "dependencies": {},
                },
                "opening-002": {
                    "receipt": "rcpt-s2",
                    "prompt_sha256": c.plan_hash(comp["images"]["opening-002"]),
                    "provider_media_id": "media-scene-2",
                    "dependencies": {},
                },
            }
        }
        c.save(ledger_file, ledger)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()
            try:
                page.goto(context_data["flow_project_url"], wait_until="domcontentloaded")
                # Confirm media-scene-1 is unmounted from the grid DOM while media-scene-2 is mounted.
                self.assertEqual(0, page.locator('img[data-media-id="media-scene-1"]').count())
                self.assertEqual(1, page.locator('img[data-media-id="media-scene-2"]').count())

                hist = flow_runner._read_tile_history_prompt(
                    page,
                    "media-scene-1",
                    project_url=context_data["flow_project_url"],
                )
                self.assertIn(" ".join(comp["images"]["opening-001"]["prompt"].split()), hist)
                self.assertTrue(page.url.endswith("/project/proj-flow-1"))

                for scene_key, mid in (("opening-001", "media-scene-1"), ("opening-002", "media-scene-2")):
                    out_file = flow_runner._open_tile_and_download_1k(
                        page,
                        self.proj,
                        scene_key,
                        comp["images"][scene_key],
                        self.plan_data,
                        st,
                        context_data,
                        ledger_file,
                        ledger,
                        mid,
                        self.dl_dir,
                        download_event_timeout_ms=2000,
                    )
                    self.assertTrue(out_file.is_file())
                    self.assertTrue(page.url.endswith("/project/proj-flow-1"))

                self.assertEqual(["media-scene-1", "media-scene-2"], harness.downloads)
                self.assertEqual("verified-original", st["assets"]["opening-001"]["provenance"]["status"])
                self.assertEqual("verified-original", st["assets"]["opening-002"]["provenance"]["status"])
                self.assertIn("media-scene-1.png", st["assets"]["opening-001"]["provider_src_key"])
            finally:
                context.close()
                browser.close()

    def test_scroll_find_media_sweeps_virtualized_container_and_return_fallback(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                def handle_route(route):
                    url = route.request.url
                    if url.endswith("/project/p1"):
                        route.fulfill(
                            status=200,
                            content_type="text/html",
                            body="""<!doctype html><html><body>
                            <div id="scroller" style="height:200px; overflow-y:auto;">
                                <div id="spacer" style="height:1200px; position:relative;"></div>
                            </div>
                            <script>
                            const scroller = document.getElementById('scroller');
                            const spacer = document.getElementById('spacer');
                            scroller.addEventListener('scroll', () => {
                                if (scroller.scrollTop >= 350 && !document.querySelector('img[data-media-id="tile-deep-1"]')) {
                                    const tile = document.createElement('FLOW-GRID-TILE-CONTAINER');
                                    tile.setAttribute('role', 'group');
                                    tile.setAttribute('aria-label', 'Deep tile');
                                    tile.innerHTML = '<img data-media-id="tile-deep-1" src="https://example.invalid/deep.png=w400">';
                                    spacer.appendChild(tile);
                                }
                            });
                            </script></body></html>""",
                        )
                    elif url.endswith("/project/p1/edit/tile-deep-1"):
                        route.fulfill(
                            status=200,
                            content_type="text/html",
                            body="""<!doctype html><html><body>
                            <button type="button">Finished editing</button>
                            </body></html>""",
                        )
                    else:
                        route.fulfill(status=404, body="not found")

                page.route("http://flow.local/**", handle_route)
                page.goto("http://flow.local/project/p1", wait_until="domcontentloaded")
                self.assertEqual(0, page.locator('img[data-media-id="tile-deep-1"]').count())
                loc = flow_runner._tile_locator(page, media_id="tile-deep-1")
                self.assertIsNotNone(loc)
                self.assertEqual(1, loc.count())

                page.goto("http://flow.local/project/p1/edit/tile-deep-1", wait_until="domcontentloaded")
                # Finished editing is a no-op button here; _return_to_project_grid must fall back cleanly to /project/p1.
                flow_runner._return_to_project_grid(page, project_url="http://flow.local/project/p1")
                self.assertEqual("http://flow.local/project/p1", page.url)
            finally:
                context.close()
                browser.close()

    def test_sync_in_flight_scrolls_virtualized_grid_to_top_when_scrolled_down(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.set_content(
                    """<!doctype html><html><body>
                    <div id="scroller" class="cdk-virtual-scrollable page-container" style="height:220px; overflow-y:auto;">
                        <div id="spacer" style="height:1800px;"></div>
                    </div>
                    <script>
                    const scroller = document.getElementById('scroller');
                    const spacer = document.getElementById('spacer');
                    function renderTop() {
                        spacer.innerHTML = scroller.scrollTop <= 10
                            ? '<FLOW-GRID-TILE-CONTAINER role="group"><img data-media-id="rpc-top-20" src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==" /></FLOW-GRID-TILE-CONTAINER>'
                            : '<FLOW-GRID-TILE-CONTAINER role="group"><img data-media-id="old-mid-1" src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==" /></FLOW-GRID-TILE-CONTAINER>';
                    }
                    scroller.scrollTop = 900;
                    renderTop();
                    scroller.addEventListener('scroll', renderTop);
                    </script></body></html>"""
                )
                self.assertEqual(0, page.locator('img[data-media-id="rpc-top-20"]').count())
                compiled = {"images": {"opening-020": {"prompt": "2D night hallway."}}}
                jobs = {"opening-020": {"status": "accepted", "rpc_media_id": "rpc-top-20", "baseline_ids": ["old-mid-1"]}}
                in_flight, ready = ["opening-020"], []
                flow_runner._sync_in_flight_jobs(
                    page, in_flight, ready, compiled, jobs, [], self.proj.with_name("submission-queue.json"), {"jobs": jobs}, self.proj
                )
                self.assertEqual([], in_flight)
                self.assertEqual(["opening-020"], ready)
                self.assertEqual("rpc-top-20", jobs["opening-020"]["provider_media_id"])
            finally:
                context.close()
                browser.close()

    def test_flow_allows_already_approved_plan_with_legacy_offscreen_speech_phrasing(self):
        p = plan(shots=1)
        p["script"][0]["speaker"] = "CHAR-01-MEERA"
        p["scenes"][0].update(
            audio_mode="offscreen",
            offscreen_staging="Rear 3/4 silhouette facing hallway.",
            action="Meera speaks softly, her mouth opening wide toward the door.",
            motion_prompt="Slow push-in as she gazes silently.",
        )
        state = {}
        c.accept_plan(p, state, "option-a")
        c.save(self.proj, p)
        c.save(self.proj.with_name("semantic-review.json"), review(p))
        plan_hash = c.plan_hash(p)
        for aid in ("CHAR-01-MEERA", "BG-01-ROOM", "opening-001"):
            img = self.root / f"{aid}.png"
            img.write_bytes(make_png_bytes())
            item = c.import_file(self.proj, img, "assets", aid)
            item["plan_sha256"] = plan_hash
            item["verified_by"] = "agent"
            item["evidence"] = "test-ready"
            item["provenance"] = {
                "origin": "flow-original",
                "status": "verified-original",
                "flow_job_id": f"job-{aid}",
                "expected_prompt_sha256": c.plan_hash({"prompt": f"{aid}-p", "plan_sha256": plan_hash}),
            }
            state.setdefault("assets", {})[aid] = item
        c.save(self.proj.with_name("state.json"), state)
        with patch("runtime.flow_runner.asset_evidence.registered_asset_ready", return_value=True):
            result = flow_runner.run_flow(self.proj, send_gallery=False)
        self.assertFalse(result["missing_count"]) if "missing_count" in result else self.assertEqual(str(self.proj), result["project"])

    def test_ensure_flow_project_navigates_away_from_wrong_project_and_recovers_from_assets(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                def handle_route(route):
                    url = route.request.url
                    if url.endswith("/project/wrong-proj") or url.endswith("/"):
                        route.fulfill(
                            status=200,
                            content_type="text/html",
                            body='<!doctype html><html><body><button>New project</button><textarea aria-label="What do you want to create?"></textarea></body></html>',
                        )
                    elif url.endswith("/project/real-proj"):
                        route.fulfill(
                            status=200,
                            content_type="text/html",
                            body='<!doctype html><html><body><textarea aria-label="What do you want to create?"></textarea></body></html>',
                        )
                    else:
                        route.fulfill(status=404, body="not found")

                page.route("http://flow-recover.local/**", handle_route)
                page.goto("http://flow-recover.local/project/wrong-proj", wait_until="domcontentloaded")
                state = {
                    "assets": {
                        "CHAR-01-MEERA": {"source_url": "http://flow-recover.local/project/real-proj"},
                    }
                }
                stale_ctx = {
                    "project_id": "wrong-proj",
                    "flow_project_url": "http://flow-recover.local/project/wrong-proj",
                    "revision": 1,
                }
                updated = flow_runner._ensure_flow_project(
                    page, self.proj, self.plan_data, stale_ctx, state=state, timeout_ms=5000
                )
                self.assertEqual("real-proj", updated["project_id"])
                self.assertEqual("http://flow-recover.local/project/real-proj", updated["flow_project_url"])
                self.assertTrue(page.url.endswith("/project/real-proj"))
            finally:
                context.close()
                browser.close()

    def test_picker_prefers_exact_media_id_or_src_key_over_duplicate_tag_matches(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.set_content(
                    """
                    <div aria-label="Asset list" role="listbox">
                        <div role="option" data-media-id="old-dup" onclick="window.picked='old'">
                            <img src="https://lh3.googleusercontent.com/stale-src=s0" />CHAR-01-AJAY
                        </div>
                        <div role="option" data-media-id="exact-mid-1" onclick="window.picked='exact'">
                            <img src="https://lh3.googleusercontent.com/exact-src=s0" />CHAR-01-AJAY
                        </div>
                    </div>
                    """
                )
                clicked = flow_runner._click_matched_option(
                    page,
                    ref_id="CHAR-01-AJAY",
                    tag_name="@CHAR-01-AJAY",
                    media_id="exact-mid-1",
                    src_key="https://lh3.googleusercontent.com/exact-src",
                    name_token="ajay",
                    prompt_token="young man",
                )
                self.assertTrue(clicked)
                self.assertEqual("exact", page.evaluate("window.picked"))
            finally:
                context.close()
                browser.close()

    def test_attach_ingredients_resolves_rotated_asb_src_key_from_grid_media_id_over_duplicate_name_tiles(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.set_content(
                    """
                    <div id="composer">
                        <div id="chips"></div>
                        <button aria-label="Add ingredients to the prompt box"
                                onclick="document.getElementById('picker').style.display='block'">+</button>
                    </div>
                    <div id="picker" style="display:none">
                        <input aria-label="Search assets" placeholder="Search assets" />
                        <div aria-label="Asset list" role="listbox">
                            <button role="option" onclick="window.picked='scene1'">
                                <img src="https://flow-content.google/image/s1=s0" />Priya and Ajay in hallway
                            </button>
                            <button role="option" onclick="window.picked='scene2'">
                                <img src="https://flow-content.google/image/s2=s0" />Priya walks toward Ajay
                            </button>
                            <button role="option" onclick="window.picked='ajay-ref'; const c=document.createElement('button'); c.setAttribute('aria-label','Ingredient'); document.getElementById('chips').appendChild(c);">
                                <img src="https://flow.google.com/asb/ROTATED_LIVE_TOKEN=s0" />Man standing in neutral pose
                            </button>
                        </div>
                    </div>
                    <flow-grid-tile-container>
                        <img data-media-id="mid-ajay-1" src="https://flow.google.com/asb/ROTATED_LIVE_TOKEN=w512" />
                    </flow-grid-tile-container>
                    """
                )
                plan_data = {
                    "characters": [{"id": "CHAR-01-AJAY", "name": "Ajay", "reference_prompt": "Young North Indian man"}],
                    "backgrounds": [],
                }
                state = {
                    "assets": {
                        "CHAR-01-AJAY": {
                            "provider_asset_id": "mid-ajay-1",
                            "provider_src_key": "https://flow.google.com/asb/STALE_OLD_TOKEN",
                        }
                    }
                }
                flow_runner._attach_ingredients(page, ["CHAR-01-AJAY"], plan_data, state, chip_timeout_seconds=2.0)
                self.assertEqual("ajay-ref", page.evaluate("window.picked"))
                self.assertEqual(1, page.locator("button[aria-label='Ingredient']").count())
            finally:
                context.close()
                browser.close()

    def test_attach_ingredients_falls_back_to_tile_grid_menu_when_asset_list_picker_is_missing(self):
        with sync_playwright() as pw, \
             patch("runtime.vision_fallback.call_vision_json", side_effect=AssertionError("VLM must not run")):
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.set_content(
                    """
                    <div id="composer"><div id="chips"></div>
                    <button aria-label="Add ingredients to the prompt box">+</button></div>
                    <flow-grid-tile-container>
                        <img data-media-id="mid-bg-fallback" src="https://flow.google.com/asb/BG_FALLBACK=w512" />
                        <button aria-label="More options" onclick="document.getElementById('menu').style.display='block'">more</button>
                    </flow-grid-tile-container>
                    <div id="menu" role="menu" style="display:none">
                        <button role="menuitem" onclick="document.getElementById('menu').style.display='none'; const b=document.createElement('button'); b.setAttribute('aria-label','Ingredient'); document.getElementById('chips').appendChild(b);">Add to prompt</button>
                    </div>
                    """
                )
                plan_data = {"characters": [], "backgrounds": [{"id": "BG-01-ROOM", "name": "Room"}]}
                state = {"assets": {"BG-01-ROOM": {"provider_asset_id": "mid-bg-fallback", "provider_src_key": "https://flow.google.com/asb/BG_FALLBACK"}}}
                orig_find = flow_runner.find_first
                with patch("runtime.flow_runner.find_first", side_effect=flow_runner.SelectorNotFoundError("Asset list", ["[aria-label='Asset list']"])):
                    flow_runner._attach_ingredients(page, ["BG-01-ROOM"], plan_data, state, chip_timeout_seconds=2.0)
                self.assertEqual(1, page.locator("button[aria-label='Ingredient']").count())
                _ = orig_find
            finally:
                context.close()
                browser.close()

    def test_prompt_match_token_recognizes_opening_pose_header(self):
        prompt = "STYLE LOCK\nOPENING POSE & PROPS: Ajay holds the brass lantern in the misty courtyard.\nCAMERA: eye-level"
        token = flow_runner._prompt_match_token(prompt)
        self.assertTrue(token.startswith("opening pose & props:"))
        self.assertIn("brass lantern", token)

    def test_flow_prefers_2k_upscaled_download_over_1k_and_validates_aspect_ratio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "projects/flow-2k/plan.json"
            proj.parent.mkdir(parents=True)
            with patch.object(c, "ROOT", root), patch.object(c, "LOCAL", root / ".local"), patch.object(c, "PROJECTS", root / "projects"):
                plan_data = plan()
                st = {}
                c.accept_plan(plan_data, st, "option-a")
                c.save(proj, plan_data)
                c.save(proj.with_name("state.json"), st)
                c.save(proj.with_name("semantic-review.json"), review(plan_data))
                visual_prompts.compile_plan(proj)
                comp = c.read(proj.with_name("visual-prompts.json"))
                st["assets"] = {
                    ref: {"sha256": "a" * 64}
                    for ref in comp["images"]["opening-001"].get("references", [])
                }
                png_1k = make_png_bytes(16, 9, (10, 20, 30))
                png_2k = make_png_bytes(32, 18, (20, 40, 60))
                clicked_resolutions = []
                prompt_text = comp["images"]["opening-001"]["prompt"]

                class Handler(BaseHTTPRequestHandler):
                    def log_message(self, format, *args):
                        return

                    def do_GET(self):
                        if self.path == "/project/proj-2k":
                            self._send(200, "text/html", b"<html><body>grid</body></html>")
                        elif self.path == "/project/proj-2k/edit/media-2k-1":
                            html = f"""<!doctype html><html><body>
                            <button aria-label="Download media" onclick="document.getElementById('dl').style.display='block'">Download media</button>
                            <div id="dl" style="display:none">
                                <div role="menuitem" onclick="dl('1k')">1K Original size</div>
                                <div role="menuitem" onclick="dl('2k')">2K Upscaled</div>
                            </div>
                            <button aria-label="Finished editing" onclick="location.href='/project/proj-2k'">Done</button>
                            <img alt="Read-only image view" src="/preview.png" />
                            <div role="region" aria-label="History"><p>{prompt_text}</p></div>
                            <script>
                            async function dl(tier) {{
                                await fetch('/api/pick/' + tier, {{method:'POST'}});
                                const a=document.createElement('a');
                                a.href='/file-' + tier + '.png?dl=1';
                                a.download='out-' + tier + '.png';
                                a.click();
                            }}
                            </script></body></html>"""
                            self._send(200, "text/html; charset=utf-8", html.encode())
                        elif self.path.startswith("/preview.png"):
                            self._send(200, "image/png", png_1k)
                        elif self.path.startswith("/file-2k.png"):
                            self._send(200, "image/png", png_2k, {"Content-Disposition": 'attachment; filename="2k.png"'})
                        elif self.path.startswith("/file-1k.png"):
                            self._send(200, "image/png", png_1k, {"Content-Disposition": 'attachment; filename="1k.png"'})
                        else:
                            self._send(404, "text/plain", b"404")

                    def do_POST(self):
                        if self.path.startswith("/api/pick/"):
                            clicked_resolutions.append(self.path.rsplit("/", 1)[-1])
                        self._send(200, "application/json", b'{"ok":true}')

                    def _send(self, code, mime, data, headers=None):
                        self.send_response(code)
                        self.send_header("Content-Type", mime)
                        self.send_header("Content-Length", str(len(data)))
                        for k, v in (headers or {}).items():
                            self.send_header(k, v)
                        self.end_headers()
                        self.wfile.write(data)

                srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                base = f"http://127.0.0.1:{srv.server_port}/project/proj-2k"
                ctx_data = {"project_id": "proj-2k", "flow_project_url": base}
                ledger = {"jobs": {"opening-001": {"receipt": "rec-1", "prompt_sha256": c.plan_hash(comp["images"]["opening-001"])}}}
                dl_dir = root / "dl"
                dl_dir.mkdir()
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(channel="chrome", headless=True)
                    ctx = browser.new_context(accept_downloads=True)
                    page = ctx.new_page()
                    try:
                        page.goto(base, wait_until="domcontentloaded")
                        out = flow_runner._open_tile_and_download_1k(
                            page,
                            proj,
                            "opening-001",
                            comp["images"]["opening-001"],
                            plan_data,
                            st,
                            ctx_data,
                            proj.with_name("submission-queue.json"),
                            ledger,
                            "media-2k-1",
                            dl_dir,
                            download_event_timeout_ms=5000,
                        )
                        self.assertTrue(out.is_file())
                    finally:
                        ctx.close()
                        browser.close()
                self.assertEqual(["2k"], clicked_resolutions)
                self.assertEqual([32, 18], st["assets"]["opening-001"]["provenance"]["dimensions"])

    def test_flow_dual_tab_generates_and_downloads_in_parallel(self):
        p = copy.deepcopy(self.plan_data)
        s3 = copy.deepcopy(p["scenes"][1])
        s3["scene"] = 3
        s3["opening"] = "Meera looking out into the dark porch rain"
        p["scenes"].append(s3)
        line3 = "बाहर तेज़ बारिश शुरू हो गई थी।"
        p["script"].append({"scene": 3, "speaker": "NARRATOR", "text": line3, "audio_mode": "tts"})
        if p.get("script_options"):
            p["script_options"][0]["text"] = p["script_options"][0]["text"].rstrip() + " " + line3

        st = {}
        c.accept_plan(p, st, "option-a")
        c.save(self.proj, p)
        c.save(self.proj.with_name("state.json"), st)
        c.save(self.proj.with_name("semantic-review.json"), review(p))
        visual_prompts.compile_plan(self.proj)

        # Prompt 3 (opening-001) renders quickly while downloads each take 1.1s on Tab 2.
        # Tab 1 keeps submitting opening-002 and opening-003 concurrently without waiting for downloads.
        harness = FlowHarness(
            self.dl_dir,
            render_delays_ms={3: 80, 4: 180, 5: 180},
            download_delay_ms=1100,
        )
        result = self._run_with_harness(
            harness,
            download_event_timeout_ms=5000,
            submit_gap_seconds=0.55,
            max_in_flight=2,
            poll_seconds=0.05,
        )
        self.assertEqual(5, result["assets_ready"])
        self.assertEqual(5, harness.submits)
        self.assertEqual(["media-gen-003", "media-gen-004", "media-gen-005"], harness.downloads)
        # Tab 2 started downloading opening-001 BEFORE Tab 1 submitted opening-003.
        self.assertLess(harness.download_times[0], harness.submit_times[4])
        saved_state = c.read(self.proj.with_name("state.json"))
        for key in ("opening-001", "opening-002", "opening-003"):
            self.assertEqual("verified-original", saved_state["assets"][key]["provenance"]["status"])
            self.assertTrue((self.proj.parent / saved_state["assets"][key]["file"]).is_file())

    def test_verify_openings_regenerates_mismatched_location_tile_once(self):
        from contextlib import contextmanager
        from playwright.sync_api import sync_playwright

        harness = FlowHarness(self.dl_dir)
        base_url = harness.start()
        self.addCleanup(harness.stop)
        vision_calls = []

        def fake_vision(prompt, images):
            vision_calls.append((prompt, len(images)))
            if len(vision_calls) == 1:
                return {"pass": False, "reason": "Wrong home doorway instead of room."}
            return {"pass": True, "reason": "Matches room setting and cast cleanly."}

        @contextmanager
        def fake_open_session(profile_dir=None, *, headless=False, download_dir=None):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.dl_dir)
                finally:
                    context.close()
                    browser.close()

        with patch.object(selectors, "FLOW_URL", base_url), \
             patch("runtime.flow_runner.open_session", fake_open_session), \
             patch("runtime.notifications.LiveProgress.update"), \
             patch("runtime.run_lifecycle.require_active"):
            result = flow_runner.run_flow(
                self.proj,
                download_dir=self.dl_dir,
                send_gallery=False,
                timeout_seconds=15,
                download_event_timeout_ms=2000,
                submit_gap_seconds=0.02,
                poll_seconds=0.05,
                verify_openings=True,
                vision_fn=fake_vision,
            )

        self.assertEqual(4, result["assets_ready"])
        self.assertEqual(5, harness.submits)  # 2 refs + 2 openings + 1 auto-regenerated opening
        compiled = c.read(self.proj.with_name("visual-prompts.json"))
        self.assertIn("STRICT SETTING FIX:", compiled["images"]["opening-001"]["prompt"])

    def test_new_flow_ui_projects_tab_aspect_dropdown_add_to_prompt_and_edit_canvas_download(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from contextlib import contextmanager
        from playwright.sync_api import sync_playwright

        png_16x9 = make_png_bytes(16, 9)
        events = {"projects_tab_clicks": 0, "new_proj_clicks": 0, "add_to_prompt_clicks": 0, "dl_clicks": 0}
        state_holder = {"submitted": 0}
        plan_copy = copy.deepcopy(self.plan_data)

        class NewUIHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def _reply(self, code, ctype, body):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length:
                    self.rfile.read(length)
                if self.path == "/api/new":
                    events["new_proj_clicks"] += 1
                    self._reply(200, "application/json", b'{"id":"proj-new-ui"}')
                elif self.path == "/api/submit":
                    state_holder["submitted"] += 1
                    n = state_holder["submitted"]
                    lbl = "@CHAR-01-MEERA" if n == 1 else ("#BGD-01-ROOM" if n == 2 else f"scene {n - 2}")
                    mid = f"media-new-{n}"
                    self._reply(200, "application/json", json.dumps({"media_id": mid, "label": lbl}).encode())
                else:
                    self._reply(404, "text/plain", b"not found")

            def do_GET(self):
                if self.path == "/":
                    html = """<!doctype html><html><body>
                    <a role="button" aria-label="Google Account: Test User">Account</a>
                    <div role="textbox" aria-label="Create an ad, short film, moodboard"></div>
                    <button role="tab" onclick="openProjectsTab()">grid_view Projects</button>
                    <button role="tab">spark Quick flows</button>
                    <div id="projects-panel" style="display:none">
                        <button onclick="createNew()">add\nNew project</button>
                    </div>
                    <script>
                    function openProjectsTab() {
                        document.getElementById('projects-panel').style.display = 'block';
                    }
                    async function createNew() {
                        await fetch('/api/new', {method:'POST'});
                        location.href = '/project/proj-new-ui';
                    }
                    </script></body></html>"""
                    self._reply(200, "text/html; charset=utf-8", html.encode())
                elif self.path == "/project/proj-new-ui":
                    html = """<!doctype html><html><body>
                    <input aria-label="Editable text" value="Dec 15 - 12:20" />
                    <button id="trig" aria-label="Settings trigger" onclick="toggleSettings()">Nano Banana 2.1 9:16 x2</button>
                    <div id="settings-pop" style="display:none">
                        <button role="radio" aria-checked="true">Image</button>
                        <button aria-label="Aspect ratio: 9:16" onclick="document.getElementById('ar-menu').style.display='block'">9:16 arrow_drop_down</button>
                        <button role="radio" onclick="setCount('x1')">x1</button>
                        <button role="radio" onclick="setCount('x2')">x2</button>
                    </div>
                    <div id="ar-menu" style="display:none">
                        <button role="menuitemradio" onclick="setRatio('16:9')">16:9 Widescreen</button>
                        <button role="menuitemradio" onclick="setRatio('9:16')">9:16 Stories</button>
                    </div>
                    <div id="chips"></div>
                    <div role="textbox" contenteditable="true" aria-label="What do you want to create?"></div>
                    <button aria-label="Add ingredients to the prompt box" onclick="openPicker()">add</button>
                    <button aria-label="Start generation" onclick="submitGen()">arrow_forward</button>
                    <div id="picker" style="display:none">
                        <input aria-label="Search assets" placeholder="Search assets" oninput="filterOpts()" />
                        <div aria-label="Asset list" role="listbox">
                            <button role="option" onclick="selectOpt('Meera CHAR-01-MEERA', this)">@CHAR-01-MEERA\nImage</button>
                            <button role="option" onclick="selectOpt('Room BG-01-ROOM', this)">#BGD-01-ROOM\nImage</button>
                        </div>
                        <button id="confirm-atp" style="display:none" onclick="confirmAdd()">Add to prompt</button>
                    </div>
                    <div id="grid"></div>
                    <script>
                    let curRatio = '9:16', curCnt = 'x2', pendingOpt = '';
                    function toggleSettings() {
                        const p = document.getElementById('settings-pop');
                        p.style.display = p.style.display === 'none' ? 'block' : 'none';
                    }
                    function syncTrig() {
                        document.getElementById('trig').textContent = 'Nano Banana 2.1 ' + curRatio + ' ' + curCnt;
                    }
                    function setRatio(r) { curRatio = r; syncTrig(); document.getElementById('ar-menu').style.display = 'none'; }
                    function setCount(c) { curCnt = c; syncTrig(); }
                    function openPicker() {
                        pendingOpt = '';
                        document.getElementById('confirm-atp').style.display = 'none';
                        document.getElementById('picker').style.display = 'block';
                    }
                    function filterOpts() {
                        const q = document.querySelector('[aria-label="Search assets"]').value.toLowerCase();
                        for (const o of document.querySelectorAll('[role="option"]')) {
                            o.style.display = (!q || o.textContent.toLowerCase().includes(q)) ? 'block' : 'none';
                        }
                    }
                    function selectOpt(val) {
                        pendingOpt = val;
                        document.getElementById('confirm-atp').style.display = 'block';
                    }
                    function confirmAdd() {
                        if (!pendingOpt) return;
                        const btn = document.createElement('button');
                        btn.setAttribute('aria-label', 'Ingredient');
                        btn.textContent = pendingOpt;
                        btn.onclick = () => btn.remove();
                        document.getElementById('chips').appendChild(btn);
                        document.getElementById('picker').style.display = 'none';
                    }
                    async function submitGen() {
                        const box = document.querySelector('[aria-label="What do you want to create?"]');
                        const resp = await fetch('/api/submit', {method:'POST', body: box.innerText});
                        const data = await resp.json();
                        box.innerText = '';
                        const wrap = document.createElement('FLOW-GRID-TILE-CONTAINER');
                        wrap.setAttribute('role', 'group');
                        wrap.setAttribute('aria-label', data.label);
                        const im = document.createElement('img');
                        im.setAttribute('data-media-id', data.media_id);
                        im.setAttribute('alt', "Tile displaying a user's image");
                        im.src = '/img/' + data.media_id + '.png';
                        im.ondblclick = () => location.href = '/project/proj-new-ui/edit/' + data.media_id;
                        wrap.appendChild(im);
                        document.getElementById('grid').prepend(wrap);
                    }
                    </script></body></html>"""
                    self._reply(200, "text/html; charset=utf-8", html.encode())
                elif self.path.startswith("/project/proj-new-ui/edit/"):
                    mid = self.path.rsplit("/", 1)[-1]
                    idx = int(mid.rsplit("-", 1)[-1]) - 3
                    comp_doc = c.read(self.server.proj_path.with_name("visual-prompts.json"))
                    sc_prompt = comp_doc["images"][f"opening-{idx + 1:03}"]["prompt"] if idx >= 0 else ""
                    html = f"""<!doctype html><html><body>
                    <button aria-label="Download media" onclick="document.getElementById('dlm').style.display='block'">download</button>
                    <div id="dlm" style="display:none">
                        <button role="menuitem" onclick="triggerDl()">1K\nOriginal size (1K)</button>
                    </div>
                    <button aria-label="Finished editing" onclick="location.href='/project/proj-new-ui'">Done</button>
                    <canvas width="1024" height="576"></canvas>
                    <div role="region" aria-label="History"><p id="hp"></p><img class="image clickable" src="/img/{mid}.png" /></div>
                    <script>
                    document.getElementById('hp').textContent = {json.dumps(sc_prompt)};
                    function triggerDl() {{
                        const a = document.createElement('a');
                        a.href = '/dl/{mid}.png';
                        a.download = '{mid}.png';
                        a.click();
                    }}
                    </script></body></html>"""
                    self._reply(200, "text/html; charset=utf-8", html.encode())
                elif self.path.startswith("/img/"):
                    self._reply(200, "image/png", png_16x9)
                elif self.path.startswith("/dl/"):
                    events["dl_clicks"] += 1
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Disposition", "attachment; filename=dl.png")
                    self.send_header("Content-Length", str(len(png_16x9)))
                    self.end_headers()
                    self.wfile.write(png_16x9)
                else:
                    self._reply(404, "text/plain", b"not found")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), NewUIHandler)
        srv.proj_path = self.proj
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base_url = f"http://127.0.0.1:{srv.server_port}/"

        login_alerts = []

        @contextmanager
        def fake_open(profile_dir=None, *, headless=False, download_dir=None):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, Path(download_dir or self.dl_dir)
                finally:
                    context.close()
                    browser.close()

        with patch.object(selectors, "FLOW_URL", base_url), \
             patch("runtime.flow_runner.open_session", fake_open), \
             patch("runtime.flow_runner.notify_owner_login", side_effect=lambda m: login_alerts.append(m)), \
             patch("runtime.notifications.LiveProgress.update"), \
             patch("runtime.run_lifecycle.require_active"):
            res = flow_runner.run_flow(
                self.proj,
                download_dir=self.dl_dir,
                send_gallery=False,
                timeout_seconds=20,
                download_event_timeout_ms=3000,
                submit_gap_seconds=0.02,
                poll_seconds=0.05,
                verify_openings=False,
            )

        self.assertEqual([], login_alerts)  # Never sends false "Please sign in" while signed in on Quick flows!
        self.assertEqual(1, events["new_proj_clicks"])
        self.assertEqual(4, res["assets_ready"])
        self.assertEqual(2, events["dl_clicks"])
        st_after = c.read(self.proj.with_name("state.json"))
        self.assertEqual([16, 9], st_after["assets"]["opening-001"]["provenance"]["dimensions"])
        self.assertIn("proj-new-ui", res["flow_project_url"])

        # Also verify genuine sign-out IS flagged by _is_flow_signed_out while signed-in landing page is NOT
        with sync_playwright() as pw:
            br = pw.chromium.launch(channel="chrome", headless=True)
            ctx = br.new_context()
            pg = ctx.new_page()
            try:
                pg.set_content('<!doctype html><html><body><a role="button" aria-label="Google Account: User">U</a><button role="tab">Projects</button></body></html>')
                self.assertFalse(flow_runner._is_flow_signed_out(pg))
                pg.set_content('<!doctype html><html><body><h1>Sign in</h1><input type="email" /><button>Sign in</button></body></html>')
                self.assertTrue(flow_runner._is_flow_signed_out(pg))
            finally:
                ctx.close()
                br.close()

    def test_ensure_standard_flow_mode_closes_agent_drawer_and_toggles_spark_off(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 720})
            page = context.new_page()
            try:
                page.set_content(
                    """<!doctype html><html><body>
                    <div id="agent-bar">
                        <button aria-label="Flow agent" aria-pressed="true" onclick="toggleAgent()">spark</button>
                        <div role="textbox" aria-label="What's next?"></div>
                    </div>
                    <div id="std-bar" style="display:none">
                        <button aria-label="Settings trigger">Nano Banana 2.1</button>
                        <div role="textbox" aria-label="What do you want to create?"></div>
                    </div>
                    <aside id="drawer">
                        <button aria-label="Close" onclick="document.getElementById('drawer').style.display='none'">right_panel_close</button>
                    </aside>
                    <script>
                    function toggleAgent() {
                        const b = document.querySelector("button[aria-label='Flow agent']");
                        b.setAttribute('aria-pressed', 'false');
                        b.textContent = 'spark_off';
                        document.getElementById('agent-bar').style.display = 'none';
                        document.getElementById('std-bar').style.display = 'block';
                    }
                    </script></body></html>"""
                )
                flow_runner._ensure_standard_flow_mode(page)
                self.assertFalse(page.locator("#drawer").is_visible())
                self.assertTrue(page.locator("button[aria-label='Settings trigger']").is_visible())
            finally:
                context.close()
                browser.close()

    def test_disabled_nano_banana_in_agent_mode_and_standard_nano_banana_2_1_enforcement(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 720})
            page = context.new_page()
            try:
                # 1. Standard mode sees visible-yet-disabled Nano Banana pill while Flow agent spark is active -> toggles spark off cleanly.
                page.set_content(
                    """<!doctype html><html><body>
                    <button id="agent" aria-label="Flow agent" aria-pressed="true" onclick="toggleStd()">spark</button>
                    <button id="trig" aria-label="Settings trigger" disabled>Nano Banana</button>
                    <div role="textbox" aria-label="What do you want to create?"></div>
                    <script>
                    function toggleStd() {
                        const a = document.getElementById('agent');
                        a.setAttribute('aria-pressed', 'false');
                        a.textContent = 'spark_off';
                        const t = document.getElementById('trig');
                        t.disabled = false;
                        t.textContent = 'Nano Banana 2.1 crop_16_9 x1';
                    }
                    </script></body></html>"""
                )
                flow_runner._ensure_standard_flow_mode(page)
                self.assertTrue(page.locator("#trig").is_enabled())

                # 2. _ensure_flow_project(..., ensure_standard_mode=False) does NOT crash on disabled Nano Banana bottom pill.
                page.set_content(
                    """<!doctype html><html><body>
                    <button aria-label="Flow agent" aria-pressed="true">spark</button>
                    <button aria-label="Settings trigger" disabled>Nano Banana</button>
                    <div role="textbox" aria-label="What's next?"></div>
                    </body></html>"""
                )
                with patch.object(flow_runner, "_extract_project_id", return_value="proj-disabled-nb"):
                    ctx_out = flow_runner._ensure_flow_project(
                        page,
                        self.proj,
                        self.plan_data,
                        {"flow_project_url": "https://flow.google.com/project/proj-disabled-nb"},
                        ensure_standard_mode=False,
                    )
                self.assertEqual("proj-disabled-nb", ctx_out["project_id"])

                # 3. Standard _verify_image_settings switches Nano Banana 3 -> Nano Banana 2.1 via Select model family.
                page.set_content(
                    """<!doctype html><html><body>
                    <button id="trig" aria-label="Settings trigger" onclick="document.getElementById('pop').style.display='block'">🍌 Nano Banana 3 16:9 x1</button>
                    <div id="pop" style="display:none">
                        <button role="radio" aria-checked="true">Image</button>
                        <button id="m-trig" aria-label="Select model family" onclick="document.getElementById('m-menu').style.display='block'">🍌 Nano Banana 3 arrow_drop_down</button>
                    </div>
                    <div id="m-menu" style="display:none">
                        <button role="menuitemradio" onclick="pickModel('Nano Banana 2 Lite')">Nano Banana 2 Lite</button>
                        <button role="menuitemradio" onclick="pickModel('Nano Banana 2.1')">Nano Banana 2.1</button>
                        <button role="menuitemradio" onclick="pickModel('Nano Banana 3')">Nano Banana 3</button>
                    </div>
                    <script>
                    function pickModel(m) {
                        document.getElementById('m-trig').textContent = m + ' arrow_drop_down';
                        document.getElementById('trig').textContent = '🍌 ' + m + ' 16:9 x1';
                        document.getElementById('m-menu').style.display = 'none';
                    }
                    document.addEventListener('keydown', (e) => {
                        if (e.key === 'Escape') {
                            document.getElementById('pop').style.display = 'none';
                            document.getElementById('m-menu').style.display = 'none';
                        }
                    });
                    </script></body></html>"""
                )
                flow_runner._verify_image_settings(page)
                self.assertIn("Nano Banana 2.1", page.locator("#trig").inner_text())

                # 4. Fail-closed guard if Select model family fails to switch off Nano Banana 3.
                page.set_content(
                    """<!doctype html><html><body>
                    <button id="trig" aria-label="Settings trigger" onclick="document.getElementById('pop').style.display='block'">🍌 Nano Banana 3 16:9 x1</button>
                    <div id="pop" style="display:none">
                        <button role="radio" aria-checked="true">Image</button>
                        <button id="m-trig" aria-label="Select model family" onclick="document.getElementById('m-menu').style.display='block'">🍌 Nano Banana 3</button>
                    </div>
                    <div id="m-menu" style="display:none">
                        <button role="menuitemradio">Nano Banana 2.1</button>
                    </div>
                    </body></html>"""
                )
                with self.assertRaisesRegex(RuntimeError, "instead of Nano Banana 2.1"):
                    flow_runner._verify_image_settings(page)
            finally:
                context.close()
                browser.close()

    def test_concurrent_vlm_audit_skips_verified_persists_progress_and_resizes_large_images(self):
        path, plan_data, st = c.project(self.proj)
        visual_prompts.compile_plan(path)
        compiled_file = path.parent / "visual-prompts.json"
        compiled = c.read(compiled_file)

        # Create 3 opening assets: scene 1 already verified-vlm (must be skipped), scene 2 fails, scene 3 passes.
        plan_hash = c.plan_hash(plan_data)
        if len(plan_data["scenes"]) < 3:
            s3 = copy.deepcopy(plan_data["scenes"][-1])
            s3["scene"] = 3
            plan_data["scenes"].append(s3)
            l3 = copy.deepcopy(plan_data["script"][-1])
            l3["scene"] = 3
            plan_data["script"].append(l3)
            plan_data["script_options"][0]["text"] = plan_data["script_options"][0]["text"].rstrip() + " " + l3["text"]
            c.accept_plan(plan_data, st, "option-a")
            c.save(path, plan_data)
            c.update(path, st)
            visual_prompts.compile_plan(path)
            compiled = c.read(compiled_file)
            plan_hash = c.plan_hash(plan_data)

        assets_dir = path.parent / "assets"
        assets_dir.mkdir(exist_ok=True)
        large_img = assets_dir / "large.png"
        import random
        Image.frombytes("RGB", (1400, 800), random.Random(42).randbytes(1400 * 800 * 3)).save(
            large_img, format="PNG", compress_level=1
        )
        self.assertGreater(large_img.stat().st_size, 200_000)
        mime, data_url = vision_fallback._encode_image_data_url(large_img, max_dim=512)
        self.assertEqual("image/jpeg", mime)
        self.assertLess(len(data_url), 120_000)

        for n, vstatus in ((1, "verified-vlm"), (2, "not_performed"), (3, "not_performed")):
            f = assets_dir / f"opening-{n:03}.png"
            f.write_bytes(make_png_bytes(16, 9, (n * 20, 40, 60)))
            st.setdefault("assets", {})[f"opening-{n:03}"] = {
                "file": f"assets/opening-{n:03}.png",
                "sha256": c.digest(f),
                "plan_sha256": plan_hash,
                "provider_asset_id": f"m-{n}",
                "provenance": {"status": "verified-original", "visual_review": vstatus},
            }
        c.update(path, st)

        seen_scenes = []
        progress_ticks = []

        def mock_vlm(prompt, imgs):
            seen_scenes.append(Path(imgs[0]).name)
            return {"pass": Path(imgs[0]).name != "opening-002.png", "reason": "wrong room"}

        bad = flow_runner._verify_and_collect_bad_openings(
            path,
            plan_data,
            st,
            compiled,
            compiled_file,
            ["opening-001", "opening-002", "opening-003"],
            vision_fn=mock_vlm,
            on_progress=lambda d, t: progress_ticks.append((d, t)),
            max_workers=2,
        )
        self.assertEqual(["opening-002"], bad)
        self.assertEqual({"opening-002.png", "opening-003.png"}, set(seen_scenes))
        self.assertEqual((0, 2), progress_ticks[0])
        self.assertEqual((2, 2), progress_ticks[-1])
        st_after = c.read(path.with_name("state.json"))
        self.assertEqual("verified-vlm", st_after["assets"]["opening-003"]["provenance"]["visual_review"])
        self.assertNotIn("opening-002", st_after["assets"])


if __name__ == "__main__":
    unittest.main()
