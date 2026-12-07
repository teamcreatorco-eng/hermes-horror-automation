"""Windows-first, resumable installer for Hermes + deterministic Playwright automation."""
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


def paths():
    source = LOCAL / "runtime/hermes-agent"
    return source, source / "venv/Scripts/python.exe", LOCAL / "hermes-home"


def prerequisites():
    return {
        "python_supported": (3, 11) <= sys.version_info[:2] < (3, 14),
        **{tool: bool(shutil.which(tool)) for tool in ["git", "ffmpeg", "ffprobe"]},
    }


def _has_chrome_installed() -> bool:
    candidates = [
        Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    return any(p.is_file() for p in candidates if str(p))


def install():
    if os.name != "nt":
        raise RuntimeError("This release supports native Windows. Use Windows PowerShell rather than WSL.")
    checks = prerequisites()
    if not all(checks.values()):
        print(json.dumps(checks, indent=2))
        raise RuntimeError("Missing prerequisite. Run onboard.ps1 to install the missing tools.")
    if not (ROOT / ".env").exists() and (ROOT / ".env.example").exists():
        shutil.copy2(ROOT / ".env.example", ROOT / ".env")
    pins = json.loads((ROOT / "versions.json").read_text(encoding="utf-8"))
    source, python, home = paths()
    from runtime.bootstrap_tls import dependency_environment

    download_env = dependency_environment(source / "venv", LOCAL)
    source.parent.mkdir(parents=True, exist_ok=True)
    if not source.exists():
        run(["git", "clone", "--filter=blob:none", "--no-checkout", pins["hermes_repository"], source], env=download_env)
        run(["git", "checkout", "--detach", pins["hermes_commit"]], cwd=source, env=download_env)
    else:
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
        if revision != pins["hermes_commit"]:
            raise RuntimeError(
                "Existing private runtime has a different revision. Do not overwrite it; review versions.json and migrate explicitly."
            )
    if not python.exists():
        venv.EnvBuilder(with_pip=True).create(source / "venv")
    download_env = dependency_environment(source / "venv", LOCAL)
    marker = LOCAL / "dependencies-installed.json"
    desired = {
        "hermes_commit": pins["hermes_commit"],
        "playwright": pins["playwright"],
        "installer_revision": 3,
    }
    if not marker.exists() or json.loads(marker.read_text(encoding="utf-8")) != desired:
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
    if missing:
        raise RuntimeError(
            "Dependencies installed cleanly, but .env is still missing: "
            + ", ".join(missing)
            + ". Add them to .env (do not paste keys into chat), then rerun ./onboard.ps1."
        )

    run([python, ROOT / "runtime/manage.py", "configure"])
    shortcut = create_desktop_shortcut()
    shortcut_note = f"  Desktop shortcut created: {shortcut}\n" if shortcut else ""
    py_rel = r".\.local\runtime\hermes-agent\venv\Scripts\python.exe"
    print(
        "Hermes dependencies and isolated profile installed and configured.\n"
        + shortcut_note
        + "Next steps:\n"
        + f'  1. Optional 5-6s intro & channel logo: cd /d "{ROOT}" && {py_rel} studio.py intro --file "PATH_TO_INTRO.mp4" && {py_rel} studio.py logo --file "PATH_TO_LOGO.png"\n'
        + f'  2. Telegram access & Allow User ID:  either set TELEGRAM_ALLOWED_USERS in .env (already configured if set), or run `cd /d "{ROOT}" && {py_rel} setup\\onboard.py pair` — then tap Start in your bot chat and run `{py_rel} setup\\onboard.py check-telegram`\n'
        + f'  3. Open BOTH Chrome accounts automatically for sign-in (run in your OWN terminal if an agent sandbox hides Chrome):\n'
        + f'       Both accounts (default): cd /d "{ROOT}" && {py_rel} studio.py login --detach\n'
        + f'       1 Chrome (low-RAM):      cd /d "{ROOT}" && {py_rel} studio.py login --count 1 --detach\n'
        + f'  4. After signing in on both browser(s), finish & verify:\n'
        + f'       cd /d "{ROOT}" && {py_rel} studio.py login --finish && {py_rel} studio.py doctor\n'
        + '  5. Start gateway visibly: double-click "Start Hermes Agent" on Desktop (or run `./start.ps1` in native PowerShell).'
    )


def required_pip_packages(playwright_version, hermes_source=None):
    """Return pinned Python packages installed into the isolated Hermes venv."""
    pkgs = []
    if hermes_source is not None:
        pkgs.extend(["-e", str(hermes_source)])
    pkgs.extend([
        "python-telegram-bot[webhooks]==22.6",
        "pywin32==311",
        f"playwright=={playwright_version}",
        "requests",
        "pillow",
        "pyyaml",
        "psutil",
        "httpx",
        "certifi",
    ])
    return pkgs


def create_desktop_shortcut(desktop_dir=None):
    """Best-effort Windows Desktop shortcut (`Start Hermes Agent.lnk`) launching `start.ps1` visibly."""
    import os
    from pathlib import Path
    import shutil
    import subprocess

    if os.name != "nt":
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
    """Choose the active IDE CLI or Notepad command to open .env cleanly beside chat."""
    goto_target = f"{env_path}:2"
    ag_exe_env = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE") or ""
    if os.environ.get("ANTIGRAVITY_AGENT") or ag_exe_env:
        candidates = []
        if ag_exe_env:
            try:
                candidates.append(Path(ag_exe_env).resolve().parents[2] / "Antigravity.exe")
            except IndexError:
                pass
        local_app = os.environ.get("LOCALAPPDATA") or ""
        if local_app:
            candidates.append(Path(local_app) / "Programs/antigravity/Antigravity.exe")
        for cand in candidates:
            if cand.is_file():
                return "antigravity", [str(cand), "--reuse-window", "--goto", goto_target]
    term_prog = (os.environ.get("TERM_PROGRAM") or "").strip().lower()
    if os.environ.get("CURSOR_TRACE_ID") or "cursor" in term_prog:
        cursor_cmd = shutil.which("cursor")
        if cursor_cmd:
            return "cursor", [cursor_cmd, "--reuse-window", "--goto", goto_target]
    for name in ("code", "cursor", "windsurf"):
        cli = shutil.which(name)
        if cli:
            return name, [cli, "--reuse-window", "--goto", goto_target]
    if os.name == "nt":
        notepad = shutil.which("notepad.exe") or "notepad.exe"
        return "notepad", [notepad, str(env_path)]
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
