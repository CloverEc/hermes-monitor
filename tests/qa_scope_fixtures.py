"""Synthetic HERMES_HOME for the QA-001 profile-scope regression suite.

Layout mirrors the independent fixture battery that reproduced the leak
(``cache/scratch/qa-m35-20261212/gen_fixtures.py``) but is rebuilt here on the
repo's own DDL helpers (``tests.test_sessions.Home`` and friends), so the pytest
suite owns it and nothing points at a real ``~/.hermes``. Every value is
synthetic and every sentinel is prefixed ``QA001-SENTINEL-``.

Vocabulary (fixed by the QA-001 brief):

==============================  =========================================
``qa-profile-live``             allowlisted, fully populated
``qa-profile-dead``             allowlisted, dead gateway lock only
``qa-profile-nx``               **forbidden** — one sentinel per surface
``qa-profile-missing``          never created (the "absent" control)
``qa-old.deleted``              tombstone directory (must stay invisible)
``qa-alpha`` board              allowlisted
``qa-beta`` board               forbidden (outside ``boards.include``)
==============================  =========================================

The forbidden profile deliberately gets a goal, a cron job, a log line, a
session with a message, a gateway lock, a heartbeat row, a served/parked entry,
a platform row, a board task, a comment, an event and a run — so one forgotten
collector shows up as a sentinel in one of the 17 tool responses.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Final

from hermes_fleetwatch.core.config import Config
from tests.fixtures import CRON_SCHEMA, SCHEMA, STATE_SCHEMA, spawn_and_reap_pid
from tests.test_sessions import Home
from tests.test_usage import USAGE_DDL

INSTALL_ID: Final = "fedcba9876543210fedcba9876543210"

LIVE: Final = "qa-profile-live"
DEAD: Final = "qa-profile-dead"
NX: Final = "qa-profile-nx"
MISSING: Final = "qa-profile-missing"
TOMB: Final = "qa-old.deleted"
ALLOWED_PROFILES: Final[tuple[str, ...]] = (LIVE, DEAD)

ALPHA: Final = "qa-alpha"
BETA: Final = "qa-beta"

#: Every sentinel the forbidden profile plants, one per leak surface.
SENTINELS: Final[dict[str, str]] = {
    "session": "QA001-SENTINEL-LEAK-NX",
    "message": "QA001-SENTINEL-LEAK-NXMSG",
    "log": "QA001-SENTINEL-LEAK-NXLOG",
    "goal": "QA001-SENTINEL-LEAK-NXGOAL",
    "cron": "QA001-SENTINEL-LEAK-NXCRON",
    "task": "QA001-SENTINEL-LEAK-NXTASK",
    "comment": "QA001-SENTINEL-LEAK-NXCOMMENT",
    "event": "QA001-SENTINEL-LEAK-NXEVENT",
    "run": "QA001-SENTINEL-LEAK-NXRUN",
    "tomb": "QA001-SENTINEL-LEAK-TOMB",
    "board": "QA001-SENTINEL-LEAK-BETA",
    "second_home": "QA001-SENTINEL-HOMEB-LIVE",
}

#: Sentinels only an allowlisted surface may show (positive controls).
VISIBLE: Final[dict[str, str]] = {
    "session": "QA001-SENTINEL-LIVE-SESS",
    "message": "QA001-SENTINEL-LIVE-MSG",
    "log": "QA001-SENTINEL-LIVE-LOG",
    "goal": "QA001-SENTINEL-LIVE-GOAL",
    "task": "QA001-SENTINEL-LIVE-TASK",
    "comment": "QA001-SENTINEL-LIVE-COMMENT",
}

#: Tokens that identify the **host-level** rows written at the home root
#: (``state.db`` goal + ``cron/`` job).  They belong to the default profile, so they must
#: disappear together with every other profile-scoped token once ``"default"`` is not in
#: ``sessions.allow_profiles`` — the fixture's allowlist never lists it.
ROOT_MARKERS: Final[tuple[str, ...]] = ("qaRoot", "qa-root-job", "<root>")


#: A PEM block planted in an allowlisted message: the redactor must mask it in place.
PEM_BLOCK: Final = "\n-----BEGIN PRIVATE KEY-----\nMIIQA001FAKEKEYBODY\n-----END PRIVATE KEY-----"


def _connect(path: Path, *ddl: str) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    for script in ddl:
        conn.executescript(script)
    return conn


def _insert(conn: sqlite3.Connection, table: str, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        conn.execute(
            f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )


def _profile_db(
    home: Path,
    profile: str,
    *,
    now: int,
    session_id: str | None = None,
    title: str = "session",
    message: str | None = None,
    goal: str | None = None,
    usage_tokens: int = 0,
) -> None:
    """Build ``profiles/<profile>/state.db`` on the shared sessions/support DDL."""
    holder = Home(home, profile)
    con = holder.build()
    con.executescript(USAGE_DDL)
    if session_id is not None:
        holder.add_session(con, session_id, started=now - 600, last=now - 60, title=title)
        if message is not None:
            holder.add_message(con, session_id, "user", message, ts=now - 600)
    if goal is not None:
        con.execute(
            "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
            (
                f"goal:{session_id or profile}",
                json.dumps(
                    {
                        "goal": goal,
                        "status": "running",
                        "turns_used": 1,
                        "max_turns": 10,
                        "created_at": now - 600,
                    }
                ),
            ),
        )
    if usage_tokens:
        con.execute(
            "INSERT INTO session_model_usage (session_id, model, api_call_count,"
            " input_tokens, output_tokens, estimated_cost_usd, first_seen, last_seen)"
            " VALUES (?, ?, 1, ?, ?, 0.5, ?, ?)",
            (session_id or profile, "qa-model", usage_tokens, usage_tokens, now - 500, now - 60),
        )
    con.commit()
    con.close()


def _write_board(path: Path, *, allowlisted: bool, now: int) -> None:
    """qa-alpha carries a hidden assignee/actor/author/run; qa-beta is out of scope."""
    conn = _connect(path, SCHEMA)
    if allowlisted:
        _insert(
            conn,
            "tasks",
            [
                {
                    "id": "qaT1",
                    "title": "task claimed by a hidden profile",
                    "body": "the assignee reference must be null-collapsed",
                    "assignee": NX,
                    "status": "todo",
                    "created_by": LIVE,
                    "created_at": now - 300,
                },
                {
                    "id": "qaT2",
                    "title": f"visible task {VISIBLE['task']}",
                    "assignee": LIVE,
                    "status": "running",
                    "created_by": LIVE,
                    "created_at": now - 200,
                },
                {
                    "id": "qaT3",
                    "title": "never assigned",
                    "assignee": None,
                    "status": "todo",
                    "created_by": "owner",
                    "created_at": now - 100,
                },
            ],
        )
        _insert(
            conn,
            "task_comments",
            [
                {
                    "task_id": "qaT1",
                    "author": NX,
                    "body": "the author reference must be null-collapsed",
                    "created_at": now - 250,
                },
                {
                    "task_id": "qaT2",
                    "author": LIVE,
                    "body": f"visible comment {VISIBLE['comment']}",
                    "created_at": now - 150,
                },
            ],
        )
        _insert(
            conn,
            "task_runs",
            [
                {
                    "task_id": "qaT1",
                    "profile": NX,
                    "status": "running",
                    "started_at": now - 240,
                },
                {
                    "task_id": "qaT2",
                    "profile": LIVE,
                    "status": "running",
                    "started_at": now - 140,
                },
            ],
        )
        _insert(
            conn,
            "task_events",
            [
                {
                    "task_id": "qaT1",
                    "kind": "claimed",
                    "payload": json.dumps({"actor": NX, "note": "claim event"}),
                    "created_at": now - 240,
                },
                {
                    "task_id": "qaT2",
                    "kind": "claimed",
                    "payload": json.dumps({"actor": LIVE}),
                    "created_at": now - 140,
                },
            ],
        )
    else:
        _insert(
            conn,
            "tasks",
            [
                {
                    "id": "qaB1",
                    "title": f"forbidden board {SENTINELS['board']}",
                    "status": "todo",
                    "created_by": NX,
                    "created_at": now - 50,
                }
            ],
        )
    conn.commit()
    conn.close()


def _cron_dir(path: Path, *, now: int, job: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "jobs.json").write_text(
        json.dumps({"jobs": [{"id": job, "schedule": "0 3 * * *", "enabled": True}]}),
        encoding="utf-8",
    )
    (path / "ticker_heartbeat").write_text(f"{now}.0 4242", encoding="utf-8")
    conn = _connect(path / "executions.db", CRON_SCHEMA)
    _insert(
        conn,
        "executions",
        [{"job_id": job, "status": "ok", "started_at": now - 120, "ended_at": now - 110}],
    )
    conn.commit()
    conn.close()


def build_qa_home(root: Path, *, now: int | None = None, marker: str = "") -> Path:
    """Create ``<root>/hermes`` as a synthetic home and return it.

    ``marker`` is appended to the allowlisted profile's sentinels so two homes can carry
    the *same* profile name with distinguishable content (multi-home isolation test).
    """
    read_at = int(time.time()) if now is None else int(now)
    home = root / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    (home / "install_id").write_text(INSTALL_ID + "\n", encoding="utf-8")

    live_sess = VISIBLE["session"] + marker
    live_msg = VISIBLE["message"] + marker + PEM_BLOCK
    live_log = VISIBLE["log"] + marker
    live_goal = VISIBLE["goal"] + marker

    # --- boards ---------------------------------------------------------------------
    boards = home / "kanban" / "boards"
    for slug, allowed in ((ALPHA, True), (BETA, False)):
        (boards / slug).mkdir(parents=True, exist_ok=True)
        (boards / slug / "board.json").write_text(
            json.dumps({"slug": slug, "name": slug.upper()}), encoding="utf-8"
        )
        _write_board(boards / slug / "kanban.db", allowlisted=allowed, now=read_at)
    (home / "kanban" / "current").write_text(ALPHA + "\n", encoding="utf-8")
    (home / "kanban" / "workspaces").mkdir(parents=True, exist_ok=True)

    # --- allowlisted profile: fully populated ---------------------------------------
    _profile_db(
        home,
        LIVE,
        now=read_at,
        session_id="qaS1",
        title=live_sess,
        message=live_msg,
        goal=live_goal,
        usage_tokens=1_000,
    )
    live = home / "profiles" / LIVE
    (live / "logs").mkdir(parents=True, exist_ok=True)
    (live / "logs" / "errors.log").write_text(
        f"2026-12-12 10:00:00 profile={LIVE} {live_log}\n", encoding="utf-8"
    )
    (live / "gateway.lock").write_text(
        json.dumps({"pid": os.getpid(), "started_at": read_at - 60}), encoding="utf-8"
    )
    (live / "runtime").mkdir(parents=True, exist_ok=True)
    (live / "runtime" / "active_sessions.json").write_text(
        json.dumps({"sessions": {"qaS1": {"profile": LIVE}}}), encoding="utf-8"
    )
    _cron_dir(live / "cron", now=read_at, job="qa-live-job")

    # --- allowlisted profile: dead gateway lock, empty but present DB ---------------
    _profile_db(home, DEAD, now=read_at)
    dead = home / "profiles" / DEAD
    (dead / "gateway.lock").write_text(
        json.dumps({"pid": spawn_and_reap_pid(), "started_at": read_at - 9_000}),
        encoding="utf-8",
    )

    # --- forbidden profile: one sentinel per surface --------------------------------
    _profile_db(
        home,
        NX,
        now=read_at,
        session_id="qaN1",
        title=SENTINELS["session"],
        message=SENTINELS["message"],
        goal=SENTINELS["goal"],
        usage_tokens=777_000,
    )
    nx = home / "profiles" / NX
    (nx / "logs").mkdir(parents=True, exist_ok=True)
    (nx / "logs" / "errors.log").write_text(
        f"2026-12-12 10:01:00 profile={NX} {SENTINELS['log']}\n", encoding="utf-8"
    )
    (nx / "gateway.lock").write_text(
        json.dumps({"pid": 5150, "started_at": read_at - 30}), encoding="utf-8"
    )
    _cron_dir(nx / "cron", now=read_at, job=SENTINELS["cron"])

    # --- tombstone -------------------------------------------------------------------
    tomb = home / "profiles" / TOMB
    (tomb / "logs").mkdir(parents=True, exist_ok=True)
    (tomb / "logs" / "errors.log").write_text(
        f"2026-12-12 10:02:00 profile={TOMB} {SENTINELS['tomb']}\n", encoding="utf-8"
    )

    # --- shared root surfaces --------------------------------------------------------
    (home / "logs").mkdir(parents=True, exist_ok=True)
    (home / "logs" / "errors.log").write_text(
        # mixed log: one line per attribution shape; three of them name the hidden profile
        f"2026-12-12 10:03:00 profile={LIVE} {live_log}\n"
        f"2026-12-12 10:03:01 profile={NX} {SENTINELS['log']}\n"
        f"2026-12-12 10:03:02 reading {home}/profiles/{NX}/state.db\n"
        f"2026-12-12 10:03:03 {NX} retried twice\n"
        f"2026-12-12 10:03:04 host cpu 5% (no attribution)\n",
        encoding="utf-8",
    )
    (home / "logs" / "auth.log").write_text(
        f"2026-12-12 10:04:00 profile={LIVE} auth ok\n", encoding="utf-8"
    )

    state = _connect(home / "state.db", STATE_SCHEMA)
    _insert(
        state,
        "gateway_heartbeats",
        [
            {
                "backend_id": "qa-live",
                "pid": os.getpid(),
                "started_at": read_at - 60,
                "last_heartbeat": read_at - 5,
                "profile": LIVE,
                "host": "qa-host",
            },
            {
                "backend_id": f"qa-{SENTINELS['log']}",
                "pid": 5150,
                "started_at": read_at - 30,
                "last_heartbeat": read_at - 5,
                "profile": NX,
                "host": "qa-host",
            },
            {
                "backend_id": "qa-hostlevel",
                "pid": 6161,
                "started_at": read_at - 20,
                "last_heartbeat": read_at - 5,
                "profile": None,
                "host": "qa-host",
            },
        ],
    )
    _insert(
        state,
        "state_meta",
        [
            {
                "key": "goal:qaRoot",
                "value": json.dumps({"goal": live_goal, "status": "running", "turns_used": 1}),
            }
        ],
    )
    state.commit()
    state.close()

    (home / "gateway.pid").write_text(
        json.dumps({"pid": os.getpid(), "started_at": read_at - 60}), encoding="utf-8"
    )
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "state" / "gateway.heartbeat").write_text(
        json.dumps({"pid": os.getpid(), "updated_at": read_at - 5, "loop_tick_tcp_port": 8765}),
        encoding="utf-8",
    )
    (home / "state" / "gateway.lifecycle.json").write_text(
        json.dumps({"pid": os.getpid(), "phase": "serving", "started_at": read_at - 60}),
        encoding="utf-8",
    )
    (home / "gateway_state.json").write_text(
        json.dumps(
            {
                "platforms": {
                    "cli": {"profile": LIVE, "connected": True},
                    "nxbot": {"profile": NX, "connected": True},
                },
                "served_profiles": [LIVE, NX],
                "parked_profiles": [NX],
                "updated_at": read_at - 5,
            }
        ),
        encoding="utf-8",
    )
    _cron_dir(home / "cron", now=read_at, job="qa-root-job")
    return home


def qa_mapping(
    home: Path, *, allow: tuple[str, ...] | None = None, extra_homes: tuple[Path, ...] = ()
) -> dict[str, Any]:
    """The config mapping under test: literal allowlist, one allowed board."""
    return {
        "homes": [str(home), *(str(extra) for extra in extra_homes)],
        "boards": {"include": [ALPHA]},
        "sessions": {"allow_profiles": list(ALLOWED_PROFILES if allow is None else allow)},
    }


def qa_config(
    home: Path, *, allow: tuple[str, ...] | None = None, extra_homes: tuple[Path, ...] = ()
) -> Config:
    return Config.from_mapping(qa_mapping(home, allow=allow, extra_homes=extra_homes))


def write_qa_config(path: Path, mapping: dict[str, Any]) -> Path:
    """Serialize a config mapping for the subprocess (stdio) transport."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(mapping), encoding="utf-8")
    return path


def all_sentinels() -> tuple[str, ...]:
    return tuple(SENTINELS.values())


#: Bare ids planted in the shared root log and the allowed profile log (Q1b C1).
SHARED_IDS: Final[dict[str, str]] = {
    "task": "t_a1b2c3d4",
    "deleg": "deleg_00aa11bb",
    "session": "20261208_101112_cafebabe",
    "kanban": "kb_55667788",
}


def plant_q1b_channels(home: Path, *, now: int | None = None) -> Path:
    """Add the Q1b residual channels to a :func:`build_qa_home` tree.

    Four leaks, all synthetic:

    * a ``task_workspaces`` row on the *allowed* board whose ``workspace_path`` points into
      ``profiles/qa-profile-nx/…`` (C4 evidence path), plus the same literal path spelled
      inside the allowed profile's own session title, session message and a board task
      title (C4 must scrub session-shaped payloads too);
    * a gateway heartbeat row with ``profile`` NULL but ``backend_id`` spelling ``NX`` and a
      legacy flat ``gateway_state.json`` platform key that names ``NX`` (C4 drops);
    * a comment authored by ``NX`` on ``qaT1`` (already planted) plus a task whose body
      names only ``NX`` and one mixed body (C3 body gate);
    * a shared root log line mixing an allowed attribution with bare session/goal id
      tokens (C1), and a profile log line that keeps the same tokens (negative control).
    """
    stamp = int(time.time()) if now is None else int(now)
    board_db = home / "kanban" / "boards" / ALPHA / "kanban.db"
    hidden_ws = home / "profiles" / NX / "workspace" / "repo"
    hidden_ws.mkdir(parents=True, exist_ok=True)
    # A literal denied path planted in *allowed-profile* content (session title/message,
    # board task title).  The tool boundary must placeholder it exactly like the disk path
    # above — the C4 redactor is content-agnostic.  This is a non-filesystem path on
    # purpose: the leak is a string in a field, not a file that has to exist.
    denied_path = f"/srv/h1/profiles/{NX}/workspace/repo"

    conn = sqlite3.connect(board_db)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "INSERT INTO task_workspaces"
        " (task_id, workspace_kind, workspace_path, branch_name, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        ("qaT2", "repo", str(hidden_ws), "qa/nx-branch", stamp - 90),
    )
    _insert(
        conn,
        "tasks",
        [
            {
                "id": "qaT4",
                "title": "handoff note",
                "body": f"rotate the token for {NX} before Friday",
                "assignee": LIVE,
                "status": "todo",
                "created_by": LIVE,
                "created_at": stamp - 80,
            },
            {
                "id": "qaT5",
                "title": "mixed note",
                "body": f"{LIVE} and {NX} paired on the migration",
                "assignee": LIVE,
                "status": "todo",
                "created_by": LIVE,
                "created_at": stamp - 70,
            },
            {
                # The absent-body control for the denied-only body on qaT4: same created_at,
                # so ``updated_at``/``revision`` match and the two detail payloads are
                # structurally identical apart from id/title.
                "id": "qaT6",
                "title": "handoff note with no body",
                "assignee": LIVE,
                "status": "todo",
                "created_by": LIVE,
                "created_at": stamp - 80,
            },
        ],
    )
    conn.execute("UPDATE tasks SET title = title || ? WHERE id = 'qaT2'", (f" {denied_path}",))
    _insert(
        conn,
        "task_comments",
        [
            {
                "task_id": "qaT1",
                "author": LIVE,
                "body": "visible first comment",
                "created_at": stamp - 150,
            },
            {
                "task_id": "qaT1",
                "author": LIVE,
                "body": "visible second comment",
                "created_at": stamp - 140,
            },
        ],
    )
    conn.commit()
    conn.close()

    # Allowed profile's own session title + message carry the same literal denied path.
    live_state = sqlite3.connect(home / "profiles" / LIVE / "state.db")
    live_state.execute(
        "UPDATE sessions SET title = title || ? WHERE id = 'qaS1'", (f" {denied_path}",)
    )
    live_state.execute(
        "UPDATE messages SET content = content || ? WHERE session_id = 'qaS1'",
        (f" {denied_path}",),
    )
    live_state.commit()
    live_state.close()

    state = sqlite3.connect(home / "state.db")
    state.row_factory = sqlite3.Row
    _insert(
        state,
        "gateway_heartbeats",
        [
            {
                "backend_id": f"qa-{NX}-orphan",
                "pid": 7171,
                "started_at": stamp - 40,
                "last_heartbeat": stamp - 5,
                "profile": None,
                "host": "qa-host",
            }
        ],
    )
    state.commit()
    state.close()

    state_path = home / "gateway_state.json"
    state_doc = json.loads(state_path.read_text(encoding="utf-8"))
    state_doc["platforms"][f"{NX}-plugin"] = {"connected": True}
    state_path.write_text(json.dumps(state_doc), encoding="utf-8")

    (home / "logs").mkdir(parents=True, exist_ok=True)
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp - 30))
    with (home / "logs" / "errors.log").open("a", encoding="utf-8") as handle:
        handle.write(
            f"{when},101 ERROR hermes.gateway: auth failed for profile={LIVE} "
            f"sid={SHARED_IDS['session']} goal={SHARED_IDS['deleg']} "
            f"board={SHARED_IDS['kanban']} task={SHARED_IDS['task']} retry\n"
        )
    live_log = home / "profiles" / LIVE / "logs" / "errors.log"
    with live_log.open("a", encoding="utf-8") as handle:
        handle.write(
            f"{when},102 ERROR hermes.gateway: auth failed for profile={LIVE} "
            f"board={SHARED_IDS['task']} profile-log-keeps-ids\n"
        )
    return home


def q1b_home(root: Path, *, now: int | None = None) -> Path:
    return plant_q1b_channels(build_qa_home(root, now=now), now=now)
