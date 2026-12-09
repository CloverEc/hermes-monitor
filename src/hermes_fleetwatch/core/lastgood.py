"""Process-lifetime last-good worktree store (DESIGN §5.8 [RV-M2 M2-M4]).

``worktree_abnormal_cleanup`` needs to compare "the directory was here last poll" with
"it is gone now" before it may claim ``ok``. Until that comparator exists the rule is a
silent failure, so §5.8 makes a last-good store mandatory for the verdict.

Scope for M2: the store is **in-memory and process-lifetime only** — the previous
worktree capture is held in the running adapter and compared on the next poll within the
same process. Disk persistence is explicitly out of scope for M2. A fresh process has no
history, and "no history" is ``insufficient_evidence``, never ``ok``.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any, Final

__all__ = ["LAST_GOOD", "LastGoodStore", "capture_worktrees"]

_MAX_ENTRIES: Final = 64
_READABLE_STATES: Final = frozenset({"ok", "empty"})


def capture_worktrees(worktrees: dict[str, Any]) -> dict[str, Any] | None:
    """Return a storable last-good capture, or ``None`` when nothing trustworthy was read.

    Only a readable capture is stored: caching an unreadable or partially-read worktree
    envelope would make the next poll compare against garbage and could fire a false
    ``worktree_abnormal_cleanup``.
    """

    if not isinstance(worktrees, dict):
        return None
    if worktrees.get("state") not in _READABLE_STATES:
        return None
    value = worktrees.get("value")
    if not isinstance(value, dict) or not isinstance(value.get("boards"), list):
        return None
    return {"worktrees": worktrees}


class LastGoodStore:
    """Small bounded map of ``home -> previous worktree capture`` (in-memory only)."""

    def __init__(self, max_entries: int = _MAX_ENTRIES) -> None:
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._max_entries = max(1, max_entries)

    def get(self, key: str) -> dict[str, Any] | None:
        entry = self._entries.get(key)
        if entry is not None:
            self._entries.move_to_end(key)
        return entry

    def remember(self, key: str, worktrees: dict[str, Any]) -> bool:
        capture = capture_worktrees(worktrees)
        if capture is None:
            # Keep the older good capture: one unreadable poll must not erase history.
            return False
        self._entries[key] = capture
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return True

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)


LAST_GOOD: Final = LastGoodStore()
