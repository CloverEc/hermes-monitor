"""Evidence-path grammar (DESIGN §5.8 [RV-M2 M2-M6], normative).

Every ``Finding.evidence`` entry is ``(path, value)`` where ``path`` resolves inside the
published snapshot document for that node.  The grammar is a dotted path with integer
list subscripts, rooted at a top-level snapshot key::

    boards.hermes-maint.tasks.value.rows[3].claim_expires
    cron.value.cron[0].ticker_heartbeat.writer_alive
    worktrees.worktrees.value.boards[0].workspaces[2].path
    cron.value.cron[0].locks[".jobs.lock"].age_s

Segment tokens are list subscripts ``[3]`` and quoted mapping keys ``["a.b"]``
(``'.jobs.lock'``-style keys are real: ``state.py`` keys the cron lock map by file
name).  Quotes may be single or double, dots and brackets inside them are literal,
and ``\\`` escapes the next character within a quoted key.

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

_SEGMENT: Final = re.compile(
    r"""(?P<name>[^\[\].]+)"""
    r"""(?P<tokens>(?:\[(?:[0-9]+|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')\])*)"""
)
_TOKEN: Final = re.compile(r"""\[([0-9]+|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')\]""")
#: Keys that need no quoting in a path; anything else is emitted as ``["key"]``.
_BARE_KEY: Final = re.compile(r"[A-Za-z0-9_-]+")


class EvidencePathError(KeyError):
    """Raised when an evidence path does not resolve in the published document."""

    def __init__(self, path: str, detail: str) -> None:
        super().__init__(f"{path!r}: {detail}")
        self.path = path
        self.detail = detail


def _unquote(body: str) -> str:
    """Decode the inside of a quoted key token (``"a.b"`` / ``'a\\'b'``)."""
    raw = body[1:-1]
    out: list[str] = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\\" and index + 1 < len(raw):
            index += 1
            out.append(raw[index])
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _split(path: str) -> list[str]:
    """Split on dots that are not inside a quoted key token."""
    chunks: list[str] = []
    current: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(path):
        char = path[index]
        if quote is not None:
            current.append(char)
            if char == "\\" and index + 1 < len(path):
                index += 1
                current.append(path[index])
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
            current.append(char)
        elif char == ".":
            chunks.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    if quote is not None:
        raise EvidencePathError(path, "unterminated quoted key")
    chunks.append("".join(current))
    return chunks


def _segments(path: str) -> list[tuple[str, list[int | str]]]:
    if not path or path.startswith(".") or path.endswith("."):
        raise EvidencePathError(path, "empty or dangling path")
    out: list[tuple[str, list[int | str]]] = []
    for chunk in _split(path):
        match = _SEGMENT.fullmatch(chunk)
        if match is None:
            raise EvidencePathError(path, f"bad segment {chunk!r}")
        steps: list[int | str] = []
        for body in _TOKEN.findall(match.group("tokens")):
            steps.append(int(body) if body.isdigit() else _unquote(body))
        out.append((match.group("name"), steps))
    return out


def resolve(document: Any, path: str) -> Any:
    """Resolve ``path`` inside ``document`` or raise :class:`EvidencePathError`."""

    node = document
    for name, steps in _segments(path):
        if not isinstance(node, Mapping):
            raise EvidencePathError(path, f"cannot descend into {type(node).__name__}")
        if name not in node:
            raise EvidencePathError(path, f"missing key {name!r}")
        node = node[name]
        for step in steps:
            if isinstance(step, int):
                if isinstance(node, str) or not isinstance(node, Sequence):
                    raise EvidencePathError(path, f"segment {name!r} is not a list")
                if step >= len(node):
                    raise EvidencePathError(path, f"index {step} out of range for {name!r}")
                node = node[step]
            else:
                if not isinstance(node, Mapping):
                    raise EvidencePathError(
                        path, f"segment {name!r} is not a mapping for key {step!r}"
                    )
                if step not in node:
                    raise EvidencePathError(path, f"missing key {step!r}")
                node = node[step]
    return node


def _key(part: str) -> str:
    if _BARE_KEY.fullmatch(part):
        return f".{part}"
    escaped = part.replace("\\", "\\\\").replace('"', '\\"')
    return f'["{escaped}"]'


#: A legal path root: a bare key, optionally followed by further bare keys.
_ROOT: Final = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")


def join(prefix: str, *parts: str | int) -> str:
    """Join a resolved ``prefix`` with further keys or list subscripts.

    Keys that are not bare identifiers (``.jobs.lock``) are quoted:
    ``join("cron.value.cron[0].locks", ".jobs.lock")`` =>
    ``cron.value.cron[0].locks[".jobs.lock"]``.

    The result is always a token :func:`resolve` can parse.  In particular a subscripts
    or a quoted key cannot open the path: ``join("", 3)`` and ``join("", ".jobs.lock")``
    used to emit ``[3]`` / ``.jobs.lock``, i.e. a token ``resolve`` rejects as "empty or
    dangling path" long after the rule that produced it (m2d-04).  Passing a non-empty
    ``prefix`` keeps the old lenient behaviour, because the caller has already rooted
    the path.
    """

    path = prefix
    for part in parts:
        if not path:
            if isinstance(part, int):
                raise EvidencePathError(
                    "[…]", "evidence path must start with a key, not a subscript"
                )
            if not _ROOT.fullmatch(part):
                raise EvidencePathError(part, "evidence path must start with a dotted key chain")
            path = part
        elif isinstance(part, int):
            path = f"{path}[{part}]"
        else:
            path = f"{path}{_key(part)}"
    # Final syntax check: never hand a rule a token the resolver cannot parse.
    _segments(path)
    return path
