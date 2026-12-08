"""Disk, DB/WAL size, log size and gateway CPU/RSS collection (DESIGN §5.6) — M1."""

from __future__ import annotations

from pathlib import Path
from typing import Any

__all__ = ["collect_resources"]


def collect_resources(home: Path) -> dict[str, Any]:
    """Return resource-health figures for a Hermes home (stdlib only; no psutil)."""
    raise NotImplementedError("M1")
