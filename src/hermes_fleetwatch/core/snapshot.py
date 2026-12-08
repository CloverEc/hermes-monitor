"""NodeSnapshot assembly: one read-only pass over a host's Hermes trees (M1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

__all__ = ["build_snapshot"]


def build_snapshot(home: Path) -> dict[str, Any]:
    """Collect a full node snapshot for the given ``HERMES_HOME`` (DESIGN §3.1, §4, §5)."""
    raise NotImplementedError("M1")
