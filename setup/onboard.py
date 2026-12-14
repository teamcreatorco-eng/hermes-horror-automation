"""Cross-platform (Windows + macOS), resumable installer for Hermes + deterministic Playwright automation."""
import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
import venv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runtime.settings import LOCAL, read_env, write_env


def run(args, cwd=None, env=None):
    result = subprocess.run([str(a) for a in args], cwd=cwd, env=env)
    if result.returncode:
        raise RuntimeError("Dependency command failed. Resolve its installer message and rerun onboarding.")


def _is_windows() -> bool:
    return os.name == "nt"


def paths():
    source = LOCAL / "runtime/hermes-agent"
    venv_py = source / ("venv/Scripts/python.exe" if _is_windows() else "venv/bin/python")
    return source, venv_py, LOCAL / "hermes-home"


def _which_tool(name: str) -> str | None:
    found = shutil.which(name)
    if not found and not _is_windows():
        found = shutil.which(name, path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    if not found and _is_windows():
        exe_name = name if name.lower().endswith(".exe") else f"{name}.exe"
        candidates = []
        if name in ("ffmpeg", "ffprobe"):
            candidates.append(LOCAL / "tools/ffmpeg/bin" / exe_name)
        elif name == "git":
            candidates.append(LOCAL / "tools/git/cmd/git.exe")
            for base_var in ("ProgramFiles", "ProgramFiles(x86)"):
                base = os.environ.get(base_var) or ""
                if base:
                    candidates.append(Path(base) / "Git/cmd/git.exe")
            la = os.environ.get("LOCALAPPDATA") or ""
            if la:
                candidates.append(Path(la) / "Programs/Git/cmd/git.exe")
        la = os.environ.get("LOCALAPPDATA") or ""
        if la:
            la_path = Path(la)
            candidates.append(la_path / "Microsoft/WinGet/Links" / exe_name)
            wg_pkgs = la_path / "Microsoft/WinGet/Packages"
            if wg_pkgs.is_dir() and name in ("ffmpeg", "ffprobe"):
                for pkg_dir in sorted(wg_pkgs.glob("Gyan.FFmpeg*")):
                    candidates.extend(sorted(pkg_dir.glob(f"*/bin/{exe_name}")))
        for cand in candidates:
            if cand.is_file():
                found = str(cand)
                break
    return found


def _find_git_exe() -> str | None:
    found = _which_tool("git")
    if not found:
        return None
    if os.name == "nt" and shutil.which("git"):
        return "git"
    return found


def _working_git() -> bool:
    git_exe = _which_tool("git")
    if not git_exe:
        return False
    if sys.platform == "darwin" and git_exe == "/usr/bin/git":
        try:
            if subprocess.run(["xcode-select", "-p"], capture_output=True, check=False).returncode != 0:
                return False
        except OSError:
            return False
    return True


def prerequisites():
    return {
        "python_supported": (3, 11) <= sys.version_info[:2] < (3, 14),
        "git": _working_git(),
        **{tool: bool(_which_tool(tool)) for tool in ["ffmpeg", "ffprobe"]},
    }


def _has_chrome_installed() -> bool:
    if _is_windows():
        candidates = [
            Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        ]
        return any(p.is_file() for p in candidates if str(p))
    if sys.platform == "darwin":
        candidates = [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
        return any(p.is_file() for p in candidates) or bool(shutil.which("google-chrome"))
    return any(bool(shutil.which(cmd)) for cmd in ("google-chrome", "chromium", "chromium-browser"))


def _is_wsl() -> bool:
    if _is_windows():
        return False
    try:
        rel = os.uname().release.lower()
        return "microsoft" in rel or "wsl" in rel
    except Exception:
        return False


def install():
    if _is_wsl():
        raise RuntimeError("This release supports native Windows or macOS. Use Windows PowerShell rather than WSL.")
    checks = prerequisites()
    if not all(checks.values()):
        if os.environ.get("HERMES_ONBOARD_WRAPPED") != "1" and "unittest" not in sys.modules:
            if _is_windows():
                pwsh = shutil.which("powershell.exe") or shutil.which("powershell")
                if pwsh and (ROOT / "onboard.ps1").is_file():
                    proc = subprocess.run([pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "onboard.ps1")])
                    if proc.returncode == 0:
                        return
                    raise RuntimeError("Automatic prerequisite installation failed; check the installer output above.")
            else:
                bash = shutil.which("bash") or "/bin/bash"
                if (ROOT / "onboard.sh").is_file():
                    proc = subprocess.run([bash, str(ROOT / "onboard.sh")])
                    if proc.returncode == 0:
                        return
                    raise RuntimeError("Automatic prerequisite installation failed; check the installer output above.")
        print(json.dumps(checks, indent=2))
        launcher = "onboard.ps1" if os.name == "nt" else "./onboard.sh"
        raise RuntimeError(f"Missing prerequisite. Run {launcher} to install the missing tools.")
    if not (ROOT / ".env").exists() and (ROOT / ".env.example").exists():
        shutil.copy2(ROOT / ".env.example", ROOT / ".env")
    pins = json.loads((ROOT / "versions.json").read_text(encoding="utf-8"))
    source, python, home = paths()
    from runtime.bootstrap_tls import dependency_environment

    download_env = dependency_environment(source / "venv", LOCAL)
    download_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    git_cmd = _find_git_exe() or "git"
    source.parent.mkdir(parents=True, exist_ok=True)
    if source.exists():
        rev_proc = subprocess.run(
            [git_cmd, "rev-parse", "HEAD"],
            cwd=source,
            capture_output=True,
            text=True,
            check=False,
        )
        if rev_proc.returncode != 0 or not (source / "pyproject.toml").is_file():
            shutil.rmtree(source)
        else:
            revision = rev_proc.stdout.strip()
            if revision != pins["hermes_commit"]:
                raise RuntimeError(
                    "Existing private runtime has a different revision. Do not overwrite it; review versions.json and migrate explicitly."
                )
    if not source.exists():
        run([git_cmd, "clone", "--config", "credential.interactive=never", "--filter=blob:none", "--no-checkout", pins["hermes_repository"], source], env=download_env)
        run([git_cmd, "checkout", "--detach", pins["hermes_commit"]], cwd=source, env=download_env)
    venv_dir = source / "venv"
    if venv_dir.exists() and not python.exists():
        shutil.rmtree(venv_dir)
    if not python.exists():
        venv.EnvBuilder(with_pip=True).create(venv_dir)
    if subprocess.run([str(python), "-m", "pip", "--version"], capture_output=True, check=False).returncode != 0:
        run([python, "-m", "ensurepip", "--upgrade"], env=download_env)
    download_env = dependency_environment(venv_dir, LOCAL)
    marker = LOCAL / "dependencies-installed.json"
    desired = {
        "hermes_commit": pins["hermes_commit"],
        "playwright": pins["playwright"],
        "installer_revision": 4,
    }
    if not marker.exists() or json.loads(marker.read_text(encoding="utf-8")) != desired:
        run([python, "-m", "pip", "install", "--upgrade", "pip", "setuptools>=77.0,<83", "wheel"], env=download_env)
        run(
            [python, "-m", "pip", "install", *required_pip_packages(pins["playwright"], source)],
            env=download_env,
        )
        if not _has_chrome_installed():
            run([python, "-m", "playwright", "install", "chromium"], env=download_env)
        marker.write_text(json.dumps(desired, indent=2) + "\n", encoding="utf-8")
    (LOCAL / "chrome-profile").mkdir(parents=True, exist_ok=True)
    run([python, ROOT / "studio.py", "setup", "--skip-intro", "--skip-logo"])

    secrets_map = read_env(ROOT / ".env")
    missing = [k for k in ("NVIDIA_API_KEY", "TELEGRAM_BOT_TOKEN") if not secrets_map.get(k)]
    rerun_hint = "./onboard.ps1" if os.name == "nt" else "./onboard.sh"
    if missing:
        raise RuntimeError(
            "Dependencies installed cleanly, but .env is still missing: "
            + ", ".join(missing)
            + f". Add them to .env (do not paste keys into chat), then rerun {rerun_hint}."
        )

    run([python, ROOT / "runtime/manage.py", "configure"])
    shortcut = create_desktop_shortcut()
    shortcut_note = f"  Desktop shortcut created: {shortcut}\n" if shortcut else ""
    if os.name == "nt":
        py_rel = r".\.local\runtime\hermes-agent\venv\Scripts\python.exe"
        cd_prefix = f'cd /d "{ROOT}" && '
        pair_cmd = rf"{py_rel} setup\onboard.py pair"
        chk_cmd = rf"{py_rel} setup\onboard.py check-telegram"
        start_hint = 'double-click "Start Hermes Agent" on Desktop (or run `./start.ps1` in native PowerShell).'
    else:
        py_rel = "./.local/runtime/hermes-agent/venv/bin/python"
        cd_prefix = f'cd "{ROOT}" && '
        pair_cmd = f"{py_rel} setup/onboard.py pair"
        chk_cmd = f"{py_rel} setup/onboard.py check-telegram"
        start_hint = 'double-click "Start Hermes Agent.command" on Desktop (or run `./start.sh` in Terminal).'
    print(
        "Hermes dependencies and isolated profile installed and configured.\n"
        + shortcut_note
        + "Next steps:\n"
        + f'  1. Optional 5-6s intro & channel logo: {cd_prefix}{py_rel} studio.py intro --file "PATH_TO_INTRO.mp4" && {py_rel} studio.py logo --file "PATH_TO_LOGO.png"\n'
        + f"  2. Telegram access & Allow User ID:  either set TELEGRAM_ALLOWED_USERS in .env (already configured if set), or run `{cd_prefix}{pair_cmd}` — then tap Start in your bot chat and run `{chk_cmd}`\n"
        + "  3. Open BOTH Chrome accounts automatically for sign-in (run in your OWN terminal if an agent sandbox hides Chrome):\n"
        + f"       Both accounts (default): {cd_prefix}{py_rel} studio.py login --detach\n"
        + f"       1 Chrome (low-RAM):      {cd_prefix}{py_rel} studio.py login --count 1 --detach\n"
        + "  4. After signing in on both browser(s), finish & verify:\n"
        + f"       {cd_prefix}{py_rel} studio.py login --finish && {py_rel} studio.py doctor\n"
        + f"  5. Start gateway visibly: {start_hint}"
    )


def required_pip_packages(playwright_version, hermes_source=None):
    """Return pinned Python packages installed into the isolated Hermes venv."""
    pkgs = []
    if hermes_source is not None:
        pkgs.extend(["-e", str(hermes_source)])
    pkgs.extend([
        "python-telegram-bot[webhooks]==22.6",
        f"playwright=={playwright_version}",
        "requests",
        "pillow",
        "pyyaml",
        "psutil",
        "httpx",
        "certifi",
    ])
    if sys.platform == "win32":
        pkgs.insert(2, "pywin32==311")
    return pkgs


def create_desktop_shortcut(desktop_dir=None):
    """Best-effort Desktop launcher (`Start Hermes Agent.lnk` on Windows, `.command` on macOS)."""
    if sys.platform == "darwin" and not _is_windows():
        desktop = Path(desktop_dir) if desktop_dir is not None else (Path.home() / "Desktop")
        if not desktop.exists():
            return None
        shortcut_path = desktop / "Start Hermes Agent.command"
        quoted_root = str(ROOT).replace('"', '\\"')
        script = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f'cd "{quoted_root}"\n'
            "exec ./start.sh\n"
        )
        shortcut_path.write_text(script, encoding="utf-8", newline="\n")
        try:
            os.chmod(shortcut_path, 0o755)
        except OSError:
            pass
        return shortcut_path

    if not _is_windows():
        return None
    pwsh = shutil.which("powershell.exe") or shutil.which("powershell")
    if not pwsh:
        return None
    if desktop_dir is None:
        try:
            proc = subprocess.run(
                [pwsh, "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            desktop_raw = (proc.stdout or "").strip()
        except Exception:
            desktop_raw = ""
        desktop = Path(desktop_raw) if desktop_raw else (Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop")
    else:
        desktop = Path(desktop_dir)
    if not desktop.exists():
        return None

    def _ps_quote(value):
        return "'" + str(value).replace("'", "''") + "'"

    shortcut_path = desktop / "Start Hermes Agent.lnk"
    start_ps1 = ROOT / "start.ps1"
    args = f'-NoProfile -ExecutionPolicy Bypass -File "{start_ps1}"'
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut({_ps_quote(shortcut_path)}); "
        f"$s.TargetPath = {_ps_quote(pwsh)}; "
        f"$s.Arguments = {_ps_quote(args)}; "
        f"$s.WorkingDirectory = {_ps_quote(ROOT)}; "
        "$s.Description = 'Start Hermes Horror Automation Telegram gateway'; "
        "$s.Save()"
    )
    try:
        proc = subprocess.run(
            [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if proc.returncode == 0 and shortcut_path.exists():
            return shortcut_path
    except Exception:
        return None
    return None


def owner_from_update(update, code):
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    if chat.get("type") != "private" or sender.get("is_bot"):
        return None
    if message.get("text", "").strip() != "/start " + code:
        return None
    if str(chat.get("id")) != str(sender.get("id")):
        return None
    return str(sender["id"])


def pair():
    from runtime.telegram_api import Telegram
    from runtime.settings import credentials
    from runtime.manage import configure_tls, live_process

    _, _, home = paths()
    values = credentials()
    configure_tls(home)
    owner_existing = (values.get("TELEGRAM_ALLOWED_USERS") or "").strip()
    if owner_existing.isdigit():
        write_env(home / ".env", {"TELEGRAM_ALLOWED_USERS": owner_existing, "TELEGRAM_HOME_CHANNEL": owner_existing})
        print("Telegram owner is already bound. No new account access granted.")
        return
    if live_process(home):
        raise RuntimeError("Stop the student gateway before first owner binding; do not run two Telegram pollers.")
    api = Telegram(values.get("TELEGRAM_BOT_TOKEN"))
    identity = api.call("getMe")
    if api.call("getWebhookInfo").get("url"):
        raise RuntimeError(
            "This bot has a webhook. Use a dedicated new bot; onboarding will not delete another application's webhook."
        )
    code = secrets.token_urlsafe(24)
    print("Open this one-time link in YOUR Telegram account:")
    print("https://t.me/" + identity["username"] + "?start=" + code, flush=True)
    print("Waiting up to two minutes. This is owner binding, not another API key.", flush=True)
    deadline = time.monotonic() + 120
    offset = None
    while time.monotonic() < deadline:
        data = {"timeout": "10", "allowed_updates": '["message"]'}
        if offset is not None:
            data["offset"] = str(offset)
        for update in api.call("getUpdates", data):
            offset = update["update_id"] + 1
            owner = owner_from_update(update, code)
            if owner:
                write_env(home / ".env", {"TELEGRAM_ALLOWED_USERS": owner, "TELEGRAM_HOME_CHANNEL": owner})
                print("Telegram owner bound. No other Telegram users are authorized.")
                return
    raise RuntimeError("Owner binding expired. Run pair again and use the newly printed link.")


def check_telegram():
    """Verify Telegram bot token, absence of conflicting webhooks, and that the owner can receive messages."""
    from runtime.telegram_api import Telegram
    from runtime.settings import credentials
    from runtime.manage import configure_tls

    _, _, home = paths()
    values = credentials()
    configure_tls(home)
    owner = (values.get("TELEGRAM_ALLOWED_USERS") or "").strip()
    if not owner.isdigit():
        raise RuntimeError(
            "TELEGRAM_ALLOWED_USERS is missing or not numeric. Set your Allow User ID in .env or run `setup/onboard.py pair`."
        )
    api = Telegram((values.get("TELEGRAM_BOT_TOKEN") or "").strip())
    identity = api.call("getMe")
    bot_username = str(identity.get("username") or "").strip()
    bot_url = f"https://t.me/{bot_username}" if bot_username else None
    if api.call("getWebhookInfo").get("url"):
        raise RuntimeError(
            "This bot has an active webhook. Clear it or use a dedicated bot token; polling requires no webhook."
        )
    try:
        api.call("getChat", {"chat_id": owner})
    except RuntimeError as exc:
        target_hint = f"Open {bot_url} in Telegram and tap Start once, then rerun check-telegram." if bot_url else "Open your bot in Telegram and tap Start once."
        raise RuntimeError(
            f"Telegram bot verified (@{bot_username}), but cannot reach user ID {owner} yet. {target_hint}"
        ) from exc
    print(
        json.dumps(
            {
                "ok": True,
                "bot_username": bot_username,
                "bot_url": bot_url,
                "owner_bound": True,
                "telegram_reachable": True,
            },
            indent=2,
        )
    )


def _detect_env_editor_cmd(env_path: Path) -> tuple[str | None, list[str] | None]:
    """Choose the active IDE CLI or OS text editor command to open .env cleanly beside chat."""
    goto_target = f"{env_path}:2"
    ag_exe_env = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE") or ""
    if os.environ.get("ANTIGRAVITY_AGENT") or ag_exe_env:
        candidates = []
        if ag_exe_env:
            try:
                p = Path(ag_exe_env).resolve()
                if _is_windows():
                    candidates.append(p.parents[2] / "Antigravity.exe")
                elif sys.platform == "darwin":
                    for parent in p.parents:
                        if parent.suffix == ".app":
                            candidates.append(parent / "Contents/Resources/app/bin/antigravity")
                            candidates.append(parent / "Contents/MacOS/Antigravity")
                            break
            except IndexError:
                pass
        if _is_windows():
            local_app = os.environ.get("LOCALAPPDATA") or ""
            if local_app:
                candidates.append(Path(local_app) / "Programs/antigravity/Antigravity.exe")
        elif sys.platform == "darwin":
            ag_cli = shutil.which("antigravity")
            if ag_cli:
                candidates.append(Path(ag_cli))
            candidates.extend([
                Path("/Applications/Antigravity.app/Contents/Resources/app/bin/antigravity"),
                Path("/Applications/Antigravity.app/Contents/MacOS/Antigravity"),
                Path.home() / "Applications/Antigravity.app/Contents/Resources/app/bin/antigravity",
                Path.home() / "Applications/Antigravity.app/Contents/MacOS/Antigravity",
            ])
        for cand in candidates:
            if cand.is_file():
                return "antigravity", [str(cand), "--reuse-window", "--goto", goto_target]
    term_prog = (os.environ.get("TERM_PROGRAM") or "").strip().lower()
    if os.environ.get("CURSOR_TRACE_ID") or "cursor" in term_prog:
        cursor_cmd = shutil.which("cursor")
        if not cursor_cmd and sys.platform == "darwin":
            mac_cursor = Path("/Applications/Cursor.app/Contents/Resources/app/bin/cursor")
            if mac_cursor.is_file():
                cursor_cmd = str(mac_cursor)
        if cursor_cmd:
            return "cursor", [cursor_cmd, "--reuse-window", "--goto", goto_target]
    mac_app_bins = {
        "code": Path("/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"),
        "cursor": Path("/Applications/Cursor.app/Contents/Resources/app/bin/cursor"),
        "windsurf": Path("/Applications/Windsurf.app/Contents/Resources/app/bin/windsurf"),
    }
    for name in ("code", "cursor", "windsurf"):
        cli = shutil.which(name)
        if not cli and sys.platform == "darwin":
            cand = mac_app_bins[name]
            if cand.is_file():
                cli = str(cand)
        if cli:
            return name, [cli, "--reuse-window", "--goto", goto_target]
    if _is_windows():
        notepad = shutil.which("notepad.exe") or "notepad.exe"
        return "notepad", [notepad, str(env_path)]
    if sys.platform == "darwin":
        mac_open = shutil.which("open") or "/usr/bin/open"
        return "textedit", [mac_open, "-t", str(env_path)]
    xdg = shutil.which("xdg-open")
    if xdg:
        return "xdg-open", [xdg, str(env_path)]
    return None, None


def open_env(*, launch_editor: bool = True) -> dict:
    """Create .env from .env.example if missing, report missing keys safely, and open it for editing."""
    env_file = ROOT / ".env"
    example_file = ROOT / ".env.example"
    created = False
    if not env_file.exists() and example_file.exists():
        shutil.copy2(example_file, env_file)
        created = True
    elif not env_file.exists():
        env_file.write_text("NVIDIA_API_KEY=\nTELEGRAM_BOT_TOKEN=\nTELEGRAM_ALLOWED_USERS=\n", encoding="utf-8")
        created = True

    values = read_env(env_file)
    missing = [k for k in ("NVIDIA_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USERS") if not (values.get(k) or "").strip()]
    opener = None
    opened = False
    if launch_editor:
        opener, cmd = _detect_env_editor_cmd(env_file)
        if cmd:
            popen_kwargs = dict(
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            if os.name == "nt":
                popen_kwargs["creationflags"] = 0x00000008 | 0x00000200
            subprocess.Popen(cmd, **popen_kwargs)
            opened = True
    out = {
        "env_path": str(env_file),
        "created": created,
        "opened": opened,
        "opener": opener,
        "missing_keys": missing,
        "ready_for_install": not any(k in missing for k in ("NVIDIA_API_KEY", "TELEGRAM_BOT_TOKEN")),
    }
    print(json.dumps(out, indent=2))
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["install", "check", "pair", "check-telegram", "open-env"])
    parser.add_argument("--no-open", action="store_true", help="Create/check .env without spawning an editor window")
    try:
        args = parser.parse_args()
        command = args.command
        if command == "install":
            install()
        elif command == "pair":
            pair()
        elif command == "check-telegram":
            check_telegram()
        elif command == "open-env":
            open_env(launch_editor=not args.no_open)
        else:
            print(json.dumps(prerequisites(), indent=2))
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(
            "ONBOARDING: " + str(error)
            if isinstance(error, (RuntimeError, ValueError))
            else "ONBOARDING: dependency/file operation failed; inspect the local setup step.",
            file=sys.stderr,
        )
        sys.exit(1)
