"""Application-level ownership of production records; allow only deterministic stage CLIs."""
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import threading
import time

from studio import core as c

_ORIG_SUBPROCESS_RUN = subprocess.run

READ_TOOLS = {
    "read_file",
    "search_files",
    "find_files",
    "list_directory",
    "file_search",
    "skills_list",
    "skill_view",
    "tool_search",
    "tool_describe",
    "tool_call",
    "clarify",
    "todo",
    "memory",
    "think",
    "reasoning",
}
STUDIO = {
    "doctor",
    "status",
    "validate",
    "preflight",
    "new",
    "chatgpt-ideas",
    "chatgpt-build",
    "draft-options",
    "build-storyboard",
    "append-scenes",
    "resume",
    "accept-script",
    "flow",
    "flow-agent",
    "gallery-prepare",
    "gallery-send",
    "gallery-decision",
    "vibes",
    "muse",
    "video",
    "tts",
    "trim-line",
    "replacement-batch",
    "choose-voice",
    "ready",
    "edit",
    "motion-prompt",
    "voices",
    "onboarding-status",
    "browser-check",
    "intro",
    "logo",
    "bgm",
    "openverse-search",
}
SCRIPTS = {
    "studio.py": STUDIO,
    "runtime/visual_prompts.py": None,
    "runtime/plan_checks.py": None,
    "runtime/notifications.py": {"milestone", "error", "stage", "options", "ideas", "vibes-reset"},
}


def _error():
    return json.dumps(
        {
            "error": (
                "Production records are tool-owned. Use python studio.py <stage> "
                "(flow, vibes, muse, video, tts, edit, gallery-send, etc.) or the documented workflow CLIs, "
                "without cd, shell operators, or inline code. "
                "Use read_file for documents and write_file only for unapproved plan.json, "
                "semantic-review.json, or speech text inputs."
            ),
            "code": "production_record_protected",
        }
    )


def _control_snapshot():
    ctrl_path = c.LOCAL / "run-control.json"
    if not ctrl_path.exists():
        return None
    try:
        data = json.loads(ctrl_path.read_text(encoding="utf-8"))
        return (data.get("id"), data.get("status"))
    except Exception:
        return None


def _terminate_process_tree(proc) -> None:
    if sys.platform == "win32":
        _ORIG_SUBPROCESS_RUN(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
    else:
        try:
            os.killpg(proc.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_interruptible_command(cmd, *, timeout: int) -> str:
    initial_ctrl = _control_snapshot()
    popen_extra = {"start_new_session": True} if sys.platform != "win32" else {}
    proc = subprocess.Popen(
        cmd,
        cwd=c.ROOT,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **popen_extra,
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _drain(stream, target):
        try:
            if stream is not None:
                target.append(stream.read())
        except Exception:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                returncode = proc.wait(timeout=0.4)
                break
            except subprocess.TimeoutExpired:
                cur_ctrl = _control_snapshot()
                if (
                    initial_ctrl is not None
                    and initial_ctrl[1] == "active"
                    and cur_ctrl is not None
                    and (cur_ctrl[1] != "active" or (initial_ctrl[0] and cur_ctrl[0] != initial_ctrl[0]))
                ):
                    _terminate_process_tree(proc)
                    t_out.join(timeout=2)
                    t_err.join(timeout=2)
                    return json.dumps(
                        {
                            "error": "Workflow command cancelled because the owner sent /stop or started a new run.",
                            "code": "workflow_command_cancelled",
                        }
                    )
                if time.monotonic() >= deadline:
                    _terminate_process_tree(proc)
                    t_out.join(timeout=2)
                    t_err.join(timeout=2)
                    raise subprocess.TimeoutExpired(cmd, timeout)

        t_out.join(timeout=5)
        t_err.join(timeout=5)
        stdout_text = "".join(out_chunks).strip()
        stderr_text = "".join(err_chunks).strip()
        combined = "\n".join(part for part in (stdout_text, stderr_text) if part)
        return json.dumps({"output": combined, "exit_code": returncode}, ensure_ascii=False)
    finally:
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe is not None and not pipe.closed:
                    pipe.close()
            except Exception:
                pass


def safe_terminal(arguments):
    command = arguments.get("command", "")
    if not isinstance(command, str) or any(x in command for x in (";", "&", "|", "`", "$", "\n", "\r", ">", "<")):
        return _error()
    try:
        raw_parts = shlex.split(command, posix=False)
    except ValueError:
        return _error()
    parts = [
        p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ('"', "'") else p
        for p in raw_parts
    ]
    if len(parts) < 2:
        return _error()
    exe = parts.pop(0).replace("\\", "/")
    python = Path(sys.executable)
    if python.name.casefold() == "pythonw.exe":
        python = python.with_name("python.exe")
    if exe.rsplit("/", 1)[-1].casefold() not in ("python", "python.exe", "python3", "python3.exe"):
        return _error()
    if parts[0] == "-m":
        if len(parts) < 2:
            return _error()
        module = parts[1]
        parts = parts[2:]
        script = module.replace(".", "/") + ".py"
    else:
        script = parts.pop(0).replace("\\", "/").removeprefix("./")
    if script not in SCRIPTS or (SCRIPTS[script] is not None and (not parts or parts[0] not in SCRIPTS[script])):
        return _error()
    if any(x in ("-c", "--install-tools") for x in parts):
        return _error()
    try:
        stage_timeout = 7200 if script == "studio.py" and parts and parts[0] in ("chatgpt-ideas", "chatgpt-build", "flow", "flow-agent", "video", "vibes", "muse", "tts", "edit") else 900
        cmd = [str(python), str(c.ROOT / script), *parts]
        if subprocess.run is not _ORIG_SUBPROCESS_RUN:
            result = subprocess.run(
                cmd,
                cwd=c.ROOT,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=stage_timeout,
            )
            combined = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
            return json.dumps({"output": combined, "exit_code": result.returncode}, ensure_ascii=False)
        return _run_interruptible_command(cmd, timeout=stage_timeout)
    except (OSError, subprocess.TimeoutExpired):
        return json.dumps(
            {
                "error": "Workflow command interrupted; reconcile its saved result before retry.",
                "code": "workflow_command_interrupted",
            }
        )


def intercept(name, args):
    if name == "terminal":
        return safe_terminal(args)
    if name in ("patch", "write_file"):
        if name == "patch":
            return _error()
        value = args.get("path") or args.get("file_path")
        if not value:
            return _error()
        file = Path(value)
        file = (file if file.is_absolute() else c.ROOT / file).resolve()
        if not file.is_relative_to(c.PROJECTS.resolve()) or len(file.relative_to(c.PROJECTS.resolve()).parts) != 2:
            return _error()
        is_chunk = bool(re.fullmatch(r"[A-Za-z0-9_-]*chunk[A-Za-z0-9_-]*\.json", file.name))
        if not (
            file.name in ("plan.json", "semantic-review.json")
            or is_chunk
            or re.fullmatch(r"(?:speech|audio-text|script-draft)[A-Za-z0-9_-]*\.txt", file.name)
        ):
            return _error()
        if file.name == "plan.json" or is_chunk:
            state = file.with_name("state.json")
            try:
                if state.exists() and (c.read(state).get("approval") or c.read(state).get("script_approval")):
                    return _error()
            except (OSError, ValueError):
                return _error()
        return None
    if name == "read_file":
        file = Path(args.get("path") or args.get("file_path") or "")
        if file.name.casefold().startswith(".env") or file.name.casefold() in (
            "config.yaml",
            "config.yml",
            "cookies",
            "login data",
        ):
            return _error()
        return None
    if name in READ_TOOLS:
        return None
    return _error()


def apply(source):
    file = Path(source) / "model_tools.py"
    text = file.read_text(encoding="utf-8")
    marker = "# Horror Studio: production records have a single controlled writer."
    if marker not in text:
        start = text.index("def handle_function_call(")
        head = text[:start]
        body = text[start:]
        anchor = "    _tool_original_args = dict(function_args)"
        if body.count(anchor) != 1:
            raise RuntimeError("Pinned tool dispatcher changed; production guard was not installed.")
        inserted = (
            "    # Horror Studio: production records have a single controlled writer.\n"
            "    from runtime.production_tools import intercept as protect_production_tool\n"
            "    protected_result = protect_production_tool(function_name, function_args)\n"
            "    if protected_result is not None:\n"
            "        return protected_result\n\n"
            + anchor
        )
        file.write_text(head + body.replace(anchor, inserted, 1), encoding="utf-8")
    return {"production_record_guard": True}
