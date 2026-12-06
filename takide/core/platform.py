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

# The applicationId of the built APK. flet derives it from pyproject's
# [tool.flet] org + project name (org="com.takide", project="TakIDE" →
# com.takide.takide — case-folded and joined with another dot). This is
# what Android Settings shows the app under, and the ONLY valid value
# for package:<id> deep links such as the all-files-access settings
# screen; a wrong id opens a dead settings page with no toggle.
# (Myket store listing uses a different id, com.takide.app — see
# integrations/myket.py.)
APP_ID = "com.takide.takide"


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


def is_scoped_storage(path: str | Path) -> bool:
    """True when `path` is Android shared/scoped storage (sdcard paths).

    On Android 11+ a non-system app cannot create/rename arbitrary files
    there without MANAGE_EXTERNAL_STORAGE ("All files access"); writes
    come back as EPERM "Operation not permitted" even though the
    directory lists fine. The UI uses this to steer the user to
    app-private storage (or warn loudly when they insist).
    """
    s = str(path)
    return s.startswith("/storage/emulated") or s.startswith("/sdcard") \
        or s.startswith("/storage/self/primary") or s.startswith("/mnt/media_rw")


def default_workspace_root() -> Path:
    """Where new projects/workspaces live on this device.

    Android: prefer app-private storage — HOME under the app's own
    /data/data dir (set by serious_python) or the app documents dir both
    write fine. /storage/emulated/0 (shared storage) can NOT create
    files without All-files-access, which is exactly the EPERM the
    user hit on 'untitled.py.takide-tmp'; it is only a last resort.
    """
    if is_android():
        # 1) app-private home (serious_python sets HOME)
        home = os.environ.get("HOME")
        if home and "/data/data" in home:
            cand = Path(home) / "projects"
            try:
                cand.mkdir(parents=True, exist_ok=True)
                return cand
            except Exception:
                pass
        # 2) public sdcard projects dir — readable, and usually writable
        #    for app-created files, but NOT for new files without
        #    All-files-access; callers warn via is_scoped_storage().
        sd = Path("/storage/emulated/0/TakIDE")
        try:
            sd.mkdir(parents=True, exist_ok=True)
            return sd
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
