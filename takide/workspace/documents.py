"""Open documents model: tracks buffers, dirty state, cursor, autosave.

A Document is identified by its fs path (local abs or remote scheme path).
Editing happens either in Monaco (WebView) or the native fallback; both push
content into the Document, which is the single source of truth the HTTP API
serves to the WebView and which autosave/Run write back to the fs.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from ..core.events import bus, EV_DOC_SAVED, EV_DOC_MODIFIED
from .fs import LocalTree


@dataclass
class Document:
    path: str
    content: bytes = b""
    dirty: bool = False
    last_saved: float = 0.0
    last_access: float = field(default_factory=time.time)
    cursor: tuple[int, int] = (1, 1)          # line, col (1-based)
    language_hint: str = ""
    view: str = "native"                        # "monaco" | "native"

    # ------------------------------------------------------------- helpers
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def set_text(self, text: str) -> None:
        self.content = text.encode("utf-8")
        self.dirty = True
        self.last_access = time.time()
        bus.publish(EV_DOC_MODIFIED, path=self.path)

    def size_kb(self) -> float:
        return len(self.content) / 1024.0


class DocumentStore:
    def __init__(self, tree: LocalTree, autosave_cb: Optional[Callable] = None):
        self.tree = tree
        self.docs: dict[str, Document] = {}
        self.order: list[str] = []  # MRU
        self.autosave_cb = autosave_cb

    # ------------------------------------------------------------------ io
    def open(self, path: str) -> Document:
        if path in self.docs:
            self.docs[path].last_access = time.time()
            self._mru(path)
            return self.docs[path]
        data = self.tree.read(path)
        doc = Document(path=path, content=data, last_saved=time.time())
        self.docs[path] = doc
        self._mru(path)
        return doc

    def close(self, path: str) -> None:
        self.docs.pop(path, None)
        if path in self.order:
            self.order.remove(path)

    def _mru(self, path: str) -> None:
        if path in self.order:
            self.order.remove(path)
        self.order.insert(0, path)

    # ---------------------------------------------------------------- save
    def save(self, path: str) -> bool:
        doc = self.docs.get(path)
        if doc is None:
            return False
        self.tree.write(doc.path, doc.content)
        doc.dirty = False
        doc.last_saved = time.time()
        bus.publish(EV_DOC_SAVED, path=path)
        return True

    def save_all(self) -> int:
        n = 0
        for path, doc in list(self.docs.items()):
            if doc.dirty:
                if self.save(path):
                    n += 1
        return n

    def autosave_tick(self, max_age: float) -> list[str]:
        """Save documents older than `max_age` seconds since last change."""
        now = time.time()
        saved: list[str] = []
        for path, doc in list(self.docs.items()):
            if doc.dirty and now - doc.last_access >= max_age:
                if self.save(path):
                    saved.append(path)
        return saved

    def refresh_from_disk(self, path: str) -> Optional[Document]:
        """Re-read a file from disk into an existing doc (git checkout etc.)."""
        doc = self.docs.get(path)
        if doc is None:
            return None
        try:
            doc.content = self.tree.read(path)
            doc.dirty = False
        except Exception:
            pass
        return doc
