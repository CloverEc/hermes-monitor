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
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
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
    scheduled_until INTEGER,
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


def process_start_epoch(pid: int) -> float:
    """Epoch seconds at which ``pid`` started, read with ``ps -o lstart=``.

    Portable across macOS and Linux and parsed back with the same local-time format the
    collector uses, so a fixture built from this value compares equal to a live probe.
    """
    try:
        completed = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env={**os.environ, "LC_ALL": "C", "LANG": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return float(int(time.time()))
    text = " ".join(completed.stdout.split())
    if not text:
        return float(int(time.time()))
    try:
        return datetime.strptime(text, "%a %b %d %H:%M:%S %Y").timestamp()
    except ValueError:
        return float(int(time.time()))


def spawn_and_reap_pid() -> int:
    """Return a pid that really existed and has been reaped (portable "dead pid").

    Beats a hard-coded ``999999``: it avoids both collision with a live process on a
    busy host and any assumption about pid numbering (RV-M1 R-B5-1).
    """
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return int(child.pid)


def dead_lock_pid(home: Path) -> int:
    """Pid recorded in the seeded (dead) ``profiles/maint/gateway.lock``."""
    lock = home / "profiles" / "maint" / "gateway.lock"
    return int(json.loads(lock.read_text(encoding="utf-8"))["pid"])


def build_hermes_home(root: Path, *, now: int | None = None) -> Path:
    """Create ``<root>/hermes`` as a synthetic HERMES_HOME and return it.

    Includes the M1b runtime surface: gateway pid/heartbeat/lifecycle/state, one profile
    with a *dead* ``gateway.lock`` (pid 999999), goal/loop ``state_meta`` rows, cron
    markers, auth-anomaly log lines and a ``config.yaml`` with a ``kanban:`` block.
    """
    read_at = int(time.time()) if now is None else int(now)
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
    seed_runtime(home, now=read_at)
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


STATE_SCHEMA: Final = """
CREATE TABLE state_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE gateway_heartbeats (
    backend_id TEXT PRIMARY KEY,
    pid INTEGER,
    started_at REAL,
    last_heartbeat REAL,
    profile TEXT,
    host TEXT
);
"""

CRON_SCHEMA: Final = """
CREATE TABLE executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at INTEGER,
    ended_at INTEGER,
    error TEXT
);
"""


def seed_runtime(home: Path, *, now: int) -> None:
    """Add the M1b runtime surface to an already-built synthetic home."""
    _write_gateway_files(home, now)
    _write_state_db(
        home / "state.db",
        goals=[
            (
                "goal:20261208_000000_ab12",
                {
                    "goal": "finish M1b",
                    "status": "running",
                    "turns_used": 2,
                    "max_turns": 10,
                    "created_at": now - 600,
                    "last_turn_at": now - 120,
                    "last_verdict": "continue",
                    "waiting_on_pid": 111,
                    "waiting_until": now - 60,
                    "waiting_reason": "expired barrier",
                    "subgoals": ["collectors"],
                },
            )
        ],
        loops=[
            (
                "loop:20261208_000000_cd34",
                {
                    "status": "running",
                    "next_due_at": now - 30,
                    "max_ticks": 5,
                    "tick": 4,
                    "last_turn_at": now - 90,
                },
            )
        ],
        heartbeats=[
            {
                "backend_id": f"default@testhost:{os.getpid()}:abcd1234",
                "pid": os.getpid(),
                "started_at": float(now - 100),
                "last_heartbeat": float(now - 5),
                "profile": "maint",
                "host": "testhost",
            }
        ],
    )
    _write_cron(home / "cron", now)
    _write_config(home / "config.yaml")
    _write_profiles(home, now)


def _write_gateway_files(home: Path, now: int) -> None:
    state_dir = home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    # The real start time of this very process, so the collector's "pid alive AND
    # recorded start time matches" verdict is exercised end-to-end, not faked.
    started = process_start_epoch(pid)
    (home / "gateway.pid").write_text(
        json.dumps(
            {
                "pid": pid,
                "kind": "gateway",
                "argv": ["hermes", "gateway"],
                "start_time": started,
                "hermes_home": str(home),
                "pidns": 1,
            }
        ),
        encoding="utf-8",
    )
    (state_dir / "gateway.heartbeat").write_text(
        json.dumps(
            {
                "pid": pid,
                "updated_at": now,
                "monotonic": 123.4,
                "start_time": started,
                "loop_tick_socket": True,
                "loop_tick_tcp_port": 0,
            }
        ),
        encoding="utf-8",
    )
    (state_dir / "gateway.lifecycle.json").write_text(
        json.dumps(
            {
                "phase": "running",
                "pid": pid,
                "pidns": 1,
                "start_time": started,
                "started_at": started,
                "create_time": started,
            }
        ),
        encoding="utf-8",
    )
    (home / "gateway_state.json").write_text(
        json.dumps(
            {
                "pid": pid,
                "active_agents": 1,
                "platforms": {
                    "chief": {
                        "discord": {
                            "state": "running",
                            "error_code": None,
                            "error_message": None,
                            "updated_at": now,
                            "writer_pid": pid,
                            "writer_start_time": now - 100,
                            "needs_attention": False,
                            "retrying_since": None,
                        }
                    }
                },
                "session_store": {"status": "ok"},
                "updated_at": now,
                "code_sha": "deadbeefcafe1234",
                "code_version": "0.23.6",
                "served_profiles": ["chief", "maint"],
                "active_work": [],
                "parked_profiles": [],
            }
        ),
        encoding="utf-8",
    )


def _write_state_db(
    path: Path,
    *,
    goals: list[tuple[str, dict[str, Any]]],
    loops: list[tuple[str, dict[str, Any]]],
    heartbeats: list[dict[str, Any]],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(STATE_SCHEMA)
    for key, payload in [*goals, *loops]:
        conn.execute(
            "INSERT INTO state_meta (key, value) VALUES (?, ?)",
            (key, json.dumps(payload)),
        )
    insert_rows(conn, "gateway_heartbeats", heartbeats)
    conn.commit()
    conn.close()


SESSIONS_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    profile_name TEXT,
    started_at REAL,
    last_activity_at REAL,
    archived INTEGER NOT NULL DEFAULT 0
);
"""


def write_sessions(home: Path, rows: list[dict[str, Any]], *, profile: str = "default") -> Path:
    """Create/append the M3a ``sessions`` table used by the M3.1b activity chain.

    The table is created only when this helper is called, so every existing fixture home
    keeps its previous shape (and its previous assertions).
    """
    if profile == "default":
        db_path = home / "state.db"
    else:
        db_path = home / "profiles" / profile / "state.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(SESSIONS_SCHEMA)
    conn.execute("DELETE FROM sessions")
    insert_rows(conn, "sessions", rows)
    conn.commit()
    conn.close()
    return db_path


def _write_cron(cron_dir: Path, now: int) -> None:
    cron_dir.mkdir(parents=True, exist_ok=True)
    (cron_dir / "jobs.json").write_text(
        json.dumps(
            {
                "jobs": [{"id": "nightly", "schedule": "0 3 * * *", "enabled": True}],
                "updated_at": now,
            }
        ),
        encoding="utf-8",
    )
    (cron_dir / "ticker_heartbeat").write_text(f"{now}.0 {os.getpid()}", encoding="utf-8")
    (cron_dir / "ticker_last_success").write_text(f"{now - 60}.0", encoding="utf-8")
    (cron_dir / ".tick.lock").write_text("", encoding="utf-8")
    conn = sqlite3.connect(cron_dir / "executions.db")
    conn.executescript(CRON_SCHEMA)
    insert_rows(
        conn,
        "executions",
        [
            {"job_id": "nightly", "status": "ok", "started_at": now - 120, "ended_at": now - 110},
            {"job_id": "nightly", "status": "error", "started_at": now - 60, "ended_at": now - 50},
            {"job_id": "nightly", "status": "ok", "started_at": now - 30, "ended_at": now - 20},
        ],
    )
    conn.commit()
    conn.close()


def _write_config(path: Path) -> None:
    path.write_text(
        """# synthetic config
kanban:
  auto_decompose: true
  dispatch_in_gateway: false
  dispatch_interval_seconds: 60
  failure_limit: 2
gateway:
  this_section: must not be read
""",
        encoding="utf-8",
    )


def _write_profiles(home: Path, now: int) -> None:
    maint = home / "profiles" / "maint"
    (maint / "logs").mkdir(parents=True, exist_ok=True)
    (maint / "runtime").mkdir(parents=True, exist_ok=True)
    (maint / "cron").mkdir(parents=True, exist_ok=True)

    # A dead gateway lock: a real child that ran and was reaped (RV-M1 R-B5-1), so the
    # fixture never depends on pid numbering or on a high pid staying unused.
    (maint / "gateway.lock").write_text(
        json.dumps(
            {
                "pid": spawn_and_reap_pid(),
                "kind": "gateway",
                "argv": ["hermes", "gateway"],
                "start_time": now - 700,
                "hermes_home": str(home),
                "pidns": 1,
            }
        ),
        encoding="utf-8",
    )
    (maint / "runtime" / "active_sessions.json").write_text(
        json.dumps({"sessions": [{"id": "s1", "last_active": now - 20}]}), encoding="utf-8"
    )
    (maint / "logs" / "errors.log").write_text(
        "\n".join(
            [
                f"{_fmt_ts(now - 300)} ERROR [sess-1] hermes.auth: login failed: 401 "
                "Unauthorized token expired",
                "  Traceback (most recent call last): continuation line attached",
                f"{_fmt_ts(now - 200)} WARNING [sess-1] hermes.transport: connect "
                "ConnectError('') host refused",
                f"{_fmt_ts(now - 100)} ERROR [sess-1] hermes.auth: oauth refresh 403 forbidden",
                f"{_fmt_ts(now - 50)} INFO [sess-1] hermes.cron: tick ok",
                f"{_fmt_ts(now - 40)} WARNING [sess-1] hermes.gateway: rate limit hit, retry",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (maint / "logs" / "gateway.log").write_text(
        f"{_fmt_ts(now - 30)} INFO [gw] hermes.gateway: transport recovered via tcp\n",
        encoding="utf-8",
    )
    _write_state_db(
        maint / "state.db",
        goals=[
            (
                "goal:20261208_010000_ef56",
                {
                    "goal": "profile goal",
                    "status": "waiting",
                    "turns_used": 1,
                    "max_turns": 4,
                    "waiting_until": now - 10,
                    "last_verdict": "wait",
                },
            )
        ],
        loops=[
            (
                "loop:20261208_010000_9876",
                {"status": "running", "next_due_at": now - 5, "max_ticks": 3},
            )
        ],
        heartbeats=[],
    )
    _write_cron(maint / "cron", now)

    # A second profile with no runtime state at all.
    chief = home / "profiles" / "chief"
    (chief / "logs").mkdir(parents=True, exist_ok=True)
    (chief / "logs" / "errors.log").write_text(
        f"{_fmt_ts(now - 10)} ERROR [s] hermes.auth: 401 invalid api key\n",
        encoding="utf-8",
    )
    # Tombstone that must be skipped entirely.
    (home / "profiles" / "old.deleted").mkdir(parents=True, exist_ok=True)


def _fmt_ts(epoch: int) -> str:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))
    return f"{stamp},000"


def write_log(path: Path, lines: list[str]) -> Path:
    """Write an explicit log body (used by the log-collector tests)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
