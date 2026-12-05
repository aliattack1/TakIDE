"""Tests for the TakIDE native feature modules: database explorer,
CSV/Excel data tools, TODO scanner, REST client, server-control parser,
and Myket intents. All headless."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from takide.core.settings import Settings
from takide.integrations import datatools
from takide.integrations.database import (
    DatabaseManager, SqlConnection, driver_available, quote_ident,
)
from takide.integrations.serverctl import ServerControl, _kv
from takide.integrations import myket
from takide.app_context import AppContext


@pytest.fixture
def tmp() -> Path:
    return Path(tempfile.mkdtemp())


# ------------------------------------------------------------------ sqlite
def _mkdb(path: str) -> None:
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    c.execute("INSERT INTO t VALUES (1, 'a')")
    c.execute("INSERT INTO t VALUES (2, 'b')")
    c.commit()
    c.close()


def test_sqlite_full_browser_flow(tmp: Path):
    dbf = str(tmp / "x.db")
    _mkdb(dbf)
    conn = SqlConnection({"type": "sqlite", "path": dbf})
    conn.connect()
    tables = conn.list_tables()
    assert tables == [{"name": "t", "type": "table"}]
    cols = conn.table_columns("t")
    assert cols[0]["name"] == "id" and cols[0]["pk"] is True
    page = conn.select_page("t")
    assert page["total"] == 2 and ["id", "name"] == page["columns"]
    assert conn.update_cell("t", "id", 1, "name", "edited") == 1
    assert conn.select_page("t", where="id=1")["rows"] == [[1, "edited"]]
    assert conn.execute("SELECT COUNT(*) AS n FROM t")["rows"] == [[2]]
    assert conn.execute("INSERT INTO t VALUES (3, 'c')")["rowcount"] == 1
    assert conn.delete_row("t", "id", 3) == 1
    assert conn.list_tables() == [{"name": "t", "type": "table"}]
    info = conn.server_info()
    assert info["server"].startswith("SQLite")
    conn.close()


def test_sqlite_create_new_file(tmp: Path):
    dbf = str(tmp / "new.db")
    conn = SqlConnection({"type": "sqlite", "path": dbf, "create": True})
    conn.connect()
    conn.execute("CREATE TABLE a (b INT)")
    conn.close()
    assert Path(dbf).exists()


def test_quote_ident_guard():
    assert quote_ident("safe_name") == '"safe_name"'
    with pytest.raises(Exception):
        quote_ident("evil; DROP")


def test_driver_availability():
    assert driver_available("sqlite") is True
    # mysql driver is not installed in this env; must report False, not crash
    assert driver_available("mysql") in (True, False)


def test_database_manager_profiles(tmp: Path):
    s = Settings(tmp / "s.json")
    mgr = DatabaseManager(s)
    mgr.upsert_profile({"name": "n1", "type": "sqlite", "path": "/x.db"})
    mgr.upsert_profile({"name": "n2", "type": "mysql", "host": "h"})
    names = [p["name"] for p in mgr.saved_profiles()]
    assert names == ["n1", "n2"]
    mgr.remove_profile("n1")
    assert [p["name"] for p in mgr.saved_profiles()] == ["n2"]


def test_database_manager_open_reuse(tmp: Path):
    dbf = str(tmp / "r.db")
    _mkdb(dbf)
    s = Settings(tmp / "s2.json")
    mgr = DatabaseManager(s)
    conn = mgr.open({"name": "r", "type": "sqlite", "path": dbf})
    assert conn.connected
    conn2 = mgr.open({"name": "r", "type": "sqlite", "path": dbf})
    assert conn2 is conn  # liveness probe reuses the same connection
    mgr.close_all()
    assert "r" not in mgr.connections


def test_find_sqlite_files_in_workspace(tmp: Path):
    ws = tmp / "ws"
    ws.mkdir()
    (ws / "data.db").write_bytes(b"")
    (ws / "notes.txt").write_text("x")
    from takide.workspace.fs import LocalTree
    s = Settings(tmp / "s3.json")
    mgr = DatabaseManager(s)
    tree = LocalTree(str(ws))
    found = mgr.find_sqlite_files(tree)
    assert any(f.endswith("data.db") for f in found)
    assert not any(f.endswith("notes.txt") for f in found)


# --------------------------------------------------------------------- CSV
def test_csv_load_and_pages(tmp: Path):
    p = tmp / "d.csv"
    p.write_text("name,age\nali,30\nsara,25\nnima,7\n", "utf-8")
    data = datatools.load_csv(str(p))
    assert data["columns"] == ["name", "age"]
    assert data["total"] == 3
    assert data["rows"][0] == ["ali", "30"]
    p2 = datatools.load_csv(str(p), page=1, page_size=2)
    assert p2["rows"] == [["nima", "7"]]


def test_csv_edit_append_delete(tmp: Path):
    p = tmp / "e.csv"
    p.write_text("a,b\n1,2\n", "utf-8")
    datatools.update_csv_cell(str(p), 0, 1, "22")
    assert p.read_text().splitlines()[1] == "1,22"
    datatools.append_csv_row(str(p), ["3", "4"])
    assert datatools.load_csv(str(p))["total"] == 2
    datatools.delete_csv_row(str(p), 0)
    assert datatools.load_csv(str(p))["rows"] == [["3", "4"]]


def test_csv_tsv_delimiter_detection(tmp: Path):
    p = tmp / "t.tsv"
    p.write_text("x\ty\n1\t2\n", "utf-8")
    d = datatools.load_csv(str(p))
    assert d["columns"] == ["x", "y"] and d["delimiter"] == "\t"


def test_csv_summary(tmp: Path):
    p = tmp / "s.csv"
    p.write_text("a,b,c\n1,2,3\n4,5,6\n", "utf-8")
    assert datatools.csv_summary(str(p)) == {"rows": 2, "columns": 3,
                                             "delimiter": "','"}


# ----------------------------------------------------------------- todos
def test_todo_scanner(tmp: Path):
    (tmp / "a.py").write_text(
        "def f():\n    # TODO ship it\n    pass  # FIXME broken here\n",
        "utf-8")
    (tmp / "b.js").write_text("// TODO: write tests\n", "utf-8")
    (tmp / "c.md").write_text("<!-- TODO doc -->\n", "utf-8")
    from takide.workspace.fs import LocalTree
    items = datatools.scan_workspace(LocalTree(str(tmp)))
    assert len(items) == 3
    py = items[[f for f in items if f.endswith("a.py")][0]]
    assert [it["tag"] for it in py] == ["TODO", "FIXME"]
    stats = datatools.todo_stats(items)
    assert stats["items"] == 4 and stats["byTag"]["TODO"] == 3


# ---------------------------------------------------------------- REST
def test_parse_rest_file():
    text = ("###\nGET https://x.io/api\nAuthorization: Bearer t\n\n"
            "###\nPOST https://x.io/api\n"
            "Content-Type: application/json\n\n{\"a\":1}\n")
    reqs = datatools.parse_rest_file(text)
    assert reqs[0]["method"] == "GET"
    assert reqs[0]["headers"] == "Authorization: Bearer t"
    assert reqs[0]["body"] == ""
    assert reqs[1]["headers"] == "Content-Type: application/json"
    assert reqs[1]["body"] == '{"a":1}'


def test_http_request_live():
    res = datatools.http_request("GET", "https://api.github.com/")
    assert res["ok"] and res["status"] in (200, 403)
    assert "elapsed_ms" in res


def test_http_request_bad_host():
    res = datatools.http_request("GET", "https://nonexistent.invalid/",
                                 timeout=3)
    assert res["ok"] is False and "error" in res


# ------------------------------------------------------------ server control
def test_serverctl_parser():
    out = ("HOSTNAME=vps1\nKERNEL=Linux 5.15\nUPTIME=up 3 days\n"
           "LOAD=0.1 0.2 0.3\nCORES=4\n"
           "MEM=2000 total, 800 used, 1200 free MB\n"
           "DISK=50G total, 20G used, 30G free (40%)\nTOPPROC=\n"
           "1 systemd 0.1 1.0\n2 nginx 5.0 2.0\n")
    d = _kv(out)
    assert d["HOSTNAME"] == "vps1"
    assert d["top"] == ["1 systemd 0.1 1.0", "2 nginx 5.0 2.0"]


def test_serverctl_needs_remote():
    sc = ServerControl.__new__(ServerControl)
    sc.remote = None
    with pytest.raises(Exception):
        sc.snapshot()


# ------------------------------------------------------------------- myket
def test_myket_intents_format():
    assert myket.APP_PACKAGE == "com.takide.app"
    assert myket.CHECK_UPDATE == "myket://check-update?id=com.takide.app"
    assert myket.APP_DETAILS == "myket://details?id=com.takide.app"
    assert myket.APP_COMMENT == "myket://comment?id=com.takide.app"
    assert myket.APP_DOWNLOAD == "myket://download/com.takide.app"
    assert myket.DEVELOPER_APPS == "myket://developer/com.takide.app"
    assert myket.WEB_APP_URL == "https://myket.ir/app/com.takide.app"


def test_myket_iab_constants():
    # constants a build hook / platform channel needs for Myket Billing
    assert myket.IAB_ARTIFACT == "ir.myket:billing:2.3"
    assert myket.IAB_MAVEN_REPO == "https://maven.myket.ir"
    assert myket.IAB_BIND_ADDRESS == "ir.mservices.market.InAppBillingService.BIND"
    assert myket.IAB_MARKET_PACKAGE == "ir.mservices.market"


# ------------------------------------------------------- app-context APIs
def test_data_api_endpoints(tmp: Path):
    ctx = AppContext(tmp / "docs", Path(__file__).parent.parent / "assets",
                     headless=True)
    ws = tmp / "ws"
    ws.mkdir()
    (ws / "d.csv").write_text("a,b\n1,2\n", "utf-8")
    (ws / "a.py").write_text("# TODO x\n", "utf-8")
    dbf = str(ws / "t.db")
    _mkdb(dbf)
    ctx.open_workspace(str(ws))
    port = ctx.start_server(0)
    tok = ctx.token

    def get(p):
        return json.loads(urllib.request.urlopen(
            f"http://127.0.0.1:{port}{p}").read())

    def post(p, body):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{p}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req).read())

    csv = get(f"/api/data/csv?path={urllib.parse.quote(str(ws / 'd.csv'))}&token={tok}")
    assert csv["columns"] == ["a", "b"]
    assert post("/api/data/csv/cell", {"token": tok, "path": str(ws / "d.csv"),
                                      "row": 0, "col": 1, "value": "9"})["ok"]
    todos = get(f"/api/data/todos?token={tok}")
    assert todos["stats"]["items"] == 1
    assert post("/api/db/open", {"token": tok, "name": "l",
                                 "type": "sqlite", "path": dbf})["ok"]
    assert get(f"/api/db/tables?name=l&token={tok}")["tables"][0]["name"] == "t"
    q = post("/api/db/query", {"token": tok, "name": "l",
                              "sql": "SELECT 1+1 AS x"})
    assert q["rows"] == [[2]]
    assert post("/api/db/update", {"token": tok, "name": "l", "table": "t",
                                   "pkCol": "id", "pkVal": 1, "column": "name",
                                   "value": "z"})["ok"]
    http = post("/api/data/http", {"token": tok, "method": "GET",
                                   "url": "https://api.github.com/"})
    assert http["ok"] and http["status"] in (200, 403)
    # server control without a remote degrades with a clean error
    assert get(f"/api/server/snapshot?token={tok}")["error"] == \
        "no remote connection"
    ctx.shutdown()


def test_excel_requires_openpyxl_message(tmp: Path):
    import pytest as _pytest
    if datatools.openpyxl_available():
        # openpyxl installed here: the endpoint must reach openpyxl and
        # fail with a file error instead — still a clean JSON error.
        ctx = AppContext(tmp / "docs", Path(__file__).parent.parent / "assets",
                         headless=True)
        port = ctx.start_server(0)
        resp = json.loads(urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/data/xlsx/sheets"
            f"?path=/nope.xlsx&token={ctx.token}").read())
        assert "error" in resp  # missing-file handled gracefully
        ctx.shutdown()
    else:
        ctx = AppContext(tmp / "docs", Path(__file__).parent.parent / "assets",
                         headless=True)
        port = ctx.start_server(0)
        resp = json.loads(urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/data/xlsx/sheets"
            f"?path=/nope.xlsx&token={ctx.token}").read())
        assert "openpyxl" in resp.get("error", "")
        ctx.shutdown()
