"""Tests for cross-platform macOS (Darwin) + Windows compatibility across onboarding, gateway, Chrome, and shell scripts."""
import contextlib
import io
import os
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from runtime import browser_session, manage, production_tools
from setup import onboard
from studio import core as c

REPO_ROOT = Path(__file__).resolve().parents[1]


class MacOSCompatibilityTests(unittest.TestCase):
    def test_onboard_paths_packages_chrome_editor_and_desktop_command_on_darwin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = root / ".local"
            desktop = root / "Desktop"
            desktop.mkdir(parents=True)
            env_file = root / ".env"
            env_file.write_text("NVIDIA_API_KEY=\n", encoding="utf-8")

            with patch.object(onboard, "ROOT", root), \
                 patch.object(onboard, "LOCAL", local), \
                 patch.object(onboard, "_is_windows", return_value=False), \
                 patch.object(onboard.sys, "platform", "darwin"):
                _, venv_py, _ = onboard.paths()
                self.assertTrue(venv_py.as_posix().endswith(".local/runtime/hermes-agent/venv/bin/python"))

                pkgs = onboard.required_pip_packages("1.65.2", root / "hermes-agent")
                self.assertIn("playwright==1.65.2", pkgs)
                self.assertIn("python-telegram-bot[webhooks]==22.6", pkgs)
                self.assertFalse(any("pywin32" in p for p in pkgs))

                shortcut = onboard.create_desktop_shortcut(desktop)
                self.assertIsNotNone(shortcut)
                self.assertEqual("Start Hermes Agent.command", shortcut.name)
                raw = shortcut.read_bytes()
                self.assertNotIn(b"\r", raw)
                self.assertIn(b"exec ./start.sh", raw)

                # TextEdit `open -t` fallback when no IDE CLI exists on macOS
                with patch.dict("os.environ", {"ANTIGRAVITY_AGENT": "", "ANTIGRAVITY_AGENTAPI_EXE": "", "TERM_PROGRAM": "", "CURSOR_TRACE_ID": ""}, clear=False), \
                     patch("setup.onboard.shutil.which", side_effect=lambda n: "/usr/bin/open" if n == "open" else None), \
                     patch("pathlib.Path.is_file", return_value=False):
                    opener, cmd = onboard._detect_env_editor_cmd(env_file)
                self.assertEqual("textedit", opener)
                self.assertEqual(["/usr/bin/open", "-t", str(env_file)], cmd)

                # macOS Chrome bundle detection
                chrome_bin = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
                with patch("pathlib.Path.is_file", autospec=True, side_effect=lambda self_p: self_p == chrome_bin), \
                     patch("setup.onboard.shutil.which", return_value=None):
                    self.assertTrue(onboard._has_chrome_installed())

    def test_manage_profile_env_start_and_site_packages_on_darwin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = root / ".local"
            source = local / "runtime/hermes-agent"
            venv = source / "venv"
            site_pkg = venv / "lib/python3.12/site-packages"
            site_pkg.mkdir(parents=True)
            bin_py = venv / "bin/python"
            bin_py.parent.mkdir(parents=True)
            bin_py.write_text("#!/bin/sh\n", encoding="utf-8")
            home = local / "hermes-home"
            home.mkdir(parents=True)
            (root / ".env").write_text("NVIDIA_API_KEY=k\nTELEGRAM_BOT_TOKEN=1:abc\nTELEGRAM_ALLOWED_USERS=12345\n", encoding="utf-8")
            (home / ".env").write_text("NVIDIA_API_KEY=k\nTELEGRAM_BOT_TOKEN=1:abc\nTELEGRAM_ALLOWED_USERS=12345\n", encoding="utf-8")

            with patch.object(manage, "ROOT", root), \
                 patch.object(manage, "LOCAL", local), \
                 patch.object(manage, "_is_windows", return_value=False), \
                 patch.object(manage.sys, "platform", "darwin"):
                self.assertEqual(site_pkg, manage._venv_site_packages(venv))
                self.assertEqual(bin_py, manage._venv_python(venv, windowed=True))

                fake_env = {
                    "PATH": "/usr/bin:/bin",
                    "HOME": "/Users/student",
                    "TMPDIR": "/var/folders/tmp",
                    "USER": "student",
                    "LANG": "en_US.UTF-8",
                    "SECRET_UNUSED": "drop-me",
                }
                orig_environ = dict(os.environ)
                try:
                    with patch.dict("os.environ", fake_env, clear=True):
                        manage.profile_env()
                        self.assertEqual("/Users/student", os.environ.get("HOME"))
                        self.assertEqual("/var/folders/tmp", os.environ.get("TMPDIR"))
                        self.assertIsNone(os.environ.get("SECRET_UNUSED"))
                        self.assertIn(str(site_pkg), os.environ.get("PYTHONPATH", ""))
                finally:
                    os.environ.clear()
                    os.environ.update(orig_environ)

                fake_child = MagicMock(pid=4321)
                fake_child.poll.return_value = None
                with patch.object(manage, "profile_env", return_value=(source, venv, home)), \
                     patch.object(manage, "live_process", return_value=None), \
                     patch.object(manage.importlib.util, "find_spec", return_value=object()), \
                     patch.object(manage, "health", return_value={"gateway_alive": True, "telegram": "connected", "playwright_ready": True}), \
                     patch.object(manage.subprocess, "Popen", return_value=fake_child) as popen_mock, \
                     contextlib.redirect_stdout(io.StringIO()):
                    manage.start()
                popen_args, popen_kw = popen_mock.call_args
                self.assertEqual(str(bin_py), popen_args[0][0])
                self.assertTrue(popen_args[0][1].replace("\\", "/").endswith("runtime/gateway_runtime.py"))
                self.assertTrue(popen_kw.get("start_new_session"))
                self.assertNotIn("creationflags", popen_kw)

    def test_browser_session_darwin_chrome_matching_and_graceful_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "Horror Studio/.local/chrome-profile"
            resolved = profile.resolve()
            self.assertTrue(
                browser_session._cmdline_matches_profile(
                    ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", f"--user-data-dir={resolved}", "--new-window"],
                    profile,
                )
            )
            self.assertFalse(
                browser_session._cmdline_matches_profile(
                    ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", f"--user-data-dir={resolved}-2"],
                    profile,
                )
            )

            with patch.object(browser_session, "_is_windows", return_value=False), \
                 patch.object(browser_session.sys, "platform", "darwin"):
                mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
                with patch("pathlib.Path.is_file", autospec=True, side_effect=lambda self_p: self_p == mac_chrome):
                    self.assertEqual(str(mac_chrome), browser_session._find_installed_chrome())

                fake_proc = MagicMock()
                pids_seq = [[901], []]
                with patch.object(browser_session, "_profile_chrome_pids", side_effect=lambda _p: pids_seq.pop(0) if pids_seq else []), \
                     patch.object(browser_session, "_recover_cdp_from_processes", return_value=(0, None)), \
                     patch.object(browser_session, "_profile_chrome_processes", return_value=[{"pid": 901, "is_main": True}]), \
                     patch("psutil.Process", return_value=fake_proc):
                    closed = browser_session._close_profile_windows(profile, timeout=1.0)
                self.assertTrue(closed)
                fake_proc.terminate.assert_called_once()

    def test_core_binary_homebrew_fallback_and_shell_scripts_lf_syntax(self):
        with patch.object(c, "_is_windows", return_value=False), \
             patch.dict("os.environ", {"PATH": "/usr/bin"}, clear=False), \
             patch("studio.core.shutil.which", side_effect=lambda name, path=None: "/opt/homebrew/bin/ffmpeg" if (name == "ffmpeg" and path and "/opt/homebrew/bin" in path) else None):
            self.assertEqual("/opt/homebrew/bin/ffmpeg", c.binary("ffmpeg"))

        scripts = ["onboard.sh", "bootstrap.sh", "start.sh", "stop.sh", "quiet-telegram.sh"]
        for name in scripts:
            p = REPO_ROOT / name
            self.assertTrue(p.is_file(), f"Missing {name}")
            raw = p.read_bytes()
            self.assertNotIn(b"\r", raw, f"{name} must use LF line endings for macOS")

        bash_exe = "/bin/bash" if os.name != "nt" else None
        if os.name == "nt":
            try:
                from runtime.windows_shell import find_git_bash
                bash_exe = find_git_bash()
            except Exception:
                bash_exe = None
        if bash_exe:
            proc = subprocess.run([bash_exe, "-n", *[str(REPO_ROOT / s) for s in scripts]], capture_output=True, text=True)
            self.assertEqual(0, proc.returncode, proc.stderr)

    def test_playwright_shortcuts_use_control_or_meta_and_posix_tree_kill(self):
        for rel in ("runtime/chatgpt_runner.py", "runtime/flow_agent_runner.py", "runtime/ui_actions.py"):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("ControlOrMeta+A", src, rel)
            self.assertNotIn('"Control+A"', src, rel)
        tts_src = (REPO_ROOT / "runtime/tts_runner.py").read_text(encoding="utf-8")
        self.assertIn("ControlOrMeta+Enter", tts_src)
        self.assertNotIn('"Control+Enter"', tts_src)

        fake_proc = MagicMock(pid=777)
        with patch.object(production_tools.sys, "platform", "darwin"), \
             patch.object(production_tools.os, "killpg", create=True) as killpg_mock:
            production_tools._terminate_process_tree(fake_proc)
        killpg_mock.assert_called_once_with(777, getattr(signal, "SIGKILL", signal.SIGTERM))
        fake_proc.kill.assert_called_once()


if __name__ == "__main__":
    unittest.main()
