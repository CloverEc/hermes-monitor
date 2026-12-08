"""Worktree-integrity **collection** (DESIGN §5.8, N4) — verdicts are M2.

Read-only facts per board:

* ``workspaces/`` directory listing (name, mtime/age, bounded size class),
* ``task_workspaces`` rows from the board DB (feature-detected; an absent table is
  ``unknown`` + ``E_SCHEMA_MISMATCH`` and cites the M1a deviation note),
* per-workspace git facts from ``git worktree list --porcelain`` of the repo resolved
  through the workspace's ``.git`` gitfile, plus a directory-exists flag,
* the repo's ``.git/worktrees/<name>`` registry with a checkout-exists flag.

Nothing here prunes, creates or deletes a worktree. ``worktree_orphan`` / ``_lost`` /
``_abnormal_cleanup`` / ``_registry_stale`` are M2 rules; this module only gathers what
those rules need.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import envelope
from .config import Config
from .kanban import BoardLocation, board_workspaces_dir, enumerate_boards
from .proc import RunFn, run_argv
from .redact import redact_text
from .sqlite_ro import read_db, table_has

__all__ = [
    "M1A_TASK_WORKSPACES_NOTE",
    "SIZE_CLASSES",
    "WorktreeFacts",
    "collect_worktrees",
    "parse_porcelain",
    "resolve_repo_from_gitfile",
    "scan_worktrees",
]

M1A_TASK_WORKSPACES_NOTE: Final = (
    "task_workspaces table absent — M1a board DDL deviation note applies; "
    "registry rows are unknown rather than empty"
)

SIZE_CLASSES: Final[tuple[str, ...]] = ("empty", "small", "medium", "large")

_SMALL_MAX: Final = 1_000_000
_MEDIUM_MAX: Final = 1_000_000_000
_SCAN_ENTRY_CAP: Final = 2000
_TASK_WORKSPACE_LIMIT: Final = 500


@dataclass
class WorktreeFacts:
    """One workspace's filesystem and git facts (no verdict)."""

    name: str
    path: str
    exists: bool
    mtime: int | None
    age_s: int | None
    size_class: str
    repo: str | None = None
    registered: bool | None = None
    branch: str | None = None
    head: str | None = None
    git_state: str = "unknown"
    git_reason: str = ""


def collect_worktrees(
    home: str | Path,
    cfg: Config,
    *,
    now: int | None = None,
    tmp_root: str | Path | None = None,
    run: RunFn = run_argv,
    copy_small_max_bytes: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Return the ``worktrees.status`` envelope covering every board of ``home``."""
    read_at = int(time.time()) if now is None else int(now)
    root = Path(home)
    boards = enumerate_boards(root, scope=cfg.boards) if root.is_dir() else []
    if tmp_root is None:
        return {
            "worktrees": envelope(
                "worktrees.status",
                value={"boards": []},
                state="unknown",
                source="kanban workspaces",
                reason="no tmp_root supplied for SQLite tiers",
                code="E_PARSE",
                read_at=read_at,
            )
        }

    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    any_workspace_dir = False
    for board in boards:
        row, board_errors = _board_worktrees(
            board,
            read_at=read_at,
            tmp_root=tmp_root,
            run=run,
            copy_small_max_bytes=copy_small_max_bytes,
        )
        rows.append(row)
        errors.extend(board_errors)
        any_workspace_dir = any_workspace_dir or row["workspaces_dir_exists"]

    value = {"boards": rows, "board_count": len(rows)}
    if errors and not any_workspace_dir and not any(row["workspaces"] for row in rows):
        return {
            "worktrees": envelope(
                "worktrees.status",
                value=value,
                state="unreachable",
                source="kanban workspaces",
                reason="; ".join(errors[:3]),
                code="E_AUTH_DENIED",
                read_at=read_at,
            )
        }
    if not rows:
        return {
            "worktrees": envelope(
                "worktrees.status",
                value=value,
                state="empty",
                source="kanban workspaces",
                reason="zero boards to scan",
                read_at=read_at,
            )
        }
    return {
        "worktrees": envelope(
            "worktrees.status",
            value=value,
            state="ok",
            source="kanban workspaces",
            reason="; ".join(errors[:3]),
            read_at=read_at,
        )
    }


def _board_worktrees(
    board: BoardLocation,
    *,
    read_at: int,
    tmp_root: str | Path,
    run: RunFn,
    copy_small_max_bytes: int | None,
) -> tuple[dict[str, Any], list[str]]:
    ws_dir = board_workspaces_dir(board)
    row: dict[str, Any] = {
        "board": board.slug,
        "workspaces_dir": str(ws_dir),
        "workspaces_dir_exists": ws_dir.is_dir(),
        "workspaces": [],
        "task_workspaces": None,
        "repos": [],
    }
    errors: list[str] = []

    facts: list[WorktreeFacts] = []
    if ws_dir.is_dir():
        try:
            entries = sorted(ws_dir.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            errors.append(f"{ws_dir}: unreadable: {exc}")
            entries = []
        for entry in entries:
            if not entry.is_dir():
                continue
            facts.append(_workspace_facts(entry, read_at))

        by_repo: dict[Path, list[WorktreeFacts]] = {}
        for fact in facts:
            repo = resolve_repo_from_gitfile(Path(fact.path))
            fact.repo = str(repo) if repo is not None else None
            if repo is not None:
                by_repo.setdefault(repo, []).append(fact)
        for repo, group in sorted(by_repo.items(), key=lambda item: str(item[0])):
            row["repos"].append(
                _apply_git_facts(repo, group, run=run, read_at=read_at)
            )

    row["workspaces"] = [
        {
            "name": fact.name,
            "path": fact.path,
            "exists": fact.exists,
            "mtime": fact.mtime,
            "age_s": fact.age_s,
            "size_class": fact.size_class,
            "repo": fact.repo,
            "registered": fact.registered,
            "branch": redact_text(fact.branch) if fact.branch else None,
            "head": fact.head,
            "git_state": fact.git_state,
            "git_reason": fact.git_reason,
        }
        for fact in facts
    ]
    task_workspaces, tw_error = _task_workspaces(
        board,
        tmp_root=tmp_root,
        read_at=read_at,
        copy_small_max_bytes=copy_small_max_bytes,
    )
    row["task_workspaces"] = task_workspaces
    if tw_error:
        errors.append(tw_error)
    return row, errors


def _workspace_facts(path: Path, read_at: int) -> WorktreeFacts:
    try:
        info = path.stat()
    except OSError:
        return WorktreeFacts(
            name=path.name,
            path=str(path),
            exists=False,
            mtime=None,
            age_s=None,
            size_class="empty",
            git_state="unknown",
            git_reason="workspace path unreadable",
        )
    size, capped = _dir_size_bounded(path)
    return WorktreeFacts(
        name=path.name,
        path=str(path),
        exists=True,
        mtime=int(info.st_mtime),
        age_s=max(0, read_at - int(info.st_mtime)),
        size_class=_size_class(size, capped),
    )


def _dir_size_bounded(path: Path) -> tuple[int, bool]:
    total = 0
    seen = 0
    for base, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            file_path = os.path.join(base, name)
            try:
                info = os.lstat(file_path)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
            seen += 1
            if seen >= _SCAN_ENTRY_CAP:
                return total, True
    return total, False


def _size_class(size: int, capped: bool) -> str:
    if capped or size >= _MEDIUM_MAX:
        return "large"
    if size >= _SMALL_MAX:
        return "medium"
    if size == 0:
        return "empty"
    return "small"


def resolve_repo_from_gitfile(workspace: Path) -> Path | None:
    """Resolve ``<repo>/.git/worktrees/<name>`` back to ``<repo>``.

    A worktree has a ``.git`` *file* containing ``gitdir: <path>``. A main checkout has
    a ``.git`` directory and is its own repo. Anything else is unresolvable (``None``).
    """
    git_path = workspace / ".git"
    try:
        if git_path.is_dir():
            return workspace
        raw = git_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not raw.startswith("gitdir:"):
        return None
    target = Path(raw[len("gitdir:") :].strip())
    if not target.is_absolute():
        target = (workspace / target).resolve()
    parts = target.parts
    if "worktrees" in parts:
        index = parts.index("worktrees")
        if index >= 1 and parts[index - 1] == ".git":
            return Path(*parts[: index - 1])
    if target.name == ".git":
        return target.parent
    return None


def _apply_git_facts(
    repo: Path, group: list[WorktreeFacts], *, run: RunFn, read_at: int
) -> dict[str, Any]:
    rc, out = run(["git", "-C", str(repo), "worktree", "list", "--porcelain"])
    record: dict[str, Any] = {
        "repo": str(repo),
        "state": "ok" if rc == 0 else "unknown",
        "reason": "" if rc == 0 else f"git worktree list exited {rc}",
        "entries": [],
        "registry": [],
    }
    if rc != 0:
        for fact in group:
            fact.git_state = "unknown"
            fact.git_reason = record["reason"]
        return record

    entries = parse_porcelain(out)
    record["entries"] = entries
    by_path = {entry["path"]: entry for entry in entries}
    for fact in group:
        entry = by_path.get(fact.path) or by_path.get(str(Path(fact.path).resolve()))
        fact.registered = entry is not None if entries else False
        if entry is None:
            fact.git_state = "unregistered"
            fact.git_reason = "workspace path absent from git worktree list"
        else:
            fact.git_state = "ok"
            fact.branch = entry.get("branch")
            fact.head = entry.get("head")

    registry_dir = repo / ".git" / "worktrees"
    try:
        registry_entries = sorted(registry_dir.iterdir(), key=lambda item: item.name)
    except OSError:
        registry_entries = []
    for reg_entry in registry_entries:
        if not reg_entry.is_dir():
            continue
        checkout = ""
        try:
            gitdir = (reg_entry / "gitdir").read_text(encoding="utf-8").strip()
            if gitdir:
                checkout = str(Path(gitdir).parent)
        except (OSError, UnicodeDecodeError):
            pass
        record["registry"].append(
            {
                "name": reg_entry.name,
                "checkout": checkout or None,
                "checkout_exists": bool(checkout) and Path(checkout).is_dir(),
                "age_s": _path_age(reg_entry, read_at),
            }
        )
    return record


def parse_porcelain(text: str) -> list[dict[str, Any]]:
    """Parse ``git worktree list --porcelain`` blocks into dicts."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            if current:
                entries.append(current)
            current = {"path": value, "head": None, "branch": None, "bare": False}
        elif key == "HEAD":
            current["head"] = value
        elif key == "branch":
            current["branch"] = value
        elif key == "bare":
            current["bare"] = True
    if current:
        entries.append(current)
    return entries


def _task_workspaces(
    board: BoardLocation,
    *,
    tmp_root: str | Path,
    read_at: int,
    copy_small_max_bytes: int | None,
) -> tuple[dict[str, Any], str | None]:
    kwargs: dict[str, Any] = {"tmp_root": tmp_root}
    if copy_small_max_bytes is not None:
        kwargs["copy_small_max_bytes"] = copy_small_max_bytes
    with read_db(board.db_path, **kwargs) as db:
        if not db.ok or db.conn is None:
            return (
                envelope(
                    "worktrees.task_workspaces",
                    value=None,
                    state=db.state,
                    source=str(board.db_path),
                    reason=db.reason,
                    code=db.code or "E_PARSE",
                    read_at=read_at,
                ),
                f"{board.slug}: {db.reason}",
            )
        if not table_has(db.conn, "task_workspaces"):
            return (
                envelope(
                    "worktrees.task_workspaces",
                    value=None,
                    state="unknown",
                    source=str(board.db_path),
                    reason=M1A_TASK_WORKSPACES_NOTE,
                    code="E_SCHEMA_MISMATCH",
                    read_at=read_at,
                ),
                None,
            )
        try:
            db.conn.row_factory = sqlite3.Row
            cursor = db.conn.execute(
                f"SELECT * FROM task_workspaces LIMIT {_TASK_WORKSPACE_LIMIT}"
            )
            rows = [
                {key: _redact_cell(row[key]) for key in row.keys()}
                for row in cursor.fetchall()
            ]
        except sqlite3.Error as exc:
            return (
                envelope(
                    "worktrees.task_workspaces",
                    value=None,
                    state="unknown",
                    source=str(board.db_path),
                    reason=f"task_workspaces query failed: {exc}",
                    code="E_PARSE",
                    read_at=read_at,
                ),
                f"{board.slug}: task_workspaces query failed",
            )
    return (
        envelope(
            "worktrees.task_workspaces",
            value=rows,
            state="ok" if rows else "empty",
            source=str(board.db_path),
            reason="" if rows else "read succeeded, zero rows",
            read_at=read_at,
        ),
        None,
    )


def _redact_cell(value: Any) -> Any:
    return redact_text(value) if isinstance(value, str) else value


def _path_age(path: Path, read_at: int) -> int:
    try:
        return max(0, read_at - int(path.stat().st_mtime))
    except OSError:
        return 0


def scan_worktrees(board_dir: Path, *, now: int | None = None) -> dict[str, Any]:
    """List a workspaces directory (kept for the M1 stub signature)."""
    read_at = int(time.time()) if now is None else int(now)
    entries = (
        sorted(board_dir.iterdir(), key=lambda item: item.name)
        if board_dir.is_dir()
        else []
    )
    return {
        "workspaces_dir": str(board_dir),
        "workspaces_dir_exists": board_dir.is_dir(),
        "workspaces": [
            {"name": entry.name, "age_s": _path_age(entry, read_at)}
            for entry in entries
            if entry.is_dir()
        ],
    }
