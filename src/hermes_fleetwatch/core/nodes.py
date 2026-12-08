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

    def to_dict(self) -> dict[str, Any]:
        return {
            "install_id": self.install_id,
            "hostname": self.hostname,
            "version": self.version,
            "node_id": self.node_id,
            "durable": self.durable,
            "reason": self.reason,
        }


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
