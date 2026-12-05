"""Application settings persisted as JSON in the app documents directory."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, List, Optional

DEFAULTS: dict[str, Any] = {
    "ui_language": "en",            # "en" | "fa" | "both"
    "theme_mode": "dark",
    "font_size": 14,
    "tab_size": 4,
    "word_wrap": False,
    "minimap": True,
    "auto_save_minutes": 2,
    "recent_workspaces": [],
    "git": {"username": "", "email": ""},
    "github": {"pat": "", "user": ""},
    "termux": {"enabled": True, "bridge_port": 9099, "allow_pkg_install": True},
    "remote_hosts": [],            # list of {name, host, port, user, auth}
    "runtimes": {},                # runtime id -> {"version": str, "installed": bool}
    "editor_engine": "hybrid",     # "monaco" | "native" | "hybrid"
    "large_file_kb": 512,          # above this, hybrid switches to native editor
    "last_opened": [],
}


class Settings:
    def __init__(self, path: Path):
        self.path = path
        self._data: dict[str, Any] = dict(DEFAULTS)
        self._listeners: List[Callable[[str, Any], None]] = []
        self._load()

    # ---------------------------------------------------------------- basic
    def _load(self) -> None:
        try:
            if self.path.exists():
                stored = json.loads(self.path.read_text("utf-8"))
                if isinstance(stored, dict):
                    self._data.update(stored)
        except Exception:
            pass  # corrupt file -> keep defaults

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), "utf-8")
        os.replace(tmp, self.path)

    def on_change(self, cb: Callable[[str, Any], None]) -> None:
        self._listeners.append(cb)

    # ------------------------------------------------------------- accessors
    def get(self, key: str, default: Any = None) -> Any:
        cur: Any = self._data
        for part in key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur

    def set(self, key: str, value: Any, save: bool = True) -> None:
        parts = key.split(".")
        cur = self._data
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value
        if save:
            self.save()
        for cb in self._listeners:
            try:
                cb(key, value)
            except Exception:
                pass

    # ----------------------------------------------------------- helpers
    def add_recent_workspace(self, path: str) -> None:
        recents: List[str] = list(self.get("recent_workspaces", []) or [])
        if path in recents:
            recents.remove(path)
        recents.insert(0, path)
        self.set("recent_workspaces", recents[:12])

    def remember_opened(self, doc_path: str) -> None:
        opened: List[str] = list(self.get("last_opened", []) or [])
        if doc_path in opened:
            opened.remove(doc_path)
        opened.insert(0, doc_path)
        self.set("last_opened", opened[:24])

    def upsert_remote_host(self, host: dict) -> None:
        hosts: List[dict] = list(self.get("remote_hosts", []) or [])
        hosts = [h for h in hosts if h.get("name") != host.get("name")]
        hosts.append(host)
        self.set("remote_hosts", hosts)

    def runtime_state(self, rid: str) -> dict:
        return (self.get("runtimes", {}) or {}).get(rid, {})

    def set_runtime_state(self, rid: str, **fields) -> None:
        runtimes = dict(self.get("runtimes", {}) or {})
        cur = dict(runtimes.get(rid, {}))
        cur.update(fields)
        runtimes[rid] = cur
        self.set("runtimes", runtimes)

    def del_remote_host(self, name: str) -> Optional[dict]:
        hosts: List[dict] = list(self.get("remote_hosts", []) or [])
        removed = next((h for h in hosts if h.get("name") == name), None)
        self.set("remote_hosts", [h for h in hosts if h.get("name") != name])
        return removed
