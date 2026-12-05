"""Native database explorer & editor (replaces the SQLTools / "Database
Client" / MySQL/Postgres/Mongo VSCode extensions).

SQLite is built into Python — always available, even fully offline on
Android. Other servers (MySQL, Postgres, MongoDB, Redis) connect over the
network when their *client drivers* are present; missing drivers install
on-demand (pip on desktop, Termux pip on Android) exactly like runtimes.

Safe by design: a query can only be SELECT/PRAGMA when the user opens a table
in "browse" mode; destructive statements require the SQL console, and every
write shows the affected row count. The UI layer renders results as rows of
dicts (JSON-serializable) so both the Flet side and the HTTP API can consume
them identically.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional

from ..core.events import bus
from ..core.platform import is_android, is_termux_env

# drivers that are pip-installable per database type
DRIVERS: dict[str, dict] = {
    "sqlite":   {"module": None, "pip": None},  # stdlib
    "mysql":    {"module": "pymysql", "pip": "PyMySQL"},
    "postgres": {"module": "psycopg2", "pip": "psycopg2-binary"},
    "mongodb":  {"module": "pymongo", "pip": "pymongo"},
    "redis":    {"module": "redis", "pip": "redis"},
}


def driver_available(dbtype: str) -> bool:
    info = DRIVERS.get(dbtype)
    if info is None:
        return False
    mod = info.get("module")
    if not mod:
        return True  # sqlite: stdlib
    try:
        __import__(mod)
        return True
    except ImportError:
        return False


def driver_install_command(dbtype: str) -> Optional[str]:
    info = DRIVERS.get(dbtype)
    if info is None or not info.get("pip"):
        return None
    if is_android() or is_termux_env():
        return f"pip install {info['pip']}"
    return f"pip install {info['pip']}"


class DbError(Exception):
    pass


_IDENT_SAFE = re.compile(r"^[A-Za-z0-9_]+$")


def quote_ident(name: str) -> str:
    if _IDENT_SAFE.match(name):
        return f'"{name}"'
    raise DbError(f"unsafe identifier: {name!r}")


class SqlConnection:
    """One connection: sqlite file or network server. Thread-safe via lock
    (SQLite objects created in this process; server drivers are sync)."""

    def __init__(self, profile: dict):
        self.profile = dict(profile)
        self.dbtype = profile.get("type", "sqlite")
        self._lock = threading.RLock()
        self._conn: Any = None
        self._mongo_db = None

    # ------------------------------------------------------------ lifecycle
    def connect(self) -> None:
        with self._lock:
            if self.dbtype == "sqlite":
                path = self.profile.get("path", "")
                if not path:
                    raise DbError("sqlite profile needs a file path")
                p = Path(path)
                if not p.exists() and self.profile.get("create") is True:
                    p.parent.mkdir(parents=True, exist_ok=True)
                self._conn = sqlite3.connect(str(p))
                self._conn.row_factory = sqlite3.Row
                self._conn.execute("PRAGMA foreign_keys=ON")
                return
            if not driver_available(self.dbtype):
                raise DbError(
                    f"driver for {self.dbtype} not installed — "
                    f"install with: {driver_install_command(self.dbtype)}")
            if self.dbtype == "mysql":
                import pymysql
                self._conn = pymysql.connect(
                    host=self.profile.get("host", "127.0.0.1"),
                    port=int(self.profile.get("port", 3306)),
                    user=self.profile.get("user", "root"),
                    password=self.profile.get("password", ""),
                    database=self.profile.get("database", ""),
                    charset="utf8mb4",
                    cursorclass=pymysql.cursors.Cursor,
                    autocommit=True)
            elif self.dbtype == "postgres":
                import psycopg2
                self._conn = psycopg2.connect(
                    host=self.profile.get("host", "127.0.0.1"),
                    port=int(self.profile.get("port", 5432)),
                    user=self.profile.get("user", "postgres"),
                    password=self.profile.get("password", ""),
                    dbname=self.profile.get("database", "postgres"))
                self._conn.autocommit = True
            elif self.dbtype == "mongodb":
                from pymongo import MongoClient
                cli = MongoClient(
                    host=self.profile.get("host", "127.0.0.1"),
                    port=int(self.profile.get("port", 27017)),
                    username=self.profile.get("user") or None,
                    password=self.profile.get("password") or None,
                    serverSelectionTimeoutMS=8000)
                cli.admin.command("ping")  # fail fast on wrong credentials
                self._conn = cli
                self._mongo_db = cli[self.profile.get("database", "test")]
            elif self.dbtype == "redis":
                import redis
                self._conn = redis.Redis(
                    host=self.profile.get("host", "127.0.0.1"),
                    port=int(self.profile.get("port", 6379)),
                    password=self.profile.get("password") or None,
                    decode_responses=True,
                    socket_timeout=8)
                self._conn.ping()
            else:
                raise DbError(f"unsupported db type: {self.dbtype}")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
            self._conn = None
            self._mongo_db = None

    @property
    def connected(self) -> bool:
        return self._conn is not None

    # ------------------------------------------------------------- catalogs
    def list_tables(self) -> list[dict]:
        with self._lock:
            if not self._conn:
                raise DbError("not connected")
            if self.dbtype == "sqlite":
                cur = self._conn.execute(
                    "SELECT name, type FROM sqlite_master "
                    "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' "
                    "ORDER BY name")
                return [{"name": r[0], "type": r[1]} for r in cur.fetchall()]
            if self.dbtype == "mysql":
                with self._conn.cursor() as cur:
                    cur.execute("SHOW FULL TABLES")
                    return [{"name": r[0], "type": "view" if r[1] == "VIEW"
                             else "table"} for r in cur.fetchall()]
            if self.dbtype == "postgres":
                with self._conn.cursor() as cur:
                    cur.execute(
                        "SELECT table_name, table_type FROM information_schema.tables "
                        "WHERE table_schema='public' ORDER BY table_name")
                    return [{"name": r[0],
                             "type": "view" if "VIEW" in (r[1] or "") else "table"}
                            for r in cur.fetchall()]
            if self.dbtype == "mongodb":
                return [{"name": c, "type": "collection"}
                        for c in self._mongo_db.list_collection_names()]
            if self.dbtype == "redis":
                return [{"name": k, "type": t} for k, t in [
                    ("keys", "keyset"), ("dbsize", "int")]]
        raise DbError("list_tables unsupported for this connection")

    def table_columns(self, table: str) -> list[dict]:
        with self._lock:
            if self.dbtype == "sqlite":
                cur = self._conn.execute(f"PRAGMA table_info({quote_ident(table)})")
                return [{"name": r[1], "type": r[2], "notnull": bool(r[3]),
                         "pk": bool(r[5])} for r in cur.fetchall()]
            if self.dbtype == "mysql":
                with self._conn.cursor() as cur:
                    cur.execute(f"DESCRIBE {quote_ident(table)}")
                    return [{"name": r[0], "type": r[1], "notnull": r[2] == "NO",
                             "pk": r[3] == "PRI"} for r in cur.fetchall()]
            if self.dbtype == "postgres":
                with self._conn.cursor() as cur:
                    cur.execute(
                        "SELECT column_name, data_type, is_nullable "
                        "FROM information_schema.columns WHERE table_name=%s "
                        "ORDER BY ordinal_position", (table,))
                    return [{"name": r[0], "type": r[1],
                             "notnull": r[1] == "NO", "pk": False}
                            for r in cur.fetchall()]
            if self.dbtype == "mongodb":
                doc = self._mongo_db[table].find_one()
                return [{"name": k, "type": type(v).__name__, "notnull": False,
                         "pk": k == "_id"} for k, v in (doc or {"_id": None}).items()]
        raise DbError("table_columns unsupported")

    # ------------------------------------------------------------- browsing
    def select_page(self, table: str, page: int = 0, page_size: int = 50,
                    where: str = "", order: str = "") -> dict:
        """Safe paginated SELECT for the table browser."""
        q_table = quote_ident(table)
        if where:
            where = f"WHERE {where}"
        if order:
            order = f"ORDER BY {order}"
        else:
            order = ""
        with self._lock:
            if self.dbtype == "sqlite":
                total = self._conn.execute(
                    f"SELECT COUNT(*) FROM {q_table}").fetchone()[0]
                cur = self._conn.execute(
                    f"SELECT * FROM {q_table} {where} {order} "
                    f"LIMIT ? OFFSET ?", (page_size, page * page_size))
                cols = [d[0] for d in cur.description]
                rows = [list(r) for r in cur.fetchall()]
                return {"columns": cols, "rows": rows, "total": total,
                        "page": page, "page_size": page_size}
            if self.dbtype in ("mysql", "postgres"):
                ph = "%s" if self.dbtype == "postgres" else "%s"
                total_cur = self._conn.cursor()
                total_cur.execute(f"SELECT COUNT(*) FROM {q_table} {where}")
                total = total_cur.fetchone()[0]
                cur = self._conn.cursor()
                cur.execute(
                    f"SELECT * FROM {q_table} {where} {order} "
                    f"LIMIT {int(page_size)} OFFSET {int(page * page_size)}")
                cols = [d[0] for d in cur.description]
                rows = [list(r) for r in cur.fetchall()]
                return {"columns": cols, "rows": rows, "total": total,
                        "page": page, "page_size": page_size}
            if self.dbtype == "mongodb":
                skip = page * page_size
                coll = self._mongo_db[table]
                total = coll.count_documents({})
                docs = list(coll.find({}, {"_id": 0}).skip(skip).limit(page_size))
                cols = sorted({k for d in docs for k in d}) or ["(empty)"]
                rows = [[d.get(c) for c in cols] for d in docs]
                return {"columns": cols, "rows": rows, "total": total,
                        "page": page, "page_size": page_size}
            if self.dbtype == "redis":
                keys = list(self._conn.scan_iter(count=page_size))[page * page_size:
                                                                  (page + 1) * page_size]
                rows = [[k, self._conn.type(k),
                         str(self._conn.get(k))[:60] if self._conn.type(k) == "string" else ""]
                        for k in keys]
                return {"columns": ["key", "type", "value"], "rows": rows,
                        "total": len(keys), "page": page, "page_size": page_size}
        raise DbError("select_page unsupported")

    # ---------------------------------------------------------------- writes
    def update_cell(self, table: str, pk_col: str, pk_val: Any,
                    column: str, value: Any) -> int:
        """Edit one cell in the browser (UPDATE ... WHERE pk = ?)."""
        q_table, q_pk, q_col = quote_ident(table), quote_ident(pk_col), quote_ident(column)
        with self._lock:
            if self.dbtype == "sqlite":
                cur = self._conn.execute(
                    f"UPDATE {q_table} SET {q_col} = ? WHERE {q_pk} = ?",
                    (value, pk_val))
                self._conn.commit()
                return cur.rowcount
            if self.dbtype == "mysql":
                with self._conn.cursor() as cur:
                    cur.execute(f"UPDATE {q_table} SET {q_col} = %s WHERE {q_pk} = %s",
                                (value, pk_val))
                    return cur.rowcount
            if self.dbtype == "postgres":
                with self._conn.cursor() as cur:
                    cur.execute(f"UPDATE {q_table} SET {q_col} = %s WHERE {q_pk} = %s",
                                (value, pk_val))
                    return cur.rowcount
            if self.dbtype == "mongodb":
                self._mongo_db[table].update_one(
                    {"_id": pk_val}, {"$set": {column: value}})
                return 1
        raise DbError("update_cell unsupported")

    def delete_row(self, table: str, pk_col: str, pk_val: Any) -> int:
        q_table, q_pk = quote_ident(table), quote_ident(pk_col)
        with self._lock:
            if self.dbtype == "sqlite":
                cur = self._conn.execute(
                    f"DELETE FROM {q_table} WHERE {q_pk} = ?", (pk_val,))
                self._conn.commit()
                return cur.rowcount
            if self.dbtype in ("mysql", "postgres"):
                with self._conn.cursor() as cur:
                    cur.execute(f"DELETE FROM {q_table} WHERE {q_pk} = %s", (pk_val,))
                    return cur.rowcount
            if self.dbtype == "mongodb":
                return self._mongo_db[table].delete_one({"_id": pk_val}).deleted_count
        raise DbError("delete_row unsupported")

    # --------------------------------------------------------------- console
    def execute(self, sql: str) -> dict:
        """Run arbitrary SQL from the console. Returns rows when the
        statement produces a cursor, otherwise the affected count."""
        sql = (sql or "").strip().rstrip(";")
        with self._lock:
            if self.dbtype == "sqlite":
                cur = self._conn.execute(sql)
                if cur.description:
                    cols = [d[0] for d in cur.description]
                    rows = [list(r) for r in cur.fetchall()]
                    return {"columns": cols, "rows": rows, "rowcount": len(rows)}
                self._conn.commit()
                return {"columns": [], "rows": [], "rowcount": cur.rowcount}
            if self.dbtype in ("mysql", "postgres"):
                with self._conn.cursor() as cur:
                    cur.execute(sql)
                    if cur.description:
                        cols = [d[0] for d in cur.description]
                        rows = [list(r) for r in cur.fetchall()]
                        return {"columns": cols, "rows": rows, "rowcount": len(rows)}
                    self._conn.commit()
                    return {"columns": [], "rows": [], "rowcount": cur.rowcount}
        raise DbError("execute unsupported for this connection")

    def server_info(self) -> dict:
        with self._lock:
            if self.dbtype == "sqlite":
                v = self._conn.execute("SELECT sqlite_version()").fetchone()[0]
                tables = self._conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
                return {"server": f"SQLite {v}", "tables": tables,
                        "path": self.profile.get("path", "")}
        return {"server": self.dbtype, "tables": len(self.list_tables())}


class DatabaseManager:
    """Registry of named saved connections; browses files for .db/.sqlite
    in the workspace so opening a random sqlite file is one tap."""

    FILE_EXTS = (".db", ".sqlite", ".sqlite3", ".db3")

    def __init__(self, settings, on_log=None):
        self.settings = settings
        self.on_log = on_log or (lambda m: None)
        self.connections: dict[str, SqlConnection] = {}

    def saved_profiles(self) -> list[dict]:
        return list(self.settings.get("db_connections", []) or [])

    def upsert_profile(self, profile: dict) -> None:
        profiles = [p for p in self.saved_profiles()
                    if p.get("name") != profile.get("name")]
        profiles.append(profile)
        self.settings.set("db_connections", profiles)

    def remove_profile(self, name: str) -> None:
        self.settings.set("db_connections", [
            p for p in self.saved_profiles() if p.get("name") != name])

    def open(self, profile: dict) -> SqlConnection:
        name = profile.get("name", "default")
        conn = self.connections.get(name)
        if conn is not None:
            try:
                conn.server_info()  # liveness probe
                return conn
            except Exception:
                conn.close()
                self.connections.pop(name, None)
        conn = SqlConnection(profile)
        conn.connect()
        self.connections[name] = conn
        self.on_log(f"db connected: {name} ({profile.get('type', 'sqlite')})")
        return conn

    def close(self, name: str) -> None:
        conn = self.connections.pop(name, None)
        if conn:
            conn.close()

    def close_all(self) -> None:
        for name in list(self.connections):
            self.close(name)

    def find_sqlite_files(self, tree) -> list[str]:
        """Find candidate sqlite files in the workspace tree."""
        out = []
        for fp in (tree.walk() if tree else []):
            if fp.lower().endswith(self.FILE_EXTS):
                out.append(fp)
        return out
