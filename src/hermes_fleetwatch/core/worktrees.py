"""Worktree-integrity scan (DESIGN §5.8, N4) — M1 signal collection, M2 rules.

Read-only: ``git worktree list --porcelain`` plus filesystem stats. Never ``git worktree
prune``, never create, never delete.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

__all__ = ["scan_worktrees"]


def scan_worktrees(board_dir: Path) -> dict[str, Any]:
    """Inventory a board's workspaces plus the git worktree registry for their repos."""
    raise NotImplementedError("M1")
