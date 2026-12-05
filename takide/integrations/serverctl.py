"""Remote server monitor & control (replaces the "Remote - SSH" plus
server-dashboard extensions with an operator console).

Runs over the same paramiko connections the remote workspace uses:
  * system snapshot: uptime, load, cpu cores, memory, disk, top processes
  * service control: systemctl status/start/stop/restart (needs sudo only
    when the service requires it — the error text is shown honestly)
  * docker helper: ps / images / logs tail (when docker exists remotely)
  * quick shell commands with output streaming back into the log panel
Everything is plain SSH exec; no agent needs to be installed server-side.
"""
from __future__ import annotations

import re
from typing import Optional

from ..workspace.remote import RemoteTree

SNAPSHOT_SCRIPT = r"""
printf 'HOSTNAME='; hostname
printf 'KERNEL='; uname -sr
printf 'UPTIME='; uptime -p 2>/dev/null || uptime
printf 'LOAD='; cat /proc/loadavg 2>/dev/null | cut -d' ' -f1-3
printf 'CORES='; nproc 2>/dev/null || grep -c ^processor /proc/cpuinfo
printf 'MEM='; free -m 2>/dev/null | awk '/Mem:/{print $2" total, "$3" used, "$4" free MB"}'
printf 'DISK='; df -h / 2>/dev/null | tail -1 | awk '{print $2" total, "$3" used, "$4" free ("$5")"}'
printf 'TOPPROC=\n'; ps -eo pid,comm,%cpu,%mem --sort=-%cpu 2>/dev/null | head -6
"""

DOCKER_PS = "docker ps --format '{{.Names}}\t{{.Status}}\t{{.Image}}' 2>/dev/null"
DOCKER_IMAGES = "docker images --format '{{.Repository}}:{{.Tag}}\t{{.Size}}' 2>/dev/null | head -20"


def _kv(output: str) -> dict:
    """Parse KEY=value output lines into a dict; TOPPROC= is multiline."""
    data: dict = {}
    current_key = None
    for line in (output or "").splitlines():
        m = re.match(r"^([A-Z]+)=(.*)$", line)
        if m:
            current_key = m.group(1)
            data[current_key] = m.group(2)
        elif current_key == "TOPPROC" and line.strip():
            data.setdefault("top", []).append(line.strip())
    return data


class ServerControl:
    """Wraps one RemoteTree (SSH) for monitoring/control operations."""

    def __init__(self, remote: RemoteTree):
        self.remote = remote

    def _run(self, cmd: str, timeout: float = 30.0) -> dict:
        return self.remote.run(cmd, timeout=timeout)

    # ------------------------------------------------------------- snapshot
    def snapshot(self) -> dict:
        res = self._run("sh -c " + repr(SNAPSHOT_SCRIPT.strip()).replace("'", '"'))
        out = res.get("out", "") + res.get("err", "")
        data = _kv(out)
        data["connected"] = res.get("code") == 0
        data["host"] = self.remote.host
        return data

    # -------------------------------------------------------------- services
    def service_status(self, service: str) -> dict:
        res = self._run(f"systemctl is-active {service}; "
                       f"systemctl is-enabled {service}")
        lines = (res.get("out") or "").split()
        return {"service": service,
                "active": lines[0] if lines else "unknown",
                "enabled": lines[1] if len(lines) > 1 else "unknown"}

    def service_action(self, service: str, action: str) -> dict:
        if action not in ("status", "start", "stop", "restart", "reload"):
            return {"error": f"unsupported action {action}"}
        res = self._run(f"systemctl {action} {service} 2>&1; "
                       f"echo EXIT=$?")
        return {"service": service, "action": action,
                "output": (res.get("out") or "").strip()[-2000:]}

    def list_services(self) -> list[dict]:
        res = self._run(
            "systemctl list-units --type=service --state=running "
            "--no-pager --no-legend 2>/dev/null | head -30 | awk '{print $1}'")
        names = [n for n in (res.get("out") or "").split() if n.endswith(".service")]
        return [{"service": n} for n in names]

    # ---------------------------------------------------------------- docker
    def docker_ps(self) -> list[dict]:
        res = self._run(DOCKER_PS)
        rows = []
        for line in (res.get("out") or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                rows.append({"name": parts[0], "status": parts[1],
                             "image": parts[2] if len(parts) > 2 else ""})
        return rows

    def docker_logs(self, container: str, tail: int = 50) -> str:
        res = self._run(f"docker logs --tail {int(tail)} {container} 2>&1")
        return (res.get("out") or "").strip()[-4000:]

    def docker_images(self) -> list[dict]:
        res = self._run(DOCKER_IMAGES)
        rows = []
        for line in (res.get("out") or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                rows.append({"image": parts[0], "size": parts[1]})
        return rows

    # ----------------------------------------------------------------- shell
    def shell(self, cmd: str, timeout: float = 120.0) -> dict:
        return self._run(cmd, timeout=timeout)

    # ---------------------------------------------------------------- network
    def listening_ports(self) -> list[dict]:
        res = self._run(
            "ss -tlnp 2>/dev/null | tail -n +2 | awk '{print $4, $6}' | head -20")
        rows = []
        for line in (res.get("out") or "").splitlines():
            parts = line.split()
            if len(parts) >= 2:
                rows.append({"address": parts[0], "process": " ".join(parts[1:])})
        return rows
