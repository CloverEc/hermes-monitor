"""Local Kanban reader tests (DESIGN §4, §4.1, §5.7, §5.8 seeds)."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from hermes_fleetwatch.core.kanban import (
    TASK_FIELDS,
    BoardLocation,
    board_workspaces_dir,
    enumerate_boards,
    read_board,
    read_current_slug,
)
from tests.fixtures import (
    BASE_TS,
    COMMENT_COUNTS,
    EVENT_COUNTS,
    RUN_COUNTS,
    TASK_COUNTS,
    build_hermes_home,
    create_board_db,
)


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    return build_hermes_home(tmp_path)


def _board(home: Path, slug: str) -> BoardLocation:
    return next(board for board in enumerate_boards(home) if board.slug == slug)


def _read(home: Path, slug: str, tmp_path: Path, **kwargs: object):
    return read_board(_board(home, slug), tmp_root=tmp_path / "scratch", **kwargs)


def test_enumerate_boards_default_and_named(home: Path) -> None:
    boards = enumerate_boards(home)
    assert [board.slug for board in boards] == ["default", "alpha"]
    default, alpha = boards
    assert default.is_default and not alpha.is_default
    assert default.db_path == home / "kanban.db"
    assert alpha.db_path == home / "kanban" / "boards" / "alpha" / "kanban.db"
    assert alpha.board_json_path == home / "kanban" / "boards" / "alpha" / "board.json"
    assert alpha.is_current and not default.is_current


def test_read_current_slug(home: Path) -> None:
    assert read_current_slug(home) == "alpha"
    (home / "kanban" / "current").write_text("  ALPHA \n", encoding="utf-8")
    assert read_current_slug(home) == "alpha"
    (home / "kanban" / "current").write_text("../evil", encoding="utf-8")
    assert read_current_slug(home) is None
    (home / "kanban" / "current").unlink()
    assert read_current_slug(home) is None


def test_kanban_home_override(tmp_path: Path, home: Path) -> None:
    other = tmp_path / "other-root"
    conn = create_board_db(other / "kanban" / "boards" / "beta" / "kanban.db")
    conn.close()
    boards = enumerate_boards(home, kanban_home=other)
    assert [board.slug for board in boards] == ["default", "beta"]
    assert boards[0].db_path == other / "kanban.db"


def test_kanban_db_pin_replaces_default_db(tmp_path: Path, home: Path) -> None:
    pinned = tmp_path / "pinned.db"
    conn = sqlite3.connect(pinned)
    conn.execute("CREATE TABLE t (x)")
    conn.close()
    boards = enumerate_boards(home, kanban_db=pinned)
    assert boards[0].db_path == pinned
    assert [board.slug for board in boards[1:]] == ["alpha"]


def test_read_board_counts(home: Path, tmp_path: Path) -> None:
    data = _read(home, "default", tmp_path)
    assert data.tier == "copy"
    assert data.tasks["state"] == "ok"
    assert len(data.tasks["value"]["rows"]) == TASK_COUNTS["default"]
    assert len(data.runs["value"]["rows"]) == RUN_COUNTS["default"]
    assert len(data.events["value"]["rows"]) == EVENT_COUNTS["default"]
    assert data.comments["value"] == COMMENT_COUNTS["default"]
    assert data.freshness["state"] == "ok"
    assert data.freshness["value"]["last_event_at"] == BASE_TS + 25


def test_read_board_alpha_counts(home: Path, tmp_path: Path) -> None:
    data = _read(home, "alpha", tmp_path)
    assert len(data.tasks["value"]["rows"]) == TASK_COUNTS["alpha"]
    assert len(data.runs["value"]["rows"]) == RUN_COUNTS["alpha"]
    assert len(data.events["value"]["rows"]) == EVENT_COUNTS["alpha"]
    assert data.comments["value"] == COMMENT_COUNTS["alpha"]


def test_task_fields_and_n3_seeds(home: Path, tmp_path: Path) -> None:
    tasks = {row["id"]: row for row in _read(home, "default", tmp_path).tasks["value"]["rows"]}
    claimed = tasks["t_a1"]
    assert claimed["claim_lock"] == "testhost:111"
    assert claimed["worker_pid"] == 111
    assert claimed["last_heartbeat_at"] == BASE_TS + 25
    assert claimed["created_by"] == "owner"
    # N3 seed: the claim happened without a prior "assigned" event.
    assert tasks["t_a2"]["created_by"] == "auto-decomposer"
    events = _read(home, "default", tmp_path).events["value"]["rows"]
    kinds = [event["kind"] for event in events if event["task_id"] == "t_a1"]
    assert "claimed" in kinds and "assigned" not in kinds


def test_block_and_goal_fields(home: Path, tmp_path: Path) -> None:
    tasks = {row["id"]: row for row in _read(home, "alpha", tmp_path).tasks["value"]["rows"]}
    blocked = tasks["t_b2"]
    assert blocked["block_kind"] == "dependency"
    assert blocked["block_recurrences"] == 2
    assert blocked["goal_mode"] == 1
    assert tasks["t_b1"]["block_kind"] is None


def test_unknown_status_passes_through_lowercased(home: Path, tmp_path: Path) -> None:
    tasks = {row["id"]: row for row in _read(home, "default", tmp_path).tasks["value"]["rows"]}
    assert tasks["t_a3"]["status"] == "in review!"


def test_v107_scheduled_until_projected_and_status_known(home: Path, tmp_path: Path) -> None:
    import sqlite3

    conn = sqlite3.connect(home / "kanban.db")
    try:
        conn.execute("UPDATE tasks SET scheduled_until = ? WHERE id = 't_a1'", (BASE_TS + 1800,))
        conn.commit()
    finally:
        conn.close()
    rows = {row["id"]: row for row in _read(home, "default", tmp_path).tasks["value"]["rows"]}
    assert rows["t_a1"]["scheduled_until"] == BASE_TS + 1800
    assert "scheduled_until" in TASK_FIELDS


def test_since_ts_filters_by_signal_timestamp(home: Path, tmp_path: Path) -> None:
    data = _read(home, "default", tmp_path, since_ts=BASE_TS + 25)
    assert {row["id"] for row in data.tasks["value"]["rows"]} == {"t_a2", "t_a3"}
    assert data.runs["state"] == "empty"
    assert data.runs["value"]["rows"] == []
    assert len(data.events["value"]["rows"]) == 1


def test_limit_applies_newest_first(home: Path, tmp_path: Path) -> None:
    data = _read(home, "default", tmp_path, limit=2)
    assert [row["id"] for row in data.tasks["value"]["rows"]] == ["t_a3", "t_a2"]


def test_capped_read_reports_total_and_truncated(home: Path, tmp_path: Path) -> None:
    """RV-M1 R-B3-5: a capped read is ok, but says how much it left behind."""
    full = _read(home, "default", tmp_path, limit=999)
    total_tasks = full.tasks["value"]["total"]
    assert total_tasks == TASK_COUNTS["default"]
    assert full.tasks["value"]["truncated"] is False

    capped = _read(home, "default", tmp_path, limit=2)
    value = capped.tasks["value"]
    assert capped.tasks["state"] == "ok"
    assert value["limit"] == 2
    assert value["total"] == total_tasks
    assert value["truncated"] is True
    assert len(value["rows"]) == 2
    assert capped.tasks["reason"] == f"truncated to 2 of {total_tasks} rows"

    exact = _read(home, "default", tmp_path, limit=total_tasks)
    assert exact.tasks["value"]["truncated"] is False
    assert exact.tasks["reason"] != f"truncated to {total_tasks} of {total_tasks} rows"


def test_empty_table_is_empty_not_unreachable(tmp_path: Path) -> None:
    db = tmp_path / "empty.db"
    create_board_db(db).close()
    board = BoardLocation("empty", db, None, is_default=True)
    data = read_board(board, tmp_root=tmp_path / "scratch")
    assert data.tasks["state"] == "empty"
    assert data.tasks["value"]["rows"] == []
    assert data.tasks["code"] is None
    assert data.runs["state"] == "empty"
    assert data.comments["state"] == "empty"
    assert data.comments["value"] == {}


def test_missing_tables_are_schema_mismatch(tmp_path: Path) -> None:
    db = tmp_path / "alien.db"
    conn = create_board_db(db, schema="CREATE TABLE unrelated (x INTEGER);")
    conn.close()
    board = BoardLocation("alien", db, None, is_default=True)
    data = read_board(board, tmp_root=tmp_path / "scratch")
    assert data.tasks["state"] == "unknown"
    assert data.tasks["code"] == "E_SCHEMA_MISMATCH"
    assert data.tasks["value"] is None
    assert data.comments["code"] == "E_SCHEMA_MISMATCH"
    assert data.freshness["state"] == "ok"


def test_partial_schema_feature_detects_columns(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    conn = create_board_db(
        db, schema="CREATE TABLE tasks (id TEXT, title TEXT, status TEXT, created_at INTEGER);"
    )
    conn.execute("INSERT INTO tasks VALUES ('t_x', 'Old row', 'Running', 10)")
    conn.commit()
    conn.close()
    board = BoardLocation("old", db, None, is_default=True)
    data = read_board(board, tmp_root=tmp_path / "scratch", now=100)
    row = data.tasks["value"]["rows"][0]
    assert row["id"] == "t_x"
    assert row["status"] == "running"
    assert row["claim_lock"] is None
    assert row["goal_mode"] is None
    assert data.tasks["state"] == "ok"


def test_missing_db_is_unreachable(tmp_path: Path) -> None:
    board = BoardLocation("ghost", tmp_path / "nope.db", None, is_default=False)
    data = read_board(board, tmp_root=tmp_path / "scratch")
    assert data.tier == "unreachable"
    for signal in ("tasks", "runs", "events", "comments", "freshness"):
        assert data.to_dict()[signal]["state"] == "unreachable"
        assert data.to_dict()[signal]["code"] == "E_NOT_FOUND"


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses permission bits")
def test_unreadable_db_is_unreachable(tmp_path: Path) -> None:
    db = tmp_path / "locked.db"
    create_board_db(db).close()
    db.chmod(0o000)
    try:
        board = BoardLocation("locked", db, None, is_default=True)
        data = read_board(board, tmp_root=tmp_path / "scratch")
        assert data.tasks["state"] == "unreachable"
        assert data.tasks["code"] == "E_AUTH_DENIED"
    finally:
        db.chmod(0o600)


def test_board_workspaces_dir(home: Path) -> None:
    assert board_workspaces_dir(_board(home, "default")) == home / "kanban" / "workspaces"
    assert (
        board_workspaces_dir(_board(home, "alpha"))
        == home / "kanban" / "boards" / "alpha" / "workspaces"
    )
    assert (_board(home, "alpha").db_path.parent / "workspaces" / "orphan-1").is_dir()


def test_read_board_rejects_negative_arguments(home: Path, tmp_path: Path) -> None:
    board = _board(home, "default")
    with pytest.raises(ValueError, match="since_ts"):
        read_board(board, tmp_root=tmp_path / "scratch", since_ts=-1)
    with pytest.raises(ValueError, match="limit"):
        read_board(board, tmp_root=tmp_path / "scratch", limit=-1)


def test_envelopes_carry_contract_keys(home: Path, tmp_path: Path) -> None:
    data = _read(home, "default", tmp_path)
    for signal in ("tasks", "runs", "events", "comments", "freshness"):
        item = data.to_dict()[signal]
        assert {"signal", "value", "source", "read_at", "state", "reason"} <= set(item)
        assert item["source"].endswith("kanban.db")
