"""Persistent Playwright browser profile launcher and login session helper."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request

from studio import core as c
from runtime import ui_selectors as selectors
from runtime.settings import credentials


def default_profile_dir() -> Path:
    """Return this clone's isolated persistent Chrome profile directory."""
    return c.LOCAL / "chrome-profile"


def default_secondary_profile_dir() -> Path:
    """Return the optional secondary persistent Chrome profile directory for dual-account Vibes."""
    return c.LOCAL / "chrome-profile-2"


def detect_secondary_profile(primary: Path | str | None = None) -> Path | None:
    """Return initialized secondary Chrome profile path if present and distinct from primary."""
    primary_resolved = Path(primary or default_profile_dir()).expanduser().resolve()
    cand = default_secondary_profile_dir().expanduser().resolve()
    if cand == primary_resolved or not cand.is_dir():
        return None
    if (cand / "Default").is_dir() or (cand / "Local State").is_file():
        return cand
    return None


def detect_extra_profiles(primary: Path | str | None = None) -> list[Path]:
    """Return all initialized extra Chrome profiles (chrome-profile-2, chrome-profile-3, ...) in numeric order."""
    primary_resolved = Path(primary or default_profile_dir()).expanduser().resolve()
    parent = primary_resolved.parent
    if not parent.is_dir():
        return []
    found: list[tuple[int, Path]] = []
    for child in parent.iterdir():
        m = re.fullmatch(r"chrome-profile-(\d+)", child.name, re.I)
        if not m or not child.is_dir():
            continue
        cand = child.resolve()
        if cand == primary_resolved:
            continue
        if (cand / "Default").is_dir() or (cand / "Local State").is_file():
            found.append((int(m.group(1)), cand))
    found.sort(key=lambda pair: pair[0])
    return [p for _, p in found]


def default_download_dir() -> Path:
    """Return the configured browser download folder or an isolated local folder."""
    configured = os.environ.get("HERMES_FLOW_DOWNLOAD_DIR") or credentials().get("HERMES_FLOW_DOWNLOAD_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return (c.LOCAL / "downloads").resolve()


def _profile_in_use_error(error: Exception) -> bool:
    return bool(re.search(r"profile.*in use|ProcessSingleton|Opening in existing browser session", str(error), re.I))


def _missing_browser_error(error: Exception) -> bool:
    return bool(re.search(r"distribution.*not found|Executable doesn't exist|not found|Failed to launch", str(error), re.I))


def launch_profile(
    playwright,
    profile_dir: Path | str | None = None,
    *,
    headless: bool = False,
    download_dir: Path | str | None = None,
    channel: str | None = "chrome",
    install_on_missing: bool = True,
):
    """Launch a persistent Chromium/Chrome context without touching user profiles or lock files."""
    profile = Path(profile_dir or default_profile_dir()).expanduser().resolve()
    profile.mkdir(parents=True, exist_ok=True)
    downloads = Path(download_dir or default_download_dir()).expanduser().resolve()
    downloads.mkdir(parents=True, exist_ok=True)
    options = {
        "headless": headless,
        "accept_downloads": True,
        "downloads_path": str(downloads),
        "ignore_default_args": ["--enable-automation"],
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    try:
        kwargs = {**options, **({"channel": channel} if channel else {})}
        return playwright.chromium.launch_persistent_context(str(profile), **kwargs)
    except Exception as error:
        if _profile_in_use_error(error):
            raise RuntimeError(
                f"Chrome is already using the automation profile {profile}. "
                "Close only that profile's windows, then resume the same project. "
                "Your ordinary Chrome profile does not need to be closed."
            ) from None
        if not _missing_browser_error(error):
            raise
        if channel:
            try:
                return playwright.chromium.launch_persistent_context(str(profile), **options)
            except Exception as fallback_error:
                if _profile_in_use_error(fallback_error):
                    raise RuntimeError(
                        f"Chrome is already using the automation profile {profile}. "
                        "Close only that profile's windows, then resume the same project."
                    ) from None
                if not install_on_missing or not _missing_browser_error(fallback_error):
                    raise
        elif not install_on_missing:
            raise
        result = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=False)
        if result.returncode != 0:
            raise RuntimeError("Playwright Chromium installation failed.") from None
        return playwright.chromium.launch_persistent_context(str(profile), **options)


def _cdp_state_path(profile: Path) -> Path:
    return profile / ".cdp.json"


def _cdp_is_alive(port: int) -> bool:
    if not port or port <= 0:
        return False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


_PORT_LOCK = threading.Lock()
_CHROME_LAUNCH_LOCK = threading.Lock()
_PROFILE_LAUNCH_LOCKS: dict[str, threading.Lock] = {}


def _profile_launch_lock(profile: Path) -> threading.Lock:
    """Return a per-profile mutex so distinct Chrome profiles launch concurrently without blocking each other."""
    try:
        key = str(profile.resolve()).casefold()
    except Exception:
        key = str(profile).casefold()
    with _CHROME_LAUNCH_LOCK:
        lock = _PROFILE_LAUNCH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROFILE_LAUNCH_LOCKS[key] = lock
        return lock


def _free_local_port() -> int:
    with _PORT_LOCK:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])


def _configure_download_preference(profile: Path, downloads: Path) -> None:
    """Point stock Chrome default downloads directory to downloads and repair off-screen placement."""
    pref_file = profile / "Default" / "Preferences"
    try:
        pref_file.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(pref_file.read_text(encoding="utf-8")) if pref_file.exists() else {}
        if not isinstance(data, dict):
            data = {}
        dl_section = data.setdefault("download", {})
        if isinstance(dl_section, dict):
            dl_section["default_directory"] = str(downloads)
            dl_section["prompt_for_download"] = False
        save_section = data.setdefault("savefile", {})
        if isinstance(save_section, dict):
            save_section["default_directory"] = str(downloads)
        browser_sec = data.get("browser")
        if isinstance(browser_sec, dict) and isinstance(browser_sec.get("window_placement"), dict):
            wp = browser_sec["window_placement"]
            try:
                left = int(wp.get("left", 40))
                top = int(wp.get("top", 40))
                right = int(wp.get("right", 1320))
                bottom = int(wp.get("bottom", 820))
            except (TypeError, ValueError):
                left, top, right, bottom = -1000, -1000, 0, 0
            if left < -100 or top < -100 or right <= left + 200 or bottom <= top + 200:
                wp["left"] = 40
                wp["top"] = 40
                wp["right"] = 1320
                wp["bottom"] = 820
                wp["maximized"] = False
        pref_file.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def _cmdline_matches_profile(raw_cmdline, profile: Path) -> bool:
    """Return True when raw_cmdline specifies --user-data-dir targeting profile (exact or symlink-resolved)."""
    targets = {str(profile.resolve()).casefold(), str(profile.expanduser().absolute()).casefold()}
    args = [str(a) for a in (raw_cmdline or [])]
    for idx, arg in enumerate(args):
        low = arg.casefold()
        for tgt in targets:
            if low in (f"--user-data-dir={tgt}", f'--user-data-dir="{tgt}"'):
                return True
        if low == "--user-data-dir" and idx + 1 < len(args):
            if args[idx + 1].strip('"').casefold() in targets:
                return True
    joined = " ".join(args)
    return any(
        re.search(rf'--user-data-dir=(?:"{re.escape(tgt)}"|{re.escape(tgt)})(?=\s|$)', joined, re.I)
        for tgt in targets
    )


def _profile_chrome_processes(profile: Path) -> list[dict]:
    """Return running Chrome processes for this exact profile with browser/debug-port metadata."""
    try:
        import psutil
    except ImportError:
        return []
    port_pat = re.compile(r"--remote-debugging-port=(\d+)", re.I)
    items: list[dict] = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").casefold()
            if "chrome" not in name and "chromium" not in name:
                continue
            raw_cmdline = proc.info.get("cmdline") or []
            if not _cmdline_matches_profile(raw_cmdline, profile):
                continue
            cmdline = " ".join(raw_cmdline)
            pm = port_pat.search(cmdline)
            items.append(
                {
                    "pid": int(proc.info["pid"]),
                    "cmdline": cmdline,
                    "is_main": "--type=" not in cmdline.casefold(),
                    "debug_port": int(pm.group(1)) if pm else None,
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
            continue
    return items


def _recover_cdp_from_processes(profile: Path) -> tuple[int, int | None]:
    """Recover an already-alive automation Chrome CDP port for profile even if .cdp.json was removed."""
    for item in _profile_chrome_processes(profile):
        port = item.get("debug_port")
        if port and item.get("is_main") and _cdp_is_alive(int(port)):
            return int(port), int(item["pid"])
    return 0, None


def _cleanup_orphan_chrome_helpers(profile: Path | None, wait_seconds: float = 4.0) -> None:
    """Wait briefly for shutting-down Chrome processes, then clean orphan helper/crashpad PIDs when no browser remains."""
    if profile is None:
        return
    try:
        import psutil
    except ImportError:
        return
    deadline = time.monotonic() + max(0.3, float(wait_seconds))
    orphan_since: float | None = None
    while time.monotonic() < deadline:
        live_pids = _profile_chrome_pids(profile)
        if not live_pids:
            return
        procs = [row for row in _profile_chrome_processes(profile) if row["pid"] in live_pids]
        if procs and any(row["is_main"] for row in procs):
            orphan_since = None
            time.sleep(0.2)
            continue
        if not procs:
            # _profile_chrome_pids was mocked or returned PIDs outside _profile_chrome_processes
            time.sleep(0.2)
            continue
        if orphan_since is None:
            orphan_since = time.monotonic()
        if time.monotonic() - orphan_since >= 0.6:
            for row in procs:
                try:
                    psutil.Process(row["pid"]).terminate()
                except Exception:
                    pass
            time.sleep(0.25)
            continue
        time.sleep(0.2)


def _close_cdp_port(port: int) -> bool:
    """Ask a CDP-managed Chrome instance to close cleanly over Browser.close without relying on Desktop HWNDs."""
    if not _cdp_is_alive(port):
        return False
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            if ctx.pages:
                ctx.new_cdp_session(ctx.pages[0]).send("Browser.close")
                return True
    except Exception:
        return False
    return False


def _close_cdp_browser(context, cdp_file: Path, pid: int | None, profile: Path | None = None) -> None:
    """Close CDP-managed Chrome cleanly on stage completion and wait for all profile processes to release locks."""
    closed = False
    try:
        pages = list(context.pages)
        if pages:
            session = context.new_cdp_session(pages[0])
            session.send("Browser.close")
            closed = True
    except Exception:
        pass
    if pid or profile is not None:
        deadline = time.monotonic() + (8.0 if closed else 2.5)
        while time.monotonic() < deadline:
            try:
                import psutil

                pid_alive = psutil.pid_exists(pid) if pid else False
            except Exception:
                pid_alive = False
            prof_alive = bool(_profile_chrome_pids(profile)) if profile is not None else False
            if not pid_alive and not prof_alive:
                break
            time.sleep(0.15)
        try:
            import psutil

            if pid and psutil.pid_exists(pid):
                proc = psutil.Process(pid)
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        except Exception:
            pass
    _cleanup_orphan_chrome_helpers(profile, wait_seconds=2.5)
    if profile is not None:
        leftover = _profile_chrome_pids(profile)
        if leftover:
            try:
                import psutil

                for lpid in leftover:
                    try:
                        p = psutil.Process(lpid)
                        p.terminate()
                        p.wait(timeout=1.5)
                    except Exception:
                        pass
            except Exception:
                pass
    try:
        cdp_file.unlink(missing_ok=True)
    except Exception:
        pass


def select_page(context, host_hints: tuple[str, ...] = ()):
    """Reuse an open tab matching host_hints when reconnecting after a kept-open failure."""
    pages = list(getattr(context, "pages", []) or [])
    for page in pages:
        url = str(getattr(page, "url", "") or "").casefold()
        if host_hints and any(h.casefold() in url for h in host_hints):
            return page
    return pages[0] if pages else context.new_page()


def current_desktop_name() -> str | None:
    """Return active Windows thread desktop name (e.g. 'Default' or 'exebox-...'), or None on non-Windows."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        if not hdesk:
            return None
        buf = ctypes.create_unicode_buffer(256)
        needed = wt.DWORD()
        if user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return buf.value
    except Exception:
        return None
    return None


def _windows_visible_popen_kwargs(*, new_group: bool = False) -> dict:
    """Return Popen kwargs ensuring stock Chrome starts visible even from CREATE_NO_WINDOW parents."""
    if os.name != "nt":
        return {"start_new_session": True} if new_group else {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 1  # SW_SHOWNORMAL
    desktop = current_desktop_name()
    if desktop and desktop.casefold() == "default":
        si.lpDesktop = "WinSta0\\Default"
    kwargs: dict = {"startupinfo": si}
    if new_group:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    return kwargs


def _enum_profile_chrome_windows(profile: Path) -> list[int]:
    """Return top-level visible or minimized Chrome window handles on the interactive Default desktop."""
    if os.name != "nt":
        return []
    pids = set(_profile_chrome_pids(profile))
    if not pids:
        return []
    try:
        import ctypes

        user32 = ctypes.windll.user32
        hwnds: list[int] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _enum_cb(hwnd, _lparam):
            wpid = ctypes.c_uint32()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            if wpid.value not in pids:
                return True
            if not (user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd)):
                return True
            if user32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            cls_buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls_buf, 64)
            if not cls_buf.value.startswith("Chrome_WidgetWin"):
                return True
            hwnds.append(int(hwnd))
            return True

        cb = WNDENUMPROC(_enum_cb)
        hdesk = user32.OpenDesktopW("Default", 0, False, 0x0041)  # DESKTOP_READOBJECTS | DESKTOP_ENUMERATE
        if hdesk:
            try:
                user32.EnumDesktopWindows(hdesk, cb, 0)
            finally:
                user32.CloseDesktop(hdesk)
        else:
            user32.EnumWindows(cb, 0)
        return hwnds
    except Exception:
        return []


def _is_windows() -> bool:
    return os.name == "nt"


def _close_profile_windows(profile: Path, timeout: float = 8.0) -> bool:
    """Politely ask Chrome windows for profile to close (WM_CLOSE, CDP, or SIGTERM) so cookies flush cleanly."""
    if not _profile_chrome_pids(profile):
        return True
    if not _is_windows():
        rec_port, _ = _recover_cdp_from_processes(profile)
        if rec_port:
            _close_cdp_port(rec_port)
        try:
            import psutil

            rows = _profile_chrome_processes(profile)
            main_pids = [row["pid"] for row in rows if row.get("is_main")] or _profile_chrome_pids(profile)
            for pid in main_pids:
                try:
                    psutil.Process(pid).terminate()
                except Exception:
                    pass
            deadline = time.monotonic() + max(0.5, float(timeout))
            while time.monotonic() < deadline and _profile_chrome_pids(profile):
                time.sleep(0.2)
        except Exception:
            pass
        _cleanup_orphan_chrome_helpers(profile, wait_seconds=1.5)
        return not _profile_chrome_pids(profile)
    try:
        import ctypes

        user32 = ctypes.windll.user32
        sent: set[int] = set()
        cdp_sent = False
        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline:
            if not _profile_chrome_pids(profile):
                return True
            hwnds = _enum_profile_chrome_windows(profile)
            for hwnd in hwnds:
                if hwnd not in sent:
                    user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
                    sent.add(hwnd)
            if not hwnds and not cdp_sent:
                cdp_sent = True
                rec_port, _ = _recover_cdp_from_processes(profile)
                if rec_port:
                    _close_cdp_port(rec_port)
            time.sleep(0.25)
    except Exception:
        return not _profile_chrome_pids(profile)
    _cleanup_orphan_chrome_helpers(profile, wait_seconds=1.5)
    return not _profile_chrome_pids(profile)


def _surface_profile_window(profile: Path, context=None, *, wait_seconds: float = 0.0) -> int:
    """Restore and surface any automation Chrome window belonging to profile on desktop."""
    if context is not None:
        try:
            pages = list(getattr(context, "pages", []) or [])
            if pages:
                pages[-1].bring_to_front()
        except Exception:
            pass
    hwnds = _enum_profile_chrome_windows(profile)
    if not hwnds and wait_seconds > 0 and _is_windows() and _profile_chrome_pids(profile):
        deadline = time.monotonic() + float(wait_seconds)
        while time.monotonic() < deadline and not hwnds:
            time.sleep(0.15)
            hwnds = _enum_profile_chrome_windows(profile)
    if not hwnds or not _is_windows():
        if sys.platform == "darwin" and not _is_windows():
            main_pids = [row["pid"] for row in _profile_chrome_processes(profile) if row.get("is_main")]
            for pid in main_pids:
                try:
                    subprocess.run(
                        [
                            "osascript",
                            "-e",
                            f'tell application "System Events" to set frontmost of first process whose unix id is {int(pid)} to true',
                        ],
                        capture_output=True,
                        check=False,
                        timeout=2,
                    )
                    return 1
                except Exception:
                    pass
        return 0
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        try:
            user32.AllowSetForegroundWindow(-1)
        except Exception:
            pass
        for hwnd in hwnds:
            user32.ShowWindow(hwnd, 9 if user32.IsIconic(hwnd) else 5)
            rect = wt.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                if rect.right <= 40 or rect.bottom <= 40 or rect.left < -500:
                    user32.SetWindowPos(hwnd, 0, 40, 40, 1280, 760, 0x0044)
            try:
                user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0043)  # HWND_TOPMOST | NOMOVE | NOSIZE | SHOWWINDOW
                user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0043)  # HWND_NOTOPMOST
            except Exception:
                pass
            user32.BringWindowToTop(hwnd)
            try:
                user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
            try:
                user32.SwitchToThisWindow(hwnd, True)
            except Exception:
                pass
        return len(hwnds)
    except Exception:
        return 0


@contextmanager
def open_session(
    profile_dir: Path | str | None = None,
    *,
    headless: bool = False,
    download_dir: Path | str | None = None,
    keep_open_on_error: bool | None = None,
):
    """Context manager yielding (context, download_dir); keeps interactive Chrome tabs open on failure."""
    from playwright.sync_api import sync_playwright

    profile = Path(profile_dir or default_profile_dir()).expanduser().resolve()
    profile.mkdir(parents=True, exist_ok=True)
    downloads = Path(download_dir or default_download_dir()).expanduser().resolve()
    downloads.mkdir(parents=True, exist_ok=True)
    keep_open = (not headless) if keep_open_on_error is None else bool(keep_open_on_error)
    chrome_exe = _find_installed_chrome() if (not headless or keep_open) else None

    if chrome_exe:
        cdp_file = _cdp_state_path(profile)
        port = 0
        pid: int | None = None
        with _profile_launch_lock(profile):
            if cdp_file.exists():
                try:
                    saved = json.loads(cdp_file.read_text(encoding="utf-8"))
                    saved_port = int(saved.get("port") or 0)
                    alive = _cdp_is_alive(saved_port)
                    if not alive and saved_port > 0:
                        time.sleep(0.25)
                        alive = _cdp_is_alive(saved_port)
                    if alive:
                        port = saved_port
                        pid = saved.get("pid")
                except Exception:
                    pass
                if not port:
                    cdp_file.unlink(missing_ok=True)

            if not port and _profile_chrome_pids(profile):
                rec_port, rec_pid = _recover_cdp_from_processes(profile)
                if rec_port:
                    port = rec_port
                    pid = rec_pid
                    try:
                        cdp_file.write_text(json.dumps({"port": port, "pid": pid}), encoding="utf-8")
                    except Exception:
                        pass
                else:
                    _cleanup_orphan_chrome_helpers(profile, wait_seconds=5.0)
                    if _profile_chrome_pids(profile):
                        rec_port, rec_pid = _recover_cdp_from_processes(profile)
                        if rec_port:
                            port = rec_port
                            pid = rec_pid
                        else:
                            raise RuntimeError(
                                f"Chrome is already using the automation profile {profile}. "
                                "Close only that profile's windows, then resume the same project. "
                                "Your ordinary Chrome profile does not need to be closed."
                            )

            if port and not headless and os.name == "nt":
                desk = current_desktop_name()
                if desk and desk.casefold() == "default" and _profile_chrome_pids(profile):
                    if not _enum_profile_chrome_windows(profile):
                        _close_cdp_port(port)
                        _close_profile_windows(profile, timeout=4.0)
                        cdp_file.unlink(missing_ok=True)
                        port = 0
                        pid = None

            if not port:
                _configure_download_preference(profile, downloads)
                port = _free_local_port()
                cmd = [
                    chrome_exe,
                    f"--user-data-dir={profile}",
                    f"--remote-debugging-port={port}",
                    "--no-first-run",
                    "--no-default-browser-check",
                ]
                if headless:
                    cmd.append("--headless=new")
                else:
                    cmd.append("--new-window")
                cmd.append("about:blank")
                popen_kwargs = (
                    _windows_visible_popen_kwargs(new_group=True)
                    if not headless
                    else (
                        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                        if os.name == "nt"
                        else {"start_new_session": True}
                    )
                )
                proc = subprocess.Popen(cmd, **popen_kwargs)
                pid = proc.pid
                cdp_file.write_text(json.dumps({"port": port, "pid": pid}), encoding="utf-8")
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    if _cdp_is_alive(port):
                        break
                    if proc.poll() is not None:
                        cdp_file.unlink(missing_ok=True)
                        break
                    time.sleep(0.2)
                if not _cdp_is_alive(port):
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    cdp_file.unlink(missing_ok=True)
                    port = 0

        if port:
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                context = browser.contexts[0] if browser.contexts else browser.new_context(accept_downloads=True)
                if not headless:
                    _surface_profile_window(profile, context, wait_seconds=2.5)
                succeeded = False
                try:
                    yield context, downloads
                    succeeded = True
                except BaseException:
                    if not keep_open:
                        _close_cdp_browser(context, cdp_file, pid, profile=profile)
                    else:
                        urls = []
                        try:
                            urls = [p.url for p in context.pages if getattr(p, "url", None)]
                        except Exception:
                            pass
                        print(
                            f"Keeping automation browser tab open after failure ({urls[-1] if urls else 'about:blank'}).",
                            file=sys.stderr,
                            flush=True,
                        )
                    raise
                finally:
                    if succeeded:
                        _close_cdp_browser(context, cdp_file, pid, profile=profile)
            return

    with sync_playwright() as pw:
        context = launch_profile(pw, profile_dir, headless=headless, download_dir=downloads)
        if not headless:
            _surface_profile_window(profile, context)
        succeeded = False
        try:
            yield context, downloads
            succeeded = True
        finally:
            if succeeded or not keep_open:
                context.close()


def notify_owner_login(message: str) -> bool:
    """Send one best-effort Telegram alert to the bound owner when interactive browser action is needed."""
    try:
        secrets = credentials()
        owner = secrets.get("TELEGRAM_ALLOWED_USERS", "")
        token = secrets.get("TELEGRAM_BOT_TOKEN", "")
        if not (owner.isdigit() and token):
            return False
        from runtime.telegram_api import Telegram

        Telegram(token).call("sendMessage", {"chat_id": owner, "text": message})
        return True
    except Exception:
        return False


def _find_installed_chrome() -> str | None:
    """Locate the user's normal installed Google Chrome binary for interactive login."""
    candidates: list[str | Path | None] = []
    if _is_windows():
        for root in (
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ):
            if root:
                candidates.append(Path(root) / "Google/Chrome/Application/chrome.exe")
        candidates.extend([shutil.which("chrome"), shutil.which("chrome.exe")])
    elif sys.platform == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            shutil.which("google-chrome"),
        ])
    else:
        candidates.extend([shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser")])

    for candidate in candidates:
        if not candidate:
            continue
        exe = Path(candidate)
        if exe.is_file():
            return str(exe)
    return None


def _find_playwright_chromium(*, auto_install: bool = False) -> str | None:
    """Locate Playwright's bundled Chromium executable (optionally installing it automatically when missing)."""
    def _probe() -> str | None:
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                exe = getattr(pw.chromium, "executable_path", None)
                if exe and Path(exe).is_file():
                    return str(Path(exe))
        except Exception:
            return None
        return None

    found = _probe()
    if found or not auto_install:
        return found
    result = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=False)
    if result.returncode != 0:
        return None
    return _probe()


def _profile_chrome_pids(profile: Path) -> list[int]:
    """Return running Chrome PIDs whose command line targets this exact automation profile."""
    try:
        import psutil
    except ImportError:
        return []
    pids: list[int] = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").casefold()
            if "chrome" not in name and "chromium" not in name:
                continue
            raw_cmdline = proc.info.get("cmdline") or []
            if _cmdline_matches_profile(raw_cmdline, profile):
                pids.append(int(proc.info["pid"]))
        except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
            continue
    return pids


def login_targets(
    urls: list[str] | None = None,
    *,
    count: int = 1,
    profile_dir: Path | str | None = None,
    vibes_only: bool = False,
    muse_only: bool = False,
    chatgpt_only: bool = False,
) -> list[dict]:
    """Build primary (and optional 2nd Vibes/Muse) login profile specs without duplicating config logic."""
    if count not in (1, 2):
        raise ValueError("Chrome login count must be 1 or 2.")
    primary = Path(profile_dir or default_profile_dir()).expanduser().resolve()
    primary_is_secondary = primary != default_profile_dir().expanduser().resolve()
    use_vibes_only = bool(vibes_only or (primary_is_secondary and not muse_only and not chatgpt_only))
    if urls:
        primary_urls = list(urls)
    elif chatgpt_only:
        primary_urls = [selectors.CHATGPT_URL]
    elif muse_only:
        primary_urls = [selectors.MUSE_URL]
    elif use_vibes_only:
        primary_urls = [selectors.VIBES_URL]
    else:
        primary_urls = [selectors.CHATGPT_URL, selectors.FLOW_URL, selectors.VIBES_URL, selectors.AI_STUDIO_SPEECH_URL]
    specs = [
        {
            "role": "secondary" if primary_is_secondary else "primary",
            "profile": primary,
            "urls": primary_urls,
            "is_secondary": primary_is_secondary,
            "vibes_only": use_vibes_only,
            "muse_only": bool(muse_only),
            "chatgpt_only": bool(chatgpt_only),
            "window_pos": "40,40",
        }
    ]
    if count == 2 and not primary_is_secondary and not chatgpt_only and (muse_only or not vibes_only):
        secondary = default_secondary_profile_dir().expanduser().resolve()
        if urls:
            secondary_urls = list(urls)
        elif muse_only:
            secondary_urls = [selectors.MUSE_URL]
        else:
            secondary_urls = [selectors.VIBES_URL]
        specs.append(
            {
                "role": "secondary",
                "profile": secondary,
                "urls": secondary_urls,
                "is_secondary": True,
                "vibes_only": not bool(urls) and not bool(muse_only),
                "muse_only": bool(muse_only),
                "window_pos": "180,90",
            }
        )
    return specs


def _wait_for_visible_profile_windows(specs: list[dict], procs: list, timeout: float = 6.0) -> bool:
    """Confirm every spawned login Chrome process remained alive and surfaced a desktop window."""
    if os.name != "nt":
        return all(proc.poll() is None for proc in procs)
    deadline = time.monotonic() + max(0.5, float(timeout))
    while time.monotonic() < deadline:
        if any(proc.poll() is not None for proc in procs):
            return False
        if all(_enum_profile_chrome_windows(spec["profile"]) for spec in specs):
            return True
        time.sleep(0.2)
    return all(_enum_profile_chrome_windows(spec["profile"]) for spec in specs)


def launch_login_sessions(
    urls: list[str] | None = None,
    *,
    count: int = 1,
    profile_dir: Path | str | None = None,
    vibes_only: bool = False,
    muse_only: bool = False,
    chatgpt_only: bool = False,
    detach: bool = False,
) -> dict:
    """Open 1 or 2 visible stock Chrome profiles simultaneously (blocking or detached)."""
    specs = login_targets(
        urls,
        count=count,
        profile_dir=profile_dir,
        vibes_only=vibes_only,
        muse_only=muse_only,
        chatgpt_only=chatgpt_only,
    )
    for spec in specs:
        spec["profile"].mkdir(parents=True, exist_ok=True)
        if _profile_chrome_pids(spec["profile"]):
            raise RuntimeError(
                f"Chrome is already using the automation profile {spec['profile']}. "
                "Close only that profile's windows, then rerun login."
            )

    chrome_exe = _find_installed_chrome() or _find_playwright_chromium(auto_install=True)
    if (len(specs) > 1 or detach) and not chrome_exe:
        raise RuntimeError(
            "Google Chrome or Playwright Chromium is required for multi-window or detached login, "
            "and automatic Chromium download did not finish cleanly."
        )

    if chrome_exe:
        popen_kwargs = _windows_visible_popen_kwargs(new_group=bool(detach))
        if detach and os.name == "nt":
            popen_kwargs["creationflags"] = popen_kwargs.get("creationflags", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        procs = []
        for spec in specs:
            cmd = [
                chrome_exe,
                f"--user-data-dir={spec['profile']}",
                "--new-window",
                f"--window-position={spec['window_pos']}",
                "--no-first-run",
                "--no-default-browser-check",
                *spec["urls"],
            ]
            procs.append(subprocess.Popen(cmd, **popen_kwargs))
        if len(specs) == 2 and specs[0].get("muse_only"):
            instructions = f"Sign in to Muse.ai ({selectors.MUSE_URL}) in both Browser 1 and Browser 2."
        elif len(specs) == 2:
            instructions = (
                "Sign in to ChatGPT (chatgpt.com), Google Flow, Vibes, and Google AI Studio (or ElevenLabs) in Browser 1, "
                "and your 2nd Vibes account in Browser 2."
            )
        elif specs[0].get("muse_only"):
            instructions = f"Sign in to Muse.ai at {selectors.MUSE_URL}."
        elif specs[0]["vibes_only"]:
            instructions = "Sign in to your secondary Google/Vibes account at https://vibes.ai/."
        elif specs[0].get("chatgpt_only"):
            instructions = "Sign in to ChatGPT at https://chatgpt.com/ inside .local/chrome-profile."
        else:
            instructions = "Sign in to ChatGPT (chatgpt.com), Google Flow, Vibes, and Google AI Studio (or ElevenLabs)."

        if detach:
            visible = _wait_for_visible_profile_windows(specs, procs, timeout=6.0)
            if not visible:
                for spec in specs:
                    _close_profile_windows(spec["profile"], timeout=3.0)
                return {
                    "opened": False,
                    "visible": False,
                    "detached": True,
                    "saved": False,
                    "count": len(specs),
                    "profiles": [{"role": s["role"], "profile": str(s["profile"]), "urls": s["urls"]} for s in specs],
                    "browser": chrome_exe,
                    "message": "Agent shell hid or terminated Chrome window; run studio.py login from your own terminal instead.",
                }
            for spec in specs:
                _surface_profile_window(spec["profile"])
            print(
                f"Opened {len(specs)} visible Chrome browser(s).\n{instructions}\n"
                "Once signed into all accounts, reply `done` (or close the login windows and run `studio.py login --finish`).",
                flush=True,
            )
            return {
                "opened": True,
                "visible": True,
                "detached": True,
                "saved": False,
                "count": len(specs),
                "profiles": [{"role": s["role"], "profile": str(s["profile"]), "urls": s["urls"]} for s in specs],
                "browser": chrome_exe,
                "instructions": instructions,
            }

        for spec in specs:
            print(f"Opened Google Chrome with isolated profile {spec['profile']}.\n{instructions}\nClose Chrome when done to save your session.", flush=True)
        for proc in procs:
            proc.wait()
        for spec in specs:
            while _profile_chrome_pids(spec["profile"]):
                time.sleep(0.5)
        has_secondary = len(specs) > 1 or specs[0]["is_secondary"]
        return {
            "profile": str(specs[0]["profile"]),
            "profiles": [{"role": s["role"], "profile": str(s["profile"]), "urls": s["urls"]} for s in specs],
            "urls": specs[0]["urls"],
            "saved": True,
            "count": len(specs),
            "browser": chrome_exe,
            "is_secondary": specs[0]["is_secondary"],
            "secondary_saved": len(specs) > 1,
            "secondary_profile": str(specs[1]["profile"]) if len(specs) > 1 else None,
            "vibes_only": specs[0]["vibes_only"] and len(specs) == 1,
            "has_secondary": has_secondary,
        }

    spec = specs[0]
    with open_session(spec["profile"], headless=False) as (context, _):
        pages = list(context.pages)
        for index, url in enumerate(spec["urls"]):
            page = pages[index] if index < len(pages) else context.new_page()
            page.goto(url, wait_until="domcontentloaded")
        print(
            f"Opened automation browser profile at {spec['profile']}.\n"
            "Sign in to Google Flow, Vibes, and Google AI Studio (or ElevenLabs), then close that Chrome window to save your session.",
            flush=True,
        )
        while context.pages:
            try:
                context.pages[0].wait_for_timeout(500)
            except Exception:
                break
    return {
        "profile": str(spec["profile"]),
        "urls": spec["urls"],
        "saved": True,
        "count": 1,
        "is_secondary": spec["is_secondary"],
        "secondary_saved": False,
        "secondary_profile": None,
        "vibes_only": spec["vibes_only"],
    }


def finish_login_sessions(
    *,
    count: int | None = None,
    profile_dir: Path | str | None = None,
    vibes_only: bool = False,
    muse_only: bool = False,
    chatgpt_only: bool = False,
) -> dict:
    """Gracefully close open login Chrome windows so cookies flush cleanly, then report profiles for config saving."""
    primary = Path(profile_dir or default_profile_dir()).expanduser().resolve()
    secondary_dir = default_secondary_profile_dir().expanduser().resolve()
    effective_count = count if count is not None else (
        2 if (profile_dir is None and not vibes_only and not chatgpt_only and (detect_secondary_profile(primary) is not None or bool(_profile_chrome_pids(secondary_dir)))) else 1
    )
    specs = login_targets(
        count=effective_count,
        profile_dir=profile_dir,
        vibes_only=vibes_only,
        muse_only=muse_only,
        chatgpt_only=chatgpt_only,
    )
    closed_profiles: list[str] = []
    still_open: list[str] = []
    for spec in specs:
        prof = spec["profile"]
        if _profile_chrome_pids(prof):
            if _close_profile_windows(prof, timeout=8.0):
                closed_profiles.append(str(prof))
            else:
                still_open.append(str(prof))
    if still_open:
        raise RuntimeError(
            "Chrome is still running for: " + ", ".join(still_open) + ". Close those login Chrome window(s), then reply done again."
        )
    has_secondary_second = len(specs) > 1
    return {
        "saved": True,
        "count": len(specs),
        "primary_profile": str(primary),
        "secondary_profile": str(specs[1]["profile"]) if has_secondary_second else None,
        "secondary_saved": has_secondary_second,
        "is_secondary": specs[0]["is_secondary"],
        "vibes_only": specs[0]["vibes_only"] and len(specs) == 1,
        "muse_only": bool(muse_only),
        "closed_profiles": closed_profiles,
    }


def run_login_session(
    urls: list[str] | None = None,
    *,
    profile_dir: Path | str | None = None,
    vibes_only: bool = False,
    muse_only: bool = False,
    chatgpt_only: bool = False,
) -> dict:
    """Open the persistent automation profile in stock Chrome so Google Sign-In succeeds cleanly."""
    return launch_login_sessions(
        urls,
        count=1,
        profile_dir=profile_dir,
        vibes_only=vibes_only,
        muse_only=muse_only,
        chatgpt_only=chatgpt_only,
        detach=False,
    )
