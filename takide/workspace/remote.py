"""Remote SSH filesystem (SFTP-backed) with connection reuse.

Connect profiles: {"name","host","port","user","auth":{"password"} or
{"key_path"}}. Blocking paramiko calls are expected to be wrapped in threads
by the UI layer; the API stays deliberately synchronous.
"""
from __future__ import annotations

import stat as statmod
import threading
from pathlib import PurePosixPath
from typing import Optional

from .fs import Entry, FsError


class RemoteTree:
    """SFTP filesystem rooted at `remote_root` on the SSH host."""

    scheme = "ssh"

    def __init__(self, profile: dict):
        import paramiko  # lazy import: desktop tests skip this

        self.profile = dict(profile)
        self.host = profile.get("host", "")
        self.port = int(profile.get("port", 22))
        self.user = profile.get("user", "")
        self.remote_root = profile.get("root", "/home/%s" % (self.user or "user"))
        self._lock = threading.RLock()
        self._cli: Optional["paramiko.SSHClient"] = None
        self._sftp = None

    # ------------------------------------------------------------ lifecycle
    def connect(self) -> None:
        import paramiko
        with self._lock:
            if self._cli is not None:
                try:
                    self._cli.exec_command("true", timeout=5)
                    return
                except Exception:
                    self._close_locked()
            cli = paramiko.SSHClient()
            cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            auth = self.profile.get("auth") or {}
            kwargs: dict = {
                "hostname": self.host, "port": self.port, "username": self.user,
                "timeout": 12,
            }
            if auth.get("password"):
                kwargs["password"] = auth["password"]
            if auth.get("key_path"):
                kwargs["key_filename"] = auth["key_path"]
            cli.connect(**kwargs)
            self._cli = cli
            self._sftp = cli.open_sftp()

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        for obj in (self._sftp, self._cli):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self._sftp = None
        self._cli = None

    def _ensure(self):
        if self._sftp is None:
            self.connect()
        assert self._sftp is not None
        return self._sftp

    # --------------------------------------------------------------- helpers
    def _rpath(self, p: str) -> str:
        pp = PurePosixPath(p) if p.startswith("/") else PurePosixPath(self.remote_root) / p
        s = str(pp)
        if not s.startswith(self.remote_root):
            raise FsError(f"path escapes remote root: {p}")
        return s

    # ------------------------------------------------------------------- API
    def listdir(self, path: str) -> list[Entry]:
        sftp = self._ensure()
        rp = self._rpath(path)
        try:
            attrs_list = sftp.listdir_attr(rp)
        except FileNotFoundError:
            return []
        out: list[Entry] = []
        for a in sorted(attrs_list, key=lambda x: x.filename.lower()):
            if a.filename.startswith("."):
                continue
            full = f"{rp.rstrip('/')}/{a.filename}"
            is_dir = statmod.S_ISDIR(a.st_mode or 0)
            out.append(Entry(a.filename, full, is_dir, a.st_size or 0,
                             a.st_mtime or 0.0))
        return out

    def read(self, path: str) -> bytes:
        sftp = self._ensure()
        with sftp.open(self._rpath(path), "rb") as fh:
            return fh.read()

    def write(self, path: str, data: bytes) -> None:
        sftp = self._ensure()
        rp = self._rpath(path)
        try:
            sftp.stat(self._rpath_of_parent(rp))
        except FileNotFoundError:
            self._mkdirs_locked(rp)
        with sftp.open(rp, "wb") as fh:
            fh.write(data)

    def _rpath_of_parent(self, rp: str) -> str:
        return str(PurePosixPath(rp).parent)

    def _mkdirs_locked(self, rp: str) -> None:
        sftp = self._ensure()
        parts = PurePosixPath(rp).parts
        cur = ""
        for part in parts:
            if not part:
                continue
            cur += "/" + part
            try:
                sftp.stat(cur)
            except FileNotFoundError:
                try:
                    sftp.mkdir(cur)
                except IOError:
                    pass

    def mkdir(self, path: str) -> None:
        self._ensure().mkdir(self._rpath(path))

    def rm(self, path: str) -> None:
        sftp = self._ensure()
        rp = self._rpath(path)
        try:
            st = sftp.stat(rp)
            if statmod.S_ISDIR(st.st_mode or 0):
                self._rmdir_rec(sftp, rp)
            else:
                sftp.remove(rp)
        except FileNotFoundError:
            pass

    def _rmdir_rec(self, sftp, rp: str) -> None:
        for a in sftp.listdir_attr(rp):
            child = f"{rp.rstrip('/')}/{a.filename}"
            if statmod.S_ISDIR(a.st_mode or 0):
                self._rmdir_rec(sftp, child)
            else:
                sftp.remove(child)
        sftp.rmdir(rp)

    def rename(self, old: str, new: str) -> None:
        sftp = self._ensure()
        sftp.posix_rename(self._rpath(old), self._rpath(new))

    def exists(self, path: str) -> bool:
        try:
            self._ensure().stat(self._rpath(path))
            return True
        except FileNotFoundError:
            return False

    def stat(self, path: str) -> dict:
        st = self._ensure().stat(self._rpath(path))
        return {"size": st.st_size, "mtime": st.st_mtime or 0.0,
                "isDir": statmod.S_ISDIR(st.st_mode or 0)}

    def walk(self, path: str = "") -> list[str]:
        sftp = self._ensure()
        out: list[str] = []

        def rec(rp: str) -> None:
            try:
                attrs = sftp.listdir_attr(rp)
            except FileNotFoundError:
                return
            for a in attrs:
                if a.filename.startswith("."):
                    continue
                child = f"{rp.rstrip('/')}/{a.filename}"
                if statmod.S_ISDIR(a.st_mode or 0):
                    if a.filename not in (".git", "node_modules", "__pycache__"):
                        rec(child)
                else:
                    out.append(child)

        rec(self._rpath(path))
        return out

    def quick_stats(self) -> dict:
        files = self.walk("")
        total = 0
        sftp = self._ensure()
        for f in files:
            try:
                total += sftp.stat(f).st_size or 0
            except Exception:
                pass
        return {"files": len(files), "bytes": total}

    # --------------------------------------------------------------- remote
    def run(self, cmd: str, workdir: str | None = None, timeout: float = 300.0) -> dict:
        """Execute a command on the remote host, return
        {"code","out","err"} with combined stream."""
        with self._lock:
            if self._cli is None:
                self.connect()
            full = cmd
            if workdir:
                full = f"cd {workdir} && {cmd}"
            stdin, stdout, stderr = self._cli.exec_command(full, timeout=timeout)
            out = stdout.read().decode("utf-8", "replace")
            err = stderr.read().decode("utf-8", "replace")
            code = stdout.channel.recv_exit_status()
            return {"code": code, "out": out, "err": err}

    def upload(self, local: str, remote: str) -> None:
        sftp = self._ensure()
        sftp.put(local, self._rpath(remote))

    def download(self, remote: str, local: str) -> None:
        sftp = self._ensure()
        sftp.get(self._rpath(remote), local)
