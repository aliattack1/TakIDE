"""Runtime platform helpers: Android detection, Termux paths, intent amicus.

Everything here must be import-safe on desktop Linux so tests run headless.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path

try:  # stdlib only; paramiko imported lazily elsewhere
    import socket
except Exception:  # pragma: no cover
    socket = None  # type: ignore

ANDROID = sys.platform == "linux" and "ANDROID_ROOT" in os.environ \
    or os.path.exists("/system/bin/link64") or os.path.exists("/data/data/com.termux")


def is_android() -> bool:
    return ANDROID


def is_termux_env() -> bool:
    return "TERMUX_VERSION" in os.environ or "com.termux" in os.environ.get(
        "PREFIX", ""
    )


def termux_prefix() -> Path | None:
    """Termux files prefix, e.g. /data/data/com.termux/files/usr."""
    if is_termux_env():
        p = os.environ.get("PREFIX")
        if p:
            return Path(p)
    for cand in ("/data/data/com.termux/files/usr",):
        if os.path.isdir(cand):
            return Path(cand)
    return None


def termux_apps_dir() -> Path | None:
    for cand in ("/data/data/com.termux/files/home",):
        if os.path.isdir(cand):
            return Path(cand)
    if is_termux_env():
        return Path.home()
    return None


def default_workspace_root() -> Path:
    """The ONLY place user projects live on this device: app-scoped
    storage. All projects are subfolders of this root (see
    core/projects.py) — the user never picks a workspace location.

    Android: HOME under the app's own /data/data dir (set by
    serious_python) needs zero permissions and always accepts file
    creation — the /storage/emulated/0 shared-storage EPERM on
    'untitled.py.takide-tmp' came from letting workspaces land there,
    so that option is gone entirely (no picker, no migration, no
    All-files-access request — nothing to grant in Android Settings).
    """
    if is_android():
        home = os.environ.get("HOME")
        base = Path(home) if home and "/data/data" in home else Path.home()
        cand = base / "projects"
        try:
            cand.mkdir(parents=True, exist_ok=True)
            return cand
        except Exception:
            return Path("/data/local/tmp/takide")
    home = Path.home()
    if is_termux_env():
        return Path(home) / "projects"
    return home / "TakProjects"


def run_termux_api(*args: str, timeout: float = 10.0) -> tuple[bool, str]:
    """Run `termux-api <args>` if the binary exists. Returns (ok, output)."""
    exe = shutil.which("termux-api")
    if not exe:
        return False, "termux-api not found"
    try:
        cp = subprocess.run(
            [exe, *args], capture_output=True, text=True, timeout=timeout
        )
        return cp.returncode == 0, (cp.stdout or "") + (cp.stderr or "")
    except Exception as exc:
        return False, str(exc)


def termux_run_command_intent(
    script_id: str,
    executable: str,
    args: list[str] | None = None,
    workdir: str | None = None,
) -> str:
    """Build the `am broadcast ... RunCommand` command string used to ask
    Termux:Tasker (or Termux itself) to execute a command.

    Requires the Termux:Tasker app (com.termux.tasker) installed and the
    `allow-external-apps` toggle enabled in Termux. Returns the shell command
    to run via `adb`-less `am` on device.
    """
    q = urllib.parse.quote
    parts = [
        "am", "broadcast",
        "--user", "0",
        "-n", "com.termux.tasker/com.termux.tasker.RunCommandService",
        "-a", "com.termux.RUN_COMMAND",
        "--es", "com.termux.RUN_COMMAND_PATH", q(executable),
        "--es", "com.termux.RUN_COMMAND_ARGUMENTS", q(" ".join(args or [])),
        "--ez", "com.termux.RUN_COMMAND_BACKGROUND", "true",
    ]
    if workdir:
        parts += ["--es", "com.termux.RUN_COMMAND_WORKDIR", q(workdir)]
    parts += ["--es", "com.termux.RUN_COMMAND_SHELL_SCRIPT", q(script_id)]
    return " ".join(parts)


def has_termux_api_app() -> bool:
    """True when termux-api CLI is present (implies Termux:API app)."""
    return shutil.which("termux-api") is not None


def human_size(n: int | float) -> str:
    x = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if x < 1024 or unit == "GB":
            return f"{x:.0f}{unit}" if unit == "B" else f"{x:.1f}{unit}"
        x /= 1024
    return f"{x:.1f}TB"


VERSION_RE = re.compile(r"(\d+(?:\.\d+){0,3})")


def first_version(text: str) -> str | None:
    m = VERSION_RE.search(text or "")
    return m.group(1) if m else None
