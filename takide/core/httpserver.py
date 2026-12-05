"""Embedded HTTP server: serves editor.html, vendor assets and the JSON API
that the Monaco page (and Markdown preview) call from inside the in-app
WebView via same-origin fetch().

Design notes
------------
* Binds 127.0.0.1 only (loopback) so nothing is exposed off-device.
* No external network is needed after install: Monaco, marked, DOMPurify and
  highlight.js are vendored under assets/vendor/.
* The editor page POSTs document content, cursor position, config changes;
  the server translates them into IDE actions (autosave, status, palette).
* A lightweight long-poll `/events` channel lets the page reflect theme
  changes and incoming "run output" without a websocket stack.
"""
from __future__ import annotations

import json
import threading
import time
import queue
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse, parse_qs

MAX_BODY = 32 * 1024 * 1024  # 32 MB documents should be plenty


class _AssetCache:
    """Small in-memory cache of static file bytes + guessed content type."""

    TYPES = {
        ".html": "text/html; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".ttf": "font/ttf",
        ".woff": "font/woff",
        ".png": "image/png",
        ".ico": "image/x-icon",
    }

    def __init__(self, root: Path, limit: int = 64):
        self.root = root
        self.limit = limit
        self._cache: dict[Path, tuple[bytes, str]] = {}
        self._lock = threading.Lock()

    def get(self, rel: str) -> tuple[bytes, str] | None:
        path = (self.root / rel).resolve()
        try:
            if not str(path).startswith(str(self.root.resolve())):
                return None  # path traversal
        except Exception:
            return None
        if not path.is_file():
            return None
        with self._lock:
            if path in self._cache:
                return self._cache[path]
        data = path.read_bytes()
        ctype = self.TYPES.get(path.suffix.lower(), "application/octet-stream")
        with self._lock:
            if len(self._cache) < self.limit:
                self._cache[path] = (data, ctype)
        return data, ctype


class EventFanout:
    """Broadcast channel: WebView pages subscribe, Python publishes."""

    def __init__(self, backlog: int = 200):
        self._backlog = backlog
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=self._backlog)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, event: dict) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass


class ApiHandler(BaseHTTPRequestHandler):
    """HTTP handler; `self.server.api` provides the route callbacks."""

    server: "LoopServer"

    # ------------------------------------------------------------- plumbing
    def log_message(self, fmt: str, *args: Any) -> None:
        pass  # keep the IDE console clean

    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "http://127.0.0.1")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj: Any, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"))

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {"_raw": raw.decode("utf-8", "replace")}

    # ---------------------------------------------------------------- GET
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}

        if route == "/health":
            return self._json({"ok": True, "ts": time.time()})

        if route == "/events":  # long-poll
            self.server.fanout_wait(self, qs.get("since", "0"))
            return

        if route.startswith("/api/"):
            fn = self.server.api.get(("GET", route))
            if fn:
                try:
                    # same three token carriers as do_POST
                    tok = self.headers.get("X-Tak-Token")
                    if tok:
                        qs.setdefault("token", tok)
                    return self._json(fn(qs))
                except Exception as exc:
                    return self._json({"error": str(exc)}, code=500)
            return self._json({"error": "no such route", "route": route}, code=404)

        # static assets under assets/vendor and pages/
        rel = route.lstrip("/")
        if not rel:
            rel = "pages/index.html"
        if rel.startswith("pages/") or rel.startswith("vendor/"):
            hit = self.server.assets.get(rel)
            if hit:
                data, ctype = hit
                if rel.endswith(".html"):
                    data = self._inject_token(data)
                return self._send(200, data, ctype)
            return self._send(404, b"not found", "text/plain")

        return self._send(404, b"not found", "text/plain")

    # ---------------------------------------------------------------- POST
    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        body = self._read_body()
        # Token can arrive three ways (see editor.html): the X-Tak-Token
        # header on every fetch, a `token` query param, or a `token` field
        # in the JSON body. Accept any of them so GET and POST endpoints
        # validate consistently. The handlers read `qs`/`body`, so inject
        # the header value into both views.
        tok = self.headers.get("X-Tak-Token")
        if tok:
            qs.setdefault("token", tok)
            if isinstance(body, dict):
                body.setdefault("token", tok)
        fn = self.server.api.get(("POST", route))
        if fn:
            try:
                return self._json(fn(body))
            except Exception as exc:
                return self._json({"error": str(exc)}, code=500)
        return self._json({"error": "no such route", "route": route}, code=404)

    def do_OPTIONS(self) -> None:  # WebView fetch() preflight safety
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "http://127.0.0.1")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        # X-Tak-Token must be allowed or preflight rejects every authorized
        # editor fetch that sends the token via header.
        self.send_header("Access-Control-Allow-Headers",
                          "Content-Type, X-Tak-Token")
        self.end_headers()

    def _inject_token(self, data: bytes) -> bytes:
        """Editor/preview pages embed a token; replace placeholder with the
        per-session one so only our WebViews can call the API."""
        tok = self.server.token.encode()
        return data.replace(b"__API_TOKEN__", tok)


class LoopServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        assets_root: Path,
        api: dict[tuple[str, str], Callable[[Any], Any]],
        token: str,
        port: int = 0,
    ):
        super().__init__(("127.0.0.1", port), ApiHandler)
        self.assets = _AssetCache(assets_root)
        self.api = api
        self.token = token
        self.fanout = EventFanout()
        self.started_at = time.time()

    # ------------------------------------------------------- fanout logic
    def fanout_wait(self, handler: ApiHandler, since: str) -> None:
        q = self.fanout.subscribe()
        try:
            deadline = time.time() + 25.0
            while time.time() < deadline:
                try:
                    ev = q.get(timeout=1.0)
                except queue.Empty:
                    continue
                payload = json.dumps([ev]).encode("utf-8")
                handler._send(200, payload)
                return
            handler._send(200, b"[]", ctype="application/json")
        finally:
            self.fanout.unsubscribe(q)

    def publish(self, event: dict) -> None:
        self.fanout.publish(event)


def start_loop_server(
    assets_root: Path,
    api: dict[tuple[str, str], Callable[[Any], Any]],
    port: int = 0,
    token: str = "",
) -> tuple[LoopServer, int]:
    srv = LoopServer(assets_root, api, token or "takide", port=port)
    t = threading.Thread(target=srv.serve_forever, daemon=True, name="takide-http")
    t.start()
    return srv, srv.server_address[1]
