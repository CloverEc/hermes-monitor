"""Tests for the read-only kanban core (DESIGN §6.7, FM-32a.2).

The suite builds real WAL databases in ``tmp_path`` — no Hermes code is imported and
no production board is touched. It pins the measured behaviours from
``FACT-SHEET-M3.2.md``:

* a live ``-wal`` board is read through a direct ``mode=ro`` handle and *must* see
  rows that are committed but not checkpointed (the ``immutable=1`` trap),
* a quiescent board (no ``-wal``) falls to the private copy tier and creates nothing,
* a failed open is an error, never an empty page,
* cursors are opaque, filter-bound, and a missing anchor is ``E_CURSOR_INVALID``.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Final

import pytest

from hermes_fleetwatch.core.config import Config, ConfigError, KanbanCfg
from hermes_fleetwatch.core.kanban_ro import (
    COMMENT_BODY_BUDGET_BYTES,
    COMMENT_PAGE_LIMIT,
    DEFAULT_LIMIT,
    MAX_COMMENT_CHARS,
    MAX_LIMIT,
    BoardRef,
    KanbanError,
    discover_boards,
    fetch_task,
    list_comments,
    list_events,
    list_task_page,
    list_tasks,
    read_board_snapshot,
    read_task_detail,
    read_workers,
)
from hermes_fleetwatch.core.redact import redact_text

BASE_TS: Final = 1_796_700_000

#: Richer than the shared fixture: the dedicated reader projects optional live columns
#: (tenant, result, …) and must keep working when they are absent.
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
    tenant TEXT,
    result TEXT,
    idempotency_key TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    worker_pid INTEGER,
    last_failure_error TEXT,
    max_runtime_seconds INTEGER,
    last_heartbeat_at INTEGER,
    current_run_id INTEGER,
    session_id TEXT,
    block_kind TEXT,
    block_recurrences INTEGER NOT NULL DEFAULT 0,
    model_override TEXT,
    provider_override TEXT,
    reasoning_effort TEXT,
    max_retries INTEGER,
    goal_mode INTEGER NOT NULL DEFAULT 0,
    goal_max_turns INTEGER
);
CREATE TABLE task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    run_id INTEGER,
    kind TEXT NOT NULL,
    payload TEXT,
    created_at INTEGER NOT NULL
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
    status TEXT NOT NULL
);
"""


def _create_db(path: Path, *, schema: str = SCHEMA) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(schema)
    conn.commit()
    return conn


def _ins(conn: sqlite3.Connection, table: str, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(row.values()))


def _home(tmp_path: Path) -> Path:
    """A home with ``alpha`` (populated), ``beta`` (empty) and a stray dir."""
    home = tmp_path / "hermes"
    boards = home / "kanban" / "boards"
    for slug in ("alpha", "beta", "not-a-board"):
        (boards / slug).mkdir(parents=True, exist_ok=True)
        (boards / slug / "board.json").write_text(json.dumps({"slug": slug}), encoding="utf-8")

    alpha = _create_db(boards / "alpha" / "kanban.db")
    _ins(
        alpha,
        "tasks",
        [
            {
                "id": "t_0001",
                "title": "First",
                "body": "body one",
                "status": "running",
                "assignee": "maint-lead",
                "created_at": BASE_TS + 10,
                "tenant": None,
            },
            {
                "id": "t_0002",
                "title": "Second",
                "body": "body two",
                "status": "done",
                "assignee": "review",
                "created_at": BASE_TS + 20,
                "tenant": None,
            },
            {
                # created_at tie with t_0002: id is the documented tiebreaker
                "id": "t_0003",
                "title": "Third",
                "body": "body three",
                "status": "Done",
                "assignee": "review",
                "created_at": BASE_TS + 20,
                "tenant": None,
            },
            {
                "id": "t_0004",
                "title": "Fourth",
                "body": "body four",
                "status": "In Review!",
                "assignee": None,
                "created_at": BASE_TS + 5,
                "tenant": None,
            },
            {
                "id": "t_0005",
                "title": "Fifth",
                "body": "body five",
                "status": "blocked",
                "assignee": "maint-lead",
                "created_at": BASE_TS,
                "tenant": None,
            },
        ],
    )
    _ins(
        alpha,
        "task_events",
        [
            {"task_id": "t_0001", "kind": "created", "payload": '{"a": 1}', "created_at": BASE_TS},
            {
                "task_id": "t_0001",
                "kind": "assigned",
                "payload": '{"b": 2}',
                "created_at": BASE_TS + 1,
            },
            {
                "task_id": "t_0001",
                "kind": "broken",
                "payload": "{not json",
                "created_at": BASE_TS + 2,
            },
            {"task_id": "t_0002", "kind": "created", "payload": None, "created_at": BASE_TS + 3},
        ],
    )
    _ins(
        alpha,
        "task_comments",
        [
            {"task_id": "t_0001", "author": "maint-lead", "body": "hello", "created_at": BASE_TS},
            {"task_id": "t_0001", "author": "review", "body": "second", "created_at": BASE_TS + 1},
            {"task_id": "t_0002", "author": "review", "body": "other", "created_at": BASE_TS + 2},
        ],
    )
    alpha.commit()
    alpha.close()

    beta = _create_db(boards / "beta" / "kanban.db")
    beta.commit()
    beta.close()
    return home


def _cfg(home: Path, include: tuple[str, ...] = ("alpha",), enabled: bool = True) -> Config:
    return Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": list(include)},
            "kanban": {"enabled": enabled},
        }
    )


def _board(home: Path, slug: str = "alpha") -> BoardRef:
    cfg = _cfg(home, (slug,))
    refs = discover_boards(cfg)
    assert len(refs) == 1
    return refs[0]


def _iso_now() -> int:
    return int(time.time())


def _cursor_payload(cursor: str) -> dict[str, Any]:
    padded = cursor + "=" * (-len(cursor) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def _forge(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------


def test_empty_allowlist_yields_zero_boards_never_all(tmp_path: Path) -> None:
    home = _home(tmp_path)
    assert discover_boards(_cfg(home, include=())) == []


def test_unknown_directories_are_ignored(tmp_path: Path) -> None:
    home = _home(tmp_path)
    refs = discover_boards(_cfg(home, include=("alpha",)))
    assert [ref.slug for ref in refs] == ["alpha"]


def test_allowlist_selects_only_named_boards(tmp_path: Path) -> None:
    home = _home(tmp_path)
    refs = discover_boards(_cfg(home, include=("beta", "alpha")))
    # config order is preserved
    assert [ref.slug for ref in refs] == ["beta", "alpha"]


def test_allowlisted_but_missing_board_is_not_present_not_a_crash(tmp_path: Path) -> None:
    home = _home(tmp_path)
    refs = discover_boards(_cfg(home, include=("ghost",)))
    assert len(refs) == 1
    assert refs[0].slug == "ghost"
    assert refs[0].db_present is False


@pytest.mark.parametrize("pattern", ["*", "hermes-*", "Alpha", "a/b", "../etc", "/abs", "a" * 65])
def test_discovery_rejects_non_literal_slugs(tmp_path: Path, pattern: str) -> None:
    home = _home(tmp_path)
    with pytest.raises(ConfigError):
        discover_boards(_cfg(home, include=(pattern,)))


def test_default_board_uses_the_root_database(tmp_path: Path) -> None:
    home = _home(tmp_path)
    (home / "kanban" / "boards" / "default").mkdir(parents=True)
    (home / "kanban" / "boards" / "default" / "board.json").write_text("{}", encoding="utf-8")
    conn = _create_db(home / "kanban.db")
    conn.close()
    refs = discover_boards(_cfg(home, include=("default",)))
    assert len(refs) == 1
    assert refs[0].db_present is True
    assert refs[0].db_path == home / "kanban.db"


def test_kanban_config_defaults_and_overrides(tmp_path: Path) -> None:
    home = _home(tmp_path)
    assert _cfg(home).kanban.enabled is True
    assert _cfg(home, enabled=False).kanban.enabled is False
    defaults = Config.from_mapping({"homes": [str(home)]})
    assert defaults.kanban.enabled is True
    assert defaults.kanban.include_comment_body is False
    assert defaults.kanban.comment_page_limit == 20
    assert defaults.kanban.comment_body_budget_bytes == 32768
    assert defaults.kanban.max_comment_chars == 4000
    assert defaults.boards.include == ()


# ---------------------------------------------------------------------------
# tier ladder / snapshots
# ---------------------------------------------------------------------------


def test_snapshot_ok_counts_and_status_vocabulary(tmp_path: Path) -> None:
    home = _home(tmp_path)
    snap = read_board_snapshot(_board(home), _cfg(home))
    assert snap["state"] == "ok"
    assert snap["code"] is None
    value = snap["value"]
    assert value["counts"] == {"tasks": 5, "events": 4, "comments": 3}
    assert value["counts_by_status"]["done"] == 2  # "Done" normalised
    assert value["unknown_statuses"] == ["in review!"]
    assert value["tables"]["task_events"] is True


def test_snapshot_of_live_wal_board_uses_direct_ro(tmp_path: Path) -> None:
    home = _home(tmp_path)
    db = home / "kanban" / "boards" / "alpha" / "kanban.db"
    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO tasks (id, title, body, status, created_at) VALUES (?, ?, ?, ?, ?)",
        ("t_live", "live", "x", "running", BASE_TS + 100),
    )
    writer.execute("COMMIT")  # committed into the WAL, deliberately not checkpointed
    assert (db.parent / "kanban.db-wal").exists()
    try:
        snap = read_board_snapshot(_board(home), _cfg(home))
        assert snap["value"]["tier"] == "ro"
        assert snap["value"]["counts"]["tasks"] == 6
    finally:
        writer.close()


def test_uncheckpointed_wal_rows_are_visible_to_list_tasks(tmp_path: Path) -> None:
    """The immutable=1 trap: a bypassing reader would miss ``t_wal`` here."""
    home = _home(tmp_path)
    db = home / "kanban" / "boards" / "alpha" / "kanban.db"
    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO tasks (id, title, body, status, created_at) VALUES (?, ?, ?, ?, ?)",
        ("t_wal", "wal", "x", "ready", BASE_TS + 50),
    )
    writer.execute("COMMIT")
    try:
        page = list_tasks(_board(home), limit=10, cfg=_cfg(home))
        ids = [row["id"] for row in page.rows]
        assert "t_wal" in ids
    finally:
        writer.close()


def test_quiescent_board_uses_copy_tier_and_creates_nothing(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    db = board.db_path
    assert not (db.parent / "kanban.db-wal").exists()
    before = {entry.name for entry in db.parent.iterdir()}
    stat_before = db.stat()
    snap = read_board_snapshot(board, _cfg(home))
    assert snap["value"]["tier"] == "copy"
    assert snap["value"]["counts"]["tasks"] == 5
    after = {entry.name for entry in db.parent.iterdir()}
    assert after == before
    stat_after = db.stat()
    assert (stat_after.st_size, stat_after.st_mtime_ns) == (
        stat_before.st_size,
        stat_before.st_mtime_ns,
    )


def test_reads_create_no_mode_ro_junk_file_and_leave_source_untouched(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    board = _board(home)
    stat_before = board.db_path.stat()
    list_tasks(board, limit=2, cfg=_cfg(home))
    list_events("t_0001", board=board, limit=2, cfg=_cfg(home))
    list_comments("t_0001", board=board, limit=2, cfg=_cfg(home))
    read_board_snapshot(board, _cfg(home))
    junk = [path for path in home.rglob("*") if "mode=ro" in path.name]
    assert junk == []
    stat_after = board.db_path.stat()
    assert (stat_after.st_size, stat_after.st_mtime_ns) == (
        stat_before.st_size,
        stat_before.st_mtime_ns,
    )


def test_missing_database_is_unreachable_not_found(tmp_path: Path) -> None:
    home = _home(tmp_path)
    refs = discover_boards(_cfg(home, include=("ghost",)))
    snap = read_board_snapshot(refs[0], _cfg(home, include=("ghost",)))
    assert snap["state"] == "unreachable"
    assert snap["code"] == "E_NOT_FOUND"
    with pytest.raises(KanbanError) as caught:
        list_tasks(refs[0], limit=5, cfg=_cfg(home, include=("ghost",)))
    assert caught.value.code == "E_NOT_FOUND"
    assert caught.value.state == "unreachable"


def test_missing_required_table_is_schema_mismatch(tmp_path: Path) -> None:
    home = _home(tmp_path)
    db = home / "kanban" / "boards" / "alpha" / "kanban.db"
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE task_comments")
    conn.commit()
    conn.close()
    snap = read_board_snapshot(_board(home), _cfg(home))
    assert snap["state"] == "unknown"
    assert snap["code"] == "E_SCHEMA_MISMATCH"
    with pytest.raises(KanbanError) as caught:
        list_comments("t_0001", board=_board(home), limit=5, cfg=_cfg(home))
    assert caught.value.code == "E_SCHEMA_MISMATCH"


def test_missing_required_column_is_schema_mismatch(tmp_path: Path) -> None:
    home = tmp_path / "hermes"
    board_dir = home / "kanban" / "boards" / "alpha"
    schema = (
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT);"
        "CREATE TABLE task_events ("
        "id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, created_at INTEGER);"
        "CREATE TABLE task_comments ("
        "id INTEGER PRIMARY KEY, task_id TEXT, body TEXT, created_at INTEGER);"
    )
    conn = _create_db(board_dir / "kanban.db", schema=schema)
    conn.close()
    snap = read_board_snapshot(_board(home), _cfg(home))
    assert snap["code"] == "E_SCHEMA_MISMATCH"
    assert "tasks.status" in snap["reason"]


def test_snapshot_of_empty_board_is_empty_with_no_code(tmp_path: Path) -> None:
    home = _home(tmp_path)
    cfg = _cfg(home, include=("beta",))
    snap = read_board_snapshot(discover_boards(cfg)[0], cfg)
    assert snap["state"] == "empty"
    assert snap["code"] is None
    assert snap["value"]["counts"]["tasks"] == 0


# ---------------------------------------------------------------------------
# task paging
# ---------------------------------------------------------------------------


def test_task_projection_is_bodyless_and_excludes_title(tmp_path: Path) -> None:
    home = _home(tmp_path)
    page = list_tasks(_board(home), limit=5, cfg=_cfg(home))
    row = next(item for item in page.rows if item["id"] == "t_0001")
    assert "title" not in row and "body" not in row
    assert row["has_title"] is True and row["title_chars"] == len("First")
    assert row["has_body"] is True and row["body_chars"] == len("body one")
    assert row["status"] == "running"


def test_task_keyset_pagination_covers_every_row_once(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        page = list_tasks(board, limit=2, cursor=cursor, cfg=_cfg(home))
        pages += 1
        seen.extend(str(row["id"]) for row in page.rows)
        if not page.has_more:
            assert page.next_cursor is None
            break
        assert page.next_cursor is not None
        cursor = page.next_cursor
    assert seen == ["t_0003", "t_0002", "t_0001", "t_0004", "t_0005"]
    assert len(seen) == len(set(seen))
    assert pages == 3


def test_task_created_at_ties_are_broken_by_id_not_rowid(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    first = list_tasks(board, limit=1, cfg=_cfg(home))
    assert [row["id"] for row in first.rows] == ["t_0003"]
    second = list_tasks(board, limit=1, cursor=first.next_cursor, cfg=_cfg(home))
    assert [row["id"] for row in second.rows] == ["t_0002"]


def test_status_filter_is_lowercased_and_matches_case_insensitively(tmp_path: Path) -> None:
    home = _home(tmp_path)
    page = list_tasks(_board(home), status="DONE", limit=10, cfg=_cfg(home))
    assert [row["id"] for row in page.rows] == ["t_0003", "t_0002"]
    assert {row["status"] for row in page.rows} == {"done"}


def test_unknown_status_is_passed_through_and_flagged(tmp_path: Path) -> None:
    home = _home(tmp_path)
    cfg = _cfg(home)
    page = list_tasks(_board(home), status="In Review!", limit=10, cfg=cfg)
    assert [row["id"] for row in page.rows] == ["t_0004"]
    assert page.rows[0]["status"] == "in review!"
    assert page.rows[0]["status_known"] is False
    snap = read_board_snapshot(_board(home), cfg)
    assert snap["value"]["unknown_statuses"] == ["in review!"]


def test_assignee_filter_is_exact(tmp_path: Path) -> None:
    home = _home(tmp_path)
    page = list_tasks(_board(home), assignee="maint-lead", limit=10, cfg=_cfg(home))
    assert {row["id"] for row in page.rows} == {"t_0001", "t_0005"}


def test_tenant_filter_is_accepted_but_cannot_widen_scope(tmp_path: Path) -> None:
    home = _home(tmp_path)
    page = list_tasks(_board(home), tenant="acme", limit=10, cfg=_cfg(home))
    assert page.rows == []
    assert page.has_more is False
    assert page.next_cursor is None


def test_limit_bounds_are_enforced(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    for bad in (0, -1, MAX_LIMIT + 1, True, "5"):  # type: ignore[list-item]
        with pytest.raises(ValueError):
            list_tasks(board, limit=bad, cfg=_cfg(home))  # type: ignore[arg-type]
    assert DEFAULT_LIMIT < MAX_LIMIT


# ---------------------------------------------------------------------------
# cursors
# ---------------------------------------------------------------------------


def test_tampered_cursor_is_cursor_invalid(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    first = list_tasks(board, limit=2, cfg=_cfg(home))
    payload = _cursor_payload(first.next_cursor or "")
    payload["f"] = "0" * 16
    with pytest.raises(KanbanError) as caught:
        list_tasks(board, limit=2, cursor=_forge(payload), cfg=_cfg(home))
    assert caught.value.code == "E_CURSOR_INVALID"
    assert caught.value.state == "unknown"


def test_cursor_from_another_board_is_cursor_invalid(tmp_path: Path) -> None:
    home = _home(tmp_path)
    first = list_tasks(_board(home, "alpha"), limit=2, cfg=_cfg(home, ("alpha",)))
    with pytest.raises(KanbanError) as caught:
        list_tasks(
            _board(home, "beta"), limit=2, cursor=first.next_cursor, cfg=_cfg(home, ("beta",))
        )
    assert caught.value.code == "E_CURSOR_INVALID"


def test_cursor_from_another_status_filter_is_cursor_invalid(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    first = list_tasks(board, status="done", limit=1, cfg=_cfg(home))
    assert first.next_cursor is not None
    with pytest.raises(KanbanError) as caught:
        list_tasks(board, status="running", limit=1, cursor=first.next_cursor, cfg=_cfg(home))
    assert caught.value.code == "E_CURSOR_INVALID"


def test_cursor_with_missing_anchor_is_cursor_invalid_never_repositioned(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    board = _board(home)
    first = list_tasks(board, limit=1, cfg=_cfg(home))
    assert first.next_cursor is not None
    db = board.db_path
    writer = sqlite3.connect(db)
    writer.execute("DELETE FROM tasks WHERE id = 't_0003'")
    writer.commit()
    writer.close()
    with pytest.raises(KanbanError) as caught:
        list_tasks(board, limit=1, cursor=first.next_cursor, cfg=_cfg(home))
    assert caught.value.code == "E_CURSOR_INVALID"


def test_garbage_and_oversized_cursors_are_rejected(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    for bad in ("!!!not-base64!!!", "A" * 5000, ""):
        with pytest.raises(KanbanError) as caught:
            list_tasks(board, limit=1, cursor=bad, cfg=_cfg(home))
        assert caught.value.code == "E_CURSOR_INVALID"


# ---------------------------------------------------------------------------
# events / comments
# ---------------------------------------------------------------------------


def test_events_are_keyset_paged_by_id_desc(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    first = list_events("t_0001", board=board, limit=2, cfg=_cfg(home))
    assert [row["id"] for row in first.rows] == [3, 2]
    assert first.has_more is True
    second = list_events("t_0001", board=board, limit=2, cursor=first.next_cursor, cfg=_cfg(home))
    assert [row["id"] for row in second.rows] == [1]
    assert second.has_more is False


def test_event_cursor_is_bound_to_its_task(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    first = list_events("t_0001", board=board, limit=1, cfg=_cfg(home))
    with pytest.raises(KanbanError) as caught:
        list_events("t_0002", board=board, limit=1, cursor=first.next_cursor, cfg=_cfg(home))
    assert caught.value.code == "E_CURSOR_INVALID"


def test_malformed_event_payload_keeps_raw_string_and_does_not_fail_page(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    page = list_events("t_0001", board=_board(home), limit=10, cfg=_cfg(home))
    broken = next(row for row in page.rows if row["kind"] == "broken")
    assert broken["payload"] == "{not json"
    assert broken["payload_json"] is False
    good = next(row for row in page.rows if row["kind"] == "created")
    assert good["payload"] == {"a": 1}
    assert good["payload_json"] is True


def test_unknown_task_history_is_an_empty_page(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    page = list_events("t_nope", board=board, limit=5, cfg=_cfg(home))
    assert page.rows == [] and page.has_more is False and page.next_cursor is None
    comments = list_comments("t_nope", board=board, limit=5, cfg=_cfg(home))
    assert comments.rows == []


def test_comments_are_truncated_redacted_and_paged(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    db = board.db_path
    writer = sqlite3.connect(db)
    writer.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        ("t_0001", "review", "x" * 9000, BASE_TS + 9),
    )
    writer.commit()
    writer.close()
    page = list_comments("t_0001", board=board, limit=1, include_body=True, cfg=_cfg(home))
    row = page.rows[0]
    assert row["body_chars"] == 9000
    assert row["body_truncated"] is True
    assert len(row["body"]) == 4000
    assert row["author"] == "review"
    assert page.has_more is True
    older = list_comments(
        "t_0001",
        board=board,
        limit=5,
        include_body=True,
        cursor=page.next_cursor,
        cfg=_cfg(home),
    )
    assert [item["id"] for item in older.rows] == [2, 1]


# ---------------------------------------------------------------------------
# explicit body fetch
# ---------------------------------------------------------------------------


def test_fetch_task_truncates_title_and_body_with_flags(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    db = board.db_path
    writer = sqlite3.connect(db)
    writer.execute(
        "UPDATE tasks SET title = ?, body = ? WHERE id = 't_0002'",
        ("T" * 300, "B" * 9000),
    )
    writer.commit()
    writer.close()
    row = fetch_task(board, "t_0002", max_chars=100, cfg=_cfg(home))
    assert row is not None
    assert row["title_chars"] == 300 and row["title_truncated"] is True
    assert len(row["title"]) == 250
    assert row["body_chars"] == 9000 and row["body_truncated"] is True
    assert len(row["body"]) == 100


def test_fetch_task_absent_is_none_not_an_error(tmp_path: Path) -> None:
    home = _home(tmp_path)
    assert fetch_task(_board(home), "t_nope", cfg=_cfg(home)) is None


def test_fetch_task_rejects_bad_caps(tmp_path: Path) -> None:
    home = _home(tmp_path)
    with pytest.raises(ValueError):
        fetch_task(_board(home), "t_0001", max_chars=0, cfg=_cfg(home))


# ---------------------------------------------------------------------------
# comments: body opt-in, budgets, limit_code (FM-32a.3)
# ---------------------------------------------------------------------------


def _add_comments(home: Path, task: str, bodies: list[str]) -> None:
    conn = sqlite3.connect(home / "kanban" / "boards" / "alpha" / "kanban.db")
    for offset, body in enumerate(bodies, start=1):
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task, "review", body, BASE_TS + 100 + offset),
        )
    conn.commit()
    conn.close()


def _cfg_kanban(home: Path, **kanban: Any) -> Config:
    return Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": ["alpha"]},
            "kanban": {"enabled": True, **kanban},
        }
    )


def test_module_defaults_derive_from_kanban_cfg() -> None:
    defaults = KanbanCfg()
    assert defaults.include_comment_body is False
    assert COMMENT_PAGE_LIMIT == defaults.comment_page_limit == 20
    assert COMMENT_BODY_BUDGET_BYTES == defaults.comment_body_budget_bytes == 32768
    assert MAX_COMMENT_CHARS == defaults.max_comment_chars == 4000


def test_comment_bodies_are_off_by_default_and_text_never_leaks(tmp_path: Path) -> None:
    home = _home(tmp_path)
    page = list_comments("t_0001", board=_board(home), cfg=_cfg(home))
    assert [row["id"] for row in page.rows] == [2, 1]
    expected_keys = {"id", "task_id", "author", "created_at", "body_chars", "has_body"}
    for row in page.rows:
        assert set(row) == expected_keys
        assert row["has_body"] is True
    dumped = json.dumps(page.rows)
    assert "hello" not in dumped and "second" not in dumped
    assert page.rows[0]["body_chars"] == len("second")
    assert page.limit_code is None


def test_comment_body_opt_in_redacts_and_reports_post_redaction_length(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    _add_comments(home, "t_0003", ["note password=hunter2supersecret end"])
    page = list_comments("t_0003", board=_board(home), include_body=True, cfg=_cfg(home))
    row = page.rows[0]
    assert "hunter2supersecret" not in row["body"]
    assert "REDACTED" in row["body"]
    assert row["body_chars"] == len(row["body"])
    assert row["body_truncated"] is False
    assert row["has_body"] is True


def test_comment_max_chars_cfg_caps_body_and_is_a_field_clip_not_a_budget(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    _add_comments(home, "t_0003", ["y" * 300])
    cfg = _cfg_kanban(home, max_comment_chars=50)
    page = list_comments("t_0003", board=_board(home), include_body=True, cfg=cfg)
    row = page.rows[0]
    assert len(row["body"]) == 50
    assert row["body_chars"] == 300 and row["body_truncated"] is True
    assert page.truncated_reason == "body"
    assert page.limit_code is None
    assert page.has_more is False


def test_comment_body_budget_stops_mid_page_and_cursor_walk_has_no_gap_or_dup(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    board = _board(home)
    _add_comments(home, "t_0003", ["x" * 300] * 6)
    cfg = _cfg_kanban(home, comment_body_budget_bytes=700)
    all_ids = [row["id"] for row in list_comments("t_0003", board=board, cfg=cfg).rows]
    assert len(all_ids) == 6

    page = list_comments("t_0003", board=board, limit=5, include_body=True, cfg=cfg)
    seen: list[int] = []
    while True:
        assert sum(len(row["body"]) for row in page.rows) <= 700
        seen.extend(row["id"] for row in page.rows)
        if not page.has_more:
            break
        assert page.next_cursor is not None
        page = list_comments(
            "t_0003",
            board=board,
            limit=5,
            include_body=True,
            cursor=page.next_cursor,
            cfg=cfg,
        )

    assert len(page.rows) == 2  # last page: ids 2 and 1 at 300 each
    assert sorted(seen) == sorted(all_ids)
    assert len(set(seen)) == 6


def test_comment_body_budget_flags_the_page_that_stopped_early(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    _add_comments(home, "t_0003", ["a" * 300] * 3)
    cfg = _cfg_kanban(home, comment_body_budget_bytes=700)
    page = list_comments("t_0003", board=board, limit=5, include_body=True, cfg=cfg)
    assert len(page.rows) == 2  # 600 chars; the third row would overshoot
    assert page.has_more is True and page.next_cursor is not None
    assert page.limit_code == "E_KANBAN_LIMIT_TRUNCATED"
    assert page.truncated_reason is not None
    assert "body_bytes" in page.truncated_reason.split(",")
    rest = list_comments(
        "t_0003",
        board=board,
        limit=5,
        include_body=True,
        cursor=page.next_cursor,
        cfg=cfg,
    )
    assert len(rest.rows) == 1 and rest.has_more is False
    assert rest.limit_code is None


def test_comment_budget_never_splits_a_body_and_still_advances(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    _add_comments(home, "t_0003", ["z" * 300, "w" * 300])
    cfg = _cfg_kanban(home, comment_body_budget_bytes=100)
    page = list_comments("t_0003", board=board, limit=5, include_body=True, cfg=cfg)
    assert len(page.rows) == 1 and len(page.rows[0]["body"]) == 300
    assert page.has_more is True
    assert page.limit_code == "E_KANBAN_LIMIT_TRUNCATED"
    assert page.truncated_reason is not None
    assert "body_bytes" in page.truncated_reason.split(",")
    rest = list_comments(
        "t_0003",
        board=board,
        limit=5,
        include_body=True,
        cursor=page.next_cursor,
        cfg=cfg,
    )
    assert len(rest.rows) == 1 and len(rest.rows[0]["body"]) == 300
    assert rest.has_more is False


def test_comment_page_limit_sets_the_default_and_explicit_limit_is_honoured(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    board = _board(home)
    _add_comments(home, "t_0003", ["c" * 5] * 6)
    cfg = _cfg_kanban(home, comment_page_limit=3)
    default_page = list_comments("t_0003", board=board, cfg=cfg)
    assert len(default_page.rows) == 3 and default_page.has_more is True
    explicit = list_comments("t_0003", board=board, limit=5, cfg=cfg)
    assert len(explicit.rows) == 5 and explicit.has_more is True


def test_include_comment_body_config_is_the_default_and_can_be_overridden(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    board = _board(home)
    cfg = _cfg_kanban(home, include_comment_body=True)
    page = list_comments("t_0001", board=board, cfg=cfg)
    assert page.rows[0]["body"] == "second"
    denied = list_comments("t_0001", board=board, include_body=False, cfg=cfg)
    assert "body" not in denied.rows[0]


def test_cfg_none_uses_the_same_defaults_as_a_parsed_config(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    assert (
        list_comments("t_0001", board=board).rows
        == list_comments("t_0001", board=board, cfg=_cfg(home)).rows
    )
    assert "body" not in list_comments("t_0001", board=board).rows[0]


def test_fetch_task_body_cap_follows_kanban_max_comment_chars(tmp_path: Path) -> None:
    home = _home(tmp_path)
    row = fetch_task(_board(home), "t_0002", cfg=_cfg_kanban(home, max_comment_chars=4))
    assert row is not None
    assert row["body_chars"] == len("body two")
    assert len(row["body"]) == 4 and row["body_truncated"] is True


@pytest.mark.parametrize(
    "field", ["comment_page_limit", "comment_body_budget_bytes", "max_comment_chars"]
)
@pytest.mark.parametrize("bad", [0, -1])
def test_kanban_config_rejects_non_positive_budgets(field: str, bad: int) -> None:
    with pytest.raises(ConfigError) as caught:
        Config.from_mapping({"homes": ["/tmp/hermes"], "kanban": {field: bad}})
    assert f"$.kanban.{field}" in str(caught.value)
    with pytest.raises(ConfigError) as caught:
        KanbanCfg(**{field: bad})
    assert f"$.kanban.{field}" in str(caught.value)


def test_kanban_config_rejects_bad_types_and_unknown_keys() -> None:
    with pytest.raises(ConfigError):
        Config.from_mapping({"homes": ["/tmp/hermes"], "kanban": {"include_comment_body": "yes"}})
    with pytest.raises(ConfigError):
        Config.from_mapping({"homes": ["/tmp/hermes"], "kanban": {"bogus_budget": 1}})
    with pytest.raises(ConfigError):
        KanbanCfg(include_comment_body=1)  # type: ignore[arg-type]


def test_event_payload_is_redacted_and_clipped_with_length_fields(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    small_raw = '{"token": "abcdefgh"}'
    big_raw = '{"password": "hunter2supersecret", "pad": "' + "p" * 1700 + '"}'
    conn = sqlite3.connect(board.db_path)
    conn.execute(
        "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
        ("t_0001", "secret", small_raw, BASE_TS + 900),
    )
    conn.execute(
        "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
        ("t_0001", "bigsecret", big_raw, BASE_TS + 901),
    )
    conn.commit()
    conn.close()

    page = list_events("t_0001", board=board, limit=10, cfg=_cfg(home))
    small = next(row for row in page.rows if row["kind"] == "secret")
    assert small["payload"] == {"token": "REDACTED"}
    assert small["payload_json"] is True
    assert small["payload_chars"] == len(redact_text(small_raw))
    assert small["payload_truncated"] is False

    big = next(row for row in page.rows if row["kind"] == "bigsecret")
    assert big["payload_truncated"] is True
    assert big["payload_chars"] == len(redact_text(big_raw))
    assert big["payload_chars"] > 1615
    assert isinstance(big["payload"], str) and len(big["payload"]) == 1615
    assert "hunter2supersecret" not in big["payload"]
    assert "REDACTED" in big["payload"]


# ---------------------------------------------------------------------------
# hygiene
# ---------------------------------------------------------------------------


def test_module_imports_no_hermes_code_and_uses_no_immutable_or_connect() -> None:
    import ast

    module_path = Path("src/hermes_fleetwatch/core/kanban_ro.py")
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    banned = {"hermes", "hermes_cli", "hermes_agent", "agent"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported & banned == set()
    # The module must never open its own SQLite handle or request immutable=1; both
    # would bypass the tier ladder (and immutable=1 hides un-checkpointed WAL rows).
    assert "sqlite3.connect(" not in source
    assert "?immutable=" not in source
    assert "mode=ro&immutable" not in source


def test_pages_echo_revision_and_tier(tmp_path: Path) -> None:
    home = _home(tmp_path)
    page = list_tasks(_board(home), limit=2, cfg=_cfg(home))
    assert page.revision["tasks"] == 5
    assert page.revision["events_max_id"] == 4
    assert page.tier in {"ro", "copy"}


def test_snapshot_envelope_has_expected_signal(tmp_path: Path) -> None:
    home = _home(tmp_path)
    snap = read_board_snapshot(_board(home), _cfg(home))
    assert snap["signal"] == "kanban.board"
    assert snap["read_at"] > 0
    assert snap["staleness_s"] == 0


# ---------------------------------------------------------------------------
# Query-time SQLite failures (review M-1): a handle that opened successfully can
# still fail mid-SELECT. Every public reader must map that to KanbanError with the
# §6.7 state/code pair, never leak the raw sqlite3 exception and never return an
# empty page.
# ---------------------------------------------------------------------------

_QUERY_ENTRYPOINTS: Final = {
    "snapshot": lambda board, cfg: read_board_snapshot(board, cfg),
    "tasks": lambda board, cfg: list_tasks(board, limit=2, cfg=cfg),
    "events": lambda board, cfg: list_events("t_0001", board=board, limit=2, cfg=cfg),
    "comments": lambda board, cfg: list_comments("t_0001", board=board, limit=2, cfg=cfg),
    "fetch": lambda board, cfg: fetch_task(board, "t_0001", cfg=cfg),
}

_QUERY_FAILURES: Final = [
    (sqlite3.OperationalError("disk I/O error"), "E_LOCK_ABSENT_RO_FAIL", "unreachable"),
    (sqlite3.DatabaseError("database disk image is malformed"), "E_PARSE", "unknown"),
]


class _SelectFailingConnection:
    """Delegate to a real connection but fail every ``SELECT`` like a dying disk."""

    def __init__(self, conn: sqlite3.Connection, error: sqlite3.Error) -> None:
        self._conn = conn
        self._error = error

    def execute(self, sql: str, *args: object, **kwargs: object) -> Any:
        if sql.lstrip().lower().startswith("select"):
            raise type(self._error)(str(self._error))
        return self._conn.execute(sql, *args, **kwargs)  # type: ignore[arg-type]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


@pytest.mark.parametrize("entry", sorted(_QUERY_ENTRYPOINTS))
@pytest.mark.parametrize("error,code,state", _QUERY_FAILURES, ids=["io-error", "malformed"])
def test_query_time_sqlite_error_maps_to_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    error: sqlite3.Error,
    code: str,
    state: str,
) -> None:
    from hermes_fleetwatch.core import kanban_ro as module

    home = _home(tmp_path)
    board = _board(home)
    call = _QUERY_ENTRYPOINTS[entry]
    original_read_db = module.read_db

    def failing_read_db(path: Path, **kwargs: Any) -> Any:
        read = original_read_db(path, **kwargs)
        if read.ok:
            conn: Any = read.conn
            read.conn = _SelectFailingConnection(conn, error)  # type: ignore[assignment]
        return read

    monkeypatch.setattr(module, "read_db", failing_read_db)
    cfg = _cfg(home)

    if entry == "snapshot":
        snap = call(board, cfg)
        assert snap["state"] == state, snap
        assert snap["code"] == code
        assert snap["value"] is None
        assert "sqlite3" in snap["reason"]
        assert str(error) in snap["reason"]
    else:
        with pytest.raises(KanbanError) as caught:
            call(board, cfg)
        assert caught.value.code == code
        assert caught.value.state == state
        assert "sqlite3" in caught.value.reason
        assert str(error) in caught.value.reason


def test_query_guard_leaves_success_paths_unchanged(tmp_path: Path) -> None:
    home = _home(tmp_path)
    board = _board(home)
    cfg = _cfg(home)
    assert read_board_snapshot(board, cfg)["state"] == "ok"
    assert len(list_tasks(board, limit=2, cfg=cfg).rows) == 2
    assert list_events("t_0001", board=board, limit=5, cfg=cfg).rows
    assert list_comments("t_0001", board=board, limit=5, cfg=cfg).rows
    fetched = fetch_task(board, "t_0001", cfg=cfg)
    assert fetched is not None and fetched["id"] == "t_0001"


def test_comment_body_budget_is_clamped_down_to_one_mib(tmp_path: Path) -> None:
    """F-3: a huge budget is silently shrunk, never allowed to switch the cap off."""
    home = _home(tmp_path)
    cfg = _cfg_kanban(home, comment_body_budget_bytes=50_000_000)
    assert cfg.kanban.comment_body_budget_bytes == 1_048_576
    assert cfg.kanban.to_dict()["comment_body_budget_bytes"] == 1_048_576
    at_cap = _cfg_kanban(home, comment_body_budget_bytes=1_048_576)
    assert at_cap.kanban.comment_body_budget_bytes == 1_048_576


def test_comment_body_masks_pem_key_before_the_char_cap(tmp_path: Path) -> None:
    """Issue #19: a PEM block in an opted-in body is gone before slicing (no fragment)."""
    home = _home(tmp_path)
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAfakekeymaterial\n"
        "-----END RSA PRIVATE KEY-----"
    )
    _add_comments(home, "t_0003", [f"intro {pem} outro"])
    cfg = _cfg_kanban(home, max_comment_chars=20)
    page = list_comments("t_0003", board=_board(home), include_body=True, cfg=cfg)
    row = page.rows[0]
    assert "fakekeymaterial" not in row["body"]
    assert "BEGIN" not in row["body"] and "END" not in row["body"]
    assert "[REDACTED:PEM]" in row["body"]
    assert len(row["body"]) == 20
    assert row["body_truncated"] is True
    assert row["body_chars"] == len("intro [REDACTED:PEM] outro")


# --- FM-32a.4.2: task detail and worker claims ---------------------------------------


def test_read_task_detail_reports_counts_and_absent_links(tmp_path: Path) -> None:
    """Counts are numbers only; a missing ``task_links`` table is ``links_available=False``."""
    home = _home(tmp_path)
    detail = read_task_detail(
        _board(home), "t_0001", cfg=_cfg(home), tmp_root=tmp_path / "scratch", prefer="copy"
    )
    assert detail is not None
    assert detail.row["id"] == "t_0001"
    assert detail.row["title"] == "First"
    assert detail.row["body"] == "body one"
    assert detail.row["body_truncated"] is False
    assert detail.comment_count == 2
    assert detail.event_count == 3
    assert detail.links_available is False
    assert detail.parents == [] and detail.children == []
    assert detail.tier == "copy"


def test_read_task_detail_absent_is_none_not_an_error(tmp_path: Path) -> None:
    home = _home(tmp_path)
    assert (
        read_task_detail(
            _board(home), "t_nope", cfg=_cfg(home), tmp_root=tmp_path / "scratch", prefer="copy"
        )
        is None
    )


def test_read_workers_uses_status_when_ended_at_is_absent(tmp_path: Path) -> None:
    """The fixture's ``task_runs`` has no ``ended_at``: open means a non-terminal status."""
    home = _home(tmp_path)
    conn = sqlite3.connect(home / "kanban" / "boards" / "alpha" / "kanban.db")
    try:
        _ins(
            conn,
            "task_runs",
            [
                {"task_id": "t_0001", "profile": "maint-lead", "status": "running"},
                {"task_id": "t_0002", "profile": "review", "status": "completed"},
                {"task_id": "t_0003", "profile": "review", "status": "crashed"},
            ],
        )
        conn.commit()
    finally:
        conn.close()
    read = read_workers(
        _board(home),
        cfg=_cfg(home),
        tmp_root=tmp_path / "scratch",
        read_at=BASE_TS + 100,
        prefer="copy",
    )
    assert "status" in read.basis
    assert read.runs_total == 3
    assert [row["task_id"] for row in read.rows] == ["t_0001"]
    # No timestamps in this schema: ages are None, and nothing claims liveness.
    assert read.rows[0]["claim_age_s"] is None
    assert read.rows[0]["liveness"] == "claim_open"
    assert read.rows[0]["liveness_proven"] is False
    assert read.last_claim_at is None


def test_read_workers_board_without_task_runs_says_so_instead_of_zero_claims(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    boards = home / "kanban" / "boards"
    (boards / "gamma").mkdir(parents=True, exist_ok=True)
    (boards / "gamma" / "board.json").write_text(json.dumps({"slug": "gamma"}), encoding="utf-8")
    conn = sqlite3.connect(boards / "gamma" / "kanban.db")
    try:
        conn.execute(
            "CREATE TABLE tasks ("
            "id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at INTEGER NOT NULL)"
        )
        conn.commit()
    finally:
        conn.close()
    read = read_workers(
        _board(home, "gamma"),
        cfg=_cfg(home, ("gamma",)),
        tmp_root=tmp_path / "scratch",
        prefer="copy",
    )
    assert read.rows == []
    assert "no task_runs table" in read.basis
    assert read.runs_total == 0


def test_v107_scheduled_status_and_scheduled_until(tmp_path: Path) -> None:
    """v1.0.7 workflow: scheduled/todo/triage are known and scheduled_until is projected."""
    for slug, extra in (("v107", "    scheduled_until INTEGER,\n"), ("legacy", "")):
        home = tmp_path / slug
        board_dir = home / "kanban" / "boards" / slug
        board_dir.mkdir(parents=True)
        (board_dir / "board.json").write_text(json.dumps({"slug": slug}), encoding="utf-8")
        marker = "    completed_at INTEGER,\n"
        schema = SCHEMA.replace(marker, marker + extra)
        conn = _create_db(board_dir / "kanban.db", schema=schema)
        _ins(
            conn,
            "tasks",
            [
                {
                    "id": "t_sched",
                    "title": "Parked until tomorrow",
                    "status": "scheduled",
                    "priority": 0,
                    "created_by": "synthetic",
                    "created_at": BASE_TS,
                    **({"scheduled_until": BASE_TS + 3600} if extra else {}),
                },
                {
                    "id": "t_todo",
                    "title": "Queued",
                    "status": "todo",
                    "priority": 0,
                    "created_by": "synthetic",
                    "created_at": BASE_TS + 1,
                },
                {
                    "id": "t_triage",
                    "title": "Inbox",
                    "status": "triage",
                    "priority": 0,
                    "created_by": "synthetic",
                    "created_at": BASE_TS + 2,
                },
            ],
        )
        conn.commit()
        conn.close()
        cfg = _cfg(home, (slug,))
        board = _board(home, slug)
        page = list_task_page(board, cfg=cfg, tmp_root=tmp_path / "scratch")
        rows = {row["id"]: row for row in page.rows}
        assert {row["status_known"] for row in page.rows} == {True}
        assert rows["t_sched"]["scheduled_until"] == (BASE_TS + 3600 if extra else None)
        detail = read_task_detail(board, "t_sched", cfg=cfg, tmp_root=tmp_path / "scratch")
        assert detail is not None
        assert detail.row["status_known"] is True
        assert detail.row["scheduled_until"] == (BASE_TS + 3600 if extra else None)
        snap = read_board_snapshot(board, cfg)
        assert snap["value"]["unknown_statuses"] == []
