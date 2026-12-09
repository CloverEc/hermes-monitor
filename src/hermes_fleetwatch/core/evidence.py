"""Evidence-path grammar (DESIGN §5.8 [RV-M2 M2-M6], normative).

Every ``Finding.evidence`` entry is ``(path, value)`` where ``path`` resolves inside the
published snapshot document for that node.  The grammar is a dotted path with integer
list subscripts, rooted at a top-level snapshot key::

    boards.hermes-maint.tasks.value.rows[3].claim_expires
    cron.value.cron[0].ticker_heartbeat.writer_alive
    worktrees.worktrees.value.boards[0].workspaces[2].path

No other roots exist.  Thresholds and computed numbers are *payload*, never paths; the
normative block bans ``thresholds.*`` and ``state.*`` roots because neither key is
published in the document (``goals``/``loops``/``cron`` are the document roots).

This module is deliberately tiny and dependency-free so rules can build paths without
doing I/O.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

__all__ = ["EvidencePathError", "join", "resolve"]

_SEGMENT: Final = re.compile(r"(?P<name>[^.[\]]+)(?P<subscripts>(?:\[\d+\])*)")
_SUBSCRIPT: Final = re.compile(r"\[(\d+)\]")


class EvidencePathError(KeyError):
    """Raised when an evidence path does not resolve in the published document."""

    def __init__(self, path: str, detail: str) -> None:
        super().__init__(f"{path!r}: {detail}")
        self.path = path
        self.detail = detail


def _segments(path: str) -> list[tuple[str, list[int]]]:
    if not path or path.startswith(".") or path.endswith("."):
        raise EvidencePathError(path, "empty or dangling path")
    out: list[tuple[str, list[int]]] = []
    for chunk in path.split("."):
        match = _SEGMENT.fullmatch(chunk)
        if match is None:
            raise EvidencePathError(path, f"bad segment {chunk!r}")
        name = match.group("name")
        subs = [int(index) for index in _SUBSCRIPT.findall(match.group("subscripts"))]
        out.append((name, subs))
    return out


def resolve(document: Any, path: str) -> Any:
    """Resolve ``path`` inside ``document`` or raise :class:`EvidencePathError`."""

    node = document
    for name, subs in _segments(path):
        if not isinstance(node, Mapping):
            raise EvidencePathError(path, f"cannot descend into {type(node).__name__}")
        if name not in node:
            raise EvidencePathError(path, f"missing key {name!r}")
        node = node[name]
        for index in subs:
            if isinstance(node, str) or not isinstance(node, Sequence):
                raise EvidencePathError(path, f"segment {name!r} is not a list")
            if index >= len(node):
                raise EvidencePathError(path, f"index {index} out of range for {name!r}")
            node = node[index]
    return node


def join(prefix: str, *parts: str | int) -> str:
    """Join a resolved ``prefix`` with further keys or list subscripts."""

    path = prefix
    for part in parts:
        if isinstance(part, int):
            path = f"{path}[{part}]"
        elif path:
            path = f"{path}.{part}"
        else:
            path = part
    return path
