"""Project management: the user's ONLY workspace model.

All work lives in app-scoped storage under default_workspace_root()/
<project-name>/ — one folder per project, no workspace picking, no
storage permissions, nothing to grant in Android Settings. The user
creates projects and switches between them; that is the whole model.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path

from .platform import default_workspace_root
from .settings import Settings

DEFAULT_PROJECT = "Default"
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def projects_root() -> Path:
    """Parent folder of all projects (app-scoped, always writable)."""
    root = default_workspace_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return root


def sanitize_project_name(raw: str) -> str:
    """Folder-safe project name: strip path separators/control chars,
    collapse whitespace, cap length. Empty → 'Project'."""
    name = _BAD_CHARS.sub("_", (raw or "").strip()).strip()
    name = re.sub(r"\s+", " ", name)
    if name in (".", ".."):
        name = "Project"
    return (name or "Project")[:60]


def list_projects() -> list[str]:
    """All project folder names, sorted; [] when none exist yet."""
    try:
        return sorted(
            p.name for p in projects_root().iterdir()
            if p.is_dir() and not p.name.startswith("."))
    except Exception:
        return []


def create_project(name: str, settings: Settings) -> str:
    """Create a project folder (with a starter main.py + README) and
    make it the active one. Returns the final folder name — uniquified
    as 'name (2)', 'name (3)' … when the name is taken."""
    root = projects_root()
    base = sanitize_project_name(name)
    final, i = base, 2
    while (root / final).exists():
        final = f"{base} ({i})"
        i += 1
    proj = root / final
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "main.py").write_text(
        'print("hello from TakIDE")\n', "utf-8")
    (proj / "README.md").write_text(
        f"# {final}\n\nCreated with TakIDE.\n", "utf-8")
    set_active_project(final, settings)
    return final


def delete_project(name: str, settings: Settings) -> None:
    """Remove a project folder entirely. Never leaves the app without
    an active project: if the deleted one was active, the next
    active_project() call auto-falls-back (or recreates Default)."""
    name = sanitize_project_name(name)
    proj = projects_root() / name
    try:
        shutil.rmtree(proj)
    except Exception:
        try:
            proj.rmdir()
        except Exception:
            pass
    if settings.get("active_project") == name:
        settings.set("active_project", None)


def rename_project(name: str, new_name: str, settings: Settings) -> str:
    """Rename a project folder; keeps it active if it was. Returns the
    final new name (uniquified if needed)."""
    root = projects_root()
    old = sanitize_project_name(name)
    new = sanitize_project_name(new_name)
    src = root / old
    if not src.is_dir() or old == new:
        return old
    final, i = new, 2
    while (root / final).exists():
        final = f"{new} ({i})"
        i += 1
    src.rename(root / final)
    if settings.get("active_project") == old:
        set_active_project(final, settings)
    return final


def set_active_project(name: str, settings: Settings) -> None:
    settings.set("active_project", name)
    settings.save()


def active_project(settings: Settings) -> str:
    """The project to open on launch: the saved one if its folder still
    exists, else the first existing one, else a fresh 'Default'.

    Never raises: if the storage root is unwritable (should be
    impossible — default_workspace_root only returns write-probed
    candidates — but a read-only filesystem or a full disk can still
    bite), degrade to the Default NAME and let open_workspace surface
    the error as a status message instead of the flet crash screen."""
    saved = settings.get("active_project")
    projects = list_projects()
    if saved and saved in projects:
        return saved
    if projects:
        set_active_project(projects[0], settings)
        return projects[0]
    try:
        return create_project(DEFAULT_PROJECT, settings)
    except Exception:
        return DEFAULT_PROJECT


def active_project_dir(settings: Settings) -> Path:
    """Directory of the active project (created if missing)."""
    name = active_project(settings)
    d = projects_root() / name
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d
