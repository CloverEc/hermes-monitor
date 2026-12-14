"""Node identity (DESIGN §3.1).

``node_id`` is ``install_id|hostname|version``. The install id lives in
``<HERMES_HOME>/install_id`` as 32 lowercase hex characters (Hermes writes it with a
trailing newline). A host that is fresh or only partially bootstrapped has no valid
id: we then return ``state=unknown`` with the exact DESIGN §3.1 reason and a
**non-durable** ``hostname|noversion`` id instead of inventing one.

The version component is a parameter, never a guess. Hermes does not persist a readable
version next to the home, but a *fresh* ``gateway_state.json`` records the running
``code_sha``; the snapshot assembler passes it in (RV-M1 R-B6-2). Without it the third
component is the literal ``noversion``.
"""

from __future__ import annotations

import re
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import envelope

__all__ = [
    "INSTALL_ID_FILENAME",
    "INSTALL_ID_RE",
    "MISSING_INSTALL_ID_REASON",
    "NO_VERSION",
    "NodeIdentity",
    "home_rel",
    "mark_collisions",
    "node_id",
    "read_install_id",
]

INSTALL_ID_FILENAME: Final = "install_id"
INSTALL_ID_RE: Final = re.compile(r"[0-9a-f]{32}")
NO_VERSION: Final = "noversion"
MISSING_INSTALL_ID_REASON: Final = "install_id not found — Hermes may be uninitialized"


@dataclass(frozen=True)
class NodeIdentity:
    """Identity components; ``durable`` is False for a tentative fallback id."""

    install_id: str | None
    hostname: str
    version: str | None
    node_id: str
    durable: bool
    reason: str | None = None
    home_rel: str = ""
    ambiguous: bool = False

    @property
    def node_key(self) -> str | None:
        """The permanent join key: the install id, or ``None`` when provisional."""
        return self.install_id

    @property
    def provisional(self) -> bool:
        """A missing install id yields a scoped, non-durable id that never joins."""
        return self.install_id is None

    @property
    def version_segment(self) -> str:
        """The exact third ``node_id`` segment, as published."""
        return self.version or NO_VERSION

    @property
    def node_key_scope(self) -> dict[str, str] | None:
        """``(node_key, normalized home)``; ``None`` while provisional.

        ``home`` is the normalized (basename) label known as ``home_rel``: §3 keeps the
        absolute path FM-41-redacted, so the scope must not smuggle one back in. Homes
        whose basenames collide under one install are indistinguishable here, and the
        ``--node`` prefix join fails closed on that multi-match instead of guessing.
        """
        if self.install_id is None:
            return None
        return {"node_key": self.install_id, "home": self.home_rel}

    def to_dict(self) -> dict[str, Any]:
        return {
            "install_id": self.install_id,
            "hostname": self.hostname,
            "version": self.version,
            "node_id": self.node_id,
            "durable": self.durable,
            "reason": self.reason,
            # FM-39 Phase A (additive): node_id string values above are byte-unchanged.
            "node_key": self.node_key,
            "node_key_scope": self.node_key_scope,
            "home_rel": self.home_rel,
            "version_segment": self.version_segment,
            "provisional": self.provisional,
            "ambiguous": self.ambiguous,
        }


def home_rel(home: str | Path) -> str:
    """The redaction-safe label for ``home``: its basename, never the absolute path.

    FM-39 §3 defines the scope as ``(node_key, normalized home)`` while FM-41 keeps
    absolute paths out of newly published fields; the basename is the same label the
    existing ``--node`` name matcher already uses, so scope and filter stay aligned.
    """
    name = Path(home).expanduser().name
    return name or "."


def mark_collisions(blocks: Iterable[dict[str, Any]]) -> None:
    """Fail closed on copied identities: same ``node_key``, differing host attribute.

    Mutates each identity block in place, setting ``ambiguous=True`` on *every* entry
    of a colliding group. Two homes under one install on one host are two scopes, not
    a collision; a group is ambiguous only when the host attribute disagrees, matching
    §3 ("same node_key with different host attribute"). Provisional entries never join,
    so they are skipped.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    hosts: dict[str, set[str]] = {}
    for block in blocks:
        key = block.get("node_key")
        if not isinstance(key, str) or not key:
            continue
        grouped.setdefault(key, []).append(block)
        hosts.setdefault(key, set()).add(str(block.get("hostname") or ""))
    for key, group in grouped.items():
        if len(hosts[key]) > 1:
            for block in group:
                block["ambiguous"] = True


def read_install_id(home: str | Path) -> str | None:
    """Return the 32-hex install id under ``home``, or ``None`` when absent/invalid.

    Any content that is not exactly 32 hex characters after stripping (and the
    ``utf-8-sig`` BOM Hermes tolerates) is treated as missing. This function never
    creates or repairs the file.
    """
    path = Path(home) / INSTALL_ID_FILENAME
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    candidate = raw.strip().lower()
    return candidate if INSTALL_ID_RE.fullmatch(candidate) else None


def node_id(
    home: str | Path,
    *,
    hostname: str | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    """Build the ``node.identity`` envelope for ``home`` (DESIGN §3.1).

    ``state`` is ``ok`` when a durable install id exists and ``unknown`` with the
    DESIGN-wording reason otherwise; the fallback id is flagged non-durable.
    """
    root = Path(home)
    install_id = read_install_id(root)
    host = hostname or _hostname()
    durable = install_id is not None
    if durable:
        node = f"{install_id}|{host}|{version or NO_VERSION}"
        reason: str | None = None
        state = "ok"
    else:
        node = f"{host}|{version or NO_VERSION}"
        reason = MISSING_INSTALL_ID_REASON
        state = "unknown"
    identity = NodeIdentity(
        install_id=install_id,
        hostname=host,
        version=version,
        node_id=node,
        durable=durable,
        reason=reason,
        home_rel=home_rel(root),
    )
    return envelope(
        signal="node.identity",
        value=identity.to_dict(),
        state=state,
        source=str(root / INSTALL_ID_FILENAME),
        reason=reason or "",
        # A missing install_id is a *missing input*, not a read fault: E_NOT_FOUND keeps
        # it distinguishable from a feature/schema gap (DESIGN §3.1 + §3.3, R-B3-3).
        code=None if durable else "E_NOT_FOUND",
    )


def _hostname() -> str:
    try:
        return socket.gethostname() or "unknown"
    except OSError:
        return "unknown"
