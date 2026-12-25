"""Offline tests for persistent Chrome profile launcher and simplified manage.configure."""
from io import BytesIO
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from studio import core as c
from runtime import browser_session, manage, settings


class BrowserSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for attr, val in (("ROOT", self.root), ("LOCAL", self.root / ".local"), ("PROJECTS", self.root / "projects")):
            p = patch.object(c, attr, val)
            p.start()
            self.addCleanup(p.stop)
        p2 = patch.object(manage, "ROOT", self.root)
        p2.start()
        self.addCleanup(p2.stop)
        p3 = patch.object(manage, "LOCAL", self.root / ".local")
        p3.start()
        self.addCleanup(p3.stop)
        for mod_attr, val in (("ROOT", self.root), ("LOCAL", self.root / ".local")):
            ps = patch.object(settings, mod_attr, val)
            ps.start()
            self.addCleanup(ps.stop)

    def test_launch_profile_uses_persistent_chrome_channel_and_downloads(self):
        pw = MagicMock()
        ctx = MagicMock()
        pw.chromium.launch_persistent_context.return_value = ctx
        profile = self.root / ".local/chrome-profile"
        dl = self.root / ".local/downloads"
        result = browser_session.launch_profile(pw, profile, download_dir=dl)
        self.assertIs(result, ctx)
        args, kwargs = pw.chromium.launch_persistent_context.call_args
        self.assertEqual(str(profile.resolve()), args[0])
        self.assertFalse(kwargs["headless"])
        self.assertTrue(kwargs["accept_downloads"])
        self.assertEqual("chrome", kwargs["channel"])
        self.assertEqual(str(dl.resolve()), kwargs["downloads_path"])

    def test_profile_in_use_raises_clear_message_without_deleting_locks(self):
        pw = MagicMock()
        pw.chromium.launch_persistent_context.side_effect = RuntimeError("ProcessSingleton: profile is already in use")
        profile = self.root / ".local/chrome-profile"
        profile.mkdir(parents=True)
        lock = profile / "SingletonLock"
        lock.write_text("locked", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "already using the automation profile"):
            browser_session.launch_profile(pw, profile)
        self.assertTrue(lock.exists())

    def test_missing_chrome_and_chromium_installs_playwright_chromium_once(self):
        pw = MagicMock()
        ctx = MagicMock()
        pw.chromium.launch_persistent_context.side_effect = [
            RuntimeError("Chromium distribution 'chrome' is not found"),
            RuntimeError("Executable doesn't exist"),
            ctx,
        ]
        with patch("runtime.browser_session.subprocess.run", return_value=MagicMock(returncode=0)) as run:
            result = browser_session.launch_profile(pw, self.root / ".local/chrome-profile")
        self.assertIs(result, ctx)
        run.assert_called_once()
        self.assertEqual(["playwright", "install", "chromium"], run.call_args[0][0][-3:])

    def test_manage_configure_drops_mcp_and_prepares_chrome_profile(self):
        import yaml

        (self.root / "skills/horror-studio").mkdir(parents=True)
        (self.root / "skills/horror-studio/SKILL.md").write_text("# Skill\n", encoding="utf-8")
        (self.root / "versions.json").write_text('{"nvidia_model": "nvidia/test-vl"}', encoding="utf-8")
        (self.root / ".env.example").write_text("NVIDIA_API_KEY=\nTELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
        (self.root / ".env").write_text("NVIDIA_API_KEY=nvapi-test\nTELEGRAM_BOT_TOKEN=123:abc\n", encoding="utf-8")

        source = self.root / ".local/runtime/hermes-agent"
        venv = source / "venv"
        home = self.root / ".local/hermes-home"
        source.mkdir(parents=True)
        with patch.object(manage, "locations", return_value=(source, venv, home)), \
             patch("runtime.windows_shell.configure", return_value="C:/Git/bin/bash.exe"):
            manage.configure()

        cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
        self.assertNotIn("mcp_servers", cfg)
        self.assertNotIn("mcp-playwright", cfg["platform_toolsets"]["telegram"])
        self.assertIs(False, cfg["approvals"]["destructive_slash_confirm"])
        self.assertTrue((self.root / ".local/chrome-profile").is_dir())
        self.assertIn("studio.py flow", (home / "SOUL.md").read_text(encoding="utf-8"))

    def test_notify_owner_login_handles_missing_and_configured_credentials(self):
        self.assertFalse(browser_session.notify_owner_login("Sign in"))
        with patch("runtime.browser_session.credentials", return_value={"TELEGRAM_ALLOWED_USERS": "9999", "TELEGRAM_BOT_TOKEN": "123:tok"}), \
             patch("runtime.telegram_api.Telegram") as tg_cls:
            self.assertTrue(browser_session.notify_owner_login("Sign in to Flow"))
            tg_cls.return_value.call.assert_called_once_with("sendMessage", {"chat_id": "9999", "text": "Sign in to Flow"})

    def test_validate_cli_outputs_plan_sha256(self):
        import contextlib, io, json, sys
        from studio import cli
        from verification.adaptive.fixtures import plan

        proj = self.root / "projects/demo/plan.json"
        proj.parent.mkdir(parents=True)
        p = plan()
        c.save(proj, p)
        c.save(proj.with_name("state.json"), {"created_at": "2026-12-01T00:00:00Z"})
        buf = io.StringIO()
        with patch.object(sys, "argv", ["studio.py", "validate", "--project", str(proj)]), contextlib.redirect_stdout(buf):
            cli.main()
        out = json.loads(buf.getvalue())
        self.assertTrue(out["valid"])
        self.assertEqual(c.plan_hash(p), out["plan_sha256"])

    def test_login_session_uses_stock_chrome_without_playwright_and_rejects_active_profile(self):
        profile = self.root / ".local/chrome-profile"
        proc = MagicMock()
        with patch("runtime.browser_session._find_installed_chrome", return_value="C:/Chrome/chrome.exe"), \
             patch("runtime.browser_session._profile_chrome_pids", side_effect=[[], []]), \
             patch("runtime.browser_session.subprocess.Popen", return_value=proc) as popen, \
             patch("runtime.browser_session.open_session") as mock_pw:
            result = browser_session.run_login_session(["https://flow.google.com/"], profile_dir=profile)
        self.assertTrue(result["saved"])
        self.assertEqual("C:/Chrome/chrome.exe", result["browser"])
        cmd = popen.call_args[0][0]
        self.assertEqual("C:/Chrome/chrome.exe", cmd[0])
        self.assertIn(f"--user-data-dir={profile.resolve()}", cmd)
        self.assertNotIn("--no-sandbox", cmd)
        mock_pw.assert_not_called()

        with patch("runtime.browser_session._profile_chrome_pids", return_value=[99999]):
            with self.assertRaisesRegex(RuntimeError, "already using the automation profile"):
                browser_session.run_login_session(["https://flow.google.com/"], profile_dir=profile)

    def test_telegram_api_falls_back_with_sni_hostname_and_rewinds_files(self):
        import httpx
        from runtime.telegram_api import Telegram, _tls_verify

        # _tls_verify finds local Windows CA bundle cleanly.
        self.assertIsNotNone(_tls_verify())

        sent_requests = []
        stream = BytesIO(b"png-bytes")
        api = Telegram("123456:fake-token")

        def fake_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host in ("dns.google", "cloudflare-dns.com"):
                return httpx.Response(200, json={"Answer": []})
            sent_requests.append((request.url.host, request.headers.get("host"), request.extensions.get("sni_hostname"), request.read()))
            if request.url.host == "api.telegram.org":
                raise httpx.ConnectError("primary dns blocked", request=request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

        real_client = httpx.Client

        def fake_client(*args, **kwargs):
            kwargs.pop("verify", None)
            return real_client(transport=httpx.MockTransport(fake_handler), timeout=kwargs.get("timeout"))

        with patch.object(httpx, "Client", side_effect=fake_client):
            res = api.call("sendPhoto", {"chat_id": "1"}, {"photo": ("a.png", stream)})
        self.assertEqual({"message_id": 42}, res)
        self.assertEqual(2, len(sent_requests))
        self.assertEqual("api.telegram.org", sent_requests[0][0])
        self.assertEqual("149.154.166.110", sent_requests[1][0])
        self.assertEqual("api.telegram.org", sent_requests[1][1])
        self.assertEqual("api.telegram.org", sent_requests[1][2])
        self.assertIn(b"png-bytes", sent_requests[1][3])

    def test_telegram_api_handles_429_flood_wait_and_read_timeout_fallback(self):
        import httpx
        from runtime.telegram_api import Telegram

        api = Telegram("123456:fake-token")
        sleeps = []
        calls = []

        def fake_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host in ("dns.google", "cloudflare-dns.com"):
                return httpx.Response(200, json={"Answer": []})
            calls.append(request.url.host)
            if len(calls) == 1:
                raise httpx.ReadTimeout("slow upload", request=request)
            if len(calls) <= 4:
                return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 35}})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 99}})

        real_client = httpx.Client

        def fake_client(*args, **kwargs):
            kwargs.pop("verify", None)
            return real_client(transport=httpx.MockTransport(fake_handler), timeout=kwargs.get("timeout"))

        with patch.object(httpx, "Client", side_effect=fake_client), \
             patch("runtime.telegram_api.time.sleep", side_effect=sleeps.append):
            res = api.call("sendMediaGroup", {"chat_id": "1"}, {"a": ("a.jpg", BytesIO(b"jpg"))})
        self.assertEqual({"message_id": 99}, res)
        self.assertEqual([36, 36, 36], sleeps)

    def test_open_session_keeps_chrome_tab_open_on_error_and_reattaches_cleanly(self):
        if not browser_session._find_installed_chrome():
            self.skipTest("Google Chrome executable required")
        import time

        prof = self.root / ".local/cdp-keep-profile"
        dl = self.root / ".local/cdp-dl"
        try:
            with self.assertRaisesRegex(RuntimeError, "forced stage failure"):
                with browser_session.open_session(
                    prof, headless=True, download_dir=dl, keep_open_on_error=True
                ) as (ctx, _):
                    page = browser_session.select_page(ctx, ())
                    page.goto("data:text/html,<title>KeepOpenTab</title><h1>Failed</h1>", wait_until="domcontentloaded")
                    raise RuntimeError("forced stage failure")

            cdp_file = browser_session._cdp_state_path(prof.resolve())
            self.assertTrue(cdp_file.exists())
            pids_after_fail = browser_session._profile_chrome_pids(prof)
            self.assertTrue(pids_after_fail)

            with browser_session.open_session(
                prof, headless=True, download_dir=dl, keep_open_on_error=True
            ) as (ctx, _):
                reattached = browser_session.select_page(ctx, ("KeepOpenTab", "data:text/html"))
                self.assertEqual("KeepOpenTab", reattached.title())

            self.assertFalse(cdp_file.exists())
            for _ in range(20):
                if not browser_session._profile_chrome_pids(prof):
                    break
                time.sleep(0.2)
            self.assertEqual([], browser_session._profile_chrome_pids(prof))
        finally:
            import psutil

            for pid in browser_session._profile_chrome_pids(prof):
                try:
                    psutil.Process(pid).terminate()
                except Exception:
                    pass

    def test_doctor_reports_non_secret_booleans_and_seed_default_config(self):
        import json
        from studio import cli

        (self.root / ".env").write_text("NVIDIA_API_KEY=nvapi-secret\nTELEGRAM_BOT_TOKEN=123:tok\n", encoding="utf-8")
        (self.root / ".local/hermes-home").mkdir(parents=True, exist_ok=True)
        (self.root / ".local/hermes-home/config.yaml").write_text("model: {}\n", encoding="utf-8")
        (self.root / ".local/hermes-home/.env").write_text("TELEGRAM_ALLOWED_USERS=99999\n", encoding="utf-8")
        (self.root / ".local/chrome-profile").mkdir(parents=True, exist_ok=True)

        cfg = c.config()
        for service, url in (("flow", "https://flow.google.com/"), ("vibes", "https://vibes.ai/"), ("google-ai-studio", "https://aistudio.google.com/generate-speech")):
            cfg.setdefault("browser", {})[service] = {"url": url, "evidence": "ok", "observed_at": c.now()}
        cli._seed_default_config(cfg, skip_intro=True, refresh_voices=True)
        c.save(self.root / ".local/config.json", cfg)

        report = cli.doctor()
        dumped = json.dumps(report)
        self.assertNotIn("nvapi-secret", dumped)
        self.assertNotIn("123:tok", dumped)
        self.assertTrue(report["env_exists"])
        self.assertTrue(report["nvidia_key_configured"])
        self.assertTrue(report["telegram_token_configured"])
        self.assertTrue(report["telegram_owner_paired"])
        self.assertTrue(report["hermes_configured"])
        self.assertTrue(report["chrome_profile_ready"])
        self.assertEqual([], report["onboarding_blockers"])

    def test_visible_popen_kwargs_sets_sw_shownormal_and_open_session_surfaces_window(self):
        import subprocess
        from contextlib import ExitStack

        kwargs = browser_session._windows_visible_popen_kwargs(new_group=True)
        if browser_session.os.name == "nt":
            self.assertEqual(subprocess.CREATE_NEW_PROCESS_GROUP, kwargs["creationflags"])
            si = kwargs["startupinfo"]
            self.assertTrue(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
            self.assertEqual(1, si.wShowWindow)

        prof = self.root / ".local/vis-profile"
        dl = self.root / ".local/vis-dl"
        fake_proc = MagicMock()
        fake_proc.pid = 4242
        fake_proc.poll.return_value = None
        fake_ctx = MagicMock()
        fake_ctx.pages = [MagicMock(url="about:blank")]
        fake_browser = MagicMock(contexts=[fake_ctx])
        fake_pw = MagicMock()
        fake_pw.__enter__.return_value = fake_pw
        fake_pw.chromium.connect_over_cdp.return_value = fake_browser

        with ExitStack() as stack:
            stack.enter_context(patch("runtime.browser_session._find_installed_chrome", return_value="C:/Chrome/chrome.exe"))
            stack.enter_context(patch("runtime.browser_session._profile_chrome_pids", return_value=[]))
            stack.enter_context(patch("runtime.browser_session._cdp_is_alive", return_value=True))
            popen = stack.enter_context(patch("runtime.browser_session.subprocess.Popen", return_value=fake_proc))
            stack.enter_context(patch("playwright.sync_api.sync_playwright", return_value=fake_pw))
            surface = stack.enter_context(patch("runtime.browser_session._surface_profile_window"))
            stack.enter_context(patch("runtime.browser_session._close_cdp_browser"))
            with browser_session.open_session(prof, headless=False, download_dir=dl):
                pass

        cmd = popen.call_args[0][0]
        self.assertIn("--new-window", cmd)
        self.assertNotIn("--headless=new", cmd)
        surface.assert_called_once()

    def test_detect_secondary_profile_and_secondary_login_vibes_only(self):
        from runtime import ui_selectors as selectors
        from studio import cli

        self.assertIsNone(browser_session.detect_secondary_profile())
        prof2 = self.root / ".local/chrome-profile-2"
        prof2.mkdir(parents=True, exist_ok=True)
        # Empty folder without Default/ or Local State must not activate dual-account mode yet.
        self.assertIsNone(browser_session.detect_secondary_profile())
        (prof2 / "Default").mkdir(parents=True, exist_ok=True)
        self.assertEqual(prof2.resolve(), browser_session.detect_secondary_profile())
        # Distinct check avoids returning prof2 when caller already runs on prof2 as primary.
        self.assertIsNone(browser_session.detect_secondary_profile(prof2))
        # detect_extra_profiles discovers chrome-profile-2, chrome-profile-3... in numeric order while skipping uninitialized dirs.
        prof_empty = self.root / ".local/chrome-profile-3"
        prof_empty.mkdir(parents=True, exist_ok=True)
        prof4 = self.root / ".local/chrome-profile-10"
        (prof4 / "Default").mkdir(parents=True, exist_ok=True)
        self.assertEqual([prof2.resolve(), prof4.resolve()], browser_session.detect_extra_profiles())
        (prof_empty / "Default").mkdir(parents=True, exist_ok=True)
        self.assertEqual([prof2.resolve(), prof_empty.resolve(), prof4.resolve()], browser_session.detect_extra_profiles())

        proc = MagicMock()
        with patch("runtime.browser_session._find_installed_chrome", return_value="C:/Chrome/chrome.exe"), \
             patch("runtime.browser_session._profile_chrome_pids", side_effect=[[], []]), \
             patch("runtime.browser_session.subprocess.Popen", return_value=proc) as popen:
            result = browser_session.run_login_session(profile_dir=prof2)
        self.assertTrue(result["saved"])
        self.assertTrue(result["is_secondary"])
        self.assertTrue(result["vibes_only"])
        self.assertEqual([selectors.VIBES_URL], result["urls"])
        self.assertEqual([selectors.VIBES_URL], [u for u in popen.call_args[0][0] if str(u).startswith("http")])

        report = cli.doctor()
        self.assertEqual(str(prof2), report["vibes_second_profile"])
        self.assertTrue(report["vibes_second_profile_ready"])

        vibes_args = cli.parser().parse_args(["vibes"])
        self.assertEqual(95.0, vibes_args.gap)
        self.assertEqual(4, vibes_args.in_flight)
        self.assertFalse(vibes_args.no_second_profile)
        self.assertFalse(vibes_args.fresh_vibes)
        self.assertFalse(vibes_args.all_scenes)

    def test_seed_default_config_preserves_existing_intro_across_login(self):
        from studio import cli

        cfg = {
            "intro": {"file": "intro/demo.mp4", "sha256": "a" * 64, "duration_seconds": 5.2},
            "preferences": {"skip_intro": False},
        }
        cli._seed_default_config(cfg, skip_intro=True, refresh_voices=True)
        self.assertIs(False, cfg["preferences"]["skip_intro"])
        self.assertEqual("intro/demo.mp4", cfg["intro"]["file"])
        self.assertIn("google-ai-studio", cfg.get("voices", {}))

        fresh = {}
        cli._seed_default_config(fresh, skip_intro=True, refresh_voices=False)
        self.assertIs(True, fresh["preferences"]["skip_intro"])

    def test_onboard_required_packages_and_desktop_shortcut(self):
        import os
        from setup import onboard

        pkgs = onboard.required_pip_packages("1.65.2", self.root / "hermes-agent")
        for expected in ("playwright==1.65.2", "psutil", "httpx", "certifi", "python-telegram-bot[webhooks]==22.6", "pywin32==311"):
            self.assertIn(expected, pkgs)

        self.assertIsNone(onboard.create_desktop_shortcut(self.root / "nonexistent-desktop"))
        fake_desktop = self.root / "Desktop"
        fake_desktop.mkdir(parents=True)
        shortcut = onboard.create_desktop_shortcut(fake_desktop)
        if os.name == "nt":
            self.assertIsNotNone(shortcut)
            self.assertTrue(shortcut.is_file())
            self.assertEqual("Start Hermes Agent.lnk", shortcut.name)

    def test_dual_chrome_detached_login_and_finish_closes_windows_and_saves_config(self):
        import contextlib, io, json, sys
        from runtime import ui_selectors as selectors
        from studio import cli

        (self.root / ".local").mkdir(parents=True, exist_ok=True)
        c.save(
            self.root / ".local/config.json",
            {"intro": {"file": "intro/demo.mp4", "sha256": "a" * 64, "duration_seconds": 5.2}, "preferences": {"skip_intro": False}},
        )

        # Case 1: Detached --count 2 opens both visible Chrome browsers side-by-side without saving config yet.
        buf = io.StringIO()
        with patch("runtime.browser_session._find_installed_chrome", return_value="C:/Chrome/chrome.exe"), \
             patch("runtime.browser_session._profile_chrome_pids", return_value=[]), \
             patch("runtime.browser_session.subprocess.Popen", side_effect=[MagicMock(), MagicMock()]) as popen, \
             patch("runtime.browser_session._wait_for_visible_profile_windows", return_value=True), \
             patch("runtime.browser_session._surface_profile_window"), \
             patch.object(sys, "argv", ["studio.py", "login", "--count", "2", "--detach"]), \
             contextlib.redirect_stdout(buf):
            cli.main()
        raw_out = buf.getvalue()
        launched = json.loads(raw_out[raw_out.index("{"):])
        self.assertTrue(launched["opened"])
        self.assertTrue(launched["visible"])
        self.assertFalse(launched["saved"])
        self.assertEqual(2, launched["count"])
        self.assertEqual(2, popen.call_count)
        cmd1, cmd2 = popen.call_args_list[0][0][0], popen.call_args_list[1][0][0]
        self.assertIn("--window-position=40,40", cmd1)
        self.assertIn("--window-position=180,90", cmd2)
        self.assertEqual([selectors.CHATGPT_URL, selectors.FLOW_URL, selectors.VIBES_URL, selectors.AI_STUDIO_SPEECH_URL], [u for u in cmd1 if str(u).startswith("http")])
        self.assertEqual([selectors.VIBES_URL], [u for u in cmd2 if str(u).startswith("http")])

        # Case 2: If an isolated agent shell hides Chrome windows, clean up hidden windows and report visible=False.
        with patch("runtime.browser_session._find_installed_chrome", return_value="C:/Chrome/chrome.exe"), \
             patch("runtime.browser_session._profile_chrome_pids", return_value=[]), \
             patch("runtime.browser_session.subprocess.Popen", side_effect=[MagicMock(), MagicMock()]), \
             patch("runtime.browser_session._wait_for_visible_profile_windows", return_value=False), \
             patch("runtime.browser_session._close_profile_windows", return_value=True) as close_win:
            hidden_res = browser_session.launch_login_sessions(count=2, detach=True)
        self.assertFalse(hidden_res["visible"])
        self.assertFalse(hidden_res["opened"])
        self.assertEqual(2, close_win.call_count)

        # Case 3: After student logs into both browsers and says `done`, --finish --count 2 closes windows politely & saves both profiles.
        buf_fin = io.StringIO()
        with patch("runtime.browser_session._profile_chrome_pids", return_value=[111]), \
             patch("runtime.browser_session._close_profile_windows", return_value=True) as close_fin, \
             patch.object(sys, "argv", ["studio.py", "login", "--finish", "--count", "2"]), \
             contextlib.redirect_stdout(buf_fin):
            cli.main()
        fin = json.loads(buf_fin.getvalue())
        self.assertTrue(fin["saved"])
        self.assertTrue(fin["secondary_saved"])
        self.assertEqual(2, close_fin.call_count)
        saved_cfg = c.read(self.root / ".local/config.json")
        self.assertIn("chatgpt", saved_cfg["browser"])
        self.assertIn("flow", saved_cfg["browser"])
        self.assertIn("vibes", saved_cfg["browser"])
        self.assertIn("google-ai-studio", saved_cfg["browser"])
        self.assertIn("vibes_secondary", saved_cfg["browser"])
        self.assertIs(False, saved_cfg["preferences"]["skip_intro"])

    def test_profile_chrome_pids_does_not_collide_between_profile_and_profile_2(self):
        from types import SimpleNamespace

        p1 = self.root / ".local/chrome-profile"
        p2 = self.root / ".local/chrome-profile-2"
        p1.mkdir(parents=True, exist_ok=True)
        p2.mkdir(parents=True, exist_ok=True)
        fake_procs = [
            SimpleNamespace(info={"pid": 101, "name": "chrome.exe", "cmdline": ["chrome.exe", f"--user-data-dir={p1.resolve()}", "--new-window"]}),
            SimpleNamespace(info={"pid": 202, "name": "chrome.exe", "cmdline": ["chrome.exe", f"--user-data-dir={p2.resolve()}", "--new-window"]}),
        ]
        with patch("psutil.process_iter", return_value=fake_procs):
            self.assertEqual([101], browser_session._profile_chrome_pids(p1))
            self.assertEqual([202], browser_session._profile_chrome_pids(p2))

    def test_recover_cdp_and_cleanup_orphan_helpers(self):
        from types import SimpleNamespace

        p1 = (self.root / ".local/chrome-profile").resolve()
        p1.mkdir(parents=True, exist_ok=True)
        main_proc = SimpleNamespace(info={"pid": 301, "name": "chrome.exe", "cmdline": ["chrome.exe", f"--user-data-dir={p1}", "--remote-debugging-port=54321", "--new-window"]})
        crash_proc = SimpleNamespace(info={"pid": 302, "name": "chrome.exe", "cmdline": ["chrome.exe", "--type=crashpad-handler", f"--user-data-dir={p1}"]})
        with patch("psutil.process_iter", return_value=[main_proc, crash_proc]), \
             patch("runtime.browser_session._cdp_is_alive", side_effect=lambda port: port == 54321):
            self.assertEqual((54321, 301), browser_session._recover_cdp_from_processes(p1))

        # Orphan non-main crashpad helper with no main browser process gets terminated cleanly.
        terminated = []

        class _FakeProc:
            def __init__(self, pid):
                self.pid = pid
            def terminate(self):
                terminated.append(self.pid)

        state = {"cleared": False}

        def fake_iter(_attrs):
            return [] if state["cleared"] else [crash_proc]

        def fake_process(pid):
            state["cleared"] = True
            return _FakeProc(pid)

        with patch("psutil.process_iter", side_effect=fake_iter), \
             patch("psutil.Process", side_effect=fake_process):
            browser_session._cleanup_orphan_chrome_helpers(p1, wait_seconds=2.5)
        self.assertEqual([302], terminated)

    def test_configure_download_preference_repairs_offscreen_window_placement(self):
        import json

        prof = self.root / ".local/offscreen-prof"
        dl = self.root / ".local/dl"
        pref = prof / "Default/Preferences"
        pref.parent.mkdir(parents=True, exist_ok=True)
        pref.write_text(
            json.dumps({
                "browser": {
                    "window_placement": {
                        "left": -32000,
                        "top": -32000,
                        "right": -31000,
                        "bottom": -31000,
                        "maximized": True,
                    }
                }
            }),
            encoding="utf-8",
        )
        browser_session._configure_download_preference(prof, dl)
        saved = json.loads(pref.read_text(encoding="utf-8"))
        wp = saved["browser"]["window_placement"]
        self.assertEqual(40, wp["left"])
        self.assertEqual(40, wp["top"])
        self.assertEqual(1320, wp["right"])
        self.assertEqual(820, wp["bottom"])
        self.assertFalse(wp["maximized"])

    def test_open_session_replaces_windowless_cdp_browser_on_default_desktop(self):
        import json
        from contextlib import ExitStack

        prof = self.root / ".local/windowless-prof"
        dl = self.root / ".local/windowless-dl"
        prof.mkdir(parents=True, exist_ok=True)
        browser_session._cdp_state_path(prof.resolve()).write_text(json.dumps({"port": 9555, "pid": 777}), encoding="utf-8")

        fake_proc = MagicMock(pid=888)
        fake_proc.poll.return_value = None
        fake_ctx = MagicMock(pages=[MagicMock(url="about:blank")])
        fake_pw = MagicMock()
        fake_pw.__enter__.return_value = fake_pw
        fake_pw.chromium.connect_over_cdp.return_value = MagicMock(contexts=[fake_ctx])

        with ExitStack() as stack:
            stack.enter_context(patch("runtime.browser_session.os.name", "nt"))
            stack.enter_context(patch("runtime.browser_session._find_installed_chrome", return_value="C:/Chrome/chrome.exe"))
            stack.enter_context(patch("runtime.browser_session._cdp_is_alive", return_value=True))
            stack.enter_context(patch("runtime.browser_session.current_desktop_name", return_value="Default"))
            stack.enter_context(patch("runtime.browser_session._profile_chrome_pids", return_value=[777]))
            stack.enter_context(patch("runtime.browser_session._enum_profile_chrome_windows", return_value=[]))
            close_port = stack.enter_context(patch("runtime.browser_session._close_cdp_port", return_value=True))
            close_win = stack.enter_context(patch("runtime.browser_session._close_profile_windows", return_value=True))
            popen = stack.enter_context(patch("runtime.browser_session.subprocess.Popen", return_value=fake_proc))
            stack.enter_context(patch("playwright.sync_api.sync_playwright", return_value=fake_pw))
            stack.enter_context(patch("runtime.browser_session._surface_profile_window"))
            stack.enter_context(patch("runtime.browser_session._close_cdp_browser"))
            with browser_session.open_session(prof, headless=False, download_dir=dl):
                pass

        close_port.assert_called_once_with(9555)
        close_win.assert_called_once()
        cmd = popen.call_args[0][0]
        self.assertIn("--new-window", cmd)

    def test_manage_health_and_start_reject_isolated_desktop(self):
        import json
        from types import SimpleNamespace

        source = self.root / ".local/runtime/hermes-agent"
        venv = source / "venv"
        home = self.root / ".local/hermes-home"
        home.mkdir(parents=True, exist_ok=True)
        (home / ".env").write_text("TELEGRAM_ALLOWED_USERS=123456\n", encoding="utf-8")
        (home / "config.yaml").write_text("model: {}\n", encoding="utf-8")
        (home / "gateway_state.json").write_text(
            json.dumps({"pid": 4321, "platforms": {"telegram": {"state": "connected"}}}), encoding="utf-8"
        )
        (home / "runtime-health.json").write_text(
            json.dumps({"pid": 4321, "playwright_ready": True, "desktop": "exebox-ABC", "desktop_visible": False}),
            encoding="utf-8",
        )

        with patch.object(manage, "locations", return_value=(source, venv, home)), \
             patch.object(manage, "live_process", return_value=SimpleNamespace(pid=4321)):
            h = manage.health()
        self.assertEqual("exebox-ABC", h["gateway_desktop"])
        self.assertFalse(h["desktop_visible"])

        with patch.object(manage, "os") as mock_os, \
             patch.object(manage, "profile_env", return_value=(source, venv, home)), \
             patch.object(manage, "locations", return_value=(source, venv, home)), \
             patch.object(manage, "live_process", return_value=None), \
             patch.object(manage, "_desktop_status", return_value=("exebox-ABC", False)), \
             patch("importlib.util.find_spec", return_value=object()):
            mock_os.name = "nt"
            mock_os.environ = {}
            with self.assertRaisesRegex(RuntimeError, "isolated shell desktop"):
                manage.start()

    def test_open_session_launches_distinct_profiles_concurrently(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import ExitStack

        prof1 = self.root / ".local/conc-prof-1"
        prof2 = self.root / ".local/conc-prof-2"
        dl1 = self.root / ".local/conc-dl-1"
        dl2 = self.root / ".local/conc-dl-2"
        prof1.mkdir(parents=True, exist_ok=True)
        prof2.mkdir(parents=True, exist_ok=True)

        both_in_cdp_poll = threading.Barrier(2, timeout=2.5)
        port_calls: dict[int, int] = {}
        call_lock = threading.Lock()

        def fake_popen(cmd, **kwargs):
            port_arg = next(a for a in cmd if a.startswith("--remote-debugging-port="))
            port = int(port_arg.split("=", 1)[1])
            proc = MagicMock(pid=10000 + port)
            proc.poll.return_value = None
            return proc

        def fake_cdp_alive(port):
            if not port or port <= 0:
                return False
            with call_lock:
                port_calls[port] = port_calls.get(port, 0) + 1
                first_hit = port_calls[port] == 1
            if first_hit:
                # Would deadlock and time out if a global _CHROME_LAUNCH_LOCK serialized both Chrome launches.
                both_in_cdp_poll.wait()
            return True

        fake_ctx = MagicMock(pages=[MagicMock(url="about:blank")])
        fake_pw = MagicMock()
        fake_pw.__enter__.return_value = fake_pw
        fake_pw.chromium.connect_over_cdp.return_value = MagicMock(contexts=[fake_ctx])

        with ExitStack() as stack:
            stack.enter_context(patch("runtime.browser_session._find_installed_chrome", return_value="C:/Chrome/chrome.exe"))
            stack.enter_context(patch("runtime.browser_session._profile_chrome_pids", return_value=[]))
            stack.enter_context(patch("runtime.browser_session._cdp_is_alive", side_effect=fake_cdp_alive))
            stack.enter_context(patch("runtime.browser_session.subprocess.Popen", side_effect=fake_popen))
            stack.enter_context(patch("playwright.sync_api.sync_playwright", return_value=fake_pw))
            stack.enter_context(patch("runtime.browser_session._surface_profile_window"))
            stack.enter_context(patch("runtime.browser_session._close_cdp_browser"))

            def open_one(prof, dl):
                with browser_session.open_session(prof, headless=False, download_dir=dl):
                    return True

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(open_one, prof1, dl1)
                f2 = pool.submit(open_one, prof2, dl2)
                self.assertTrue(f1.result(timeout=5.0))
                self.assertTrue(f2.result(timeout=5.0))

    def test_student_allow_user_id_sync_check_telegram_skip_override_and_touch_session(self):
        import io
        import json
        import sys
        from contextlib import redirect_stdout
        from datetime import datetime, timedelta, timezone
        from setup import onboard
        from studio import cli

        home = self.root / ".local/hermes-home"
        source = self.root / ".local/runtime/hermes-agent"
        venv = source / "venv"
        (self.root / "skills/horror-studio").mkdir(parents=True)
        (self.root / "skills/horror-studio/SKILL.md").write_text("# Skill\n", encoding="utf-8")
        (self.root / "versions.json").write_text('{"nvidia_model": "nvidia/test-vl"}', encoding="utf-8")
        (self.root / ".env.example").write_text("NVIDIA_API_KEY=\nTELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
        (self.root / ".env").write_text(
            "NVIDIA_API_KEY=nvapi-test\n"
            "TELEGRAM_BOT_TOKEN=123456:TESTTOKEN\n"
            "TELEGRAM_ALLOWED_USERS=777888999\n",
            encoding="utf-8",
        )
        with patch.object(manage, "locations", return_value=(source, venv, home)), \
             patch("runtime.windows_shell.configure", return_value="C:/Git/bin/bash.exe"):
            manage.configure()
        home_env = settings.read_env(home / ".env")
        self.assertEqual("777888999", home_env["TELEGRAM_ALLOWED_USERS"])
        self.assertEqual("777888999", home_env["TELEGRAM_HOME_CHANNEL"])

        # Updating TELEGRAM_ALLOWED_USERS in .env updates home .env cleanly, and non-numeric IDs fail clearly.
        (self.root / ".env").write_text(
            "NVIDIA_API_KEY=nvapi-test\n"
            "TELEGRAM_BOT_TOKEN=123456:TESTTOKEN\n"
            "TELEGRAM_ALLOWED_USERS=111222333\n",
            encoding="utf-8",
        )
        with patch.object(manage, "locations", return_value=(source, venv, home)), \
             patch("runtime.windows_shell.configure", return_value="C:/Git/bin/bash.exe"):
            manage.configure()
        home_env2 = settings.read_env(home / ".env")
        self.assertEqual("111222333", home_env2["TELEGRAM_ALLOWED_USERS"])
        self.assertEqual("111222333", home_env2["TELEGRAM_HOME_CHANNEL"])

        (self.root / ".env").write_text(
            "NVIDIA_API_KEY=nvapi-test\n"
            "TELEGRAM_BOT_TOKEN=123456:TESTTOKEN\n"
            "TELEGRAM_ALLOWED_USERS=@bad_username\n",
            encoding="utf-8",
        )
        with patch.object(manage, "locations", return_value=(source, venv, home)), \
             patch("runtime.windows_shell.configure", return_value="C:/Git/bin/bash.exe"), \
             self.assertRaisesRegex(RuntimeError, "numeric Telegram user ID"):
            manage.configure()

        # Verify onboard.check_telegram validates bot token + /start reachability without sending chat spam.
        (self.root / ".env").write_text(
            "NVIDIA_API_KEY=nvapi-test\n"
            "TELEGRAM_BOT_TOKEN=123456:TESTTOKEN\n"
            "TELEGRAM_ALLOWED_USERS=111222333\n",
            encoding="utf-8",
        )
        fake_api = MagicMock()
        fake_api.call.side_effect = [
            {"id": 123, "username": "student_horror_bot"},
            {"url": ""},
            {"id": 111222333, "type": "private"},
        ]
        buf = io.StringIO()
        with patch.object(onboard, "ROOT", self.root), \
             patch.object(onboard, "LOCAL", self.root / ".local"), \
             patch.object(onboard, "paths", return_value=(source, venv / "Scripts/python.exe", home)), \
             patch("runtime.manage.configure_tls", return_value=None), \
             patch("runtime.telegram_api.Telegram", return_value=fake_api), \
             redirect_stdout(buf):
            onboard.check_telegram()
        check_out = json.loads(buf.getvalue())
        self.assertTrue(check_out["ok"])
        self.assertEqual("student_horror_bot", check_out["bot_username"])
        self.assertTrue(check_out["telegram_reachable"])

        unstarted_api = MagicMock()
        unstarted_api.call.side_effect = [
            {"id": 123, "username": "student_horror_bot"},
            {"url": ""},
            RuntimeError("Telegram getChat failed (HTTP 400). Credentials withheld."),
        ]
        with patch.object(onboard, "ROOT", self.root), \
             patch.object(onboard, "LOCAL", self.root / ".local"), \
             patch.object(onboard, "paths", return_value=(source, venv / "Scripts/python.exe", home)), \
             patch("runtime.manage.configure_tls", return_value=None), \
             patch("runtime.telegram_api.Telegram", return_value=unstarted_api), \
             self.assertRaisesRegex(RuntimeError, "https://t\\.me/student_horror_bot"):
            onboard.check_telegram()

        # Verify explicit `studio.py setup --skip-logo --skip-intro` overrides prior enabled prefs cleanly.
        c.save(
            self.root / ".local/config.json",
            {
                "intro": {"file": "intro/intro.mp4", "sha256": "a" * 64},
                "logo": {"file": "logo/logo.png", "sha256": "b" * 64},
                "preferences": {"skip_intro": False, "skip_logo": False},
                "browser": {},
                "voices": {},
            },
        )
        with patch("studio.cli.doctor", return_value={"tools": {"ffmpeg": "ok", "ffprobe": "ok"}}), \
             patch.object(sys, "argv", ["studio.py", "setup", "--skip-logo"]), \
             redirect_stdout(io.StringIO()):
            cli.main()
        cfg_after = c.config()
        self.assertFalse(cfg_after["preferences"]["skip_intro"])
        self.assertTrue(cfg_after["preferences"]["skip_logo"])

        # Verify c.touch_session refreshes >7d stale browser & voice timestamps so onboarding stays green.
        stale = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        c.save(
            self.root / ".local/config.json",
            {
                "preferences": {"skip_intro": True, "skip_logo": True},
                "browser": {
                    "flow": {"observed_at": stale},
                    "vibes": {"observed_at": stale},
                    "google-ai-studio": {"observed_at": stale},
                },
                "voices": {"google-ai-studio": {"provider": "google-ai-studio", "observed_at": stale, "partial": True, "voices": []}},
            },
        )
        self.assertTrue(c.onboarding_errors())
        c.touch_session("flow", url="https://flow.google.com/")
        c.touch_session("vibes", url="https://vibes.ai/")
        c.touch_session("google-ai-studio", url="https://aistudio.google.com/generate-speech", voice_id="Riko")
        self.assertEqual([], c.onboarding_errors())
        refreshed = c.config()
        self.assertEqual([{"id": "Riko", "name": "Riko"}], refreshed["voices"]["google-ai-studio"]["voices"])

    def test_open_env_creates_opens_editor_and_login_defaults_to_both_chrome_accounts(self):
        import io
        import json
        import sys
        from contextlib import redirect_stdout
        from setup import onboard
        from studio import cli

        repo_example = Path(manage.__file__).resolve().parents[1] / ".env.example"
        example_lines = repo_example.read_text(encoding="utf-8").splitlines()
        top_block = "\n".join(example_lines[:6])
        self.assertIn("NVIDIA_API_KEY=", top_block)
        self.assertIn("TELEGRAM_BOT_TOKEN=", top_block)
        self.assertIn("TELEGRAM_ALLOWED_USERS=", top_block)

        fresh_root = self.root / "fresh-student"
        fresh_root.mkdir()
        (fresh_root / ".env.example").write_text(repo_example.read_text(encoding="utf-8"), encoding="utf-8")
        fake_ag = self.root / "Antigravity.exe"
        fake_ag.write_text("exe", encoding="utf-8")

        with patch.object(onboard, "ROOT", fresh_root), \
             patch.dict("os.environ", {"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_AGENTAPI_EXE": "", "LOCALAPPDATA": str(self.root)}, clear=False), \
             patch("setup.onboard._detect_env_editor_cmd", return_value=("antigravity", [str(fake_ag), "--reuse-window", "--goto", f"{fresh_root / '.env'}:2"])), \
             patch("setup.onboard.subprocess.Popen") as popen_mock, \
             redirect_stdout(io.StringIO()):
            env_res = onboard.open_env(launch_editor=True)
        self.assertTrue(env_res["created"])
        self.assertTrue(env_res["opened"])
        self.assertEqual("antigravity", env_res["opener"])
        self.assertEqual(["NVIDIA_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USERS"], env_res["missing_keys"])
        self.assertFalse(env_res["ready_for_install"])
        self.assertEqual([str(fake_ag), "--reuse-window", "--goto", f"{fresh_root / '.env'}:2"], popen_mock.call_args[0][0])

        # Fallback editor detection prefers Antigravity, Code/Cursor, or Windows Notepad.
        with patch.dict("os.environ", {"ANTIGRAVITY_AGENT": "", "ANTIGRAVITY_AGENTAPI_EXE": "", "TERM_PROGRAM": "", "CURSOR_TRACE_ID": "", "LOCALAPPDATA": ""}, clear=False), \
             patch("setup.onboard.shutil.which", side_effect=lambda name: "C:/Code/code.cmd" if name == "code" else None):
            opener_name, opener_cmd = onboard._detect_env_editor_cmd(fresh_root / ".env")
        self.assertEqual("code", opener_name)
        self.assertEqual(["C:/Code/code.cmd", "--reuse-window", "--goto", f"{fresh_root / '.env'}:2"], opener_cmd)

        # `studio.py login --detach` without `--count` automatically opens both Chrome accounts (count=2).
        buf_dual = io.StringIO()
        with patch("runtime.browser_session.launch_login_sessions", return_value={"opened": True, "visible": True, "count": 2}) as launch_mock, \
             patch.object(sys, "argv", ["studio.py", "login", "--detach"]), \
             redirect_stdout(buf_dual):
            cli.main()
        self.assertEqual(2, launch_mock.call_args.kwargs["count"])
        self.assertTrue(json.loads(buf_dual.getvalue())["opened"])

        # Single-profile flags still keep count=1 cleanly.
        with patch("runtime.browser_session.launch_login_sessions", return_value={"opened": True, "visible": True, "count": 1}) as launch_single, \
             patch.object(sys, "argv", ["studio.py", "login", "--chatgpt-only", "--detach"]), \
             redirect_stdout(io.StringIO()):
            cli.main()
        self.assertEqual(1, launch_single.call_args.kwargs["count"])

        # Removed Pavo / Upscaler commands are unavailable in CLI and production_tools, while Muse CLI is enabled.
        from runtime.production_tools import intercept
        for dead_cmd in ("pavo", "upscale"):
            self.assertIn("error", json.loads(intercept("terminal", {"command": f"python studio.py {dead_cmd} --project projects/story/plan.json"})))
        self.assertIn("muse", cli.parser().parse_args(["muse"]).command)
        with self.assertRaises(SystemExit):
            cli.parser().parse_args(["pavo"])
        with self.assertRaises(SystemExit):
            cli.parser().parse_args(["upscale"])

    def test_fresh_pc_onboarding_fallbacks_for_chromium_ffmpeg_git_bash_and_partial_clone(self):
        import subprocess
        from setup import onboard
        from runtime import windows_shell

        # 1. Fresh PC without stock Google Chrome falls back cleanly to Playwright Chromium for dual detached login.
        with patch("runtime.browser_session._find_installed_chrome", return_value=None), \
             patch("runtime.browser_session._find_playwright_chromium", return_value="C:/ms-playwright/chrome.exe"), \
             patch("runtime.browser_session._profile_chrome_pids", return_value=[]), \
             patch("runtime.browser_session.subprocess.Popen", side_effect=[MagicMock(), MagicMock()]) as popen, \
             patch("runtime.browser_session._wait_for_visible_profile_windows", return_value=True), \
             patch("runtime.browser_session._surface_profile_window"):
            res = browser_session.launch_login_sessions(count=2, detach=True)
        self.assertTrue(res["opened"])
        self.assertEqual(2, res["count"])
        self.assertEqual("C:/ms-playwright/chrome.exe", popen.call_args_list[0][0][0][0])

        # 2. Portable FFmpeg under .local/tools/ffmpeg/bin is discovered even without global PATH.
        ff_dir = self.root / ".local/tools/ffmpeg/bin"
        ff_dir.mkdir(parents=True, exist_ok=True)
        (ff_dir / "ffmpeg.exe").write_text("exe", encoding="utf-8")
        with patch.object(c, "_is_windows", return_value=True), \
             patch("studio.core.shutil.which", return_value=None), \
             patch.dict("os.environ", {"LOCALAPPDATA": ""}, clear=False):
            self.assertEqual(str(ff_dir / "ffmpeg.exe"), c.binary("ffmpeg"))

        # 3. Incomplete .local/runtime/hermes-agent clone from an interrupted download is wiped and re-cloned cleanly.
        pins_file = self.root / "versions.json"
        pins_file.write_text('{"hermes_repository":"https://example.invalid/hermes.git","hermes_commit":"abc123","playwright":"1.65.2"}', encoding="utf-8")
        (self.root / ".env.example").write_text("NVIDIA_API_KEY=\nTELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
        (self.root / ".env").write_text("NVIDIA_API_KEY=k\nTELEGRAM_BOT_TOKEN=t\n", encoding="utf-8")
        broken_source = self.root / ".local/runtime/hermes-agent"
        broken_source.mkdir(parents=True, exist_ok=True)
        (broken_source / "partial.tmp").write_text("half", encoding="utf-8")
        fake_venv_py = broken_source / ("venv/Scripts/python.exe" if onboard._is_windows() else "venv/bin/python")

        def _fake_subprocess_run(args, **_kw):
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                return subprocess.CompletedProcess(args, 128, "", "fatal: not a git repository")
            return subprocess.CompletedProcess(args, 0, "pip 25.0", "")

        def _fake_onboard_run(args, cwd=None, env=None):
            if args[:2] == ["git", "clone"]:
                broken_source.mkdir(parents=True, exist_ok=True)
                (broken_source / ".git").mkdir(exist_ok=True)
                (broken_source / "pyproject.toml").write_text("[project]\nname='hermes'\n", encoding="utf-8")
                fake_venv_py.parent.mkdir(parents=True, exist_ok=True)
                fake_venv_py.write_text("py", encoding="utf-8")

        with patch.object(onboard, "ROOT", self.root), \
             patch.object(onboard, "LOCAL", self.root / ".local"), \
             patch.object(onboard, "prerequisites", return_value={"python_supported": True, "git": True, "ffmpeg": True, "ffprobe": True}), \
             patch("runtime.bootstrap_tls.dependency_environment", return_value={}), \
             patch.object(onboard, "_has_chrome_installed", return_value=True), \
             patch.object(onboard, "create_desktop_shortcut", return_value=None), \
             patch.object(onboard.subprocess, "run", side_effect=_fake_subprocess_run), \
             patch.object(onboard, "run", side_effect=_fake_onboard_run) as run_mock:
            onboard.install()
        self.assertTrue((broken_source / "pyproject.toml").is_file())
        self.assertFalse((broken_source / "partial.tmp").exists())
        self.assertTrue(any(call.args[0][:2] == ["git", "clone"] for call in run_mock.call_args_list))

        # 4. macOS /usr/bin/git shim without Xcode CLT is reported as git=False.
        with patch.object(onboard.sys, "platform", "darwin"), \
             patch.object(onboard, "_which_tool", return_value="/usr/bin/git"), \
             patch.object(onboard.subprocess, "run", return_value=subprocess.CompletedProcess(["xcode-select", "-p"], 2)):
            self.assertFalse(onboard._working_git())

        # 5. PortableGit in .local/tools/git resolves cleanly on Windows when PATH lacks Git.
        pgit = self.root / ".local/tools/git"
        (pgit / "bin").mkdir(parents=True, exist_ok=True)
        (pgit / "usr/bin").mkdir(parents=True, exist_ok=True)
        (pgit / "cmd").mkdir(parents=True, exist_ok=True)
        (pgit / "bin/bash.exe").write_text("exe", encoding="utf-8")
        (pgit / "usr/bin/msys-2.0.dll").write_text("dll", encoding="utf-8")
        (pgit / "cmd/git.exe").write_text("exe", encoding="utf-8")
        with patch("runtime.windows_shell.shutil.which", return_value=None), \
             patch.dict("os.environ", {"ProgramFiles": "", "ProgramFiles(x86)": "", "LOCALAPPDATA": ""}, clear=False):
            self.assertEqual(str((pgit / "bin/bash.exe").resolve()), windows_shell.find_git_bash())

        # 6. PortableGit cmd/git.exe and bootstrap scripts resolve cleanly when PATH lacks system git.
        with patch.object(onboard, "LOCAL", self.root / ".local"), \
             patch.object(onboard, "_is_windows", return_value=True), \
             patch("setup.onboard.shutil.which", return_value=None), \
             patch.dict("os.environ", {"ProgramFiles": "", "ProgramFiles(x86)": "", "LOCALAPPDATA": ""}, clear=False):
            self.assertEqual(str(pgit / "cmd/git.exe"), onboard._find_git_exe())
            self.assertTrue(onboard._working_git())
        repo_dir = Path(__file__).resolve().parents[1]
        self.assertTrue((repo_dir / "bootstrap.ps1").is_file())
        self.assertTrue((repo_dir / "bootstrap.sh").is_file())


if __name__ == "__main__":
    unittest.main()
