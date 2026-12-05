"""VSIX extension manager backed by Open VSX (the open marketplace used by
VSCode-adjacent editors; standard VSCode VSIX format).

Search -> download .vsix -> unzip -> parse package.json -> apply:
  * themes      (workbench color customizations -> editor page CSS vars)
  * grammars    (TextMate .tmLanguage.json -> Monaco monaco.language register)
  * snippets    (JSON snippets -> Monaco completion provider)
  * keybindings (keybindings.json -> Monaco keybinding rules)

Extensions are stored under <app-docs>/takide/extensions/<ext.id>/.
The editor page fetches the applied bundle via /api/extensions/bundle.
"""
from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path
from typing import Optional

import requests

from ..core.events import bus, EV_EXT_INSTALLED
from ..core.platform import human_size

OPEN_VSX = "https://open-vsx.org/api"
TIMEOUT = 25


class VsixError(Exception):
    pass


class Extension:
    def __init__(self, meta: dict, root: Path):
        self.meta = meta
        self.root = root

    @property
    def id(self) -> str:
        return f"{self.meta.get('publisher', '')}.{self.meta.get('name', '')}"

    @property
    def label(self) -> str:
        return self.meta.get("displayName") or self.meta.get("name", "?")

    def as_dict(self) -> dict:
        m = self.meta
        return {
            "id": self.id, "label": self.label,
            "version": m.get("version", ""), "description": m.get("description", ""),
            "publisher": m.get("publisher", ""),
            "categories": m.get("categories", []),
            "icon": self._icon_rel(),
        }

    def _icon_rel(self) -> Optional[str]:
        icon = self.meta.get("icon") or ""
        if icon:
            return str(Path(icon).as_posix())
        return None


class ExtensionManager:
    def __init__(self, store_dir: Path, on_log=None):
        self.store = Path(store_dir)
        self.store.mkdir(parents=True, exist_ok=True)
        self.on_log = on_log or (lambda m: None)

    # ------------------------------------------------------------- search
    def search(self, query: str, size: int = 30) -> list[dict]:
        if not query.strip():
            return []
        r = requests.get(
            f"{OPEN_VSX}/-/search", params={"query": query, "size": size, "sortBy": "downloadCount"},
            timeout=TIMEOUT,
        )
        r.raise_for_status()
        data = r.json().get("extensions", [])
        out = []
        for e in data:
            m = e.get("name") and e or {}
            out.append({
                "id": f"{e.get('publisher',{}).get('name','')}.{e.get('name','')}",
                "name": e.get("name", ""),
                "label": e.get("displayName") or e.get("name", ""),
                "publisher": e.get("publisher", {}).get("name", ""),
                "version": e.get("version", ""),
                "description": (e.get("description") or "")[:140],
                "avgRating": e.get("averageRating"),
                "downloadCount": e.get("downloadCount"),
                "timestamp": e.get("timestamp", ""),
                "url": e.get("url", ""),
            })
        return out

    def get_metadata(self, ext_id: str) -> dict:
        pub, _, name = ext_id.partition(".")
        r = requests.get(f"{OPEN_VSX}/{pub}/{name}", timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()

    # ------------------------------------------------------------ download
    def download_vsix(self, ext_id: str, version: str = "") -> Path:
        pub, _, name = ext_id.partition(".")
        ver = version or self.get_metadata(ext_id).get("version", "")
        url = f"{OPEN_VSX}/{pub}/{name}/{ver}/file/{name}-{ver}.vsix"
        self.on_log(f"downloading {url}")
        r = requests.get(url, timeout=180, stream=True)
        r.raise_for_status()
        dest = self.store / "downloads" / f"{name}-{ver}.vsix"
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(64 * 1024):
                if chunk:
                    fh.write(chunk)
        return dest

    # ---------------------------------------------------------------- install
    def install(self, ext_id: str, version: str = "") -> Optional[Extension]:
        """Download + unzip + parse package.json; returns the Extension."""
        vsix = self.download_vsix(ext_id, version)
        root = self.store / ext_id.replace(".", "-", 1)
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True)
        with zipfile.ZipFile(vsix) as zf:
            for member in zf.namelist():
                if member.startswith("extension/"):
                    zf.extract(member, root)
        ext_dir = root / "extension"
        pj = ext_dir / "package.json"
        if not pj.is_file():
            raise VsixError("package.json missing in VSIX")
        meta = json.loads(pj.read_text("utf-8"))
        ext = Extension(meta, ext_dir)
        bus.publish(EV_EXT_INSTALLED, ext=ext.id, version=meta.get("version"))
        self.on_log(f"installed {ext.id} {meta.get('version')}")
        return ext

    def uninstall(self, ext_id: str) -> bool:
        root = self.store / ext_id.replace(".", "-", 1)
        if root.is_dir():
            shutil.rmtree(root)
            return True
        return False

    def list_installed(self) -> list[dict]:
        out = []
        if not self.store.is_dir():
            return out
        for child in sorted(self.store.iterdir()):
            pj = child / "extension" / "package.json"
            if pj.is_file():
                try:
                    meta = json.loads(pj.read_text("utf-8"))
                    e = Extension(meta, child / "extension")
                    out.append(e.as_dict())
                except Exception:
                    continue
        return out

    # ------------------------------------------------------------- payload
    def build_bundle(self) -> dict:
        """Everything Monaco needs from all installed extensions:
        themes (colors), grammars, snippets, keybindings."""
        themes, grammars, snippets, keybindings = [], [], [], []
        for child in self.store.iterdir():
            ext_dir = child / "extension"
            pj = ext_dir / "package.json"
            if not pj.is_file():
                continue
            try:
                meta = json.loads(pj.read_text("utf-8"))
            except Exception:
                continue
            ident = f"{meta.get('publisher','')}.{meta.get('name','')}"
            contributes = meta.get("contributes") or {}
            for th in contributes.get("themes") or []:
                path = (ext_dir / th.get("path", "")).resolve()
                if path.is_file() and path.suffix == ".json":
                    try:
                        themes.append({
                            "id": th.get("id") or th.get("label", "theme"),
                            "label": th.get("label", th.get("id", "theme")),
                            "kind": th.get("type", th.get("uiTheme", "vs-dark")),
                            "path": str(path),
                        })
                    except Exception:
                        pass
            for gr in contributes.get("grammars") or []:
                path = (ext_dir / gr.get("path", "")).resolve()
                if path.is_file():
                    grammars.append({
                        "language": gr.get("language", ""),
                        "scopeName": gr.get("scopeName", ""),
                        "path": str(path),
                    })
            for sn in contributes.get("snippets") or []:
                path = (ext_dir / sn.get("path", "")).resolve()
                if path.is_file():
                    try:
                        data = json.loads(path.read_text("utf-8"))
                        snippets.append({
                            "language": sn.get("language", ""),
                            "items": data,
                        })
                    except Exception:
                        pass
            kb = ext_dir / "package.json"
            for kbr in contributes.get("keybindings") or []:
                keybindings.append(kbr)
        return {
            "themes": themes, "grammars": grammars,
            "snippets": snippets, "keybindings": keybindings,
        }

    def theme_json(self, theme_path: str) -> Optional[dict]:
        p = Path(theme_path)
        if p.is_file():
            try:
                return json.loads(p.read_text("utf-8"))
            except Exception:
                return None
        return None
