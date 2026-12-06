"""AppContext: single composition root that owns settings, workspace,
documents, git, runtimes, termux bridge, extensions, remote sessions and the
HTTP server. The Flet UI and the headless tests both drive this object.
"""
from __future__ import annotations

import base64
import os
import secrets
import shlex
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Optional

from .core.events import (
    EV_GIT_STATE, EV_LOG_LINE, EV_RUN_FINISHED, EV_RUN_STARTED, EV_STATUS,
    EV_TERMINAL_OUT, bus,
)
from .core.httpserver import LoopServer, start_loop_server
from .core.i18n import tr
from .core.settings import Settings
from .core.platform import default_workspace_root, is_android
from .workspace.documents import DocumentStore
from .workspace.fs import LocalTree, FsError
from .workspace.languages import lang_of
from .workspace.remote import RemoteTree
from .runtimes.registry import BY_ID as RUNTIME_BY_ID, RuntimeManager
from .integrations.git import GitRepo
from .integrations.termux import TermuxBridge
from .integrations.vsix import ExtensionManager
from .integrations.markdown_render import render as render_md
from .integrations import datatools
from .integrations.database import DatabaseManager
from .integrations.serverctl import ServerControl


class AppContext:
    def __init__(self, docs_dir: Path, assets_dir: Path, headless: bool = False):
        self.docs_dir = Path(docs_dir)
        self.assets_dir = Path(assets_dir)
        self.settings = Settings(self.docs_dir / "takide_settings.json")
        self._headless = headless
        self.workspace_root: Optional[str] = None
        self.tree: Optional[LocalTree] = None
        self.docs: Optional[DocumentStore] = None
        self.git: Optional[GitRepo] = None
        self.remote: Optional[RemoteTree] = None
        self.remote_name: Optional[str] = None
        # set by open_workspace(): False when the active workspace sits in
        # Android shared storage AND fails the write probe — the UI offers
        # migration to app storage in that state (EPERM on file create).
        self.shared_storage_writable: bool = True

        self.runtimes = RuntimeManager(on_log=self.log, settings=self.settings)
        self.termux = TermuxBridge(
            port=int(self.settings.get("termux.bridge_port", 9099)),
            on_log=self.log,
        )
        self.extensions = ExtensionManager(
            self.docs_dir / "takide" / "extensions", on_log=self.log)
        self.databases = DatabaseManager(self.settings, on_log=self.log)
        self.serverctl: Optional[ServerControl] = None

        self.run_output: list[str] = []
        self.token: str = secrets.token_urlsafe(16)
        self.server: Optional[LoopServer] = None
        self.port: int = 0
        self._lock = threading.RLock()
        self.on_run_output: Optional[Callable[[str], None]] = None

    # ------------------------------------------------------------------ log
    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with self._lock:
            self.run_output.append(line)
            del self.run_output[:-2000]
        bus.publish(EV_LOG_LINE, line=line)
        if self.on_run_output:
            try:
                self.on_run_output(line)
            except Exception:
                pass

    # ------------------------------------------------------------- pickers
    async def pick_data_file(self, suffix: str) -> Optional[str]:
        """Pick a CSV/Excel file from the workspace tree (or an already-open
        doc); returns a local path or None."""
        if not self.tree:
            return None
        exts = (suffix.lower(),)
        candidates = []
        for fp in self.tree.walk():
            if fp.lower().endswith(exts):
                candidates.append(fp)
        if not candidates:
            self.status(f"no {suffix} files in workspace")
            return None
        self._last_data_candidates = candidates
        self.status(f"{len(candidates)} {suffix} files — newest opened")
        # default: most recently modified
        best = max(candidates,
                   key=lambda p: Path(p).stat().st_mtime if Path(p).exists() else 0)
        return best

    async def pick_directory(self) -> Optional[str]:
        """Open the OS directory picker; returns a local path or None.

        Bug fixed here: this used `ft.FilePicker(page=self.page)`, but
        FilePicker.__init__ has no `page` kwarg in flet 1.x — the TypeError
        was swallowed by the except, picker stayed None, and the "Open
        workspace" button silently did NOTHING on Android. Construct
        plain, append to page.services (that is what binds it to the page),
        then await the dialog.
        """
        try:
            import flet as ft
            picker = ft.FilePicker() if getattr(self, "page", None) else None
        except Exception:
            picker = None
        if picker is None:
            return None
        self.page.services.append(picker)
        try:
            path = await picker.get_directory_path(
                initial_directory=str(default_workspace_root()))
        except Exception:
            return None
        finally:
            try:
                self.page.services.remove(picker)
            except Exception:
                pass
        return path

    def status(self, msg: str) -> None:
        bus.publish(EV_STATUS, message=msg)

    # ------------------------------------------------------------- workspace
    def open_workspace(self, root: str) -> None:
        from .core.platform import is_scoped_storage
        self.tree = LocalTree(root)
        self.workspace_root = str(Path(root).resolve())
        self.docs = DocumentStore(self.tree)
        self.git = GitRepo(self.workspace_root, settings=self.settings)
        self.remote = None
        self.remote_name = None
        self.settings.add_recent_workspace(self.workspace_root)
        if is_scoped_storage(self.workspace_root):
            # shared storage: verify we can actually CREATE files there;
            # if not, remember it so the UI can OFFER migration (the old
            # behavior only set a status-line message that scrolled away —
            # the user then hit EPERM on new-file with no way forward).
            try:
                probe = Path(self.workspace_root) / ".takide-write-probe"
                probe.write_bytes(b"")
                probe.unlink()
                self.shared_storage_writable = True
                self.status(f"workspace: {Path(self.workspace_root).name}"
                            " (shared storage, limited writes)")
            except Exception as exc:
                self.shared_storage_writable = False
                self.log(f"scoped storage not writable: {exc}")
                self.status("⚠ shared storage is read-only here — "
                            "migrate to app storage (see dialog)")
                bus.publish(EV_STATUS, message="read-only workspace")
        else:
            self.shared_storage_writable = True
            self.status(f"workspace: {Path(self.workspace_root).name}")

    def migrate_workspace_to_app_storage(self) -> Optional[str]:
        """Copy the whole shared-storage workspace into app-private
        storage and make it the active workspace. Returns the new root
        (None on failure). This is the EPERM fix: app dirs need no
        permissions, so file creation always works after migration."""
        from .core.platform import default_workspace_root
        if not self.workspace_root:
            return None
        src = Path(self.workspace_root)
        dst_root = default_workspace_root()
        dst = dst_root / f"{src.name}-migrated"
        try:
            if dst.exists():
                # keep any earlier migration, make this one unique
                dst = dst_root / f"{src.name}-migrated-{int(time.time())}"
            import shutil
            shutil.copytree(src, dst,
                            ignore=shutil.ignore_patterns(
                                ".takide-write-probe", "*.takide-tmp"))
        except Exception as exc:
            self.log(f"migration failed: {exc}")
            return None
        self.open_workspace(str(dst))
        return str(dst)

    def probe_workspace_writable(self) -> bool:
        """Create+delete a probe file to test whether the active
        workspace accepts new files RIGHT NOW (i.e. after the user
        granted All-files access outside the app). Also refreshes
        shared_storage_writable so the UI stops offering migration."""
        if not self.workspace_root:
            return False
        try:
            probe = Path(self.workspace_root) / ".takide-write-probe"
            probe.write_bytes(b"")
            probe.unlink()
            self.shared_storage_writable = True
            return True
        except Exception as exc:
            self.log(f"probe: {exc}")
            self.shared_storage_writable = False
            return False

    def open_remote(self, profile: dict) -> None:
        """Connect an SSH host AND make it the active workspace tree, so the
        explorer, open_doc/save and run all work against the remote host
        (SFTP-backed). This is the 'real functionality after connection':
        previously connecting did nothing visible beyond a status line."""
        rt = RemoteTree(profile)
        rt.connect()
        self.remote = rt
        self.remote_name = profile.get("name", profile.get("host", "remote"))
        # swap the ACTIVE tree to the remote: explorer + docs now operate
        # over SFTP; open_doc(path) reads remote files, save writes back.
        self.tree = rt
        self.workspace_root = rt.remote_root
        self.docs = DocumentStore(rt)
        self.git = None           # no local git object for remote roots
        self.serverctl = ServerControl(rt)
        self.status(f"remote: {self.remote_name} ({rt.remote_root})")
        self.log(f"remote workspace active: {rt.remote_root}")

    def close_remote(self) -> None:
        """Drop the remote session and fall back to local workspace."""
        if self.remote:
            try:
                self.remote.close()
            except Exception:
                pass
        self.remote = None
        self.remote_name = None
        last = self.settings.get("recent_workspaces", [])
        if last and Path(last[0]).is_dir():
            self.open_workspace(last[0])
        self.status("remote closed — local workspace active")

    # ------------------------------------------------------------------ run
    def run_file(self, path: str, cb: Optional[Callable[[str], None]] = None
                 ) -> dict:
        """Run a file: ensure runtime, build command, execute (local or via
        Termux agent on Android). Returns a result dict."""
        from .workspace.languages import runtime_for
        # remote workspace: execute over SSH instead of locally
        if self.remote is not None and self.tree is not None \
                and self.tree.scheme == "ssh":
            return self._run_remote(path, cb)
        rid = runtime_for(path)
        if not rid:
            return {"ok": False, "error": f"no runtime for {path}"}
        rt = RUNTIME_BY_ID[rid]
        if rt is None:
            return {"ok": False, "error": f"unknown runtime {rid}"}
        if self.runtimes.version_of(rt) is None:
            return {"ok": False, "needs_install": rid,
                    "prompt": tr("runtime_install_prompt", self.lang(),
                                 name=rt.name)}
        return self._exec_runtime(rt, path, cb)

    def _run_remote(self, path: str, cb) -> dict:
        """Execute the active remote file on the SSH host with its own
        interpreter (python3/node/… resolved on the host itself)."""
        from .workspace.languages import runtime_for
        rid = runtime_for(path)
        tpl = {"python": "python3", "node": "node", "php": "php",
               "ruby": "ruby", "lua": "lua", "perl": "perl",
               "bash": "bash", "golang": "go run", "rust": "rustc -O"}
        interp = tpl.get(rid or "", "")
        if not interp:
            return {"ok": False,
                    "error": f"cannot run {rid or 'this'} files remotely yet"}
        name = PurePosixPath(path).name if "/" in path else path
        remote_path = path if path.startswith("/") else \
            f"{self.remote.remote_root.rstrip('/')}/{path}"
        cmd = f"{interp} {shlex.quote(remote_path)}"
        self.log(f"ssh: {cmd}")
        bus.publish(EV_RUN_STARTED, command=cmd, file=remote_path)
        try:
            res = self.remote.run(cmd, workdir=str(
                PurePosixPath(remote_path).parent))
        except Exception as exc:
            self.log(f"remote run error: {exc}")
            return {"ok": False, "error": str(exc)}
        for ln in ((res.get("out") or "") + (res.get("err") or "")).splitlines():
            self._emit_run_line(ln, cb)
        self.log(f"exit {res.get('code')}")
        bus.publish(EV_RUN_FINISHED, code=res.get("code"))
        return {"ok": res.get("code") == 0, "via": "ssh",
                "code": res.get("code")}

    def _exec_runtime(self, rt, path: str, cb) -> dict:
        info = self.runtimes.build_run_command(rt, path)
        self.log(f"run: {info['command']}")
        bus.publish(EV_RUN_STARTED, command=info["command"], file=path)
        # prefer Termux agent on Android for real pty-like environment
        if self.termux.available and self.termux.is_agent_up():
            out = self.termux.exec(
                info["command"], cwd=info["workdir"], interactive=True,
                line_cb=lambda ln: self._emit_run_line(ln, cb))
            self.log("exit " + str((out or {}).get("code", "?")))
            bus.publish(EV_RUN_FINISHED, code=(out or {}).get("code"))
            return {"ok": True, "via": "termux", "result": out}
        import subprocess
        try:
            cp = subprocess.run(
                info["command"], shell=True, cwd=info["workdir"],
                capture_output=True, text=True, timeout=300)
            for ln in ((cp.stdout or "") + (cp.stderr or "")).splitlines():
                self._emit_run_line(ln, cb)
            self.log(f"exit {cp.returncode}")
            bus.publish(EV_RUN_FINISHED, code=cp.returncode)
            return {"ok": cp.returncode == 0, "via": "local",
                    "code": cp.returncode}
        except Exception as exc:
            self.log(f"run error: {exc}")
            return {"ok": False, "error": str(exc)}

    def _emit_run_line(self, line: str, cb) -> None:
        self.log(line)
        if cb:
            try:
                cb(line)
            except Exception:
                pass
        if self.on_run_output:
            try:
                self.on_run_output(line)
            except Exception:
                pass

    def install_runtime(self, rid: str) -> dict:
        """Install a runtime toolchain. Honest result: ok/via/output, and
        ok=False with a REAL reason when nothing could run — the old code
        swallowed 'pkg: not found' inside subprocess and reported success,
        which is exactly why downloads 'didn't work' with no message."""
        rt = RUNTIME_BY_ID.get(rid)
        if rt is None:
            return {"ok": False, "error": "unknown runtime"}
        if self.termux.available and self.termux.is_agent_up():
            out = self.termux.pkg_install(
                rt.termux_pkg or rt.apt_pkg or [])
            if out is None:
                return {"ok": False,
                        "error": "Termux agent did not answer; install the "
                                 "agent from the Terminal panel first"}
            return {"ok": True, "via": "termux", "output": out}
        # no agent: on Android, `pkg` does not exist inside the app sandbox
        from .core.platform import is_android
        if is_android():
            return {
                "ok": False,
                "error": ("no Termux agent — Android builds can't run pkg "
                          "directly. Install Termux + its agent (Terminal "
                          "panel → install agent), or run the file via the "
                          "remote SSH host."),
            }
        try:
            out = self.runtimes.install(rt)
        except FileNotFoundError as exc:
            return {"ok": False,
                    "error": f"installer not available: {exc}"}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if out is None:
            return {"ok": False,
                    "error": "no automatic installer on this platform; see "
                             f"{rt.url}"}
        return {"ok": True, "via": "local", "output": out}

    def net_check(self) -> dict:
        """One-shot connectivity + market probe for startup diagnostics."""
        import requests
        out = {"internet": False, "openvsx": False, "pypi": False}
        for name, url in (("internet", "https://www.google.com/generate_204"),
                          ("openvsx", "https://open-vsx.org/api/-/search?query=py&size=1"),
                          ("pypi", "https://pypi.org/pypi/json")):
            try:
                requests.get(url, timeout=6)
                out[name if name != "internet" else "internet"] = True
            except Exception:
                pass
        return out

    def lang(self) -> str:
        return self.settings.get("ui_language", "en") or "en"

    # ---------------------------------------------------------------- server
    def start_server(self, port: int = 0) -> int:
        api = self._build_api()
        self.server, self.port = start_loop_server(
            self.assets_dir, api, port=port or 0, token=self.token)
        self.log(f"http api on 127.0.0.1:{self.port}")
        return self.port

    def publish_event(self, ev: dict) -> None:
        if self.server:
            self.server.publish(ev)

    # ------------------------------------------------------------------- api
    def _check_token(self, qs: dict) -> bool:
        tok = qs.get("token", "")
        return tok == self.token

    def _build_api(self) -> dict[tuple[str, str], Callable]:
        return {
            ("GET", "/api/editor/state"): self._api_state,
            ("GET", "/api/editor/doc"): self._api_doc,
            ("GET", "/api/editor/raw"): self._api_raw,
            ("GET", "/api/workspace/files"): self._api_workspace_files,
            ("GET", "/api/extensions/bundle"): self._api_ext_bundle,
            ("GET", "/api/extensions/asset"): self._api_ext_asset,
            ("GET", "/api/runtimes"): self._api_runtimes,
            ("POST", "/api/editor/save"): self._api_save,
            ("POST", "/api/editor/close"): self._api_close,
            ("POST", "/api/editor/run"): self._api_run,
            ("POST", "/api/markdown/render"): self._api_md,
            ("POST", "/api/terminal/exec"): self._api_term_exec,
            # data tools (CSV/Excel/TODO/REST) + databases + server control
            ("GET", "/api/data/csv"): self._api_csv,
            ("POST", "/api/data/csv/cell"): self._api_csv_cell,
            ("POST", "/api/data/csv/append"): self._api_csv_append,
            ("POST", "/api/data/csv/delete"): self._api_csv_delete,
            ("GET", "/api/data/xlsx/sheets"): self._api_xlsx_sheets,
            ("GET", "/api/data/xlsx"): self._api_xlsx,
            ("POST", "/api/data/xlsx/cell"): self._api_xlsx_cell,
            ("GET", "/api/data/todos"): self._api_todos,
            ("POST", "/api/data/http"): self._api_http_req,
            ("POST", "/api/db/open"): self._api_db_open,
            ("GET", "/api/db/tables"): self._api_db_tables,
            ("GET", "/api/db/table"): self._api_db_table,
            ("GET", "/api/db/columns"): self._api_db_columns,
            ("POST", "/api/db/query"): self._api_db_query,
            ("POST", "/api/db/update"): self._api_db_update,
            ("POST", "/api/db/delete"): self._api_db_delete,
            ("GET", "/api/server/snapshot"): self._api_srv_snapshot,
            ("POST", "/api/server/service"): self._api_srv_service,
            ("GET", "/api/server/docker"): self._api_srv_docker,
            ("POST", "/api/server/shell"): self._api_srv_shell,
        }

    # editor ------------------------------------------------------------
    def _api_state(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        docs = []
        if self.docs:
            for p in self.docs.order:
                d = self.docs.docs[p]
                docs.append({"path": p, "dirty": d.dirty,
                             "name": p.rsplit("/", 1)[-1]})
        return {
            "docs": docs,
            "active": (self.docs.order[0] if self.docs and self.docs.order
                       else None),
            "themeName": None,
            "dark": (self.settings.get("theme_mode", "dark") != "light"),
            "lang": self.lang(),
        }

    def _api_doc(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        path = qs.get("path", "")
        if not self.docs:
            return {"error": "no workspace"}
        doc = self.docs.open(path)
        size_kb = doc.size_kb()
        large = size_kb > float(self.settings.get("large_file_kb", 512))
        return {
            "path": path, "content": doc.text(),
            "language": lang_of(path),
            "fontSize": int(self.settings.get("font_size", 14)),
            "tabSize": int(self.settings.get("tab_size", 4)),
            "wordWrap": bool(self.settings.get("word_wrap", False)),
            "minimap": bool(self.settings.get("minimap", True)),
            # settings-dialog keys (editor_* prefix, newest UI) take
            # precedence over legacy keys when the user saved them
            "wordWrap": bool(self.settings.get(
                "editor_wordwrap",
                self.settings.get("word_wrap", False))),
            "minimap": bool(self.settings.get(
                "editor_minimap",
                self.settings.get("minimap", True))),
            "large": large,
            "native_fallback": large and self.settings.get(
                "editor_engine", "hybrid") == "hybrid",
        }

    def _api_raw(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        path = qs.get("path", "")
        if self.remote and path.startswith("remote:"):
            data = self.remote.read(path[7:])
        elif self.tree:
            data = self.tree.read(path)
        else:
            return {"error": "no fs"}
        return {"_b64": base64.b64encode(data).decode()}

    def _api_workspace_files(self, qs: dict) -> dict:
        """List workspace files (relative paths) for the editor's open-file
        picker — shown when no document is open yet. Depth-limited."""
        if not self._check_token(qs):
            return {"error": "bad token"}
        files: list[str] = []
        if self.tree:
            def walk(rel: str, depth: int) -> None:
                if depth > 3:
                    return
                try:
                    entries = self.tree.listdir(rel)
                except Exception:
                    return
                for ent in entries:
                    r = ent.path if ent.path else rel
                    if ent.is_dir:
                        walk(r, depth + 1)
                    else:
                        files.append(r)
                if len(files) > 200:
                    return
            walk(self.tree.root, 0)
        return {"files": files[:200]}

    def _api_save(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        path = body.get("path", "")
        content = body.get("content", "")
        if not self.docs:
            return {"error": "no workspace"}
        doc = self.docs.docs.get(path)
        if doc is None:
            doc = self.docs.open(path)
        doc.set_text(content)
        ok = self.docs.save(path)
        self.publish_event({"type": "toast", "message": "saved " +
                           path.rsplit("/", 1)[-1]})
        return {"ok": ok}

    def _api_close(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        path = body.get("path", "")
        if self.docs:
            self.docs.close(path)
        return {"ok": True}

    def _api_run(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        path = body.get("path", "")
        # save first
        if self.docs and path in self.docs.docs and self.docs.docs[path].dirty:
            self.docs.save(path)
        res = self.run_file(path)
        return res

    def _api_md(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        text = body.get("markdown", "")
        base = body.get("base_dir", "")
        return render_md(text, base_dir=base)

    def _api_term_exec(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        cmd = body.get("cmd", "")
        if isinstance(cmd, list):
            cmd = " ".join(cmd)
        if self.termux.available and self.termux.is_agent_up():
            out = self.termux.exec(cmd, cwd=body.get("cwd"),
                                   interactive=body.get("interactive", False))
            return {"ok": out is not None, "result": out}
        import subprocess
        cp = subprocess.run(cmd, shell=True, capture_output=True,
                            text=True, timeout=120)
        return {"ok": cp.returncode == 0, "result": {
            "code": cp.returncode, "out": (cp.stdout or "") + (cp.stderr or "")}}

    # extensions ---------------------------------------------------------
    def _api_ext_bundle(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        bundle = self.extensions.build_bundle()
        # inline theme JSON contents so the page gets them in one roundtrip
        for th in bundle["themes"]:
            th["json"] = self.extensions.theme_json(th.pop("path", ""))
        # grammars/snippets stay path-based (fetched on demand)
        return bundle

    def _api_ext_asset(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        path = qs.get("path", "")
        p = Path(path)
        # only allow reads inside the extension store
        store = str(self.extensions.store.resolve())
        try:
            if not str(p.resolve()).startswith(store):
                return {"error": "forbidden"}
        except Exception:
            return {"error": "forbidden"}
        if p.is_file():
            try:
                return {"data": p.read_text("utf-8")}
            except Exception:
                return {"error": "binary"}
        return {"error": "missing"}

    # runtimes -----------------------------------------------------------
    def _api_runtimes(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        return {"runtimes": self.runtimes.status()}

    # ---------------------------------------------------------------- shutdown
    def shutdown(self) -> None:
        if self.server:
            self.server.shutdown()
        if self.remote:
            try:
                self.remote.close()
            except Exception:
                pass
        self.termux.stop()
        self.databases.close_all()

    # -------------------------------------------------------- data tool APIs
    def _api_csv(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        path = qs.get("path", "")
        page = int(qs.get("page", "0"))
        try:
            return datatools.load_csv(path, page=page, page_size=100)
        except Exception as exc:
            return {"error": str(exc)}

    def _api_csv_cell(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        try:
            datatools.update_csv_cell(body["path"], int(body["row"]),
                                      int(body["col"]), body.get("value", ""))
            return {"ok": True}
        except Exception as exc:
            return {"error": str(exc)}

    def _api_csv_append(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        try:
            n = datatools.append_csv_row(body["path"],
                                         list(body.get("values", [])))
            return {"ok": True, "rows": n}
        except Exception as exc:
            return {"error": str(exc)}

    def _api_csv_delete(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        try:
            datatools.delete_csv_row(body["path"], int(body["row"]))
            return {"ok": True}
        except Exception as exc:
            return {"error": str(exc)}

    def _api_xlsx_sheets(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        if not datatools.openpyxl_available():
            return {"error": "openpyxl not installed",
                    "install": datatools.openpyxl_install_command()}
        try:
            return {"sheets": datatools.list_sheets(qs.get("path", ""))}
        except Exception as exc:
            return {"error": str(exc)}

    def _api_xlsx(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        if not datatools.openpyxl_available():
            return {"error": "openpyxl not installed",
                    "install": datatools.openpyxl_install_command()}
        try:
            return datatools.load_sheet(qs.get("path", ""),
                                        sheet=qs.get("sheet") or None,
                                        page=int(qs.get("page", "0")))
        except Exception as exc:
            return {"error": str(exc)}

    def _api_xlsx_cell(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        if not datatools.openpyxl_available():
            return {"error": "openpyxl not installed"}
        try:
            datatools.update_sheet_cell(body["path"], int(body["row"]),
                                        int(body["col"]), body.get("value", ""),
                                        sheet=body.get("sheet") or None)
            return {"ok": True}
        except Exception as exc:
            return {"error": str(exc)}

    def _api_todos(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        if not self.tree:
            return {"error": "no workspace"}
        items = datatools.scan_workspace(self.tree)
        return {"items": items, "stats": datatools.todo_stats(items)}

    def _api_http_req(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        return datatools.http_request(
            body.get("method", "GET"), body.get("url", ""),
            headers_text=body.get("headers", ""),
            body=body.get("body", ""),
            timeout=float(body.get("timeout", 30)))

    # ------------------------------------------------------------ db APIs
    def _db_conn(self, name: str):
        conn = self.databases.connections.get(name)
        if conn is None:
            return None, {"error": f"connection {name!r} not open"}
        return conn, None

    def _api_db_open(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        profile = {
            "name": body.get("name", "default"),
            "type": body.get("type", "sqlite"),
            "path": body.get("path", ""),
            "host": body.get("host", ""),
            "port": int(body.get("port", 0) or 0),
            "user": body.get("user", ""),
            "password": body.get("password", ""),
            "database": body.get("database", ""),
            "create": body.get("create", False),
        }
        try:
            conn = self.databases.open(profile)
            return {"ok": True, "info": conn.server_info()}
        except Exception as exc:
            return {"error": str(exc)}

    def _api_db_tables(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        conn, err = self._db_conn(qs.get("name", "default"))
        if err:
            return err
        try:
            return {"tables": conn.list_tables()}
        except Exception as exc:
            return {"error": str(exc)}

    def _api_db_table(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        conn, err = self._db_conn(qs.get("name", "default"))
        if err:
            return err
        try:
            return conn.select_page(qs.get("table", ""),
                                    page=int(qs.get("page", "0")),
                                    page_size=int(qs.get("pageSize", "50")),
                                    where=qs.get("where", ""),
                                    order=qs.get("order", ""))
        except Exception as exc:
            return {"error": str(exc)}

    def _api_db_columns(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        conn, err = self._db_conn(qs.get("name", "default"))
        if err:
            return err
        try:
            return {"columns": conn.table_columns(qs.get("table", ""))}
        except Exception as exc:
            return {"error": str(exc)}

    def _api_db_query(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        conn, err = self._db_conn(body.get("name", "default"))
        if err:
            return err
        try:
            return conn.execute(body.get("sql", ""))
        except Exception as exc:
            return {"error": str(exc)}

    def _api_db_update(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        conn, err = self._db_conn(body.get("name", "default"))
        if err:
            return err
        try:
            n = conn.update_cell(body.get("table", ""),
                                 body.get("pkCol", "id"),
                                 body.get("pkVal"),
                                 body.get("column", ""),
                                 body.get("value"))
            self.log(f"db update: {body.get('table')}.{body.get('column')} -> {n} row(s)")
            return {"ok": True, "rowcount": n}
        except Exception as exc:
            return {"error": str(exc)}

    def _api_db_delete(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        conn, err = self._db_conn(body.get("name", "default"))
        if err:
            return err
        try:
            n = conn.delete_row(body.get("table", ""),
                                body.get("pkCol", "id"),
                                body.get("pkVal"))
            self.log(f"db delete: {body.get('table')} -> {n} row(s)")
            return {"ok": True, "rowcount": n}
        except Exception as exc:
            return {"error": str(exc)}

    # -------------------------------------------------------- server control
    def _api_srv_snapshot(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        if not self.serverctl:
            return {"error": "no remote connection"}
        try:
            return self.serverctl.snapshot()
        except Exception as exc:
            return {"error": str(exc)}

    def _api_srv_service(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        if not self.serverctl:
            return {"error": "no remote connection"}
        try:
            return self.serverctl.service_action(body.get("service", ""),
                                                 body.get("action", "status"))
        except Exception as exc:
            return {"error": str(exc)}

    def _api_srv_docker(self, qs: dict) -> dict:
        if not self._check_token(qs):
            return {"error": "bad token"}
        if not self.serverctl:
            return {"error": "no remote connection"}
        try:
            return {"containers": self.serverctl.docker_ps(),
                    "images": self.serverctl.docker_images()}
        except Exception as exc:
            return {"error": str(exc)}

    def _api_srv_shell(self, body: dict) -> dict:
        if body.get("token") != self.token:
            return {"error": "bad token"}
        if not self.serverctl:
            return {"error": "no remote connection"}
        try:
            res = self.serverctl.shell(body.get("cmd", ""))
            self.log(f"remote $ {body.get('cmd', '')}")
            for ln in ((res.get("out") or "") + (res.get("err") or "")).splitlines():
                self.log(ln)
            return res
        except Exception as exc:
            return {"error": str(exc)}
