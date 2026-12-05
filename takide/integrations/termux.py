"""Termux integration layer.

Three levels of cooperation with Termux, all optional:
1. Termux installed & `termux-prefix` visible  -> runtimes (pkg) & shells work
2. Termux:Tasker + allow-external-apps        -> RUN_COMMAND intents work
3. Termux:API                                  -> termux-api commands work

The bridge agent: a small Python file installed into
$PREFIX/../home/.takide/agent.py. The IDE launches it inside Termux via
RUN_COMMAND intents; it opens a TCP socket on 127.0.0.1:<port> and accepts
JSON lines: {"cmd": [...], "cwd": str} replying {"code", "out"} and streaming
stdout lines. This is what powers the embedded terminal ("python manage.py
runserver", "migrate", npm, etc.) without any root.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from ..core.events import bus, EV_TERMUX_STATE, EV_TERMINAL_OUT
from ..core.platform import (
    has_termux_api_app, is_android, is_termux_env, run_termux_api,
    termux_prefix, termux_apps_dir,
)

AGENT_SOURCE = r'''#!/data/data/com.termux/files/usr/bin/python3
"""TakIDE Termux bridge agent. Started by the IDE via RUN_COMMAND intents.
Listens on 127.0.0.1:<port> and executes JSON line commands for the IDE."""
import json, os, socket, subprocess, sys, threading

HOST, PORT = "127.0.0.1", int(os.environ.get("ORBIT_AGENT_PORT", "9099"))
LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent.log")

def log(msg):
    try:
        with open(LOG, "a") as fh: fh.write(msg + "\n")
    except Exception: pass

def handle(conn, addr):
    buf = b""
    try:
        conn.settimeout(600)
        while True:
            chunk = conn.recv(65536)
            if not chunk: break
            buf += chunk
            if b"\n" in buf:
                req_raw, buf = buf.split(b"\n", 1)
                if not req_raw.strip(): continue
                try: req = json.loads(req_raw.decode("utf-8"))
                except Exception:
                    conn.sendall(json.dumps({"code":1,"out":"bad json"}).encode()+b"\n"); continue
                cmd = req.get("cmd")
                if cmd is None: continue
                cwd = req.get("cwd") or os.environ.get("HOME")
                env = dict(os.environ)
                env.update(req.get("env") or {})
                interactive = bool(req.get("interactive"))
                if interactive:
                    p = subprocess.Popen(cmd, shell=isinstance(cmd, str), cwd=cwd,
                                         env=env, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True)
                    for line in p.stdout:
                        conn.sendall(json.dumps({"stream": line.rstrip("\n")}).encode()+b"\n")
                    p.wait()
                    conn.sendall(json.dumps({"code": p.returncode}).encode()+b"\n")
                else:
                    p = subprocess.run(cmd if isinstance(cmd, list) else [cmd],
                                       shell=isinstance(cmd, str), cwd=cwd, env=env,
                                       capture_output=True, text=True, timeout=600)
                    out = (p.stdout or "") + (p.stderr or "")
                    conn.sendall(json.dumps({"code": p.returncode, "out": out[:200000]}).encode()+b"\n")
    except Exception as exc:
        log(f"handler error: {exc}")
    finally:
        try: conn.close()
        except Exception: pass

def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, PORT)); srv.listen(8)
    log(f"agent listening on {HOST}:{PORT}")
    while True:
        conn, addr = srv.accept()
        threading.Thread(target=handle, args=(conn, addr), daemon=True).start()

if __name__ == "__main__":
    main()
'''


class TermuxBridge:
    """Detects Termux, installs the agent, executes commands inside Termux."""

    def __init__(self, port: int = 9099, on_log: Optional[Callable] = None):
        self.port = port
        self.on_log = on_log or (lambda m: None)
        self.prefix: Optional[Path] = termux_prefix()
        self.home: Optional[Path] = termux_apps_dir()
        self._sock: Optional[socket.socket] = None
        self._connected = False
        self._launch_lock = threading.Lock()

    # ------------------------------------------------------------ detection
    @property
    def available(self) -> bool:
        return self.prefix is not None or is_termux_env()

    def describe(self) -> dict:
        return {
            "available": self.available,
            "prefix": str(self.prefix) if self.prefix else "",
            "home": str(self.home) if self.home else "",
            "tasker": self._tasker_available(),
            "api_app": has_termux_api_app(),
        }

    def _tasker_available(self) -> bool:
        # Termux:Tasker package is only queryable via <queries> in the APK
        # manifest; assume present when termux binaries are on PATH.
        return self.available

    # ---------------------------------------------------------- agent setup
    def agent_path(self) -> Optional[Path]:
        if self.home:
            return Path(self.home) / ".takide" / "agent.py"
        return None

    def install_agent(self) -> Optional[Path]:
        p = self.agent_path()
        if not p:
            return None
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(AGENT_SOURCE, "utf-8")
        os.chmod(p, 0o755)
        return p

    def launch_agent_cmd(self) -> Optional[list[str]]:
        """Command to start the agent inside Termux."""
        prefix = self.prefix
        p = self.install_agent()
        if not prefix or not p:
            return None
        py = prefix / "bin" / "python3"
        env = f"ORBIT_AGENT_PORT={self.port}"
        # bash -c so the env var is applied inside Termux
        return ["bash", "-c", f"export {env} && exec {py} {p}"]

    # ------------------------------------------------------------- am/broadc
    def start_agent_via_intent(self) -> bool:
        """Fire the RUN_COMMAND broadcast (works when Termux:Tasker is
        installed and allow-external-apps is on). On-device only."""
        if not is_android():
            return False
        cmd = self.launch_agent_cmd()
        if not cmd:
            return False
        script_id = "takide-agent"
        from ..core.platform import termux_run_command_intent
        intent = termux_run_command_intent(
            script_id, cmd[0], cmd[2:], workdir=str(self.home or "/"),
        )
        try:
            subprocess.run(["am"] + intent.split(), capture_output=True, timeout=10)
            return True
        except Exception as exc:
            self.on_log(f"intent failed: {exc}")
            return False

    # ------------------------------------------------------------- sockets
    def _connect(self, timeout: float = 2.0) -> Optional[socket.socket]:
        if self._sock is not None:
            return self._sock
        try:
            s = socket.create_connection(("127.0.0.1", self.port), timeout)
            self._sock = s
            return s
        except Exception:
            return None

    def is_agent_up(self) -> bool:
        s = self._connect()
        return s is not None

    def stop(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
        self._sock = None
        self._connected = False

    # --------------------------------------------------------------- exec
    def exec(self, cmd, cwd: Optional[str] = None, timeout: float = 600.0,
             interactive: bool = False, line_cb: Optional[Callable] = None
             ) -> Optional[dict]:
        """Run a command inside Termux through the agent socket.
        `cmd` may be a str (shell) or list (argv). Returns the reply dict or
        None when the agent is unreachable."""
        s = self._connect()
        if s is None:
            return None
        payload = {"cmd": cmd, "cwd": cwd, "interactive": interactive}
        try:
            s.sendall(json.dumps(payload).encode() + b"\n")
            if not interactive:
                s.settimeout(timeout)
                buf = b""
                while b"\n" not in buf:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                line, _, rest = buf.partition(b"\n")
                return json.loads(line.decode("utf-8"))
            # interactive: stream lines to line_cb until {"code":...}
            s.settimeout(timeout)
            buf = b""
            last: dict = {"code": 0}
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        ev = json.loads(line.decode("utf-8"))
                    except Exception:
                        continue
                    if "stream" in ev and line_cb:
                        line_cb(ev["stream"])
                    elif "code" in ev:
                        last = ev
                        if ev.get("code") is not None:
                            return last
            return last
        except Exception as exc:
            self.stop()
            return {"code": -1, "out": str(exc)}

    # ------------------------------------------------------------ termux-api
    def api(self, *args: str) -> tuple[bool, str]:
        return run_termux_api(*args)

    # ------------------------------------------------------- pkg operations
    def pkg_install(self, pkgs: list[str]) -> Optional[dict]:
        """Install packages via `pkg` inside Termux through the agent."""
        cmd = ["pkg", "install", "-y", *pkgs]
        return self.exec(cmd, interactive=True,
                        line_cb=lambda ln: self.on_log(ln))

    def exec_shell(self, shell_cmd: str, cwd: Optional[str] = None,
                  line_cb: Optional[Callable] = None) -> Optional[dict]:
        return self.exec(shell_cmd, cwd=cwd, interactive=True, line_cb=line_cb)
