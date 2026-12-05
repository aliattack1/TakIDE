"""Workspace filesystem abstraction: local dirs and remote SSH hosts expose
the same async-free interface (blocking calls wrapped by the UI in threads).

RemoteTree keeps an SFTP connection (paramiko) and mirrors the API used by
LocalTree: listdir, read, write, mkdir, rm, rename, stat, exists.
"""
from __future__ import annotations

import os
import shutil
import stat as statmod
import time
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from ..core.events import bus, EV_STATUS
from ..core.platform import human_size


class Entry:
    __slots__ = ("name", "path", "is_dir", "size", "mtime", "children")

    def __init__(self, name: str, path: str, is_dir: bool,
                 size: int = 0, mtime: float = 0.0, children: int = 0):
        self.name = name
        self.path = path
        self.is_dir = is_dir
        self.size = size
        self.mtime = mtime
        self.children = children

    def as_dict(self) -> dict:
        return {
            "name": self.name, "path": self.path, "isDir": self.is_dir,
            "size": self.size, "mtime": self.mtime, "children": self.children,
            "sizeLabel": human_size(self.size) if not self.is_dir else "",
        }


class FsError(Exception):
    pass


# --------------------------------------------------------------------- local
class LocalTree:
    """Local filesystem rooted at `root`; all paths are absolute strings."""

    scheme = "local"

    def __init__(self, root: str):
        self.root = str(Path(root).resolve())
        if not os.path.isdir(self.root):
            raise FsError(f"not a directory: {self.root}")

    def _resolve(self, p: str) -> Path:
        full = Path(p) if os.path.isabs(p) else Path(self.root) / p
        rp = full.resolve()
        if not str(rp).startswith(self.root):
            raise FsError(f"path escapes workspace: {p}")
        return rp

    def listdir(self, path: str) -> list[Entry]:
        base = self._resolve(path)
        out: list[Entry] = []
        try:
            names = os.listdir(base)
        except FileNotFoundError:
            return []
        for name in sorted(names, key=str.lower):
            if name.startswith("."):
                continue  # hide dotfiles in the tree like VSCode does
            full = base / name
            try:
                st = full.stat()
            except OSError:
                continue
            is_dir = statmod.S_ISDIR(st.st_mode)
            out.append(Entry(name, str(full), is_dir, st.st_size, st.st_mtime))
        return out

    def read(self, path: str) -> bytes:
        p = self._resolve(path)
        return p.read_bytes()

    def write(self, path: str, data: bytes) -> None:
        p = self._resolve(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write via temp file + rename. On Android scoped storage
        # (/storage/emulated/0/...) creating NEW files is permitted only
        # through media-store APIs, so BOTH the tmp file creation and the
        # rename can EPERM even when the directory is listable. Fall back
        # to writing the target directly; if that fails too, raise with
        # an actionable message (workspace should live in app storage).
        tmp = p.with_suffix(p.suffix + ".takide-tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, p)
        except PermissionError:
            try:
                tmp.unlink()
            except OSError:
                pass
            p.write_bytes(data)

    def mkdir(self, path: str) -> None:
        self._resolve(path).mkdir(parents=True, exist_ok=True)

    def rmdir(self, path: str) -> None:
        self._resolve(path).rmdir()

    def rm(self, path: str) -> None:
        p = self._resolve(path)
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()

    def rename(self, old: str, new: str) -> None:
        po, pn = self._resolve(old), self._resolve(new)
        po.parent.mkdir(parents=True, exist_ok=True)
        os.replace(po, pn)

    def exists(self, path: str) -> bool:
        return self._resolve(path).exists()

    def stat(self, path: str) -> dict:
        st = self._resolve(path).stat()
        return {"size": st.st_size, "mtime": st.st_mtime,
                "isDir": statmod.S_ISDIR(st.st_mode)}

    def walk(self, path: str = "") -> list[str]:
        out: list[str] = []
        base = self._resolve(path)
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames
                           if d not in (".git", "node_modules", "__pycache__")]
            for f in filenames:
                if not f.startswith("."):
                    out.append(str(Path(dirpath) / f))
        return out

    def quick_stats(self) -> dict:
        total_files = 0
        total_bytes = 0
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames
                           if d not in (".git", "node_modules", "__pycache__")]
            for f in filenames:
                fp = Path(dirpath) / f
                try:
                    total_bytes += fp.stat().st_size
                    total_files += 1
                except OSError:
                    pass
        return {"files": total_files, "bytes": total_bytes}
