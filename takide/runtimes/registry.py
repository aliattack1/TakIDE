"""Runtime registry: language toolchains the IDE can run, with on-demand
install. Nothing is downloaded at startup; install happens only when the user
runs a file of that type (prompt) or requests it from the Runtimes view.

On Android+Termux every non-Python toolchain is installed via Termux `pkg`
(e.g. `pkg install openjdk-21`). On desktop the same commands use the system
package manager or official downloads. The registry stores the exact install
command and a verification command per runtime so the UI can show honest
status: available / missing / version.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from ..core.events import bus, EV_RUNTIME_INSTALLING, EV_RUNTIME_READY
from ..core.platform import (first_version, is_android, is_termux_env,
                             termux_prefix)


@dataclass
class Runtime:
    rid: str
    name: str
    bin: str                       # binary name to probe
    version_args: list[str] = field(default_factory=lambda: ["--version"])
    # verify command -> parse version
    web3: bool = False             # covers web3-style workflows (npm, truffle…)
    termux_pkg: list[str] = field(default_factory=list)
    apt_pkg: list[str] = field(default_factory=list)   # desktop debian
    brew_pkg: str = ""
    url: str = ""                  # docs/homepage
    note: str = ""
    # how to execute a file of this runtime: format with {file},{dir}
    run_tpl: str = "{bin} {file}"
    interp_tpl: str = ""           # for compiled: compile step tpl
    entry_project_files: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.name} ({self.rid})"


def _termux_pkg_bin(pkg: str) -> str:
    """Binaries sometimes differ from package names on Termux."""
    return {
        "openjdk-21": "java",
        "openjdk-17": "java",
        "rust": "rustc",
        "golang": "go",
        "clang": "clang",
        "dotnet": "dotnet",
        "php": "php",
        "ruby": "ruby",
        "lua53": "lua",
        "lua54": "lua",
        "perl": "perl",
        "r-base": "R",
    }.get(pkg, pkg)


REGISTRY: list[Runtime] = [
    Runtime(
        rid="python", name="Python 3", bin="python3",
        version_args=["--version"],
        termux_pkg=["python"], apt_pkg=["python3"],
        url="https://www.python.org",
        run_tpl="{bin} {file}",
        note="Batteries included; pip install via terminal.",
    ),
    Runtime(
        rid="node", name="Node.js (Web3 & web)", bin="node", web3=True,
        version_args=["--version"],
        termux_pkg=["nodejs"], apt_pkg=["nodejs"],
        url="https://nodejs.org",
        run_tpl="{bin} {file}",
        entry_project_files=["package.json"],
        note="npm/npx/hardhat/truffle workflows run through the terminal.",
    ),
    Runtime(
        rid="clang", name="C & C++ (clang)", bin="clang",
        version_args=["--version"],
        termux_pkg=["clang"], apt_pkg=["clang"],
        url="https://clang.llvm.org",
        interp_tpl="{bin} {file} -o {out} && {out}",
        run_tpl="{bin} {file} -o {out} && {out}",
        note="Compile & run in one step; .c → binary next to the file.",
    ),
    Runtime(
        rid="dotnet", name=".NET / C#", bin="dotnet",
        version_args=["--version"],
        termux_pkg=["dotnet-sdk"],  # community package
        apt_pkg=["dotnet-sdk-8.0"],
        url="https://dotnet.microsoft.com",
        run_tpl="{bin} run {dir}", interp_tpl="{bin} run {dir}",
        note="dotnet run inside the project directory.",
    ),
    Runtime(
        rid="openjdk", name="Java (OpenJDK)", bin="java",
        version_args=["-version"],
        termux_pkg=["openjdk-21"], apt_pkg=["openjdk-21-jdk"],
        url="https://openjdk.org",
        interp_tpl="javac {file} -d {out} && java -cp {out} {main}",
        run_tpl="javac {file} -d {out} && java -cp {out} {main}",
        note="javac then run the main class.",
    ),
    Runtime(
        rid="php", name="PHP", bin="php", version_args=["--version"],
        termux_pkg=["php"], apt_pkg=["php-cli"],
        url="https://php.net", run_tpl="{bin} {file}",
    ),
    Runtime(
        rid="rust", name="Rust", bin="rustc", version_args=["--version"],
        termux_pkg=["rust"], apt_pkg=["rustc"],
        url="https://rust-lang.org",
        run_tpl="rustc {file} -o {out} && {out}",
    ),
    Runtime(
        rid="golang", name="Go", bin="go", version_args=["version"],
        termux_pkg=["golang"], apt_pkg=["golang-go"],
        url="https://go.dev", run_tpl="go run {file}",
    ),
    Runtime(
        rid="ruby", name="Ruby", bin="ruby", version_args=["--version"],
        termux_pkg=["ruby"], apt_pkg=["ruby"],
        url="https://www.ruby-lang.org", run_tpl="{bin} {file}",
    ),
    Runtime(
        rid="lua", name="Lua", bin="lua", version_args=["-v"],
        termux_pkg=["lua54"], apt_pkg=["lua5.4"],
        url="https://lua.org", run_tpl="{bin} {file}",
    ),
    Runtime(
        rid="perl", name="Perl", bin="perl", version_args=["--version"],
        termux_pkg=["perl"], apt_pkg=["perl"],
        url="https://perl.org", run_tpl="{bin} {file}",
    ),
    Runtime(
        rid="r", name="R", bin="R", version_args=["--version"],
        termux_pkg=["r-base"], apt_pkg=["r-base-core"],
        url="https://r-project.org", run_tpl="Rscript {file}",
    ),
    Runtime(
        rid="bash", name="Shell", bin="bash", version_args=["--version"],
        termux_pkg=["bash"], apt_pkg=["bash"],
        url="https://gnu.org/software/bash/", run_tpl="{bin} {file}",
    ),
]

BY_ID: dict[str, Runtime] = {r.rid: r for r in REGISTRY}


class RuntimeManager:
    """Probe, install (Termux pkg / apt), and run file commands."""

    def __init__(self, on_log=None, settings=None):
        self.on_log = on_log or (lambda msg: None)
        self.settings = settings
        self._installing: set[str] = set()

    # ------------------------------------------------------------ probing
    def find_bin(self, rt: Runtime) -> Optional[str]:
        """Locate the runtime binary, including Termux prefix paths."""
        candidates = [rt.bin]
        if rt.rid == "python":
            candidates.append("python")
        prefix = termux_prefix()
        for cand in candidates:
            p = shutil.which(cand)
            if p:
                return p
            if prefix:
                direct = str(prefix / "bin" / cand)
                if os.access(direct, os.X_OK):
                    return direct
        return None

    def version_of(self, rt: Runtime) -> Optional[str]:
        path = self.find_bin(rt)
        if not path:
            return None
        try:
            cp = subprocess.run(
                [path, *rt.version_args], capture_output=True, text=True,
                timeout=15,
            )
            text = (cp.stdout or "") + (cp.stderr or "")
            return first_version(text) or (text.strip()[:24] or None)
        except Exception:
            return None

    def status(self) -> list[dict]:
        out = []
        for rt in REGISTRY:
            ver = self.version_of(rt)
            out.append({
                "id": rt.rid, "name": rt.name, "version": ver or "",
                "installed": ver is not None,
                "web3": rt.web3,
                "url": rt.url, "note": rt.note,
                "installing": rt.rid in self._installing,
            })
        return out

    # ----------------------------------------------------------- installing
    def install_command(self, rt: Runtime) -> tuple[str, list[str]]:
        """(display command, argv) used to install `rt` on this platform."""
        if is_android() or is_termux_env():
            pkgs = rt.termux_pkg or rt.apt_pkg
            return (f"pkg install -y {' '.join(pkgs)}",
                    ["pkg", "install", "-y", *pkgs])
        if shutil.which("apt-get"):
            pkgs = rt.apt_pkg or rt.termux_pkg
            return (f"sudo apt-get install -y {' '.join(pkgs)}",
                    ["sudo", "apt-get", "install", "-y", *pkgs])
        if shutil.which("brew"):
            pkg = rt.brew_pkg or rt.apt_pkg[0] if rt.apt_pkg else rt.rid
            return (f"brew install {pkg}", ["brew", "install", pkg])
        return (rt.url, [])  # manual: open docs

    def install(self, rt: Runtime, runner: Optional[Callable] = None) -> Optional[str]:
        """Install via Termux pkg/apt. `runner` executes the argv list and
        returns combined output (used by the Termux bridge or subprocess).
        Returns output text or None when unsupported."""
        if rt.rid in self._installing:
            return "already installing"
        self._installing.add(rt.rid)
        bus.publish(EV_RUNTIME_INSTALLING, runtime=rt.rid, name=rt.name)
        try:
            display, argv = self.install_command(rt)
            self.on_log(f"$ {display}")
            if runner is not None:
                out = runner(argv)
            elif argv:
                cp = subprocess.run(argv, capture_output=True, text=True)
                out = (cp.stdout or "") + (cp.stderr or "")
            else:
                out = f"No automatic installer on this platform; see {rt.url}"
            ver = self.version_of(rt)
            if ver:
                bus.publish(EV_RUNTIME_READY, runtime=rt.rid, version=ver)
            return out or "(no output)"
        finally:
            self._installing.discard(rt.rid)

    # ----------------------------------------------------------------- run
    def build_run_command(self, rt: Runtime, file: str) -> dict:
        """Compose the exact shell command to run `file` with `rt`."""
        binp = self.find_bin(rt) or rt.bin
        out_bin = str(Path(file).with_suffix(""))          # a.c -> ./a
        d = os.path.dirname(file) or "."
        main = Path(file).stem
        cmd = (rt.run_tpl or "{bin} {file}").format(
            bin=binp, file=file, out=out_bin, dir=d, main=main)
        return {"command": cmd, "runtime": rt.rid, "workdir": d}

    def ensure_runnable(self, path: str) -> tuple[Optional[Runtime], Optional[str]]:
        """Return (runtime, missing-runtime-id) for a file path. If the
        runtime is missing, callers should prompt to install (the actual
        download only happens after user consent)."""
        from ..workspace.languages import runtime_for
        rid = runtime_for(path)
        if not rid:
            return None, None
        rt = BY_ID.get(rid)
        if rt is None:
            return None, None
        if self.version_of(rt) is None:
            return rt, rid
        return rt, None
