"""Offline tests verifying vision fallback triggers ONLY when selectors break."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from studio import core as c
from runtime.ui_actions import click_control
from runtime.vision_fallback import SelectorNotFoundError


class VisionFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for attr, val in (("ROOT", self.root), ("LOCAL", self.root / ".local"), ("PROJECTS", self.root / "projects")):
            p = patch.object(c, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def test_normal_click_uses_zero_vision_calls(self):
        vision_calls = []

        def fake_vision(*args, **kwargs):
            vision_calls.append(args)
            return {"found": False}

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 800, "height": 600})
                page.set_content('<button id="go" onclick="window.clicked = (window.clicked || 0) + 1">Start generation</button>')
                res = click_control(page, "Start generation", ["button:has-text('Start generation')"], timeout_ms=1000, vision_fn=fake_vision)
                self.assertEqual("selector", res["method"])
                self.assertEqual(1, page.evaluate("window.clicked"))
                self.assertEqual([], vision_calls)
            finally:
                browser.close()

    def test_broken_selector_triggers_vlm_once_clicks_coords_and_logs_repair(self):
        vision_calls = []

        def fake_vision(prompt, images):
            vision_calls.append((prompt, images))
            return {"found": True, "label": "Changed Generate Button", "role": "button", "x": 120, "y": 40, "reason": "Renamed control"}

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 800, "height": 600})
                page.set_content(
                    '<button style="position:fixed;left:40px;top:20px;width:160px;height:40px" '
                    'onclick="window.repaired = true">Changed Generate Button</button>'
                )
                res = click_control(
                    page,
                    "Start generation",
                    ["button:has-text('Nonexistent Label')"],
                    timeout_ms=500,
                    vision_fn=fake_vision,
                )
                self.assertEqual("vision", res["method"])
                self.assertEqual(1, len(vision_calls))
                self.assertTrue(page.evaluate("Boolean(window.repaired)"))
                log_file = self.root / ".local/debug/selector-repairs.jsonl"
                self.assertTrue(log_file.is_file())
                logged = json.loads(log_file.read_text(encoding="utf-8").splitlines()[-1])
                self.assertEqual("Start generation", logged["control"])
                self.assertEqual("Changed Generate Button", logged["repaired_label"])
            finally:
                browser.close()

    def test_vision_not_found_or_oob_fails_closed_without_looping(self):
        calls = 0

        def fake_vision(*args):
            nonlocal calls
            calls += 1
            return {"found": True, "x": 9999, "y": 9999}

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page(viewport={"width": 640, "height": 480})
                page.set_content("<p>Empty page</p>")
                with self.assertRaises(SelectorNotFoundError):
                    click_control(page, "Download media", ["button:has-text('Missing')"], timeout_ms=400, vision_fn=fake_vision)
                self.assertEqual(1, calls)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
