"""Git integration: dulwich (pure-python, works on Android without git binary)
with CLI fallback when `git` exists. Surface API:
  status() -> staged/unstaged/untracked lists
  stage/unstage/discard, commit, branch ops, log, clone, push, pull
Everything operates on a LocalTree root. Remote ops accept auth (PAT).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..core.events import bus, EV_GIT_STATE

try:
    from dulwich.repo import Repo
    from dulwich.porcelain import (
        add, commit as dw_commit, clone as dw_clone, push as dw_push,
        pull as dw_pull,
    )
    HAS_DULWICH = True
except Exception:
    HAS_DULWICH = False


class GitError(Exception):
    pass


@dataclass
class GitFile:
    path: str
    status: str  # M / A / D / ? / R
    old_path: str = ""

    def as_dict(self):
        return {"path": self.path, "status": self.status, "oldPath": self.old_path}


@dataclass
class GitStatus:
    branch: str = ""
    upstream: str = ""
    ahead: int = 0
    behind: int = 0
    staged: list = field(default_factory=list)
    unstaged: list = field(default_factory=list)
    untracked: list = field(default_factory=list)
    has_git: bool = False
    detached: bool = False

    def as_dict(self):
        return {
            "branch": self.branch, "upstream": self.upstream,
            "ahead": self.ahead, "behind": self.behind,
            "staged": [f.as_dict() for f in self.staged],
            "unstaged": [f.as_dict() for f in self.unstaged],
            "untracked": [f.as_dict() for f in self.untracked],
            "hasGit": self.has_git, "detached": self.detached,
        }


class GitRepo:
    """One open repository; `root` is the workspace root (or any dir in it)."""

    def __init__(self, root: str, settings=None):
        self.root = str(root)
        self.settings = settings
        self.use_cli = shutil.which("git") is not None
        self._repo = None
        if HAS_DULWICH:
            try:
                self._repo = Repo(self.root)
            except Exception:
                self._repo = None
        if self._repo is None and not self.use_cli:
            # init through dulwich if creating
            pass

    # ----------------------------------------------------------- detection
    @staticmethod
    def detect(root: str) -> Optional[str]:
        """Return repo root if `root` lies inside a work tree."""
        cur = Path(root).resolve()
        for cand in [cur, *cur.parents]:
            if (cand / ".git").exists():
                return str(cand)
            if str(cand) == "/":
                break
        return None

    def is_repo(self) -> bool:
        return GitRepo.detect(self.root) is not None

    def init(self) -> None:
        if self.use_cli:
            subprocess.run(["git", "init"], cwd=self.root, capture_output=True)
        elif HAS_DULWICH:
            from dulwich.repo import Repo
            self._repo = Repo.init(self.root)
        else:
            raise GitError("no git backend available")

    # ---------------------------------------------------------------- status
    def status(self) -> GitStatus:
        st = GitStatus()
        repo_root = GitRepo.detect(self.root)
        st.has_git = repo_root is not None
        if not st.has_git:
            return st
        if self._repo is not None:
            self._status_dulwich(st, repo_root)
        else:
            self._status_cli(st)
        return st

    def _status_dulwich(self, st: GitStatus, repo_root: str) -> None:
        from dulwich.porcelain import status as dw_status, active_branch
        rep = self._repo
        try:
            st.branch = active_branch(rep).decode() or ""
        except Exception:
            st.branch = ""
        staged, unstaged, untracked = dw_status(self.root)
        for p in staged.get("add", []) or []:
            st.staged.append(GitFile(self._rel(p, repo_root), "A"))
        for p in staged.get("delete", []) or []:
            st.staged.append(GitFile(self._rel(p, repo_root), "D"))
        for p in staged.get("modify", []) or []:
            st.staged.append(GitFile(self._rel(p, repo_root), "M"))
        for p in (unstaged or []):
            st.unstaged.append(GitFile(self._rel(p, repo_root), "M"))
        for p in (untracked or []):
            st.untracked.append(GitFile(self._rel(p, repo_root), "?"))

    def _status_cli(self, st: GitStatus) -> None:
        cp = subprocess.run(
            ["git", "status", "--porcelain=v1", "-b"],
            cwd=self.root, capture_output=True, text=True,
        )
        if cp.returncode != 0:
            raise GitError(cp.stderr or "git status failed")
        lines = cp.stdout.splitlines()
        if lines:
            head = lines[0]
            if head.startswith("## "):
                parts = head[3:].split("...")
                st.branch = parts[0]
                if len(parts) > 1:
                    st.upstream = parts[1]
                    st.ahead = (int(m.group(1)) if
                                (m := __import__("re").search(r"ahead (\d+)", head)) else 0)
                    st.behind = (int(m.group(1)) if
                                 (m := __import__("re").search(r"behind (\d+)", head)) else 0)
                if st.branch.startswith("(no branch"):
                    st.detached = True
                    st.branch = st.branch.strip("()").replace("no branch, ", "")
        for line in lines[1:]:
            if len(line) < 4:
                continue
            x, y, path = line[0], line[1], line[3:]
            path = path.split(" -> ")[-1].strip('"')
            if x == "?" and y == "?":
                st.untracked.append(GitFile(path, "?"))
            else:
                if x not in (" ", "U"):
                    st.staged.append(GitFile(path, x))
                if y not in (" ",):
                    st.unstaged.append(GitFile(path, y if y != "D" else "D"))

    def _rel(self, p, repo_root: str) -> str:
        if isinstance(p, bytes):
            p = p.decode()
        return p

    # -------------------------------------------------------------- staging
    def stage(self, paths: list[str]) -> None:
        if self.use_cli:
            subprocess.run(["git", "add", "--", *paths], cwd=self.root,
                          capture_output=True)
        elif self._repo is not None:
            from dulwich.porcelain import add as dw_add
            if not paths:
                dw_add(repo=self.root)
            else:
                dw_add(repo=self.root, paths=paths)

    def unstage(self, paths: list[str]) -> None:
        if self.use_cli:
            subprocess.run(["git", "reset", "HEAD", "--", *paths], cwd=self.root,
                          capture_output=True)
        elif self._repo is not None:
            from dulwich.porcelain import reset
            try:
                reset(self.root)
            except Exception:
                pass

    def discard(self, paths: list[str]) -> None:
        if self.use_cli:
            subprocess.run(["git", "checkout", "--", *paths], cwd=self.root,
                          capture_output=True)

    # ---------------------------------------------------------------- commit
    def _identity(self) -> tuple[str, str]:
        if self.settings is not None:
            name = (self.settings.get("git.username") or
                    os.environ.get("GIT_AUTHOR_NAME", "TakIDE"))
            email = (self.settings.get("git.email") or
                     os.environ.get("GIT_AUTHOR_EMAIL", "takide@localhost"))
            return name, email
        return "TakIDE", "takide@localhost"

    def commit(self, message: str) -> str:
        if self.use_cli:
            # CI runners (GitHub Actions, Docker) have no global git
            # identity, so a bare `git commit` fails with "Author identity
            # unknown" / "empty ident name not allowed". Pass -c flags so
            # the commit always carries an identity (mirrors what the
            # dulwich path does via _identity()).
            name, email = self._identity()
            cp = subprocess.run(
                ["git", "-c", f"user.name={name}",
                 "-c", f"user.email={email}",
                 "commit", "-m", message], cwd=self.root,
                capture_output=True, text=True)
            if cp.returncode != 0:
                raise GitError(cp.stderr or "commit failed")
            return cp.stdout.strip()
        if self._repo is not None:
            name, email = self._identity()
            from dulwich.porcelain import commit as dw_commit
            sha = dw_commit(self.root, message=message,
                            author=f"{name} <{email}>")
            return sha.decode() if isinstance(sha, bytes) else str(sha)
        raise GitError("no git backend")

    def log(self, limit: int = 50) -> list[dict]:
        out = []
        if self.use_cli:
            cp = subprocess.run(
                ["git", "log", f"-{limit}", "--pretty=format:%H%x1f%an%x1f%at%x1f%s"],
                cwd=self.root, capture_output=True, text=True)
            for line in (cp.stdout or "").splitlines():
                parts = line.split("\x1f")
                if len(parts) == 4:
                    out.append({"sha": parts[0], "author": parts[1],
                                "time": int(parts[2]), "subject": parts[3]})
        elif self._repo is not None:
            from dulwich.porcelain import log as dw_log
            try:
                for e in dw_log(self.root, max_entries=limit):
                    out.append({"sha": e.sha().decode() if hasattr(e, 'sha') else '',
                                "author": getattr(e, 'author', '').decode()
                                if isinstance(getattr(e, 'author', ''), bytes) else '',
                                "time": 0, "subject": ""})
            except Exception:
                pass
        return out

    def branches(self) -> list[dict]:
        out = []
        if self.use_cli:
            cp = subprocess.run(["git", "branch", "-a", "-v"],
                                cwd=self.root, capture_output=True, text=True)
            for line in (cp.stdout or "").splitlines():
                line = line.strip()
                if not line:
                    continue
                cur = line.startswith("* ")
                if cur:
                    line = line[2:]
                name, _, tip = line.partition(" ")
                out.append({"name": name, "current": cur, "tip": tip.strip()[:8]})
        elif self._repo is not None:
            from dulwich.porcelain import active_branch
            try:
                act = active_branch(self._repo).decode()
            except Exception:
                act = ""
            try:
                for ref, sha in self._repo.get_refs().items():
                    if ref.startswith(b"refs/heads/"):
                        nm = ref.decode().replace("refs/heads/", "")
                        out.append({"name": nm, "current": nm == act,
                                    "tip": sha.decode()[:8]})
            except Exception:
                pass
        return out

    def checkout(self, name: str, create: bool = False) -> None:
        if self.use_cli:
            args = ["git", "checkout"] + (["-b"] if create else []) + [name]
            subprocess.run(args, cwd=self.root, capture_output=True)
        elif self._repo is not None:
            from dulwich.porcelain import checkout as dw_checkout
            if create:
                from dulwich.porcelain import branch_create
                branch_create(self._repo, name)
            dw_checkout(self._repo, name)

    # -------------------------------------------------------------- remote
    def _remote_url(self, remote: str = "origin") -> str:
        cp = subprocess.run(["git", "remote", "get-url", remote],
                            cwd=self.root, capture_output=True, text=True)
        return (cp.stdout or "").strip()

    def _authed_url(self, url: str, token: str = "") -> str:
        if token and url.startswith("https://"):
            return url.replace("https://", f"https://x-access-token:{token}@")
        return url

    def clone(self, url: str, dest: str, token: str = "") -> str:
        authed = self._authed_url(url, token)
        if self.use_cli:
            cp = subprocess.run(["git", "clone", authed, dest],
                                capture_output=True, text=True)
            if cp.returncode != 0:
                raise GitError(cp.stderr or "clone failed")
            return dest
        if HAS_DULWICH:
            from dulwich.porcelain import clone as dw_clone
            target = dw_clone(authed, dest)
            return str(target)
        raise GitError("no git backend")

    def push(self, remote: str = "origin", token: str = "",
             branch: str = "") -> str:
        if self.use_cli:
            cp = subprocess.run(["git", "push", remote, branch or "HEAD"],
                                cwd=self.root, capture_output=True, text=True)
            return (cp.stdout or "") + (cp.stderr or "")
        if self._repo is not None:
            from dulwich.porcelain import push as dw_push
            from dulwich.porcelain import Error as DError
            try:
                dw_push(self.root, remote_location=self._authed_url(
                    self._remote_url(remote), token))
                return "pushed"
            except DError as exc:
                raise GitError(str(exc))
        raise GitError("no git backend")

    def pull(self, remote: str = "origin", token: str = "") -> str:
        if self.use_cli:
            cp = subprocess.run(["git", "pull", remote],
                                cwd=self.root, capture_output=True, text=True)
            return (cp.stdout or "") + (cp.stderr or "")
        if self._repo is not None:
            from dulwich.porcelain import pull as dw_pull
            dw_pull(self.root, remote_location=self._authed_url(
                self._remote_url(remote), token))
            return "pulled"
        raise GitError("no git backend")


# ------------------------------------------------------------------- github
class GitHub:
    """Thin GitHub REST helper using a PAT (no oauth dance on device)."""

    API = "https://api.github.com"

    def __init__(self, pat: str, on_log=None):
        self.pat = pat
        self.on_log = on_log or (lambda m: None)

    def _headers(self) -> dict:
        h = {"Accept": "application/vnd.github+json"}
        if self.pat:
            h["Authorization"] = f"Bearer {self.pat}"
        return h

    def _get(self, path: str) -> dict:
        import requests
        r = requests.get(f"{self.API}{path}", headers=self._headers(), timeout=25)
        r.raise_for_status()
        return r.json()

    def me(self) -> dict:
        return self._get("/user")

    def repos(self, user: str = "") -> list[dict]:
        user = user or self.me()["login"]
        return self._get(f"/users/{user}/repos")

    def repo(self, owner: str, repo: str) -> dict:
        return self._get(f"/repos/{owner}/{repo}")

    def create_repo(self, name: str, private: bool = False,
                    description: str = "") -> dict:
        import requests
        r = requests.post(
            f"{self.API}/user/repos",
            headers=self._headers(),
            json={"name": name, "private": private, "description": description,
                  "auto_init": False},
            timeout=30)
        r.raise_for_status()
        return r.json()

    def add_remote_and_push(self, local_root: str, owner: str, repo: str,
                            branch: str = "main") -> dict:
        url = f"https://github.com/{owner}/{repo}.git"
        rep = GitRepo(local_root)
        subprocess.run(["git", "remote", "add", "origin", url],
                       cwd=local_root, capture_output=True)
        return {"pushed": rep.push("origin", self.pat, branch)}

    def list_branches(self, owner: str, repo: str) -> list[str]:
        return [b["name"] for b in self._get(f"/repos/{owner}/{repo}/branches")]
