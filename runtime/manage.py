"""Configure, start, stop, and inspect this clone's isolated Hermes profile."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runtime.settings import LOCAL, read_env, write_env

ALLOWED_PROFILE_ENV = {
    "NVIDIA_API_KEY",
    "NVIDIA_BASE_URL",
    "NVIDIA_MODEL",
    "GEMINI_API_KEY",
    "GEMINI_VISION_MODEL",
    "ELEVENLABS_API_KEY",
    "ELEVENLABS_VOICE_ID",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_USERS",
    "N8N_API_KEY",
    "N8N_BASE_URL",
    "MAX_REPLACEMENT_BATCHES",
    "HERMES_FLOW_DOWNLOAD_DIR",
    "AUDIO_PROVIDER",
    "AI_STUDIO_SPEECH_URL",
}


def _is_windows() -> bool:
    return os.name == "nt"


def _venv_site_packages(venv: Path) -> Path:
    win_site = venv / "Lib/site-packages"
    if _is_windows() or win_site.is_dir():
        return win_site
    lib_dir = venv / "lib"
    if lib_dir.is_dir():
        matches = sorted(lib_dir.glob("python*/site-packages"))
        if matches:
            return matches[0]
    return win_site


def _venv_python(venv: Path, *, windowed: bool = False) -> Path:
    if _is_windows():
        return venv / ("Scripts/pythonw.exe" if windowed else "Scripts/python.exe")
    return venv / "bin/python"


def locations():
    source = LOCAL / "runtime/hermes-agent"
    return source, source / "venv", LOCAL / "hermes-home"


def configure():
    import yaml
    from runtime.asset_evidence import write_instruction_manifest
    from runtime.quiet_telegram import POLICY as telegram_policy, configure as quiet_telegram
    from runtime.windows_shell import configure as configure_windows_shell

    source, _, home = locations()
    home.mkdir(parents=True, exist_ok=True)
    (LOCAL / "chrome-profile").mkdir(parents=True, exist_ok=True)
    (LOCAL / "downloads").mkdir(parents=True, exist_ok=True)

    if not (ROOT / ".env").exists():
        shutil.copy2(ROOT / ".env.example", ROOT / ".env")
    secrets = read_env(ROOT / ".env")
    missing = [k for k in ("NVIDIA_API_KEY", "TELEGRAM_BOT_TOKEN") if not secrets.get(k)]
    if missing:
        raise RuntimeError(
            "Fill " + ", ".join(missing) + " in the local .env, then rerun onboarding. Do not paste secrets into chat."
        )

    old_path = home / "config.yaml"
    config = yaml.safe_load(old_path.read_text(encoding="utf-8")) or {} if old_path.exists() else {}

    refs_dir = home / "skills/horror-studio/references"
    refs_dir.mkdir(parents=True, exist_ok=True)
    for stale in refs_dir.glob("*.md"):
        stale.unlink(missing_ok=True)
    shutil.copy2(ROOT / "skills/horror-studio/SKILL.md", home / "skills/horror-studio/SKILL.md")
    for extra_skill_dir in (ROOT / "skills").iterdir():
        skill_md = extra_skill_dir / "SKILL.md"
        if extra_skill_dir.is_dir() and extra_skill_dir.name != "horror-studio" and skill_md.is_file():
            dest_dir = home / "skills" / extra_skill_dir.name
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(skill_md, dest_dir / "SKILL.md")
    write_instruction_manifest(
        ROOT / "skills/horror-studio/SKILL.md",
        home / "skills/horror-studio/SKILL.md",
        home / "instruction-manifest.json",
    )
    (refs_dir / "workspace.json").write_text(
        json.dumps({"workspace": str(ROOT)}, indent=2) + "\n", encoding="utf-8"
    )

    copied = {k: v for k, v in secrets.items() if v and k in (ALLOWED_PROFILE_ENV - {"TELEGRAM_ALLOWED_USERS"})}
    old_env = read_env(home / ".env")
    root_owner = (secrets.get("TELEGRAM_ALLOWED_USERS") or "").strip()
    old_owner = (old_env.get("TELEGRAM_ALLOWED_USERS") or "").strip()
    if root_owner:
        if not root_owner.isdigit():
            raise RuntimeError(
                "TELEGRAM_ALLOWED_USERS in .env must be a numeric Telegram user ID (or leave it blank to bind via setup/onboard.py pair)."
            )
        copied["TELEGRAM_ALLOWED_USERS"] = root_owner
        copied["TELEGRAM_HOME_CHANNEL"] = root_owner
    elif old_owner.isdigit():
        copied["TELEGRAM_ALLOWED_USERS"] = old_owner
        copied["TELEGRAM_HOME_CHANNEL"] = old_owner
    copied["GATEWAY_ALLOW_ALL_USERS"] = "false"
    write_env(home / ".env", copied)

    model = secrets.get("NVIDIA_MODEL") or json.loads((ROOT / "versions.json").read_text(encoding="utf-8"))["nvidia_model"]
    config.pop("mcp_servers", None)
    approvals = dict(config.get("approvals") or {})
    approvals["destructive_slash_confirm"] = False
    config.update(
        model={"default": model, "provider": "nvidia", "supports_vision": True},
        terminal={"backend": "local", "cwd": str(ROOT)},
        toolsets=["hermes-cli"],
        platform_toolsets={
            "cli": ["terminal", "file", "skills"],
            "telegram": ["terminal", "file", "skills"],
        },
        agent={
            "max_turns": 90,
            "disabled_toolsets": [],
            "gateway_timeout": 7200,
            "gateway_timeout_warning": 3600,
        },
        approvals=approvals,
        compression={"enabled": True, "threshold": 0.40, "target_ratio": 0.15, "protect_last_n": 8, "protect_first_n": 0},
        student={"workspace": str(ROOT), "browser_profile_dir": str(LOCAL / "chrome-profile")},
    )
    quiet_telegram(config)
    bash = configure_windows_shell(config, secrets.get("HERMES_GIT_BASH_PATH"))
    if bash:
        write_env(home / ".env", {"HERMES_GIT_BASH_PATH": bash})
    old_path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding="utf-8")

    shell_hint = "Native Windows runs Git Bash syntax; invoke" if os.name == "nt" else "Invoke"
    soul = (
        "You orchestrate this user's Hindi folk-horror video pipeline. Read skills/horror-studio/SKILL.md.\n"
        f"Workspace: {ROOT}. {shell_hint} studio.py through the runtime Python.\n"
        "Never micromanage browser clicks or guess web elements. Browser automation runs deterministically via "
        "python studio.py chatgpt-ideas, python studio.py chatgpt-build, python studio.py flow-agent (or flow), "
        "python studio.py video (Vibes.ai default or Muse.ai via studio.py muse / --provider muse), python studio.py tts, and python studio.py edit "
        "using the persistent .local/chrome-profile (and optional .local/chrome-profile-2, chrome-profile-3... for Vibes/Muse).\n"
        "Vibes.ai is the default video generator, and Muse.ai (studio.py muse / --video-provider muse) opens 4 completely fresh chat tabs per Chrome browser to generate 4 scenes at once cleanly across all signed-in Chrome profiles whenever chosen at intake or requested by the owner (for example: 'instead of Vibes.ai, use Muse AI'). Only Idea selection (3 ChatGPT ideas) and the numbered Telegram scene gallery are creative checkpoints. "
        "studio.py flow-agent automatically navigates the new Google Flow UI (Projects tab -> New project -> Flow agent Use side panel -> Image defaults Nano Banana 2.1 + 16:9 + x1; standard fallback also uses Nano Banana 2.1), tags @CHAR and #BGD tiles, and falls back to standard studio.py flow on side-panel/batch failure — NEVER ask the user to manually open Flow Agent, click Projects/New project, or manually paste prompts in Chrome. "
        "studio.py tts generates per-scene narration by default (--chunk-mode scene) and NEVER blocks on word count or narration duration: long non-supplied lines are auto-trimmed automatically and studio.py edit fits/extends video cleanly around untouched 1.0x voiceover without cutting words or stopping (never ask the user to edit plan.json or trim words manually). Before running studio.py tts, ALWAYS run python studio.py tts-provider --project PROJECT/plan.json: ONLY if it returns {\"asked\": true} (because ELEVENLABS_API_KEY is set in .env), wait with [[SILENT]] for the owner's Telegram tap; otherwise proceed immediately to python studio.py tts without mentioning ElevenLabs. "
        "studio.py edit automatically uploads the full-quality MP4 to Telegram AND opens/reveals the saved video on the user's PC; NEVER send a text-only Delivered summary instead of the video. "
        "Never edit, patch, or rewrite runtime/*.py, studio/*.py, prompts/*, or plan.json directly during a video run; if any CLI stage hits a blocker, report the exact CLI error cleanly. On continue/resume, always inspect studio.py status and ACTUALLY execute the incomplete stage CLI (such as flow-agent, video, tts, or edit) in terminal before concluding anything is still blocked — never echo an earlier chat turn's error or ask for login --detach without re-running the stage CLI first. "
        "When a CLI stage already updated Telegram (ideas card, LiveProgress, scene gallery, voiceover choice, or final video), output strictly [[SILENT]] alone with NO extra text so no duplicate chat message is sent. "
        "Never print .env or secrets. Resume saved projects without duplicating queued jobs.\n"
        + telegram_policy
        + "\n"
    )
    (home / "SOUL.md").write_text(soul, encoding="utf-8")
    print(
        json.dumps(
            {
                "configured": True,
                "profile_home": str(home),
                "chrome_profile": str(LOCAL / "chrome-profile"),
                "credentials_printed": False,
            }
        )
    )


def configure_tls(home):
    if not _is_windows():
        return None
    import certifi

    pem = Path(certifi.where()).read_text(encoding="ascii")
    for certificate, encoding, trust in ssl.enum_certificates("ROOT"):
        if encoding == "x509_asn" and (trust is True or "1.3.6.1.5.5.7.3.1" in trust):
            pem += "\n" + ssl.DER_cert_to_PEM_cert(certificate)
    bundle = home / "cache/windows-ca.pem"
    bundle.parent.mkdir(parents=True, exist_ok=True)
    bundle.write_text(pem, encoding="ascii")
    os.environ["SSL_CERT_FILE"] = str(bundle)
    os.environ["REQUESTS_CA_BUNDLE"] = str(bundle)
    return bundle


def profile_env():
    source, venv, home = locations()
    keep = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "USERNAME",
        "USERDOMAIN",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "PROGRAMDATA",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
        "PUBLIC",
        "OS",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_IDENTIFIER",
        "PROCESSOR_LEVEL",
        "PROCESSOR_REVISION",
        "PSMODULEPATH",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TERM",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_RUNTIME_DIR",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "SSH_AUTH_SOCK",
        "__CF_USER_TEXT_ENCODING",
    }
    inherited = {k: v for k, v in os.environ.items() if k.upper() in keep}
    if sys.platform == "darwin":
        path_parts = [p for p in (inherited.get("PATH") or "").split(os.pathsep) if p]
        for brew_dir in ("/opt/homebrew/bin", "/usr/local/bin"):
            if Path(brew_dir).is_dir() and brew_dir not in path_parts:
                path_parts.insert(0, brew_dir)
        inherited["PATH"] = os.pathsep.join(path_parts)
    values = read_env(home / ".env")
    safe = {k: v for k, v in values.items() if k in ALLOWED_PROFILE_ENV}
    if _is_windows():
        from runtime.windows_shell import find_git_bash

        safe["HERMES_GIT_BASH_PATH"] = find_git_bash(
            read_env(ROOT / ".env").get("HERMES_GIT_BASH_PATH") or values.get("HERMES_GIT_BASH_PATH")
        )
    safe.update(
        TELEGRAM_HOME_CHANNEL=values.get("TELEGRAM_ALLOWED_USERS", ""),
        GATEWAY_ALLOW_ALL_USERS="false",
        TELEGRAM_ALLOW_ALL_USERS="false",
        GATEWAY_ALLOWED_USERS="",
    )
    temporary = home / ".env.sanitized.tmp"
    home.mkdir(parents=True, exist_ok=True)
    temporary.write_text(
        "# Managed student runtime settings; edit the repository .env for credentials.\n"
        + "\n".join(k + "=" + v for k, v in safe.items())
        + "\n",
        encoding="utf-8",
    )
    temporary.replace(home / ".env")
    os.environ.clear()
    os.environ.update(inherited)
    os.environ.update(safe)
    os.environ["HERMES_HOME"] = str(home)
    os.environ["VIRTUAL_ENV"] = str(venv)
    os.environ["PYTHONPATH"] = os.pathsep.join([str(source), str(ROOT), str(_venv_site_packages(venv))])
    os.environ["PYTHONUTF8"] = "1"
    os.environ["HERMES_GATEWAY_DETACHED"] = "1"
    configure_tls(home)
    return source, venv, home


def live_process(home):
    import psutil

    file = home / "gateway_state.json"
    if not file.exists():
        return None
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
        p = psutil.Process(data["pid"])
        if p.environ().get("HERMES_HOME") != str(home):
            return None
        return p
    except (ValueError, KeyError, psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def _desktop_status():
    from runtime.browser_session import current_desktop_name

    name = current_desktop_name()
    visible = name is None or name.casefold() == "default"
    return name, visible


def health():
    import psutil

    _, _, home = locations()
    p = live_process(home)
    data = json.loads((home / "gateway_state.json").read_text(encoding="utf-8")) if p else {}
    try:
        runtime_health = json.loads((home / "runtime-health.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        runtime_health = {}
    gateway_desktop = runtime_health.get("desktop") if p else None
    desktop_visible = bool(runtime_health.get("desktop_visible", True)) if p else None
    return {
        "gateway_alive": bool(p),
        "telegram": data.get("platforms", {}).get("telegram", {}).get("state", "not-running"),
        "playwright_ready": bool(p and runtime_health.get("pid") == p.pid and runtime_health.get("playwright_ready")),
        "gateway_desktop": gateway_desktop,
        "desktop_visible": desktop_visible,
        "chrome_profile_ready": (LOCAL / "chrome-profile").is_dir(),
        "profile_configured": (home / "config.yaml").exists(),
        "ram_used_percent": psutil.virtual_memory().percent,
    }


def start():
    source, venv, home = profile_env()
    values = read_env(home / ".env")
    if not values.get("TELEGRAM_ALLOWED_USERS", "").isdigit():
        raise RuntimeError("Bind your Telegram owner first: run setup/onboard.py pair with the runtime Python.")
    if importlib.util.find_spec("playwright") is None:
        rerun = "./onboard.ps1" if _is_windows() else "./onboard.sh"
        raise RuntimeError(f"Python Playwright is missing in the runtime venv. Rerun {rerun}.")

    desktop_name, desktop_visible = _desktop_status()
    p = live_process(home)
    if p:
        status = health()
        if status.get("desktop_visible") is False:
            launcher = ".\\start.ps1" if _is_windows() else "./start.sh"
            raise RuntimeError(
                f"Existing Hermes gateway (PID {p.pid}) is running on an isolated shell desktop "
                f"({status.get('gateway_desktop')!r}), where Chrome windows open invisibly. "
                f"Stop it (`manage.py stop`) and start again from your terminal (`{launcher}`) or Desktop shortcut."
            )
        if status["telegram"] != "connected" or not status["playwright_ready"]:
            raise RuntimeError(
                "The gateway exists but is unhealthy. Inspect health/logs and repair it before restarting; no second poller started."
            )
        print(json.dumps({"already_running": True, "pid": p.pid, **status}))
        return

    if _is_windows() and not desktop_visible and os.environ.get("HERMES_ALLOW_NON_DEFAULT_DESKTOP") != "1":
        raise RuntimeError(
            f"Cannot start Hermes gateway from isolated shell desktop {desktop_name!r} because Chrome windows would open invisibly. "
            "Run `.\\start.ps1` from your own Windows PowerShell terminal or double-click 'Start Hermes Agent' on the Desktop."
        )

    runner = _venv_python(venv, windowed=True)
    if not runner.is_file():
        raise RuntimeError("Runtime Python executable is missing. Rerun onboarding to repair the runtime.")
    logfile = home / "logs/gateway-stdio.log"
    logfile.parent.mkdir(parents=True, exist_ok=True)
    (home / "runtime-health.json").unlink(missing_ok=True)
    with open(logfile, "ab", buffering=0) as stream:
        if _is_windows():
            flags = 0x00000008 | 0x00000200 | 0x08000000 | 0x01000000
            si = subprocess.STARTUPINFO()
            if desktop_name and desktop_name.casefold() == "default":
                si.lpDesktop = "WinSta0\\Default"
            kwargs = dict(cwd=ROOT, env=dict(os.environ), stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, startupinfo=si, close_fds=True)
            try:
                child = subprocess.Popen([str(runner), str(ROOT / "runtime/gateway_runtime.py")], creationflags=flags, **kwargs)
            except OSError:
                child = subprocess.Popen(
                    [str(runner), str(ROOT / "runtime/gateway_runtime.py")], creationflags=flags & ~0x01000000, **kwargs
                )
        else:
            child = subprocess.Popen(
                [str(runner), str(ROOT / "runtime/gateway_runtime.py")],
                cwd=ROOT,
                env=dict(os.environ),
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=stream,
                start_new_session=True,
                close_fds=True,
            )
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise RuntimeError("Gateway startup failed. Inspect .local/hermes-home/logs/gateway-stdio.log.")
        status = health()
        if status["gateway_alive"] and status["telegram"] == "connected" and status["playwright_ready"]:
            print(json.dumps({"started": True, "pid": child.pid, **status}))
            return
        time.sleep(1)
    raise RuntimeError("Gateway started but is not fully ready yet. Run health to inspect.")


def stop():
    _, _, home = locations()
    p = live_process(home)
    if not p:
        print(json.dumps({"stopped": True, "already_stopped": True}))
        return
    state = json.loads((home / "gateway_state.json").read_text(encoding="utf-8"))
    if state.get("active_agents", 0):
        raise RuntimeError("An agent is active. Cancel the current task in Telegram before stopping.")
    p.terminate()
    p.wait(timeout=10)
    print(json.dumps({"stopped": True, "pid": p.pid}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["configure", "start", "stop", "health"])
    args = parser.parse_args()
    try:
        if args.command == "configure":
            configure()
        elif args.command == "start":
            start()
        elif args.command == "stop":
            stop()
        else:
            print(json.dumps(health(), indent=2))
    except (RuntimeError, ValueError, OSError) as error:
        print(
            "HERMES SETUP: " + str(error)
            if isinstance(error, (RuntimeError, ValueError))
            else "HERMES SETUP: file/process operation failed. Inspect the selected student profile.",
            file=sys.stderr,
        )
        sys.exit(1)
