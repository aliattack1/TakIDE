"""Runtime platform helpers: Android detection, Termux paths, intent amicus.

Everything here must be import-safe on desktop Linux so tests run headless.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

try:  # stdlib only; paramiko imported lazily elsewhere
    import socket
except Exception:  # pragma: no cover
    socket = None  # type: ignore

# The applicationId of the built APK (flet derives it from pyproject's
# org + project name: com.takide + TakIDE → com.takide.takide).
APP_PACKAGE = "com.takide.takide"

# app-scoped storage root override, set by main.py from flet's
# StoragePaths.get_application_documents_directory() once it resolves —
# the most reliable "app storage" anchor there is. platform detection
# below is the fallback when that service is unavailable.
_WORKSPACE_ROOT_OVERRIDE: Path | None = None


def set_workspace_root(path: str | Path | None) -> None:
    """Pin the projects root to the given app-storage directory (called
    by main.py after StoragePaths resolves the app documents dir); pass
    None to un-pin and fall back to platform detection."""
    global _WORKSPACE_ROOT_OVERRIDE
    _WORKSPACE_ROOT_OVERRIDE = Path(path) if path is not None else None


def _package_from_cmdline(data: bytes) -> str | None:
    """Android app package name from /proc/self/cmdline content, or None.

    The app process (and the serious_python interpreter forked inside
    it) carries the package name as its process name, e.g.
    'com.takide.takide' or 'com.takide.takide:python'. Termux processes
    show an exec PATH (/data/data/com.termux/files/usr/bin/python) —
    those are NOT this app, so only slash-free com./ir./org. tokens
    count (plus /data/data/<pkg> exec paths for other apps' runtimes)."""
    for raw in data.split(b"\0"):
        if not raw:
            continue
        s = raw.decode("utf-8", "replace").strip()
        if not s:
            continue
        # strip the Android process suffix ('pkg:python', 'pkg:gpu')
        s = s.split(":")[0]
        if "/" not in s and re.match(r"^(com|ir|org|net|io)\.[\w.]+$", s):
            return s
        m = re.search(r"/data/(?:data|user)/\d+/(com\.[\w.]+)/", s)
        if m and "/files/" not in s:
            return m.group(1)
    return None


def _android_package() -> str | None:
    """Package name of the running Android app, best-effort, or None."""
    try:
        with open("/proc/self/cmdline", "rb") as f:
            return _package_from_cmdline(f.read())
    except Exception:
        return None


def is_android() -> bool:
    """True when running inside Android (app process or Termux).

    The old module-level check missed the real app process: ANDROID_ROOT
    is not exported to it, and it probed /system/bin/link64 — a typo for
    linker64 — so detection failed, the desktop branch ran, and startup
    died on mkdir /data/TakProjects (Errno 13). Now: env markers, the
    real linker paths, or a package name in our own cmdline."""
    if sys.platform != "linux":
        return False
    if "ANDROID_ROOT" in os.environ or "ANDROID_DATA" in os.environ:
        return True
    if any(os.path.exists(p) for p in
           ("/system/bin/linker64", "/system/bin/linker", "/system/etc")):
        return True
    return _android_package() is not None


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


def _probe_writable(base: Path) -> bool:
    """base is usable as a projects root only if we can create it AND
    create a file inside it (tests run with a throwaway HOME)."""
    try:
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=base, prefix=".probe-"):
            pass
        return True
    except Exception:
        return False


def default_workspace_root() -> Path:
    """The ONLY place user projects live on this device: app-scoped
    storage. All projects are subfolders of this root (see
    core/projects.py) — the user never picks a workspace location.

    Every candidate is write-PROBED and the first writable one wins, so
    an unwritable candidate (the on-device EPERM on /data/TakProjects —
    HOME is /data in the app process and ANDROID detection failed —)
    can never crash startup again: we fall through to the next one and
    only ever return a directory we just verified we can write to.
    Order on Android (all zero-permission app storage):
      1. the app documents dir pinned by main.py (StoragePaths service)
      2. Android/data/<package>/files (external app storage)
      3. /data/data/<package>/files (internal app storage)
    Desktop/Termux keep the previous layout (~/TakProjects, ~/projects).
    """
    if _WORKSPACE_ROOT_OVERRIDE is not None:
        return _WORKSPACE_ROOT_OVERRIDE
    if is_android():
        pkg = _android_package() or APP_PACKAGE
        home = os.environ.get("HOME") or ""
        cands = []
        if home and "/data/data" in home:
            # HOME already points inside app storage (some runtimes)
            cands.append(Path(home) / "projects")
        cands.append(Path(f"/storage/emulated/0/Android/data/{pkg}/files/projects"))
        cands.append(Path(f"/data/data/{pkg}/files/projects"))
        cands.append(Path(f"/data/user/0/{pkg}/files/projects"))
        for cand in cands:
            if _probe_writable(cand):
                return cand
        # nothing writable? last resort: TEMPDIR (always app-scoped on
        # Android, vanishes with the process) — better than a crash
        return Path(tempfile.gettempdir()) / "takide"
    home = Path.home()
    if is_termux_env():
        return home / "projects"
    root = home / "TakProjects"
    if _probe_writable(root):
        return root
    return Path(tempfile.gettempdir()) / "takide-projects"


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
