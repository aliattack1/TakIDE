"""Headless tests for TakIDE core logic. Run: pytest tests/ -q

Covers: settings, i18n, event bus, http server API (incl. token and
traversal), documents/autosave, language registry, git ops (dulwich+CLI),
termux bridge protocol, runtimes registry, VSIX parsing/bundle, markdown
render safety, remote tree path logic.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import urllib.request
from pathlib import Path

import pytest

import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from takide.core.settings import Settings
from takide.core.i18n import tr
from takide.core.events import EventBus
from takide.core.httpserver import start_loop_server
from takide.workspace.fs import LocalTree
from takide.workspace.documents import DocumentStore
from takide.workspace.languages import lang_of, runtime_for, lang_info
from takide.workspace.remote import RemoteTree
from takide.runtimes.registry import RuntimeManager, BY_ID
from takide.integrations.git import GitRepo
from takide.integrations.termux import TermuxBridge, AGENT_SOURCE
from takide.integrations.vsix import ExtensionManager, Extension
from takide.integrations.markdown_render import render as render_md
from takide.app_context import AppContext


@pytest.fixture
def tmp() -> Path:
    return Path(tempfile.mkdtemp())


# ------------------------------------------------------------------ core
def test_settings_roundtrip(tmp: Path):
    s = Settings(tmp / "s.json")
    s.set("ui_language", "fa")
    s2 = Settings(tmp / "s.json")
    assert s2.get("ui_language") == "fa"
    s.set("git.username", "ada")
    assert Settings(tmp / "s.json").get("git.username") == "ada"


def test_settings_active_project(tmp: Path):
    s = Settings(tmp / "s.json")
    s.set("active_project", "my-app")
    assert Settings(tmp / "s.json").get("active_project") == "my-app"
    assert s.get("recent_workspaces") is None  # old key fully removed


def test_i18n_languages():
    assert tr("terminal", "en") == "Terminal"
    assert tr("terminal", "fa") == "ترمینال"
    both = tr("terminal", "both")
    assert "Terminal" in both and "ترمینال" in both
    assert tr("runtime_install_prompt", "en", name="Rust") == \
        "Rust is not installed. Install now?"


def test_event_bus():
    bus = EventBus()
    got = []
    bus.subscribe("t", lambda p: got.append(p["v"]))
    bus.publish("t", v=1)
    bus.publish("other", v=2)
    assert got == [1]


# --------------------------------------------------------------- languages
def test_language_mapping():
    assert lang_of("x.py") == "python"
    assert lang_of("x.rs") == "rust"
    assert lang_of("Dockerfile") == "dockerfile"
    assert runtime_for("m.py") == "python"
    assert runtime_for("a.cs") == "dotnet"
    assert runtime_for("x.md") is None
    info = lang_info("t.go")
    assert info["runtime"] == "golang" and info["icon"] == "Go"


# ------------------------------------------------------------- workspace fs
def test_local_tree_ops(tmp: Path):
    (tmp / "sub").mkdir()
    (tmp / "sub" / "f.txt").write_text("data", "utf-8")
    tree = LocalTree(str(tmp))
    names = [e.name for e in tree.listdir("sub")]
    assert names == ["f.txt"]
    assert tree.read("sub/f.txt") == b"data"
    tree.write("sub/g.txt", b"new")
    assert tree.exists("sub/g.txt")
    assert any(str(p).endswith("f.txt") for p in tree.walk("sub"))
    # traversal rejected
    with pytest.raises(Exception):
        tree.read("../escape.txt")


def test_documents_and_autosave(tmp: Path):
    p = tmp / "a.py"
    p.write_text("x = 1\n", "utf-8")
    ds = DocumentStore(LocalTree(str(tmp)))
    doc = ds.open(str(p))
    assert doc.text().strip() == "x = 1"
    doc.set_text("x = 2\n")
    assert doc.dirty
    assert ds.save(str(p))
    assert p.read_text() == "x = 2\n"
    ds.autosave_tick(0)  # force age
    p.write_text("changed externally", "utf-8")
    ds.refresh_from_disk(str(p))
    assert "externally" in ds.docs[str(p)].text()


# ------------------------------------------------------------- projects
def test_projects_model(tmp: Path, monkeypatch):
    """The app-scoped project model: create/list/switch/delete, active
    persistence, and the no-permissions guarantee (everything lives
    under default_workspace_root())."""
    from takide.core import projects as pm
    monkeypatch.setenv("HOME", str(tmp / "home"))
    monkeypatch.setattr(pm, "default_workspace_root",
                        lambda: tmp / "home" / "TakProjects")
    s = Settings(tmp / "s.json")

    # fresh state: active_project() auto-creates Default
    assert pm.list_projects() == []
    assert pm.active_project(s) == "Default"
    assert (tmp / "home" / "TakProjects" / "Default" / "main.py").exists()

    # create + sanitize + uniquify
    pm.create_project("my app", s)
    pm.create_project("my app", s)
    names = pm.list_projects()
    assert names == ["Default", "my app", "my app (2)"]
    assert s.get("active_project") == "my app (2)"

    # delete active → falls back to first remaining
    pm.delete_project("my app (2)", s)
    assert pm.active_project(s) == "Default"

    # directory-escape attempt is neutralized (path chars → '_')
    assert pm.sanitize_project_name("../../etc") == ".._.._etc"


def test_android_package_detection(monkeypatch):
    """/proc/self/cmdline package parsing: the on-device crash came from
    is_android() missing the app process entirely (ANDROID_ROOT unset
    there, the old probe checked link64 — a typo for linker64)."""
    from takide.core import platform as p
    parse = p._package_from_cmdline
    assert parse(b"com.takide.takide\0") == "com.takide.takide"
    # process-name form used by serious_python workers
    assert parse(b"com.takide.takide:python\0") == "com.takide.takide"
    # Termux interpreter is a DIFFERENT app's runtime — not this app
    assert parse(b"/data/data/com.termux/files/usr/bin/python3\0") is None
    # plain desktop process
    assert parse(b"python3\0script.py\0") is None
    # another package's process
    assert parse(b"com.whatsapp\0MainActivity\0") == "com.whatsapp"

    # is_android stays False on the desktop test runner
    monkeypatch.delenv("ANDROID_ROOT", raising=False)
    assert not p.is_android()


def test_workspace_root_never_unwritable(tmp: Path, monkeypatch):
    """default_workspace_root() must return a path we can actually
    write to. The on-device crash was exactly this contract broken:
    HOME=/data in the app process + failed ANDROID detection produced
    mkdir /data/TakProjects → EPERM crash screen. Regression: with the
    Android branch taken and every Android candidate unwritable, the
    tempdir fallback must save startup, not raise."""
    from takide.core import platform as p

    monkeypatch.setenv("HOME", str(tmp / "fakehome"))  # irrelevant here
    monkeypatch.setattr(p, "is_android", lambda: True)
    monkeypatch.setattr(p, "_android_package", lambda: "com.takide.takide")

    ro = tmp / "readonly"
    ro.mkdir()
    ro.chmod(0o500)  # r-x: no creates inside

    # every on-device candidate dir resolves into the readonly tree
    real_probe = p._probe_writable

    def probe_ro(base):
        base = Path(ro) / base.name
        return real_probe(base)

    monkeypatch.setattr(p, "_probe_writable", probe_ro)

    root = p.default_workspace_root()
    # contract: whatever came back is writable (tempdir fallback won)
    root.mkdir(parents=True, exist_ok=True)
    probe = root / ".write-probe"
    probe.write_bytes(b"")
    probe.unlink()
    assert str(root) != "/data/TakProjects"


# ------------------------------------------------------------- http server
def test_http_api_and_static(tmp: Path):
    ctx = AppContext(tmp / "docs", Path(__file__).parent.parent / "assets",
                     headless=True)
    ws = tmp / "ws"; ws.mkdir()
    (ws / "hi.py").write_text('print("yo")\n', "utf-8")
    ctx.open_workspace(str(ws))
    port = ctx.start_server(0)
    tok = ctx.token

    def get(path: str):
        return json.loads(urllib.request.urlopen(
            f"http://127.0.0.1:{port}{path}").read())

    def post(path: str, body: dict):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req).read())

    st = get(f"/api/editor/state?token={tok}")
    assert st["docs"] == [] and st["active"] is None
    d = get(f"/api/editor/doc?path={urllib.parse.quote(str(ws / 'hi.py'))}&token={tok}")
    assert d["language"] == "python" and "print" in d["content"]
    assert post("/api/editor/save", {"token": tok, "path": str(ws / "hi.py"),
                                     "content": "print(3)"})["ok"]
    run = post("/api/editor/run", {"token": tok, "path": str(ws / "hi.py")})
    assert run["ok"] and any("print(3)" in ln or "exit 0" in ln
                             for ln in ctx.run_output)
    # token check
    bad = get(f"/api/editor/state?token=WRONG")
    assert "error" in bad
    # token via X-Tak-Token HEADER (what editor.html sends on every
    # fetch): server must accept it for GET and POST alike — saves from
    # the Monaco page carry NO token in the body.
    hdr = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/editor/state",
        headers={"X-Tak-Token": tok})
    st2 = json.loads(urllib.request.urlopen(hdr).read())
    assert "error" not in st2
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/editor/save",
        data=json.dumps({"path": str(ws / "hi.py"),
                         "content": "print(4)"}).encode(),
        headers={"Content-Type": "application/json", "X-Tak-Token": tok})
    saved = json.loads(urllib.request.urlopen(req).read())
    assert saved.get("ok"), saved
    # static page has token injected
    html = urllib.request.urlopen(
        f"http://127.0.0.1:{port}/pages/editor.html").read().decode()
    assert "__API_TOKEN__" not in html and tok in html
    # vendor asset reachable
    loader = urllib.request.urlopen(
        f"http://127.0.0.1:{port}/vendor/vs/loader.js").read()
    assert len(loader) > 1000
    ctx.shutdown()


def test_http_static_traversal_blocked(tmp: Path):
    srv, port = start_loop_server(
        Path(__file__).parent.parent / "assets", {}, port=0, token="t")
    try:
        with pytest.raises(Exception):
            urllib.request.urlopen(
                "http://127.0.0.1:%d/pages/../takide/core/settings.py" % port)
    finally:
        srv.shutdown()


# -------------------------------------------------------------------- git
def test_git_lifecycle(tmp: Path):
    r = GitRepo(str(tmp))
    r.init()
    (tmp / "a.txt").write_text("v1", "utf-8")
    (tmp / ".gitignore").write_text("*.log\n", "utf-8")
    r.stage(["a.txt", ".gitignore"])
    r.commit("first")
    (tmp / "a.txt").write_text("v2", "utf-8")
    st = r.status()
    paths = [f.path for f in st.unstaged] + [f.path for f in st.staged]
    assert "a.txt" in paths
    # default branch depends on the environment: CI runners have no global
    # init.defaultBranch, so `git init` creates "master" there, while dev
    # machines often default to "main".
    default_branch = st.branch
    assert default_branch in ("main", "master")
    log = r.log()
    assert log and log[0]["subject"] == "first"
    r.checkout("dev", create=True)
    names = [b["name"] for b in r.branches()]
    assert "dev" in names and default_branch in names
    r.checkout(default_branch)


def test_git_detect(tmp: Path):
    inner = tmp / "x" / "y"; inner.mkdir(parents=True)
    r = GitRepo(str(inner)); r.init()
    assert Path(GitRepo.detect(str(inner))).resolve() == inner.resolve()


# ------------------------------------------------------------------ termux
def test_termux_intent_and_agent():
    b = TermuxBridge(port=9099)
    # desktop: not available, launch returns None, describe degrades cleanly
    assert b.available is False
    assert b.launch_agent_cmd() is None
    assert b.describe()["available"] is False
    intent_src = AGENT_SOURCE
    assert "ORBIT_AGENT_PORT" in intent_src
    assert "subprocess" in intent_src and "127.0.0.1" in intent_src


def test_termux_agent_protocol():
    """Run the agent source standalone and speak its JSON-line protocol.

    Uses a dedicated ephemeral port (ORBIT_AGENT_PORT env var, which the
    agent reads) instead of the default 9099: a leaked agent from an
    earlier run once held 9099 and every later test run connected to that
    stale one-command-at-a-time agent and stalled the suite for its full
    600 s socket timeout. An owned port also means the test can't collide
    with anything else in the sandbox/CI runner.
    """
    import subprocess, socket, time
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    src = AGENT_SOURCE.replace(
        '#!/data/data/com.termux/files/usr/bin/python3', '#!/usr/bin/env python3')
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
        fh.write(src); agent = fh.name
    os.chmod(agent, 0o755)
    proc = subprocess.Popen([sys.executable, agent],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env={**os.environ, "ORBIT_AGENT_PORT": str(port)})
    try:
        for _ in range(50):
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=0.3)
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise AssertionError("agent did not listen")
        with s:
            s.settimeout(10)  # never block the suite on a broken agent
            s.sendall(json.dumps(
                {"cmd": ["echo", "takide-protocol-ok"]}).encode() + b"\n")
            buf = b""
            while b"\n" not in buf:
                buf += s.recv(4096)
            reply = json.loads(buf.split(b"\n")[0])
            assert reply["code"] == 0
            assert "takide-protocol-ok" in reply["out"]
    finally:
        proc.terminate(); proc.wait()
        os.unlink(agent)


# ---------------------------------------------------------------- runtimes
def test_runtimes_registry():
    m = RuntimeManager()
    py = BY_ID["python"]
    assert m.find_bin(py) is not None
    assert (m.version_of(py) or "").startswith("3")
    cmd = m.build_run_command(py, "/tmp/w/hello.py")
    assert cmd["command"].endswith("/tmp/w/hello.py") or \
        "hello.py" in cmd["command"]
    st = {r["id"]: r for r in m.status()}
    assert st["python"]["installed"] is True
    # every runtime declares install packages for termux or apt
    for rid, rt in BY_ID.items():
        assert rt.termux_pkg or rt.apt_pkg, f"{rid} has no install source"
        assert rt.run_tpl, f"{rid} has no run template"


def test_runtimes_ensure_runnable_prompts_missing():
    m = RuntimeManager()
    rt, missing = m.ensure_runnable("/tmp/foo.mw")
    assert rt is None and missing is None  # unknown ext: no runtime
    # rust is a real runtime; on this desktop it may or may not exist.
    rt2, miss2 = m.ensure_runnable("/tmp/foo.rs")
    assert rt2 is not None


def test_install_command_variants():
    m = RuntimeManager()
    disp, argv = m.install_command(BY_ID["openjdk"])
    assert "openjdk" in disp
    if argv:
        assert argv[0] in ("pkg", "sudo", "brew")


# -------------------------------------------------------------------- vsix
def _make_vsix(tmp: Path, name="testext", contributes=True) -> Path:
    d = tmp / "src" / "extension"
    d.mkdir(parents=True)
    meta = {"name": name, "publisher": "acme", "version": "1.2.3",
            "displayName": f"Test {name}"}
    if contributes:
        meta["contributes"] = {
            "themes": [{"label": "Test Theme", "type": "vs-dark",
                        "path": "themes/t.json"}],
            "grammars": [{"language": "tst", "scopeName": "source.tst",
                          "path": "grammars/tst.json"}],
            "snippets": [{"language": "tst", "path": "snippets/t.json"}],
        }
    (d / "package.json").write_text(json.dumps(meta), "utf-8")
    for sub in ("themes", "grammars", "snippets"):
        (d / sub).mkdir()
    (d / "themes" / "t.json").write_text(
        json.dumps({"type": "dark", "colors": {"editor.background": "#111"}}),
        "utf-8")
    (d / "grammars" / "tst.json").write_text(
        json.dumps({"scopeName": "source.tst", "patterns": []}), "utf-8")
    (d / "snippets" / "t.json").write_text(
        json.dumps({"f": {"prefix": "f", "body": ["fence()"]}}), "utf-8")
    out = tmp / f"{name}.vsix"
    import zipfile
    with zipfile.ZipFile(out, "w") as zf:
        for f in d.rglob("*"):
            if f.is_file():
                zf.write(f, "extension/" + f.relative_to(d).as_posix())
    return out


def test_vsix_install_and_bundle(tmp: Path):
    em = ExtensionManager(tmp / "store")
    vsix = _make_vsix(tmp)
    import zipfile, shutil
    (em.store / "downloads").mkdir(parents=True)
    shutil.copy(vsix, em.store / "downloads" / "testext-1.2.3.vsix")
    root = em.store / "acme-testext"; root.mkdir(parents=True)
    with zipfile.ZipFile(em.store / "downloads" / "testext-1.2.3.vsix") as z:
        z.extractall(root)
    ext = Extension(json.loads(
        (root / "extension" / "package.json").read_text()), root / "extension")
    assert ext.id == "acme.testext" and ext.label == "Test testext"
    bundle = em.build_bundle()
    assert len(bundle["themes"]) == 1
    th = bundle["themes"][0]
    assert (th.get("json") or em.theme_json(th["path"]))["colors"][
        "editor.background"] == "#111"
    assert len(bundle["grammars"]) == 1 and len(bundle["snippets"]) == 1
    installed = em.list_installed()
    assert installed and installed[0]["id"] == "acme.testext"


# --------------------------------------------------------------- markdown
def test_markdown_render_safety():
    r = render_md("# H\n\n<script>alert(1)</script>\n\n<img src=\"a.png\" "
                  "onerror=\"x()\">", base_dir="/w")
    assert "<script" not in r["html"]
    assert "onerror" not in r["html"]
    assert "relative:/w/a.png" in r["html"]
    r2 = render_md("```python\nprint(1)\n```", "")
    assert "codehilite" in r2["html"] or "print" in r2["html"]


# ----------------------------------------------------------------- remote
def test_remote_path_guard():
    rt = RemoteTree.__new__(RemoteTree)
    rt.remote_root = "/home/u/projects"
    assert rt._rpath("file.txt") == "/home/u/projects/file.txt"
    assert rt._rpath("/home/u/projects/x.py") == "/home/u/projects/x.py"
    import pytest as _pytest
    with _pytest.raises(Exception):
        rt._rpath("/etc/passwd")
    with _pytest.raises(Exception):
        rt._rpath("/etc/passwd")


# ------------------------------------------------------------ app context
def test_app_context_run_python(tmp: Path):
    ctx = AppContext(tmp / "d", Path(__file__).parent.parent / "assets",
                     headless=True)
    ws = tmp / "w"; ws.mkdir()
    (ws / "m.py").write_text("print(41 + 1)\n", "utf-8")
    ctx.open_workspace(str(ws))
    res = ctx.run_file(str(ws / "m.py"))
    assert res["ok"], res
    assert any("42" in ln for ln in ctx.run_output)


def test_app_context_missing_runtime(tmp: Path):
    ctx = AppContext(tmp / "d", Path(__file__).parent.parent / "assets",
                     headless=True)
    ws = tmp / "w"; ws.mkdir()
    (ws / "z.zzz").write_text("??", "utf-8")
    ctx.open_workspace(str(ws))
    res = ctx.run_file(str(ws / "z.zzz"))
    assert res["ok"] is False and "no runtime" in res["error"]


def test_markdown_api_endpoint(tmp: Path):
    ctx = AppContext(tmp / "d", Path(__file__).parent.parent / "assets",
                     headless=True)
    ws = tmp / "w"; ws.mkdir()
    (ws / "r.md").write_text("# Title\n\nbody", "utf-8")
    ctx.open_workspace(str(ws))
    port = ctx.start_server(0)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/markdown/render",
        data=json.dumps({"token": ctx.token, "markdown": "# x"}).encode(),
        headers={"Content-Type": "application/json"})
    out = json.loads(urllib.request.urlopen(req).read())
    assert "<h1" in out["html"]
    ctx.shutdown()


# ------------------------------------------------------------------- ui smoke
def test_ui_builds_full_tree(tmp: Path, monkeypatch):
    """The whole control tree must construct without exceptions and every
    TabBarView must sit inside a bounded-height parent (the unbounded
    TabBarView made the bottom panel render as a Flutter error box).
    on_mount needs a page, so only build() is exercised here."""
    from takide.ui.shell import TakUI
    ctx = AppContext(tmp / "docs", Path(__file__).parent.parent / "assets",
                     headless=True)
    ws = tmp / "w"; ws.mkdir()
    (ws / "m.py").write_text("x = 1\n", "utf-8")
    ctx.open_workspace(str(ws))
    ui = TakUI(ctx)
    tree = ui.build()
    assert tree is not None

    def walk(c):
        yield c
        for ch in getattr(c, "controls", None) or []:
            yield from walk(ch)
        for ch in getattr(c, "content", None) and [c.content] or []:
            yield from walk(ch)

    tbv = [c for c in walk(tree) if type(c).__name__ == "TabBarView"]
    assert tbv, "TabBarView missing from tree"
    for v in tbv:
        assert getattr(v, "expand", None), (
            "TabBarView without expand=True renders as an unbounded-height "
            "Flutter error")
    ctx.shutdown()


def test_workspace_files_api_and_events(tmp: Path):
    """/api/workspace/files (new): lists files for the empty-state picker;
    /events no longer crashes with NameError (EventFanout backlog bug)."""
    ctx = AppContext(tmp / "docs", Path(__file__).parent.parent / "assets",
                     headless=True)
    ws = tmp / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "hi.py").write_text("x = 1\n", "utf-8")
    (ws / "sub" / "deep.md").write_text("# d", "utf-8")
    ctx.open_workspace(str(ws))
    port = ctx.start_server(0)
    tok = ctx.token
    out = json.loads(urllib.request.urlopen(
        f"http://127.0.0.1:{port}/api/workspace/files?token={tok}").read())
    names = [p.rsplit("/", 1)[-1] for p in out["files"]]
    assert "hi.py" in names and "deep.md" in names, out
    # bad token rejected
    bad = json.loads(urllib.request.urlopen(
        f"http://127.0.0.1:{port}/api/workspace/files?token=WRONG").read())
    assert "error" in bad
    # /events long-poll: must return 200 [] (the NameError killed it before)
    r = urllib.request.urlopen(
        f"http://127.0.0.1:{port}/events?token={tok}&since=0", timeout=30)
    body = r.read()
    assert r.status == 200 and json.loads(body) is not None
    ctx.shutdown()


def test_explorer_tree_builds_without_icon_crash(tmp: Path):
    """Regression for the 'Entry' object has no attribute 'icon' crash that
    killed render_sidebar at startup: build the explorer control list for a
    workspace with dirs + files and assert no exception and rows exist."""
    from takide.ui.shell import TakUI
    ctx = AppContext(tmp / "docs", Path(__file__).parent.parent / "assets",
                     headless=True)
    ws = tmp / "ws"
    (ws / "pkg").mkdir(parents=True)
    (ws / "a.py").write_text("a = 1\n", "utf-8")
    (ws / "pkg" / "b.js").write_text("b()\n", "utf-8")
    ctx.open_workspace(str(ws))
    ui = TakUI(ctx)
    ui.build()
    controls = ui._side_explorer()  # used to raise AttributeError
    assert controls, "explorer produced no controls"
    # every view must render without exceptions (activity-bar wiring)
    for view in ("explorer", "search", "runtimes"):
        ui.side_content.controls.clear()
        ui.render_sidebar(view)
    # nested dir expansion path
    ui._expanded_dirs.add(str(ws / "pkg"))
    controls = ui._side_explorer()
    assert controls, "expanded explorer produced no controls"
    ctx.shutdown()
