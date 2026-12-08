"""Synthetic HERMES_HOME fixture for the M1a test suite.

Builds two real SQLite (WAL) board DBs — ``default`` and ``alpha`` — with known
tasks/runs/events/comments, plus the N3/N4 seed conditions DESIGN §5.7/§5.8 need:

* ``t_a1`` is claimed with **no prior ``assigned`` event** (N3),
* ``t_a2`` was created by ``auto-decomposer`` (N3 child),
* ``alpha/workspaces/orphan-1`` exists with no ``task_workspaces`` row (N4 orphan),
* ``t_b1`` has a ``task_workspaces`` row pointing at a **missing** directory (N4 lost).

The kanban schema mirrors the real columns the reader feature-detects. ``task_events``
/ ``task_runs`` / ``task_workspaces`` are the subset DESIGN §4 names; ``task_workspaces``
is synthetic (no matching DDL exists in the Hermes checkout this repo targets).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Final

INSTALL_ID: Final = "0123456789abcdef0123456789abcdef"
BASE_TS: Final = 1_796_700_000

TASK_COUNTS: Final = {"default": 4, "alpha": 2}
RUN_COUNTS: Final = {"default": 1, "alpha": 2}
EVENT_COUNTS: Final = {"default": 2, "alpha": 3}
COMMENT_COUNTS: Final = {"default": {"t_a1": 1}, "alpha": {"t_b1": 2, "t_b2": 1}}

SCHEMA: Final = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT,
    assignee TEXT,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    created_by TEXT,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    completed_at INTEGER,
    workspace_kind TEXT NOT NULL DEFAULT 'scratch',
    workspace_path TEXT,
    branch_name TEXT,
    claim_lock TEXT,
    claim_expires INTEGER,
    worker_pid INTEGER,
    worker_started_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    max_runtime_seconds INTEGER,
    last_heartbeat_at INTEGER,
    current_run_id INTEGER,
    block_kind TEXT,
    block_recurrences INTEGER NOT NULL DEFAULT 0,
    goal_mode INTEGER NOT NULL DEFAULT 0,
    goal_max_turns INTEGER
);
CREATE TABLE task_links (
    parent_id TEXT NOT NULL,
    child_id TEXT NOT NULL,
    PRIMARY KEY (parent_id, child_id)
);
CREATE TABLE task_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    author TEXT,
    body TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    profile TEXT,
    status TEXT NOT NULL,
    claim_lock TEXT,
    claim_expires INTEGER,
    worker_pid INTEGER,
    last_heartbeat_at INTEGER,
    started_at INTEGER,
    ended_at INTEGER,
    outcome TEXT,
    error TEXT,
    max_runtime_seconds INTEGER
);
CREATE TABLE task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    run_id INTEGER,
    kind TEXT NOT NULL,
    payload TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE task_workspaces (
    task_id TEXT PRIMARY KEY,
    workspace_kind TEXT NOT NULL DEFAULT 'scratch',
    workspace_path TEXT NOT NULL,
    branch_name TEXT,
    created_at INTEGER NOT NULL
);
"""


def build_hermes_home(root: Path) -> Path:
    """Create ``<root>/hermes`` as a synthetic HERMES_HOME and return it."""
    home = root / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    (home / "install_id").write_text(INSTALL_ID + "\n", encoding="utf-8")

    boards = home / "kanban" / "boards"
    (boards / "default").mkdir(parents=True, exist_ok=True)
    (boards / "default" / "board.json").write_text(
        json.dumps({"slug": "default", "name": "Default"}), encoding="utf-8"
    )
    (home / "kanban" / "current").write_text("alpha\n", encoding="utf-8")
    (home / "kanban" / "workspaces").mkdir(parents=True, exist_ok=True)

    _write_default_board(home / "kanban.db")
    _write_alpha_board(home, boards / "alpha")
    return home


def create_board_db(path: Path, *, schema: str = SCHEMA) -> sqlite3.Connection:
    """Create an empty WAL-mode DB at ``path`` and return an open connection."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(schema)
    conn.commit()
    return conn


def insert_rows(conn: sqlite3.Connection, table: str, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        columns = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(row.values()))


def _write_default_board(db_path: Path) -> None:
    conn = create_board_db(db_path)
    insert_rows(
        conn,
        "tasks",
        [
            {
                "id": "t_a1",
                "title": "Restart gateway",
                "body": "claim without assigned event (N3 seed)",
                "status": "running",
                "priority": 2,
                "created_by": "owner",
                "created_at": BASE_TS + 10,
                "started_at": BASE_TS + 20,
                "workspace_kind": "worktree",
                "workspace_path": str(db_path.parent / "kanban" / "workspaces" / "t_a1"),
                "claim_lock": "testhost:111",
                "claim_expires": BASE_TS + 500,
                "worker_pid": 111,
                "worker_started_at": "123|456",
                "last_heartbeat_at": BASE_TS + 25,
                "current_run_id": 1,
            },
            {
                "id": "t_a2",
                "title": "Auto split backlog",
                "status": "todo",
                "priority": 0,
                "created_by": "auto-decomposer",
                "created_at": BASE_TS + 30,
            },
            {
                "id": "t_a3",
                "title": "Legacy lane",
                "status": "In Review!",
                "created_by": "owner",
                "created_at": BASE_TS + 40,
            },
            {
                "id": "t_a4",
                "title": "Old done item",
                "status": "done",
                "created_by": "owner",
                "created_at": BASE_TS + 5,
                "completed_at": BASE_TS + 6,
            },
        ],
    )
    insert_rows(
        conn,
        "task_runs",
        [
            {
                "id": 1,
                "task_id": "t_a1",
                "profile": "maint",
                "status": "running",
                "worker_pid": 111,
                "last_heartbeat_at": BASE_TS + 25,
                "started_at": BASE_TS + 21,
            }
        ],
    )
    insert_rows(
        conn,
        "task_events",
        [
            {"task_id": "t_a1", "run_id": 1, "kind": "claimed", "created_at": BASE_TS + 22},
            {"task_id": "t_a1", "run_id": 1, "kind": "heartbeat", "created_at": BASE_TS + 25},
        ],
    )
    insert_rows(
        conn,
        "task_comments",
        [{"task_id": "t_a1", "author": "owner", "body": "looks good", "created_at": BASE_TS + 26}],
    )
    conn.commit()
    conn.close()


def _write_alpha_board(home: Path, board_dir: Path) -> None:
    board_dir.mkdir(parents=True, exist_ok=True)
    (board_dir / "board.json").write_text(
        json.dumps({"slug": "alpha", "name": "Alpha"}), encoding="utf-8"
    )
    workspaces = board_dir / "workspaces"
    (workspaces / "orphan-1").mkdir(parents=True, exist_ok=True)

    conn = create_board_db(board_dir / "kanban.db")
    insert_rows(
        conn,
        "tasks",
        [
            {
                "id": "t_b1",
                "title": "Ship docs",
                "status": "ready",
                "created_by": "owner",
                "created_at": BASE_TS + 50,
                "workspace_kind": "worktree",
                "workspace_path": str(workspaces / "missing-xyz"),
            },
            {
                "id": "t_b2",
                "title": "Blocked dependency",
                "status": "blocked",
                "created_by": "owner",
                "created_at": BASE_TS + 55,
                "block_kind": "dependency",
                "block_recurrences": 2,
                "goal_mode": 1,
            },
        ],
    )
    insert_rows(
        conn,
        "task_runs",
        [
            {
                "id": 1,
                "task_id": "t_b1",
                "profile": "maint",
                "status": "done",
                "started_at": BASE_TS + 51,
                "ended_at": BASE_TS + 60,
                "outcome": "completed",
            },
            {
                "id": 2,
                "task_id": "t_b2",
                "profile": "maint",
                "status": "released",
                "worker_pid": 222,
                "started_at": BASE_TS + 56,
                "ended_at": BASE_TS + 58,
                "last_heartbeat_at": BASE_TS + 57,
                "outcome": "reclaimed",
            },
        ],
    )
    insert_rows(
        conn,
        "task_events",
        [
            {"task_id": "t_b1", "run_id": 1, "kind": "claimed", "created_at": BASE_TS + 52},
            {"task_id": "t_b1", "run_id": 1, "kind": "completed", "created_at": BASE_TS + 60},
            {"task_id": "t_b2", "run_id": 2, "kind": "blocked", "created_at": BASE_TS + 57},
        ],
    )
    insert_rows(
        conn,
        "task_comments",
        [
            {"task_id": "t_b1", "author": "owner", "body": "one", "created_at": BASE_TS + 53},
            {"task_id": "t_b1", "author": "maint", "body": "two", "created_at": BASE_TS + 54},
            {"task_id": "t_b2", "author": "owner", "body": "three", "created_at": BASE_TS + 59},
        ],
    )
    insert_rows(
        conn,
        "task_workspaces",
        [
            {
                "task_id": "t_b1",
                "workspace_kind": "worktree",
                "workspace_path": str(workspaces / "missing-xyz"),
                "created_at": BASE_TS + 50,
            }
        ],
    )
    conn.commit()
    conn.close()
    # ``home`` keeps the fixture signature symmetrical; the default board lives at root.
    assert home.is_dir()
