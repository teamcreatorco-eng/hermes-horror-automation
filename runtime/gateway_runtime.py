"""Background gateway entrypoint: TLS trust, Telegram callbacks, and Playwright readiness."""
import json
import os
from pathlib import Path
import runpy
import site
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
venv = Path(os.environ["VIRTUAL_ENV"])
_site_pkg = venv / "Lib/site-packages"
if os.name != "nt" and not _site_pkg.is_dir() and (venv / "lib").is_dir():
    _site_pkg = next(iter(sorted((venv / "lib").glob("python*/site-packages"))), _site_pkg)
site.addsitedir(str(_site_pkg))
home = Path(os.environ["HERMES_HOME"])
log = home / "logs/gateway-stdio.log"
log.parent.mkdir(parents=True, exist_ok=True)
if sys.stdout is None:
    sys.stdout = open(log, "a", encoding="utf-8", buffering=1)
if sys.stderr is None:
    sys.stderr = sys.stdout

from runtime.manage import profile_env

profile_env()

from runtime.gallery_patch import apply as patch_gallery
from runtime.workflow_integrity import apply as patch_workflow
from runtime.production_tools import apply as patch_production_tools
from runtime.run_lifecycle import apply as patch_lifecycle

patch_gallery(root / ".local/runtime/hermes-agent")
patch_workflow(root / ".local/runtime/hermes-agent")
patch_production_tools(root / ".local/runtime/hermes-agent")
patch_lifecycle(root / ".local/runtime/hermes-agent")

try:
    import playwright  # noqa: F401
    playwright_ready = True
except ImportError as exc:
    rerun = "onboard.ps1" if os.name == "nt" else "onboard.sh"
    raise RuntimeError(f"Python Playwright is missing in the runtime venv. Rerun {rerun}.") from exc

from runtime.asset_evidence import instruction_status
from runtime.browser_session import current_desktop_name

desktop_name = current_desktop_name()
instructions = instruction_status(root / "skills/horror-studio/SKILL.md", home / "skills/horror-studio/SKILL.md")
(home / "runtime-health.json").write_text(
    json.dumps(
        {
            "pid": os.getpid(),
            "desktop": desktop_name,
            "desktop_visible": (desktop_name is None or desktop_name.casefold() == "default"),
            "playwright_ready": playwright_ready,
            "tls_verification": True,
            "instructions": instructions,
            "telegram_scene_multiselect": True,
            "repository_skill_guard": True,
            "raw_generation_guard": True,
            "fresh_generation_routing": True,
            "production_record_guard": True,
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
sys.argv = ["hermes", "gateway", "run"]
runpy.run_module("hermes_cli.main", run_name="__main__")
