"""Tiny synchronous pub/sub event bus used across the IDE."""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Callable, Dict, List

Handler = Callable[[dict], None]


class EventBus:
    def __init__(self) -> None:
        self._subs: Dict[str, List[Handler]] = defaultdict(list)

    def subscribe(self, topic: str, handler: Handler) -> None:
        if handler not in self._subs[topic]:
            self._subs[topic].append(handler)

    def unsubscribe(self, topic: str, handler: Handler) -> None:
        if handler in self._subs[topic]:
            self._subs[topic].remove(handler)

    def publish(self, topic: str, **payload: Any) -> None:
        for handler in list(self._subs.get(topic, [])):
            try:
                handler(payload)
            except Exception:
                pass  # UI handlers must never break the bus


# Global bus instance
bus = EventBus()

# Canonical topics
EV_THEME_CHANGED = "theme.changed"
EV_DOC_OPENED = "doc.opened"
EV_DOC_SAVED = "doc.saved"
EV_DOC_CLOSED = "doc.closed"
EV_DOC_ACTIVATED = "doc.activated"
EV_DOC_MODIFIED = "doc.modified"
EV_STATUS = "status.message"
EV_LOG_LINE = "log.line"
EV_TERMINAL_OUT = "terminal.out"
EV_RUN_STARTED = "run.started"
EV_RUN_FINISHED = "run.finished"
EV_EXT_INSTALLED = "extension.installed"
EV_RUNTIME_INSTALLING = "runtime.installing"
EV_RUNTIME_READY = "runtime.ready"
EV_GIT_STATE = "git.state"
EV_TERMUX_STATE = "termux.state"
