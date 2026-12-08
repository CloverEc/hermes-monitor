"""Schema feature-detection over ``pragma_table_info`` (DESIGN §3.4, §8) — M1."""

from __future__ import annotations

from pathlib import Path
from typing import Any

__all__ = ["detect_schema"]


def detect_schema(db_path: Path) -> dict[str, Any]:
    """Report tables/columns present in a SQLite DB; tolerate unknown forward-compat columns."""
    raise NotImplementedError("M1")
