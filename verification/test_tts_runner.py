"""Offline tests for AI Studio / ElevenLabs narration, RIFF WAVE check, voice lock, and 2-try handoff."""
import contextlib
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from studio import core as c, editor
from runtime import tts_runner
from verification.adaptive.fixtures import plan


def valid_wav_bytes(samples: int = 800) -> bytes:
    data_size = samples * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        24000,
        48000,
        2,
        16,
        b"data",
        data_size,
    )
    return header + (b"\x00\x01" * samples)


class TTSRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for attr, val in (("ROOT", self.root), ("LOCAL", self.root / ".local"), ("PROJECTS", self.root / "projects")):
            p = patch.object(c, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def test_aistudio_generate_narration_fills_style_and_text_and_validates_riff_wave(self):
        target = self.root / "narration-0001.wav"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(
                    """
                    <textarea aria-label="Style instructions"></textarea>
                    <textarea aria-label="Text"></textarea>
                    <button>Run</button>
                    <audio></audio>
                    <script>
                    document.querySelector('button').onclick = () => {
                        const bytes = new Uint8Array(46);
                        const view = new DataView(bytes.buffer);
                        bytes.set([82, 73, 70, 70]);
                        view.setUint32(4, 38, true);
                        bytes.set([87, 65, 86, 69], 8);
                        document.querySelector('audio').src = URL.createObjectURL(new Blob([bytes], {type: 'audio/wav'}));
                    };
                    </script>
                    """
                )
                out = tts_runner.generate_narration(page, "मीरा ने मेज़ से चाबी उठाई।", "Calm Hindi storyteller", target)
                self.assertEqual(target, out)
                self.assertEqual("Calm Hindi storyteller", page.get_by_label("Style instructions").input_value())
                self.assertEqual("मीरा ने मेज़ से चाबी उठाई।", page.get_by_label("Text").input_value())
                raw = target.read_bytes()
                self.assertEqual(b"RIFF", raw[:4])
                self.assertEqual(b"WAVE", raw[8:12])
            finally:
                browser.close()

    def test_non_riff_wave_blob_is_rejected(self):
        target = self.root / "bad.wav"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(
                    """
                    <textarea aria-label="Text"></textarea>
                    <button>Run</button>
                    <audio></audio>
                    <script>
                    document.querySelector('button').onclick = () => {
                        document.querySelector('audio').src = URL.createObjectURL(new Blob(['<html>error</html>'], {type: 'text/html'}));
                    };
                    </script>
                    """
                )
                with self.assertRaisesRegex(RuntimeError, "RIFF WAVE"):
                    tts_runner.generate_narration(page, "टेस्ट लाइन", "", target)
                self.assertFalse(target.exists())
            finally:
                browser.close()

    def test_two_run_failures_emit_exact_user_handoff_and_never_continue_silent(self):
        target = self.root / "handoff.wav"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content('<textarea aria-label="Text"></textarea><button>Run</button><audio></audio>')
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf), patch("runtime.tts_runner.notify_owner_login") as notify_mock:
                    with self.assertRaisesRegex(RuntimeError, "did not produce audio after two attempts"):
                        tts_runner.generate_narration(
                            page,
                            "चुप नहीं रहना है।",
                            "Eerie",
                            target,
                            attempt_timeout_ms=150,
                            handoff_timeout_ms=150,
                            poll_ms=50,
                        )
                self.assertIn("Hey, when I open Google AI Studio, just click on the Run button so I can proceed.", buf.getvalue())
                notify_mock.assert_called_once_with("Hey, when I open Google AI Studio, just click on the Run button so I can proceed.")
                self.assertFalse(target.exists())
            finally:
                browser.close()

    def test_voice_lock_mismatch_guard_and_resume_skip(self):
        proj = self.root / "projects/story/plan.json"
        proj.parent.mkdir(parents=True)
        p = plan()
        state = {}
        c.accept_plan(p, state, "option-a")
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})

        with self.assertRaisesRegex(RuntimeError, "Narrator voice differs"):
            tts_runner.run_tts(proj, voice_name="Enzo")

        # Matching cached narration for all narrator scenes skips launching browser completely.
        direction = "Calm, eerie North Indian Hindi folk-horror storyteller"
        (proj.parent / "narration").mkdir(parents=True)
        for line, scene in zip(p["script"], p["scenes"]):
            if scene["audio_mode"] == "native":
                continue
            wav = proj.parent / "narration" / f"narration-{scene['scene']:04}.wav"
            wav.write_bytes(valid_wav_bytes())
            tts_runner.save_narration_identity(wav, tts_runner.narration_identity(line["text"], direction, "Riko"))
        with patch.object(c, "media", return_value=({}, {}, 1.5)), \
             patch("runtime.tts_runner.open_session") as mock_open:
            res = tts_runner.run_tts(proj, voice_name="Riko", voice_direction=direction)
        mock_open.assert_not_called()
        self.assertEqual("Riko", res["voice"])
        saved_state = c.read(proj.with_name("state.json"))
        self.assertIn("1", saved_state["audio"])
        self.assertIn("2", saved_state["audio"])

    def test_manual_wav_drop_in_without_sidecar_imports_cleanly_under_riko(self):
        proj = self.root / "projects/manual-story/plan.json"
        proj.parent.mkdir(parents=True)
        p = plan()
        state = {}
        c.accept_plan(p, state, "option-a")
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        (proj.parent / "narration").mkdir(parents=True)
        for scene in p["scenes"]:
            if scene["audio_mode"] == "native":
                continue
            (proj.parent / "narration" / f"narration-{scene['scene']:04}.wav").write_bytes(valid_wav_bytes())

        with patch.object(c, "media", return_value=({}, {}, 1.5)), \
             patch("runtime.tts_runner.open_session") as mock_open:
            res = tts_runner.run_tts(proj, voice_name="Riko")
        mock_open.assert_not_called()
        self.assertEqual("Riko", res["voice"])
        self.assertEqual("Riko", c.read(proj.with_name("narrator-voice.json"))["voice_name"])
        saved_state = c.read(proj.with_name("state.json"))
        self.assertIn("1", saved_state["audio"])
        self.assertIn("2", saved_state["audio"])

    def test_new_aistudio_hub_voice_search_style_menu_and_403_detection(self):
        target = self.root / "hub-narration.wav"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(
                    """<!doctype html><html><body>
                    <mat-card role="button" data-testid="create-new-dialog-card"
                              onclick="document.getElementById('hub').style.display='none'; document.getElementById('comp').style.display='block'">
                        Create new dialog
                    </mat-card>
                    <div id="hub"></div>
                    <div id="comp" style="display:none">
                        <button id="spbtn" onclick="document.getElementById('vdrawer').style.display='block'">Speaker 1 - Fola<span>arrow_drop_down</span></button>
                        <div id="vdrawer" class="cdk-overlay-pane" style="display:none">
                            <input aria-label="Search voices" oninput="document.getElementById('riko').style.display=this.value.toLowerCase().includes('riko')?'inline-block':'none'" />
                            <button aria-label="Favorite Riko" onclick="window.wrongFav=true">favorite</button>
                            <button id="riko" aria-label="Riko" style="display:none"
                                    onclick="document.getElementById('spbtn').innerText='Speaker 1 - Riko'">Riko Confident and clear.</button>
                            <button aria-label="Close panel" onclick="document.getElementById('vdrawer').style.display='none'">close</button>
                        </div>
                        <button aria-label="Style" onclick="document.getElementById('stylemenu').style.display='block'">Style</button>
                        <div id="stylemenu" class="cdk-overlay-pane" style="display:none">
                            <textarea aria-label="Describe the voice style"></textarea>
                        </div>
                        <textarea aria-label="Speech block text"></textarea>
                        <button onclick="genWav()">Run</button>
                        <div id="err" role="alert" style="display:none"></div>
                        <audio src="null"></audio>
                    </div>
                    <script>
                    function genWav() {
                        const bytes = new Uint8Array(46);
                        const view = new DataView(bytes.buffer);
                        bytes.set([82, 73, 70, 70]);
                        view.setUint32(4, 38, true);
                        bytes.set([87, 65, 86, 69], 8);
                        setTimeout(() => {
                            document.querySelector('audio').src = URL.createObjectURL(new Blob([bytes], {type: 'audio/wav'}));
                        }, 120);
                    }
                    </script></body></html>"""
                )
                tts_runner._open_aistudio_composer(page, timeout_ms=5000)
                selected = tts_runner._select_aistudio_voice(page, "Riko")
                self.assertEqual("Riko", selected)
                self.assertEqual("Riko", tts_runner._read_selected_voice(page))
                out = tts_runner.generate_narration(page, "यह केवल एक परीक्षण है।", "Eerie whisper", target)
                self.assertEqual(target, out)
                self.assertEqual("Eerie whisper", page.get_by_label("Describe the voice style").input_value())

                # Now simulate 403 permission error toast: fails immediately without waiting for timeout.
                page.evaluate("() => { document.getElementById('err').style.display='block'; document.getElementById('err').innerText='Http response at 400 or 500 level, error: , http status code: 403'; }")
                with self.assertRaisesRegex(RuntimeError, "403"):
                    tts_runner.generate_narration(page, "दूसरी लाइन", "Calm", self.root / "fail.wav", attempt_timeout_ms=5000)
            finally:
                browser.close()

    def test_multi_scene_shared_speaker_keeps_identical_voice_timestamp_for_ready_check(self):
        proj = self.root / "projects/multi-narrator/plan.json"
        proj.parent.mkdir(parents=True)
        p = plan(shots=2)
        state = {}
        c.accept_plan(p, state, "option-a")
        plan_hash = c.plan_hash(p)
        state["assets"] = {
            asset_id: {"path": f"assets/{asset_id}.png", "sha256": f"sha-{asset_id}", "plan_sha256": plan_hash, "verified_by": "agent", "evidence": "ok"}
            for asset_id in ("CHAR-01-MEERA", "BG-01-ROOM", "opening-001", "opening-002")
        }
        state["reviews"] = {}
        state["selections"] = {}
        for key in ("1", "2"):
            take_rec = {"plan_sha256": plan_hash, "verdict": "pass", "url": f"https://vibes.ai/take/{key}"}
            state["reviews"][key] = {f"batch-{key}": {"1": take_rec}}
            state["selections"][key] = {
                "plan_sha256": plan_hash,
                "batch": f"batch-{key}",
                "take": 1,
                "source_url": take_rec["url"],
                "review_sha256": c.plan_hash(take_rec),
                "path": f"renders/{key}.mp4",
                "sha256": f"r{key}",
            }
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        (proj.parent / "narration").mkdir(parents=True)
        for n in (1, 2):
            (proj.parent / "narration" / f"narration-{n:04}.wav").write_bytes(valid_wav_bytes())

        with patch.object(c, "media", return_value=({}, {"width": 1280, "height": 720}, 1.5)), \
             patch("runtime.tts_runner.open_session") as mock_open, \
             patch("studio.gallery.require_continue", return_value=None), \
             patch("studio.core.onboarding_errors", return_value=[]), \
             patch("studio.core.checked_asset", return_value=None), \
             patch("studio.core.validate_vibes_batch_reviews", return_value=None), \
             patch("studio.core.input_fingerprint", return_value={}), \
             patch("studio.core.checked_file", side_effect=lambda _p, item: self.root / (item.get("path") or item["file"])):
            tts_runner.run_tts(proj, voice_name="Riko")
            mock_open.assert_not_called()
            saved_state = c.read(proj.with_name("state.json"))
            self.assertEqual(saved_state["voices"]["NARRATOR"], saved_state["audio"]["1"]["voice"])
            self.assertEqual(saved_state["voices"]["NARRATOR"], saved_state["audio"]["2"]["voice"])
            self.assertTrue(c.ready(proj, p, saved_state))

    def test_aistudio_waits_past_streaming_short_chunk_until_full_wav_settles(self):
        target = self.root / "settled.wav"
        short_wav_js = list(valid_wav_bytes(samples=1440))  # 0.06s chunk at 24kHz
        full_wav_js = list(valid_wav_bytes(samples=12000))  # 0.50s complete WAV at 24kHz
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.set_content(
                    f"""<!doctype html><html><body>
                    <textarea aria-label="Style instructions"></textarea>
                    <textarea aria-label="Text"></textarea>
                    <button id="run" onclick="startGen()">Run</button>
                    <audio src="null"></audio>
                    <script>
                    function makeUrl(arr) {{
                        return URL.createObjectURL(new Blob([new Uint8Array(arr)], {{type: 'audio/wav'}}));
                    }}
                    function startGen() {{
                        const btn = document.getElementById('run');
                        const aud = document.querySelector('audio');
                        btn.innerText = 'Stop';
                        setTimeout(() => {{ aud.src = makeUrl({json.dumps(short_wav_js)}); }}, 80);
                        setTimeout(() => {{ btn.innerText = 'Run'; }}, 180);
                        setTimeout(() => {{ aud.src = makeUrl({json.dumps(full_wav_js)}); }}, 450);
                    }}
                    </script></body></html>"""
                )
                out = tts_runner.generate_narration(
                    page, "मीरा ने दरवाज़ा खोला।", "Calm storyteller", target, attempt_timeout_ms=6000, poll_ms=80
                )
                self.assertEqual(target, out)
                _, _, dur = c.media(target, "audio")
                self.assertGreaterEqual(dur, 0.45)
            finally:
                browser.close()

    def test_aistudio_downloads_full_wav_via_download_button_when_audio_stays_tiny_stream_chunk(self):
        target = self.root / "downloaded-via-button.wav"
        short_wav_js = list(valid_wav_bytes(samples=720))   # 0.03s streaming placeholder header
        full_wav_js = list(valid_wav_bytes(samples=12000))  # 0.50s complete downloadable WAV
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                context = browser.new_context(accept_downloads=True)
                page = context.new_page()
                page.set_content(
                    f"""<!doctype html><html><body>
                    <textarea aria-label="Style instructions"></textarea>
                    <textarea aria-label="Text"></textarea>
                    <button id="run" onclick="startGen()">Run</button>
                    <audio src="null"></audio>
                    <button id="dl" aria-label="Download" style="display:none" onclick="dlNow()">download</button>
                    <script>
                    function makeUrl(arr) {{
                        return URL.createObjectURL(new Blob([new Uint8Array(arr)], {{type: 'audio/wav'}}));
                    }}
                    function startGen() {{
                        const btn = document.getElementById('run');
                        const aud = document.querySelector('audio');
                        const dl = document.getElementById('dl');
                        btn.innerText = 'Stop';
                        setTimeout(() => {{ aud.src = makeUrl({json.dumps(short_wav_js)}); }}, 60);
                        setTimeout(() => {{ btn.innerText = 'Run'; dl.style.display = 'inline-block'; }}, 150);
                    }}
                    function dlNow() {{
                        const a = document.createElement('a');
                        a.href = makeUrl({json.dumps(full_wav_js)});
                        a.download = 'Generated Audio.wav';
                        document.body.appendChild(a);
                        a.click();
                        a.remove();
                    }}
                    </script></body></html>"""
                )
                out = tts_runner.generate_narration(
                    page, "मीरा ने दरवाज़ा खोला।", "Calm storyteller", target, attempt_timeout_ms=6000, poll_ms=80
                )
                self.assertEqual(target, out)
                _, _, dur = c.media(target, "audio")
                self.assertGreaterEqual(dur, 0.45)
            finally:
                browser.close()

    def test_wav_duration_uses_sample_rate_and_block_align_over_inflated_byte_rate(self):
        samples = 12000  # 0.50s at 24kHz mono 16-bit
        data_size = samples * 2
        header = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF",
            36 + data_size,
            b"WAVE",
            b"fmt ",
            16,
            1,
            1,
            24000,
            96000,  # Inflated byte_rate matching live Google AI Studio output
            2,
            16,
            b"data",
            data_size,
        )
        raw = header + (b"\x00\x01" * samples)
        dur = tts_runner._wav_duration_seconds(raw)
        self.assertIsNotNone(dur)
        self.assertAlmostEqual(0.50, dur, places=3)

    def test_run_tts_ignores_truncated_cached_wav_and_regenerates(self):
        proj = self.root / "projects/trunc-story/plan.json"
        proj.parent.mkdir(parents=True)
        p = plan(shots=1)
        state = {}
        c.accept_plan(p, state, "option-a")
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})
        narration_dir = proj.parent / "narration"
        narration_dir.mkdir(parents=True)
        bad_wav = narration_dir / "narration-0001.wav"
        bad_wav.write_bytes(valid_wav_bytes(samples=480))  # 0.02s streaming stub
        direction = "Calm, eerie North Indian Hindi folk-horror storyteller"
        tts_runner.save_narration_identity(bad_wav, tts_runner.narration_identity(p["script"][0]["text"], direction, "Riko"))

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        fake_ctx = unittest.mock.MagicMock()
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (fake_ctx, self.root / "dl")
        cm.__exit__.return_value = False

        def fake_generate(_page, _text, _dir, target):
            Path(target).write_bytes(valid_wav_bytes(samples=12000))
            return Path(target)

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_generate) as gen_mock:
            tts_runner.run_tts(proj, voice_name="Riko", voice_direction=direction)
        gen_mock.assert_called_once()
        _, _, final_dur = c.media(bad_wav, "audio")
        self.assertGreaterEqual(final_dur, 0.45)

        # c.ready must also fail cleanly if an audio file is truncated (< 0.25s).
        bad_audio_path = proj.parent / c.read(proj.with_name("state.json"))["audio"]["1"]["file"]
        bad_audio_path.write_bytes(valid_wav_bytes(samples=480))
        saved_state = c.read(proj.with_name("state.json"))
        saved_state["audio"]["1"]["sha256"] = c.digest(bad_audio_path)
        plan_h = c.plan_hash(p)
        saved_state["gallery"] = {"status": "continued", "id": "gid"}
        saved_state["reviews"] = {"1": {"b1": {"1": {"plan_sha256": plan_h, "input_sha256": "in", "url": "https://vibes.ai/t1", "verdict": "pass"}}}}
        saved_state["selections"] = {"1": {"plan_sha256": plan_h, "batch": "b1", "take": 1, "source_url": "https://vibes.ai/t1", "review_sha256": c.plan_hash(saved_state["reviews"]["1"]["b1"]["1"]), "file": "videos/s1.mp4", "sha256": "vs1"}}
        with patch("studio.gallery.require_continue", return_value=True), \
             patch("studio.core.onboarding_errors", return_value=[]), \
             patch("studio.core.checked_asset", return_value=None), \
             patch("studio.core.input_fingerprint", return_value="in"), \
             patch("studio.core.validate_vibes_batch_reviews", return_value=None), \
             patch("studio.core.checked_file", side_effect=lambda _p, item: proj.parent / item["file"]), \
             patch.object(c, "media", side_effect=[({}, {"width": 1280, "height": 720}, 5.0), ({}, {}, 0.02)]):
            with self.assertRaisesRegex(ValueError, "truncated/empty narration audio"):
                c.ready(proj, p, saved_state)

    def test_direction_change_archives_old_wav_to_backups_and_regenerates(self):
        proj = self.root / "projects/dir-change/plan.json"
        proj.parent.mkdir(parents=True)
        p = plan(shots=1)
        state = {}
        c.accept_plan(p, state, "option-a")
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})
        narration_dir = proj.parent / "narration"
        narration_dir.mkdir(parents=True)
        old_wav = narration_dir / "narration-0001.wav"
        old_wav.write_bytes(valid_wav_bytes(samples=12000))
        tts_runner.save_narration_identity(
            old_wav, tts_runner.narration_identity(p["script"][0]["text"], "Calm, eerie storyteller", "Riko")
        )

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False
        seen_directions = []

        def fake_generate(_page, _text, direction, target):
            seen_directions.append(direction)
            Path(target).write_bytes(valid_wav_bytes(samples=14000))
            return Path(target)

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_generate):
            tts_runner.run_tts(proj, voice_name="Riko", voice_direction="Fast, crisp storyteller")

        self.assertEqual(["Fast, crisp storyteller"], seen_directions)
        backups = list((narration_dir / "_backups").glob("narration-0001-*.wav"))
        self.assertEqual(1, len(backups))
        self.assertTrue((narration_dir / "_backups" / f"{backups[0].name}.identity.json").is_file())
        self.assertTrue(old_wav.is_file())

    def test_oversized_narration_against_real_video_retries_brisk_and_fits_edit(self):
        proj = self.root / "projects/pace-fit/plan.json"
        (proj.parent / "videos").mkdir(parents=True)
        (proj.parent / "narration").mkdir(parents=True)
        p = plan(shots=1)
        state = {}
        c.accept_plan(p, state, "option-a")
        vid = proj.parent / "videos/scene-001.mp4"
        editor.ff([
            "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "2.0", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", vid,
        ])
        state["selections"] = {"1": {"file": "videos/scene-001.mp4", "sha256": c.digest(vid)}}
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})

        def make_tone_wav(out: Path, secs: float):
            editor.ff([
                "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=24000",
                "-t", f"{secs:.2f}", "-c:a", "pcm_s16le", out,
            ])

        cached_wav = proj.parent / "narration/narration-0001.wav"
        make_tone_wav(cached_wav, 3.5)  # requires ~1.86x > 1.2x on 2.0s video
        tts_runner.save_narration_identity(
            cached_wav, tts_runner.narration_identity(p["script"][0]["text"], tts_runner.DEFAULT_VOICE_DIRECTION, "Riko")
        )

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False
        seen_directions = []

        def fake_generate(_page, _text, direction, target):
            seen_directions.append(direction)
            make_tone_wav(Path(target), 3.1 if len(seen_directions) == 1 else 1.5)
            return Path(target)

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_generate):
            tts_runner.run_tts(proj, voice_name="Riko")

        self.assertEqual(2, len(seen_directions))
        self.assertEqual(tts_runner.DEFAULT_VOICE_DIRECTION, seen_directions[0])
        self.assertIn("rapid crisp one-breath delivery", seen_directions[1])
        self.assertEqual(2, len(list((proj.parent / "narration/_backups").glob("narration-0001-*.wav"))))
        _, _, final_dur = c.media(cached_wav, "audio")
        self.assertLessEqual(final_dur, 1.8)

    def test_tampered_audio_hash_with_matching_identity_still_raises(self):
        proj = self.root / "projects/tampered/plan.json"
        proj.parent.mkdir(parents=True)
        p = plan(shots=1)
        state = {}
        c.accept_plan(p, state, "option-a")
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})
        narration_dir = proj.parent / "narration"
        narration_dir.mkdir(parents=True)
        wav = narration_dir / "narration-0001.wav"
        wav.write_bytes(valid_wav_bytes(samples=12000))
        tts_runner.save_narration_identity(
            wav, tts_runner.narration_identity(p["script"][0]["text"], tts_runner.DEFAULT_VOICE_DIRECTION, "Riko")
        )
        wav.write_bytes(valid_wav_bytes(samples=12200))
        with self.assertRaisesRegex(RuntimeError, "Narration audio changed since generation"):
            tts_runner.run_tts(proj, voice_name="Riko")

    def test_full_script_tts_generates_single_block_splits_at_pauses_and_respects_target_seconds(self):
        proj = self.root / "projects/full-block/plan.json"
        (proj.parent / "narration").mkdir(parents=True)
        p = plan(shots=3)
        state = {}
        c.accept_plan(p, state, "option-a")
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})

        seen_calls = []

        def fake_generate(_page, text, direction, target):
            seen_calls.append((text, direction, Path(target)))
            # Build 3 distinct speech segments separated by clean 0.35s silence pauses.
            editor.ff([
                "-v", "error",
                "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=24000:duration=0.80",
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.35",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=0.90",
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.35",
                "-f", "lavfi", "-i", "sine=frequency=520:sample_rate=24000:duration=0.80",
                "-filter_complex", "[0:a][1:a][2:a][3:a][4:a]concat=n=5:v=0:a=1[out]",
                "-map", "[out]", "-c:a", "pcm_s16le", str(target),
            ])
            return Path(target)

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_generate):
            res = tts_runner.run_tts(proj, voice_name="Riko", chunk_mode="full", target_seconds=15.0)

        self.assertEqual(3, res["narrated_scenes"])
        self.assertEqual(1, len(seen_calls))  # Whole 3-line script generated in ONE AI Studio call.
        sent_text, sent_dir, _ = seen_calls[0]
        self.assertIn("\n\n", sent_text)
        for row in p["script"]:
            self.assertIn(row["text"], sent_text)
        self.assertIn("15 seconds", sent_dir)
        self.assertNotIn("brisk", sent_dir.lower())
        for n in (1, 2, 3):
            out_wav = proj.parent / f"narration/narration-{n:04}.wav"
            self.assertTrue(out_wav.is_file())
            _, _, dur = c.media(out_wav, "audio")
            self.assertGreaterEqual(dur, 0.70)
            self.assertLessEqual(dur, 1.45)

        # --force archives existing WAVs and regenerates cleanly.
        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_generate):
            tts_runner.run_tts(proj, voice_name="Riko", chunk_mode="full", target_seconds=15.0, force=True)
        self.assertEqual(2, len(seen_calls))
        self.assertGreaterEqual(len(list((proj.parent / "narration/_backups").glob("*.wav"))), 3)

    def test_from_audio_splits_past_26s_at_wide_paragraph_pauses_over_short_dips(self):
        proj = self.root / "projects/from-audio-30s/plan.json"
        proj.parent.mkdir(parents=True)
        p = plan(shots=2)
        p["script"][0]["text"] = "दादाजी ने बहुत देर तक अंधेरे रास्ते और पुराने बरगद की हिलती हुई डरावनी छायाओं की पूरी कहानी धीरे-धीरे सुनाई।" * 3
        p["script"][1]["text"] = "सब शांत था।"
        if p.get("script_options"):
            p["script_options"][0]["text"] = f"{p['script'][0]['text']} {p['script'][1]['text']}"
        state = {}
        c.accept_plan(p, state, "option-a")
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})

        full_wav = self.root / "supplied-30s.wav"
        # Scene 1: 12.0s speech + short 0.25s comma dip + 14.0s speech (~26.25s), THEN 0.85s real pause, THEN Scene 2 (3.5s) past 27s.
        editor.ff([
            "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=24000:duration=12.00",
            "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.25",
            "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=24000:duration=14.00",
            "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.85",
            "-f", "lavfi", "-i", "sine=frequency=520:sample_rate=24000:duration=3.50",
            "-filter_complex", "[0:a][1:a][2:a][3:a][4:a]concat=n=5:v=0:a=1[out]",
            "-map", "[out]", "-c:a", "pcm_s16le", str(full_wav),
        ])

        with patch("runtime.tts_runner.open_session") as mock_open:
            res = tts_runner.run_tts(proj, voice_name="Riko", from_audio=full_wav)
        mock_open.assert_not_called()
        self.assertEqual(2, res["narrated_scenes"])
        _, _, d1 = c.media(proj.parent / "narration/narration-0001.wav", "audio")
        _, _, d2 = c.media(proj.parent / "narration/narration-0002.wav", "audio")
        # Scene 2 cleanly captures the segment starting after 26.67s (~3.5s) instead of writing an empty 78-byte WAV.
        self.assertGreater(d1, 20.0)
        self.assertGreater(d2, 3.0)

    def test_compact_excess_pauses_trims_only_outer_dead_air_never_cuts_internal_speech(self):
        proj = self.root / "projects/pause-compact/plan.json"
        (proj.parent / "videos").mkdir(parents=True)
        (proj.parent / "narration").mkdir(parents=True)
        p = plan(shots=1)
        state = {}
        c.accept_plan(p, state, "option-a")
        vid = proj.parent / "videos/scene-001.mp4"
        editor.ff(["-v", "error", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=24:d=2.60", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid)])
        vid_sha = c.digest(vid)
        state["selections"] = {"1": {"file": "videos/scene-001.mp4", "sha256": vid_sha, "batch": "b1", "take": 1}}
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False
        gen_calls = []

        def fake_generate(_page, _text, _dir, target):
            gen_calls.append(Path(target))
            # 0.40s outer lead silence + (0.80s speech + 0.25s internal breath + 0.80s speech = 1.85s unbroken interior) + 0.80s outer tail silence = 3.05s > 2.60s clip.
            editor.ff([
                "-v", "error",
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.40",
                "-f", "lavfi", "-i", "sine=frequency=340:sample_rate=24000:duration=0.80",
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.25",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=0.80",
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.80",
                "-filter_complex", "[0:a][1:a][2:a][3:a][4:a]concat=n=5:v=0:a=1[out]",
                "-map", "[out]", "-c:a", "pcm_s16le", str(target),
            ])
            return Path(target)

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_generate):
            tts_runner.run_tts(proj, voice_name="Riko")

        # Rescued in 1 generation cleanly without touching the internal 0.25s pause; direct _compact_excess_pauses trims ONLY outer dead air.
        self.assertEqual(1, len(gen_calls))
        out_wav = proj.parent / "narration/narration-0001.wav"
        self.assertTrue(tts_runner._compact_excess_pauses(out_wav, 2.00))
        _, _, dur = c.media(out_wav, "audio")
        self.assertLessEqual(dur, 2.00)
        self.assertGreaterEqual(dur, 1.80)

        # Pure internal multi-pause audio MUST NOT be chopped internally if outer trim does not suffice.
        chopped_guard = self.root / "no-internal-chop.wav"
        editor.ff([
            "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=360:sample_rate=24000:duration=0.90",
            "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.35",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=0.90",
            "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[out]",
            "-map", "[out]", "-c:a", "pcm_s16le", str(chopped_guard),
        ])
        self.assertFalse(tts_runner._compact_excess_pauses(chopped_guard, 1.80))

    def test_silent_native_vibes_clip_gets_tts_fallback_in_ready_and_editor(self):
        proj = self.root / "projects/silent-native/plan.json"
        (proj.parent / "assets").mkdir(parents=True)
        (proj.parent / "videos").mkdir(parents=True)
        p = plan(shots=1)
        p["script"][0]["speaker"] = "CHAR-01-MEERA"
        p["scenes"][0]["audio_mode"] = "native"
        state = {}
        c.accept_plan(p, state, "option-a")
        p_hash = c.plan_hash(p)

        png_bytes = b"\x89PNG\r\n\x1a\n"
        # Create valid minimal assets via ffmpeg
        char_img = proj.parent / "assets/char.png"
        bg_img = proj.parent / "assets/bg.png"
        open_img = proj.parent / "assets/open.png"
        for im in (char_img, bg_img, open_img):
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1280x720:d=0.1", "-frames:v", "1", str(im)])
        for aid, src_im in (("CHAR-01-MEERA", char_img), ("BG-01-ROOM", bg_img), ("opening-001", open_img)):
            it = c.import_file(proj, src_im, "assets", aid)
            it["plan_sha256"] = p_hash
            state.setdefault("assets", {})[aid] = it
        c.save(proj, p)
        state["gallery"] = {"id": "gal-1", "status": "continued", "at": c.now()}

        vid = proj.parent / "videos/scene-001-silent.mp4"
        editor.ff(["-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1280x720:r=24:d=2.4", "-c:v", "libx264", "-profile:v", "high", "-level:v", "3.1", "-pix_fmt", "yuv420p", str(vid)])
        inp = c.input_fingerprint(proj, p, state, 1)
        rev = {str(i): {"url": f"https://vibes.ai/u/{i}", "verdict": "pass" if i == 1 else "reject", "reviewed_by": "agent", "full_playback": True, "observations": {"start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "ok", "continuity": "ok"}, "native_sync_verified": True, "speech_only_verified": True, "input_sha256": inp, "plan_sha256": p_hash, "at": c.now()} for i in range(1, 5)}
        state["reviews"] = {"1": {"b1": rev}}
        v_item = c.import_file(proj, vid, "videos", "scene-001-take-1")
        v_item.update(batch="b1", take=1, provider="vibes", source_url="https://vibes.ai/u/1", review_sha256=c.plan_hash(rev["1"]), plan_sha256=p_hash)
        state["selections"] = {"1": v_item}
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False

        def fake_generate(_page, _text, _dir, target):
            Path(target).parent.mkdir(parents=True, exist_ok=True)
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=1.2", "-c:a", "pcm_s16le", str(target)])
            return Path(target)

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_generate):
            res = tts_runner.run_tts(proj, voice_name="Riko")

        self.assertEqual(1, res["narrated_scenes"])
        _, p_loaded, s_loaded = c.project(proj)
        c.save(c.LOCAL / "config.json", {"preferences": {"skip_intro": True}, "browser": {"flow": {"observed_at": c.now()}, "vibes": {"observed_at": c.now()}}})
        with patch("studio.core.onboarding_errors", return_value=[]), \
             patch("studio.gallery.require_continue", return_value=None):
            self.assertTrue(c.ready(proj, p_loaded, s_loaded))
            delivery = editor.render(proj, p_loaded, s_loaded)
        report = c.read(delivery["edit_report"])
        self.assertEqual("native-tts-fallback", report["scenes"][0]["mode"])
        self.assertEqual(1, report["scenes"][0]["tempo_multiplier"])
        self.assertTrue(Path(delivery["video_path"]).is_file())

    def test_clean_speech_never_speeds_up_voice_velocity(self):
        # Strictly forbid >1.0x audio tempo speedup even when audio is only ~1.08x longer than the clip.
        src = self.root / "slightly-long.wav"
        out = self.root / "out.wav"
        editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=2.35", "-c:a", "pcm_s16le", str(src)])
        with self.assertRaisesRegex(ValueError, "1\\.0x natural velocity"):
            editor.clean_speech(src, out, 2.20, trim_to_speech=True)
        with self.assertRaisesRegex(ValueError, "1\\.0x natural velocity"):
            editor.clean_speech(src, out, 2.20, trim_to_speech=False)

        fit_wav = self.root / "fits-1x.wav"
        editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=1.90", "-c:a", "pcm_s16le", str(fit_wav)])
        res = editor.clean_speech(fit_wav, out, 2.20, trim_to_speech=True)
        self.assertEqual(1.0, res["tempo_multiplier"])

        # Tight natural speech (~0.04s below clip length) must fit cleanly at 1.0x instead of falsely rejecting,
        # while truly oversized speech on >=4s clips must reject rather than silently truncating words via atrim.
        tight_wav = self.root / "tight-fits-1x.wav"
        editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=5.16", "-c:a", "pcm_s16le", str(tight_wav)])
        res_tight_trim = editor.clean_speech(tight_wav, out, 5.208, trim_to_speech=True)
        res_tight_full = editor.clean_speech(tight_wav, out, 5.208, trim_to_speech=False)
        self.assertEqual(1.0, res_tight_trim["tempo_multiplier"])
        self.assertEqual(1.0, res_tight_full["tempo_multiplier"])

        over_5s_wav = self.root / "over-5s-clip.wav"
        editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=5.55", "-c:a", "pcm_s16le", str(over_5s_wav)])
        with self.assertRaisesRegex(ValueError, "1\\.0x natural velocity"):
            editor.clean_speech(over_5s_wav, out, 5.208, trim_to_speech=True)

    def test_whole_script_single_go_joins_narrator_and_silent_native_scenes(self):
        proj = self.root / "projects/single-go-native/plan.json"
        (proj.parent / "narration").mkdir(parents=True)
        (proj.parent / "videos").mkdir(parents=True)
        p = plan(shots=3)
        # Scene 1: vo (NARRATOR), Scene 2: silent native (CHAR-01-MEERA), Scene 3: vo (NARRATOR).
        p["scenes"][1]["audio_mode"] = "native"
        p["script"][1]["speaker"] = "CHAR-01-MEERA"
        if p.get("script_options"):
            p["script_options"][0]["lines"] = list(p["script"])
        state = {}
        c.accept_plan(p, state, "option-a")
        p_hash = c.plan_hash(p)
        silent_vid = proj.parent / "videos/scene-002-silent.mp4"
        editor.ff(["-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1280x720:r=24:d=3.0", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(silent_vid)])
        v_item = c.import_file(proj, silent_vid, "videos", "scene-002-take-1")
        v_item.update(batch="b1", take=1, provider="vibes", source_url="https://vibes.ai/u/2", plan_sha256=p_hash)
        state["selections"] = {"2": v_item}
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})

        seen_calls = []

        def fake_generate(_page, text, direction, target):
            seen_calls.append((text, direction, Path(target)))
            editor.ff([
                "-v", "error",
                "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=24000:duration=0.80",
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.35",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=0.80",
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.35",
                "-f", "lavfi", "-i", "sine=frequency=520:sample_rate=24000:duration=0.80",
                "-filter_complex", "[0:a][1:a][2:a][3:a][4:a]concat=n=5:v=0:a=1[out]",
                "-map", "[out]", "-c:a", "pcm_s16le", str(target),
            ])
            return Path(target)

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_generate):
            res = tts_runner.run_tts(proj, voice_name="Riko", chunk_mode="full")

        self.assertEqual(3, res["narrated_scenes"])
        self.assertEqual(1, len(seen_calls))
        for row in p["script"]:
            self.assertIn(row["text"], seen_calls[0][0])

    def test_whole_script_single_go_one_download_never_regenerates_or_splits_on_native(self):
        # 1. Native dialogue scenes in the middle do NOT fragment narration into multiple downloads; all narrator lines stay in 1 go.
        proj_gap = self.root / "projects/full-gap-native/plan.json"
        (proj_gap.parent / "narration").mkdir(parents=True)
        (proj_gap.parent / "videos").mkdir(parents=True)
        p_gap = plan(shots=3)
        p_gap["scenes"][1]["audio_mode"] = "native"
        p_gap["script"][1]["speaker"] = "CHAR-01-MEERA"
        if p_gap.get("script_options"):
            p_gap["script_options"][0]["lines"] = list(p_gap["script"])
        st_gap = {}
        c.accept_plan(p_gap, st_gap, "option-a")
        h_gap = c.plan_hash(p_gap)
        native_vid = proj_gap.parent / "videos/scene-002-native.mp4"
        editor.ff([
            "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=24:d=3.0",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=3.0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(native_vid),
        ])
        v2 = c.import_file(proj_gap, native_vid, "videos", "scene-002-take-1")
        v2.update(batch="b1", take=1, provider="vibes", source_url="https://vibes.ai/u/2", plan_sha256=h_gap)
        st_gap["selections"] = {"2": v2}
        c.save(proj_gap, p_gap)
        c.save(proj_gap.with_name("state.json"), st_gap)
        c.save(proj_gap.with_name("narrator-voice.json"), {"voice_name": "Riko"})

        gap_calls = []

        def fake_gap_gen(_page, text, direction, target):
            gap_calls.append((text, direction))
            editor.ff([
                "-v", "error",
                "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=24000:duration=1.10",
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.40",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=1.10",
                "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[out]",
                "-map", "[out]", "-c:a", "pcm_s16le", str(target),
            ])
            return Path(target)

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_gap_gen):
            res_gap = tts_runner.run_tts(proj_gap, voice_name="Riko", chunk_mode="full")
            # Changing target_seconds on subsequent check must NOT invalidate cached identities or re-download.
            res_cached = tts_runner.run_tts(proj_gap, voice_name="Riko", chunk_mode="full", target_seconds=20.0)

        self.assertEqual(2, res_gap["narrated_scenes"])
        self.assertEqual(2, res_cached["narrated_scenes"])
        self.assertEqual(1, len(gap_calls))  # Scenes 1 + 3 joined across native Scene 2 in ONE call, cached thereafter.
        self.assertIn(p_gap["script"][0]["text"], gap_calls[0][0])
        self.assertIn(p_gap["script"][2]["text"], gap_calls[0][0])

        # 2. In full mode, continuous voiceover fits across two clips (5.50s <= 6.00s total) without internal cuts,
        #    while true total overflow (>6.00s) fails cleanly after strictly 1 download (never retrying/chopping audio).
        proj = self.root / "projects/full-one-go-overflow/plan.json"
        (proj.parent / "narration").mkdir(parents=True)
        (proj.parent / "videos").mkdir(parents=True)
        p = plan(shots=2)
        state = {}
        c.accept_plan(p, state, "option-a")
        p_hash = c.plan_hash(p)
        state["selections"] = {}
        for idx in (1, 2):
            vid = proj.parent / f"videos/scene-{idx:03}.mp4"
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1280x720:r=24:d=3.0", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid)])
            item = c.import_file(proj, vid, "videos", f"scene-{idx:03}-take-1")
            item.update(batch="b1", take=1, provider="vibes", source_url=f"https://vibes.ai/u/{idx}", plan_sha256=p_hash)
            state["selections"][str(idx)] = item
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})

        seen_calls = []

        def fake_generate_fit(_page, text, direction, target):
            seen_calls.append((text, direction))
            editor.ff([
                "-v", "error",
                "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=24000:duration=3.50",
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.40",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=1.60",
                "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[out]",
                "-map", "[out]", "-c:a", "pcm_s16le", str(target),
            ])
            return Path(target)

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_generate_fit):
            res_fit = tts_runner.run_tts(proj, voice_name="Riko", chunk_mode="full")
            # Re-running cached must NOT open Chrome again even though Scene 1 alone was 3.50s > 3.0s clip 1!
            res_fit_2 = tts_runner.run_tts(proj, voice_name="Riko", chunk_mode="full")

        self.assertEqual(2, res_fit["narrated_scenes"])
        self.assertEqual(2, res_fit_2["narrated_scenes"])
        self.assertEqual(1, len(seen_calls))
        saved_state = c.read(proj.with_name("state.json"))
        self.assertEqual(1, len(saved_state.get("audio_blocks", [])))
        self.assertEqual([1, 2], saved_state["audio_blocks"][0]["scenes"])

        # True total overflow (>6.00s) completes with strictly 1 download without failing or chopping pauses,
        # and editor cleanly extends the tail video frames around the unbroken 1.0x narration.
        seen_calls.clear()

        def fake_generate_over(_page, text, direction, target):
            seen_calls.append((text, direction))
            editor.ff([
                "-v", "error",
                "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=24000:duration=4.50",
                "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.40",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=3.00",
                "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[out]",
                "-map", "[out]", "-c:a", "pcm_s16le", str(target),
            ])
            return Path(target)

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_generate_over):
            res_over = tts_runner.run_tts(proj, voice_name="Riko", chunk_mode="full", force=True)

        self.assertEqual(1, len(seen_calls))  # Strictly 1 go, 1 download — zero retries!
        self.assertEqual(2, res_over["narrated_scenes"])
        p_over, st_over = c.read(proj), c.read(proj.with_name("state.json"))
        with patch.object(c, "ready"), patch("studio.core.config", return_value={"preferences": {"skip_intro": True, "skip_logo": True, "skip_bgm": True, "skip_sfx": True}}):
            dlv_over = editor.render(proj, p_over, st_over)
        rep_over = c.read(dlv_over["edit_report"])
        self.assertTrue(Path(dlv_over["video_path"]).is_file())
        self.assertGreater(rep_over["inserted_story_holds"], 0)
        self.assertGreaterEqual(dlv_over["duration_seconds"], 7.9)
        self.assertEqual(1.0, rep_over["scenes"][0]["tempo_multiplier"])

        # 3. Supplied scripts preserve verbatim lines (even 23-65 words!) without blocking pre-Chrome or in editor.
        p["script_source"] = "supplied"
        p["target_seconds"] = None
        p["script"][0]["text"] = " ".join(["शब्द"] * 65)
        if p.get("script_options"):
            opt0 = dict(p["script_options"][0])
            opt0["id"] = "supplied"
            opt0["lines"] = list(p["script"])
            opt0["text"] = " ".join(row["text"] for row in p["script"])
            p["script_options"] = [opt0]
        c.accept_plan(p, state, "supplied")
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)

        def fake_sup_long(_page, _text, _dir, target):
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=380:sample_rate=24000:duration=6.40", "-c:a", "pcm_s16le", str(target)])
            return Path(target)

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_sup_long):
            res_sup = tts_runner.run_tts(proj, voice_name="Riko", force=True)
        # Re-running resume with already-accepted 6.40s audio does not re-open Chrome or archive valid WAVs.
        with patch("runtime.tts_runner.open_session") as resume_open:
            res_resume = tts_runner.run_tts(proj, voice_name="Riko")
        resume_open.assert_not_called()
        self.assertEqual(2, res_resume["narrated_scenes"])
        self.assertEqual(2, res_sup["narrated_scenes"])
        p_sup, st_sup = c.read(proj), c.read(proj.with_name("state.json"))
        self.assertEqual(65, len(p_sup["script"][0]["text"].split()))
        with patch.object(c, "ready"), patch("studio.core.config", return_value={"preferences": {"skip_intro": True, "skip_logo": True, "skip_bgm": True, "skip_sfx": True}}):
            dlv_sup = editor.render(proj, p_sup, st_sup)
        rep_sup = c.read(dlv_sup["edit_report"])
        self.assertTrue(Path(dlv_sup["video_path"]).is_file())
        self.assertGreater(rep_sup["inserted_story_holds"], 0)
        self.assertEqual(0.0, rep_sup["dead_tail_trimmed_seconds"])

    def test_default_scene_chunk_mode_generates_paced_per_scene_audio_and_clears_blocks(self):
        proj = self.root / "projects/default-scene-tts/plan.json"
        (proj.parent / "videos").mkdir(parents=True)
        (proj.parent / "narration").mkdir(parents=True)
        p = plan(shots=2)
        state = {}
        c.accept_plan(p, state, "option-a")
        p_hash = c.plan_hash(p)
        state["selections"] = {}
        for idx in (1, 2):
            vid = proj.parent / f"videos/scene-{idx:03}.mp4"
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=24:d=5.2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid)])
            item = c.import_file(proj, vid, "videos", f"scene-{idx:03}-take-1")
            item.update(batch="b1", take=1, provider="vibes", source_url=f"https://vibes.ai/u/{idx}", plan_sha256=p_hash)
            state["selections"][str(idx)] = item
        state["audio_blocks"] = [{"scenes": [1, 2], "file": "audio/stale.wav", "plan_sha256": p_hash}]
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        c.save(proj.with_name("narrator-voice.json"), {"voice_name": "Riko"})

        seen = []

        def fake_scene_gen(_page, text, direction, target):
            seen.append((text, direction))
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=24000:duration=2.1", "-c:a", "pcm_s16le", str(target)])
            return Path(target)

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False

        with patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_scene_gen):
            res = tts_runner.run_tts(proj, voice_name="Riko")

        self.assertEqual(2, res["narrated_scenes"])
        self.assertEqual(2, len(seen))
        self.assertRegex(seen[0][1], r"inside 4\.[56] seconds")
        self.assertRegex(seen[1][1], r"inside 4\.[56] seconds")
        saved = c.read(proj.with_name("state.json"))
        self.assertEqual([], saved.get("audio_blocks"))
        self.assertIn("1", saved["audio"])
        self.assertIn("2", saved["audio"])

    def test_compact_excess_pauses_preserves_short_breaths_when_trimming_long_gaps_suffices(self):
        wav = self.root / "breath-plus-tail.wav"
        editor.ff([
            "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=360:sample_rate=24000:duration=0.80",
            "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.18",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=24000:duration=0.80",
            "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono:d=0.60",
            "-filter_complex", "[0:a][1:a][2:a][3:a]concat=n=4:v=0:a=1[out]",
            "-map", "[out]", "-c:a", "pcm_s16le", str(wav),
        ])
        changed = tts_runner._compact_excess_pauses(wav, 2.00)
        self.assertTrue(changed)
        _, _, dur = c.media(wav, "audio")
        self.assertLessEqual(dur, 2.00)
        self.assertGreaterEqual(dur, 1.74)  # 0.18s natural breath preserved intact!

    def test_single_narrator_voice_riko_normalization_and_default(self):
        self.assertEqual("Riko", tts_runner._normalize_requested_voice(None, "google-ai-studio"))
        self.assertEqual("Riko", tts_runner._normalize_requested_voice("Rico", "google-ai-studio"))
        self.assertEqual("Riko", tts_runner._normalize_requested_voice("riko", "google-ai-studio"))

    def _build_ready_pre_tts_project(self, name: str, scene2_text: str):
        from runtime import visual_prompts
        from studio import gallery

        proj = self.root / f"projects/{name}/plan.json"
        (proj.parent / "assets").mkdir(parents=True)
        (proj.parent / "videos").mkdir(parents=True)
        (proj.parent / "narration").mkdir(parents=True)
        p = plan(shots=2)
        p["workflow_mode"] = "chatgpt"
        p["script_source"] = "scratch"
        p["backgrounds"] = []
        p["scenes"][0].update({"background": "", "audio_mode": "narration"})
        p["scenes"][1].update({"background": "", "audio_mode": "narration"})
        p["script"][0]["text"] = "अमावस्या की रात गाँव में सन्नाटा था।"
        p["script"][1]["text"] = scene2_text
        p["script_options"] = [{"id": "idea-1", "title": p["title"], "text": f"{p['script'][0]['text']} {scene2_text}"}]

        state = {}
        c.accept_plan(p, state, "idea-1")
        c.save(proj, p)
        c.save(proj.with_name("state.json"), state)
        visual_prompts.compile_plan(proj)
        compiled = c.read(proj.with_name("visual-prompts.json"))
        p_hash = c.plan_hash(p)

        # Character reference proof (in-provider reference) registered first so opening dependencies resolve cleanly
        ch_id = p["characters"][0]["id"]
        ch_sha = "a" * 64
        state.setdefault("assets", {})[ch_id] = {
            "sha256": ch_sha,
            "plan_sha256": p_hash,
            "provider_asset_id": f"ref-{ch_id}",
            "provenance": {
                "status": "verified-reference",
                "sha256": ch_sha,
                "provider_project_id": "p1",
                "provider_media_id": f"ref-{ch_id}",
                "submission_receipt": f"rec-{ch_id}",
                "prompt_sha256": c.plan_hash(compiled["images"][ch_id]),
                "dependencies": {},
            },
        }

        # Create real 1280x720 still opening PNGs & verified Flow provenance
        png_1 = proj.parent / "assets/opening-001.png"
        png_2 = proj.parent / "assets/opening-002.png"
        for idx, dst in ((1, png_1), (2, png_2)):
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1280x720", "-frames:v", "1", str(dst)])
            imp = c.import_file(proj, dst, "assets", f"opening-{idx:03}")
            aid = f"opening-{idx:03}"
            sha = imp["sha256"]
            deps = {ref: state["assets"][ref]["sha256"] for ref in compiled["images"][aid].get("references", [])}
            imp.update(
                plan_sha256=p_hash,
                source_url=f"https://flow.google.com/project/p1/media/{aid}",
                provider_asset_id=f"m-{aid}",
                provenance={
                    "status": "verified-original",
                    "sha256": sha,
                    "provider_project_id": "p1",
                    "provider_media_id": f"m-{aid}",
                    "submission_receipt": f"rec-{aid}",
                    "prompt_sha256": c.plan_hash(compiled["images"][aid]),
                    "dependencies": deps,
                    "dimensions": [1280, 720],
                },
            )
            state["assets"][aid] = imp
        c.update(proj, state)

        # Gallery approved (Continue) + 4-take reviews + selected 1280x720 5.21s Vibes clips
        manifest = gallery._prepare(proj, p, state)
        state = c.read(proj.with_name("state.json"))
        state["gallery"] = {"id": manifest["id"], "status": "continued", "deliveries": {}, "at": c.now()}

        for idx in (1, 2):
            vid = proj.parent / f"videos/sc-{idx:03}.mp4"
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1280x720:r=24:d=5.21", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid)])
            inputs = c.input_fingerprint(proj, p, state, idx)
            batch_id = f"b-{idx}"
            batch = {}
            for t in range(1, 5):
                batch[str(t)] = {
                    "verdict": "pass" if t == 1 else "reject",
                    "url": f"https://vibes.ai/projects/p1/takes/{idx}-{t}",
                    "reviewed_by": "agent",
                    "observations": {"start": "ok", "middle": "ok", "end": "ok", "motion": "ok", "speech": "ok", "continuity": "ok"},
                    "full_playback": True,
                    "input_sha256": inputs,
                    "plan_sha256": p_hash,
                    "at": c.now(),
                }
            state.setdefault("reviews", {})[str(idx)] = {batch_id: batch}
            sel = c.import_file(proj, vid, "videos", f"scene-{idx:03}-take-1")
            sel.update(
                batch=batch_id,
                take=1,
                provider="vibes",
                source_url=batch["1"]["url"],
                review_sha256=c.plan_hash(batch["1"]),
                plan_sha256=p_hash,
            )
            state.setdefault("selections", {})[str(idx)] = sel
        c.update(proj, state)
        return proj

    def test_overlong_non_supplied_line_auto_trims_and_preserves_full_ready_state(self):
        # Exact 23-word Hindi cliffhanger that blocked student runs on a 5.21s Vibes clip.
        bloated_23w = "सुबह रवि गायब था। कमरे में सिर्फ एक लाल चूड़ी मिली और दीवार पर लिखा था... अब अगली सुहागरात तुम्हारी पत्नी की होगी!"
        proj = self._build_ready_pre_tts_project("student-23w-fix", bloated_23w)

        seen_texts = []

        def fake_gen(_page, text, _direction, target):
            seen_texts.append(text)
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=24000:duration=2.4", "-c:a", "pcm_s16le", str(target)])
            return Path(target)

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False

        with patch("runtime.settings.credentials", return_value={}), \
             patch("studio.core.onboarding_errors", return_value=[]), \
             patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_gen):
            res = tts_runner.run_tts(proj, voice_name="Riko")
            updated_plan = c.read(proj)
            updated_state = c.read(proj.with_name("state.json"))
            self.assertTrue(c.ready(proj, updated_plan, updated_state))

        self.assertEqual(2, res["narrated_scenes"])
        self.assertEqual(2, len(seen_texts))
        self.assertLessEqual(len(seen_texts[1].split()), 12)
        self.assertEqual(seen_texts[1], updated_plan["script"][1]["text"])

    def test_runtime_pace_overflow_auto_trims_before_third_try_and_cli_trim_line(self):
        import sys
        from runtime import production_tools
        from studio import cli

        self.assertIn("trim-line", production_tools.STUDIO)
        thirteen_words = "दरवाज़े पर किसी ने रात को तीन बार ज़ोर से दस्तक दी।"
        proj = self._build_ready_pre_tts_project("runtime-overflow-fix", thirteen_words)

        attempts_sc2 = []

        def fake_gen_slow_then_fit(_page, text, _direction, target):
            if "0002" in Path(target).name:
                attempts_sc2.append(text)
                dur = 6.1 if len(attempts_sc2) <= 2 else 2.2
            else:
                dur = 2.2
            editor.ff(["-v", "error", "-f", "lavfi", "-i", f"sine=frequency=410:sample_rate=24000:duration={dur}", "-c:a", "pcm_s16le", str(target)])
            return Path(target)

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False

        with patch("runtime.settings.credentials", return_value={}), \
             patch("studio.core.onboarding_errors", return_value=[]), \
             patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_gen_slow_then_fit):
            res = tts_runner.run_tts(proj, voice_name="Riko")
            self.assertTrue(c.ready(proj, c.read(proj), c.read(proj.with_name("state.json"))))

        self.assertEqual(2, res["narrated_scenes"])
        # Scene 2 took 2 slow tries with 12 words, auto-trimmed to <=9 words, and passed on 3rd try!
        self.assertEqual(3, len(attempts_sc2))
        self.assertLessEqual(len(attempts_sc2[-1].split()), 9)

        # Also test `studio.py trim-line` CLI re-binds hashes and invalidates only that scene's audio
        buf = io.StringIO()
        with patch.object(sys, "argv", ["studio.py", "trim-line", "--project", str(proj), "--scene", "2", "--text", "दरवाज़े पर भयानक दस्तक गूँजी।"]), \
             contextlib.redirect_stdout(buf):
            cli.main()
        out = json.loads(buf.getvalue())
        self.assertEqual(2, out["scene"])
        self.assertEqual("दरवाज़े पर भयानक दस्तक गूँजी।", out["text"])
        st_after = c.read(proj.with_name("state.json"))
        self.assertIn("1", st_after["audio"])
        self.assertNotIn("2", st_after["audio"])

    def test_very_long_50w_non_supplied_line_auto_trims_preflight_without_stopping(self):
        bloated_50w = " ".join(["सुबह", "रवि", "कमरे", "से", "अचानक", "गायब", "हो", "गया", "और", "खून"] * 5)
        self.assertEqual(50, len(bloated_50w.split()))
        proj = self._build_ready_pre_tts_project("student-50w-fix", bloated_50w)

        seen_texts = []

        def fake_gen(_page, text, _direction, target):
            seen_texts.append(text)
            editor.ff(["-v", "error", "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=24000:duration=2.4", "-c:a", "pcm_s16le", str(target)])
            return Path(target)

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False

        with patch("runtime.settings.credentials", return_value={}), \
             patch("studio.core.onboarding_errors", return_value=[]), \
             patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_gen):
            res = tts_runner.run_tts(proj, voice_name="Riko")
            updated_plan = c.read(proj)
            updated_state = c.read(proj.with_name("state.json"))
            self.assertTrue(c.ready(proj, updated_plan, updated_state))

        self.assertEqual(2, res["narrated_scenes"])
        self.assertEqual(2, len(seen_texts))
        self.assertLessEqual(len(seen_texts[1].split()), 12)
        self.assertEqual(seen_texts[1], updated_plan["script"][1]["text"])

    def test_attempt4_ultra_tight_condense_rescues_slow_scene_and_short_2w_line_succeeds(self):
        eleven_words = "हवेली के काले दरवाज़े के पीछे अचानक अजीब साया हिलने लगा।"
        proj = self._build_ready_pre_tts_project("attempt4-and-short2w", eleven_words)
        p_init = c.read(proj)
        st_init = c.read(proj.with_name("state.json"))
        # Scene 1 gets an ultra-short 2-word line to verify short lines never block TTS or readiness.
        c.retime_scene_text(proj, p_init, st_init, 1, "रात सुनसान।")

        attempts_sc2 = []

        def fake_gen_slow_until_try4(_page, text, _direction, target):
            if "0002" in Path(target).name:
                attempts_sc2.append(text)
                dur = 6.1 if len(attempts_sc2) <= 3 else 2.1
            else:
                dur = 1.4
            editor.ff(["-v", "error", "-f", "lavfi", "-i", f"sine=frequency=415:sample_rate=24000:duration={dur}", "-c:a", "pcm_s16le", str(target)])
            return Path(target)

        fake_page = unittest.mock.MagicMock()
        fake_page.url = "https://aistudio.google.com/generate-speech"
        cm = unittest.mock.MagicMock()
        cm.__enter__.return_value = (unittest.mock.MagicMock(), self.root / "dl")
        cm.__exit__.return_value = False

        with patch("runtime.settings.credentials", return_value={}), \
             patch("studio.core.onboarding_errors", return_value=[]), \
             patch("runtime.tts_runner.open_session", return_value=cm), \
             patch("runtime.tts_runner.select_page", return_value=fake_page), \
             patch("runtime.tts_runner._open_aistudio_composer"), \
             patch("runtime.tts_runner._wait_for_ready_input"), \
             patch("runtime.tts_runner._select_aistudio_voice", return_value="Riko"), \
             patch("runtime.tts_runner._read_selected_voice", return_value="Riko"), \
             patch("runtime.tts_runner.generate_narration", side_effect=fake_gen_slow_until_try4):
            res = tts_runner.run_tts(proj, voice_name="Riko")
            updated_plan = c.read(proj)
            updated_state = c.read(proj.with_name("state.json"))
            self.assertTrue(c.ready(proj, updated_plan, updated_state))

        self.assertEqual(2, res["narrated_scenes"])
        self.assertEqual(4, len(attempts_sc2))
        self.assertLessEqual(len(attempts_sc2[-1].split()), 6)
        self.assertEqual("रात सुनसान।", updated_plan["script"][0]["text"])
        self.assertEqual(attempts_sc2[-1], updated_plan["script"][1]["text"])

    def test_conditional_elevenlabs_telegram_option_and_direct_api_synthesis(self):
        import asyncio
        from types import SimpleNamespace as NS
        from runtime import intake_callbacks, notifications

        proj = self._build_ready_pre_tts_project("eleven-api-test", "रात को पुरानी हवेली से एक अजीब आवाज़ आई।")
        fake_tg_calls = []

        # 1. Without ELEVENLABS_API_KEY in .env: never show ElevenLabs option on Telegram.
        with patch.object(c, "ROOT", self.root), patch.object(c, "LOCAL", self.root / ".local"), \
             patch("runtime.intake_callbacks._runtime_creds", return_value={"TELEGRAM_BOT_TOKEN": "123:ABC", "TELEGRAM_ALLOWED_USERS": "999"}), \
             patch("runtime.intake_callbacks.Telegram") as mock_tg_cls:
            res_no_key = intake_callbacks.send_tts_provider_card(proj)
            self.assertFalse(res_no_key["asked"])
            self.assertEqual("google-ai-studio", res_no_key["provider"])
            mock_tg_cls.assert_not_called()

        # 2. With ELEVENLABS_API_KEY in .env: show Telegram choice card and handle tap to dispatch elevenlabs.
        def fake_tg_call(self_api, method, data=None, files=None):
            fake_tg_calls.append((method, data))
            return {"message_id": 777}

        async def exercise_callback():
            with patch.object(c, "ROOT", self.root), patch.object(c, "LOCAL", self.root / ".local"), \
                 patch("runtime.intake_callbacks._runtime_creds", return_value={"TELEGRAM_BOT_TOKEN": "123:ABC", "TELEGRAM_ALLOWED_USERS": "999", "ELEVENLABS_API_KEY": "el-secret-123"}), \
                 patch("runtime.intake_callbacks.Telegram.call", fake_tg_call):
                asked = notifications.notify("tts-provider", project=proj)
                self.assertTrue(asked["asked"])
                self.assertEqual(777, asked["message_id"])
                markup = json.loads(fake_tg_calls[-1][1]["reply_markup"])
                cb_el = markup["inline_keyboard"][0][1]["callback_data"]
                self.assertTrue(cb_el.endswith(":a:el"))

                dispatched = []

                class FakeAdapter:
                    def _is_callback_user_authorized(self, *a, **kw):
                        return True

                    def build_source(self, **kw):
                        return NS(**kw)

                    async def handle_message(self, event):
                        dispatched.append(event.text)

                answers = []
                edits = []

                class FakeQuery:
                    id = "q-el-1"
                    data = cb_el
                    from_user = NS(id=999, first_name="Owner", full_name="Owner")
                    message = NS(message_id=777, chat_id=999, chat=NS(type="private"), message_thread_id=None)

                    async def answer(self, text="", show_alert=False):
                        answers.append(text)

                    async def edit_message_text(self, text="", reply_markup=None):
                        edits.append(text)

                await intake_callbacks.handle(FakeAdapter(), NS(callback_query=FakeQuery(), update_id=88))
                self.assertEqual(["ElevenLabs API selected"], answers)
                self.assertIn("--provider elevenlabs", dispatched[0])
                self.assertEqual("elevenlabs", c.read(proj.with_name("state.json"))["tts_provider_choice"])

        asyncio.run(exercise_callback())

        # 3. Direct ElevenLabs REST API synthesis creates MP3s cleanly without launching Chrome (open_session not called).
        mp3_bytes = self._mp3_bytes_for_test(duration=1.8)
        posted = []

        class FakeResp:
            def __init__(self, status_code, *, content=b"", json_data=None):
                self.status_code = status_code
                self.is_success = 200 <= status_code < 300
                self.content = content
                self._json = json_data

            def json(self):
                return self._json

        class FakeHttpxClient:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get(self, url, headers=None):
                return FakeResp(200, json_data={"voices": [{"voice_id": "v_hindi_01", "name": "Ravi"}]})

            def post(self, url, json=None, headers=None):
                posted.append((url, json, headers))
                return FakeResp(200, content=mp3_bytes)

        with patch("runtime.tts_runner.credentials", return_value={"ELEVENLABS_API_KEY": "el-secret-123"}), \
             patch("runtime.tts_runner.notifications._effective_credentials", return_value={}), \
             patch("runtime.tts_runner.open_session") as mock_open, \
             patch("httpx.Client", FakeHttpxClient):
            res_tts = tts_runner.run_tts(proj)
        mock_open.assert_not_called()
        self.assertEqual("elevenlabs", res_tts["provider"])
        self.assertEqual(2, res_tts["narrated_scenes"])
        self.assertEqual(2, len(posted))
        self.assertIn("/v1/text-to-speech/v_hindi_01", posted[0][0])
        self.assertEqual("eleven_multilingual_v2", posted[0][1]["model_id"])

    def _mp3_bytes_for_test(self, duration: float = 1.6) -> bytes:
        mp3_tmp = self.root / "sample-api.mp3"
        editor.ff([
            "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={duration}",
            "-c:a", "libmp3lame", "-b:a", "128k", str(mp3_tmp),
        ])
        return mp3_tmp.read_bytes()


if __name__ == "__main__":
    unittest.main()
