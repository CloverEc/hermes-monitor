"""WAL-safe read-only SQLite access tiers (DESIGN §3.4) — M1.

Five tiers in order: ``Connection.backup()`` snapshot, direct ``mode=ro`` when ``-shm``
exists, short-window copy for small DBs without ``-shm``, ``unreachable`` +
``E_LOCK_ABSENT_RO_FAIL`` for large DBs without ``-shm``, and the in-process persistence
reader on the plugin path. Never DDL, never migrations, never ``.dispatch.lock``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

__all__ = ["read_rows"]


def read_rows(db_path: Path, query: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
    """Run a SELECT-only query under the tier ladder and return raw rows."""
    raise NotImplementedError("M1")
