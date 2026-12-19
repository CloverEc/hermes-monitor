"""Local Kanban board reader (DESIGN §4, §4.1, §5.7, §5.8).

Board resolution mirrors Hermes ``hermes_cli/kanban_db.py``:

* root = ``kanban_home`` override, else the supplied ``HERMES_HOME``;
* default board DB = ``<root>/kanban.db`` (or the ``kanban_db`` pin);
* named boards = ``<root>/kanban/boards/<slug>/kanban.db``;
* ``<root>/kanban/current`` names the active board (absent = ``default``).

Environment variables are **not** read implicitly: callers pass ``kanban_home`` /
``kanban_db`` explicitly. Tables and columns are feature-detected, so a board DB from
an older Hermes degrades per signal instead of failing the whole read. Unknown task
status strings pass through lowercased — the reader never assumes a CHECK constraint.

All reads go through :mod:`hermes_fleetwatch.core.sqlite_ro`; nothing here writes.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import envelope
from .config import BoardScope
from .redact import redact_text
from .sqlite_ro import DEFAULT_COPY_SMALL_MAX_BYTES, columns_of, read_db, table_has

__all__ = [
    "BoardData",
    "BoardLocation",
    "TASK_FIELDS",
    "board_workspaces_dir",
    "enumerate_boards",
    "rows_of",
    "read_board",
    "read_current_slug",
]

DEFAULT_BOARD_SLUG: Final = "default"

#: Slugs are directory names in Hermes; stay inside the same grammar.
_BOARD_SLUG_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

#: Task columns surfaced in M1a (DESIGN §4). Detail-heavy columns such as ``body``
#: are fetched by the M1b detail tool instead of every poll.
TASK_FIELDS: Final[tuple[str, ...]] = (
    "id",
    "title",
    "status",
    "assignee",
    "priority",
    "created_by",
    "created_at",
    "started_at",
    "completed_at",
    "scheduled_until",
    "workspace_kind",
    "workspace_path",
    "claim_lock",
    "claim_expires",
    "worker_pid",
    "worker_started_at",
    "consecutive_failures",
    "max_runtime_seconds",
    "last_heartbeat_at",
    "current_run_id",
    "block_kind",
    "block_recurrences",
    "goal_mode",
    "goal_max_turns",
)

RUN_FIELDS: Final[tuple[str, ...]] = (
    "id",
    "task_id",
    "profile",
    "status",
    "claim_lock",
    "claim_expires",
    "worker_pid",
    "last_heartbeat_at",
    "started_at",
    "ended_at",
    "outcome",
    "error",
    "max_runtime_seconds",
)

EVENT_FIELDS: Final[tuple[str, ...]] = ("id", "task_id", "run_id", "kind", "created_at")


@dataclass(frozen=True)
class BoardLocation:
    """A board's DB and metadata paths; no I/O is performed here."""

    slug: str
    db_path: Path
    board_json_path: Path | None
    is_default: bool
    is_current: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "db_path": str(self.db_path),
            "board_json_path": str(self.board_json_path) if self.board_json_path else None,
            "is_default": self.is_default,
            "is_current": self.is_current,
        }


@dataclass
class BoardData:
    """One board read: per-signal envelopes plus the tier/rationale used."""

    board: BoardLocation
    tier: str
    tasks: dict[str, Any]
    runs: dict[str, Any]
    events: dict[str, Any]
    comments: dict[str, Any]
    freshness: dict[str, Any]
    read_at: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "board": self.board.to_dict(),
            "tier": self.tier,
            "tasks": self.tasks,
            "runs": self.runs,
            "events": self.events,
            "comments": self.comments,
            "freshness": self.freshness,
            "read_at": self.read_at,
        }


def read_current_slug(home: str | Path, *, kanban_home: str | Path | None = None) -> str | None:
    """Return the slug in ``<root>/kanban/current``; ``None`` when absent/invalid."""
    root = Path(kanban_home) if kanban_home is not None else Path(home)
    try:
        raw = (root / "kanban" / "current").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    slug = raw.strip().lower()
    return slug if _BOARD_SLUG_RE.fullmatch(slug) else None


def enumerate_boards(
    home: str | Path,
    *,
    kanban_db: str | Path | None = None,
    kanban_home: str | Path | None = None,
    scope: BoardScope | None = None,
) -> list[BoardLocation]:
    """List every local board, default first, then named boards sorted by slug.

    ``kanban_db`` mirrors the ``HERMES_KANBAN_DB`` pin: it replaces the *default*
    board's DB path. ``kanban_home`` mirrors ``HERMES_KANBAN_HOME``: it replaces the
    root used for ``kanban.db``, ``kanban/boards`` and ``kanban/current``.
    """
    root = Path(kanban_home) if kanban_home is not None else Path(home)
    current = read_current_slug(root, kanban_home=root)
    default_db = Path(kanban_db) if kanban_db is not None else root / "kanban.db"

    boards_root = root / "kanban" / "boards"
    default_meta = boards_root / DEFAULT_BOARD_SLUG / "board.json"
    default_board = BoardLocation(
        slug=DEFAULT_BOARD_SLUG,
        db_path=default_db,
        board_json_path=default_meta if default_meta.is_file() else None,
        is_default=True,
        is_current=current in (None, DEFAULT_BOARD_SLUG),
    )

    named: list[BoardLocation] = []
    try:
        entries = sorted(boards_root.iterdir(), key=lambda path: path.name)
    except OSError:
        entries = []
    for entry in entries:
        if not entry.is_dir() or entry.name == DEFAULT_BOARD_SLUG:
            continue
        if not _BOARD_SLUG_RE.fullmatch(entry.name):
            continue
        db_path = entry / "kanban.db"
        meta = entry / "board.json"
        if not db_path.is_file() and not meta.is_file():
            continue
        named.append(
            BoardLocation(
                slug=entry.name,
                db_path=db_path,
                board_json_path=meta if meta.is_file() else None,
                is_default=False,
                is_current=current == entry.name,
            )
        )
    boards = [default_board, *named]
    if scope is None:
        return boards
    return [board for board in boards if scope.matches(board.slug)]


def board_workspaces_dir(board: BoardLocation) -> Path:
    """Workspace root for N4 scans: legacy ``<root>/kanban/workspaces`` or board-local."""
    if board.is_default:
        return board.db_path.parent / "kanban" / "workspaces"
    return board.db_path.parent / "workspaces"


def read_board(
    board: BoardLocation,
    *,
    tmp_root: str | Path,
    since_ts: int | None = None,
    limit: int = 500,
    copy_small_max_bytes: int = DEFAULT_COPY_SMALL_MAX_BYTES,
    now: int | None = None,
) -> BoardData:
    """Read tasks/runs/events/comments for ``board`` under the SQLite tier ladder."""
    read_at = int(time.time()) if now is None else int(now)
    source = str(board.db_path)

    if since_ts is not None and since_ts < 0:
        raise ValueError("since_ts must be non-negative epoch seconds")
    if limit < 0:
        raise ValueError("limit must be non-negative")

    with read_db(board.db_path, tmp_root=tmp_root, copy_small_max_bytes=copy_small_max_bytes) as db:
        if not db.ok or db.conn is None:
            code = db.code or "E_PARSE"
            state = db.state
            return BoardData(
                board=board,
                tier=db.tier,
                tasks=_failed("kanban.tasks", source, code, db.reason, read_at, state),
                runs=_failed("kanban.runs", source, code, db.reason, read_at, state),
                events=_failed("kanban.events", source, code, db.reason, read_at, state),
                comments=_failed("kanban.comments", source, code, db.reason, read_at, state),
                freshness=_failed("kanban.freshness", source, code, db.reason, read_at, state),
                read_at=read_at,
            )

        conn = db.conn
        try:
            tasks = _read_rows(
                conn,
                "kanban.tasks",
                "tasks",
                TASK_FIELDS,
                "created_at",
                since_ts,
                limit,
                source,
                read_at,
                normalize_status=True,
            )
            runs = _read_rows(
                conn,
                "kanban.runs",
                "task_runs",
                RUN_FIELDS,
                "started_at",
                since_ts,
                limit,
                source,
                read_at,
            )
            events = _read_rows(
                conn,
                "kanban.events",
                "task_events",
                EVENT_FIELDS,
                "created_at",
                since_ts,
                limit,
                source,
                read_at,
            )
            comments = _read_comments(conn, source, read_at)
            freshness = _freshness(
                board.db_path,
                [tasks, runs, events],
                read_at,
                other_reason=db.reason if db.tier != "backup" else "",
            )
        except sqlite3.Error as exc:
            reason = f"query failed: {exc}"
            code = "E_PARSE"
            return BoardData(
                board=board,
                tier=db.tier,
                tasks=_failed("kanban.tasks", source, code, reason, read_at),
                runs=_failed("kanban.runs", source, code, reason, read_at),
                events=_failed("kanban.events", source, code, reason, read_at),
                comments=_failed("kanban.comments", source, code, reason, read_at),
                freshness=_failed("kanban.freshness", source, code, reason, read_at),
                read_at=read_at,
            )
        return BoardData(
            board=board,
            tier=db.tier,
            tasks=tasks,
            runs=runs,
            events=events,
            comments=comments,
            freshness=freshness,
            read_at=read_at,
        )


def _failed(
    signal: str,
    source: str,
    code: str,
    reason: str,
    read_at: int,
    state: str | None = None,
) -> dict[str, Any]:
    # DESIGN §3.3: E_SCHEMA_MISMATCH/E_PARSE are ``unknown``; transport-ish failures are
    # ``unreachable``. Open failures (missing/unreadable DB) override to ``unreachable``
    # because §3.2 requires missing input to render as unreachable, never empty.
    if state is None:
        state = "unknown" if code in ("E_SCHEMA_MISMATCH", "E_PARSE") else "unreachable"
    return envelope(
        signal=signal,
        value=None,
        state=state,
        source=source,
        reason=reason,
        code=code,
        read_at=read_at,
    )


def _read_rows(
    conn: sqlite3.Connection,
    signal: str,
    table: str,
    fields: tuple[str, ...],
    ts_field: str,
    since_ts: int | None,
    limit: int,
    source: str,
    read_at: int,
    *,
    normalize_status: bool = False,
) -> dict[str, Any]:
    columns = columns_of(conn, table)
    if not columns:
        return envelope(
            signal=signal,
            value=None,
            state="unknown",
            source=source,
            reason=f"table {table!r} missing from board schema",
            code="E_SCHEMA_MISMATCH",
            read_at=read_at,
        )

    selected = [name for name in fields if name in columns]
    if not selected:
        return envelope(
            signal=signal,
            value=None,
            state="unknown",
            source=source,
            reason=f"table {table!r} has none of the expected columns",
            code="E_SCHEMA_MISMATCH",
            read_at=read_at,
        )

    sql = f"SELECT {', '.join(selected)} FROM {table}"
    params: list[Any] = []
    if since_ts is not None and ts_field in columns:
        sql += f" WHERE {ts_field} >= ?"
        params.append(int(since_ts))
    if ts_field in columns:
        sql += f" ORDER BY {ts_field} DESC"
    else:
        sql += " ORDER BY rowid DESC"
    count_sql = f"SELECT COUNT(*) FROM {table}"
    count_params: list[Any] = []
    if since_ts is not None and ts_field in columns:
        count_sql += f" WHERE {ts_field} >= ?"
        count_params.append(int(since_ts))
    try:
        total = int(conn.execute(count_sql, count_params).fetchone()[0])
    except (sqlite3.Error, TypeError, IndexError):
        total = -1

    sql += " LIMIT ?"
    params.append(int(limit))

    conn.row_factory = sqlite3.Row
    rows = conn.execute(sql, params).fetchall()
    values: list[dict[str, Any]] = []
    for row in rows:
        record = {name: row[name] if name in selected else None for name in fields}
        if normalize_status and record.get("status") is not None:
            record["status"] = str(record["status"]).strip().lower()
        title = record.get("title")
        if table == "tasks" and isinstance(title, str):
            record["title"] = redact_text(title)
        error = record.get("error")
        if table == "task_runs" and isinstance(error, str):
            record["error"] = redact_text(error)
        values.append(record)

    # DESIGN §4 (RV-M1 R-B3-5): every board read echoes the cap it applied. A capped
    # read is still ok, but says so, so count-derived rules can refuse to run on a
    # partial set instead of quietly under-counting.
    truncated = total >= 0 and len(values) < total
    payload = {
        "rows": values,
        "limit": int(limit),
        "total": total,
        "truncated": truncated,
    }
    if not values:
        return envelope(
            signal=signal,
            value=payload,
            state="empty",
            source=source,
            reason="read succeeded, zero rows",
            read_at=read_at,
        )
    return envelope(
        signal=signal,
        value=payload,
        state="ok",
        source=source,
        reason=(f"truncated to {len(values)} of {total} rows" if truncated else "read succeeded"),
        read_at=read_at,
    )


def rows_of(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Rows from a board envelope, tolerating the pre-R-B3-5 list shape."""
    value = item.get("value")
    if isinstance(value, dict):
        rows = value.get("rows")
    else:
        rows = value
    return [row for row in rows or [] if isinstance(row, dict)]


def _read_comments(conn: sqlite3.Connection, source: str, read_at: int) -> dict[str, Any]:
    if not table_has(conn, "task_comments", ("task_id",)):
        return envelope(
            signal="kanban.comments",
            value=None,
            state="unknown",
            source=source,
            reason="table 'task_comments' missing from board schema",
            code="E_SCHEMA_MISMATCH",
            read_at=read_at,
        )
    rows = conn.execute(
        "SELECT task_id, COUNT(*) AS n FROM task_comments GROUP BY task_id"
    ).fetchall()
    counts = {str(row[0]): int(row[1]) for row in rows}
    if not counts:
        return envelope(
            signal="kanban.comments",
            value={},
            state="empty",
            source=source,
            reason="read succeeded, zero rows",
            read_at=read_at,
        )
    return envelope(
        signal="kanban.comments", value=counts, state="ok", source=source, read_at=read_at
    )


def _freshness(
    db_path: Path,
    envelopes: list[dict[str, Any]],
    read_at: int,
    *,
    other_reason: str,
) -> dict[str, Any]:
    """Board freshness from DB/WAL mtimes and the newest row timestamps."""
    mtime = 0
    for path in (db_path, db_path.with_name(db_path.name + "-wal")):
        try:
            mtime = max(mtime, int(path.stat().st_mtime))
        except OSError:
            continue

    last_by_signal: dict[str, int | None] = {}
    for item in envelopes:
        if item["state"] not in ("ok", "empty"):
            continue
        last: int | None = None
        for row in rows_of(item):
            for key in ("created_at", "started_at", "completed_at"):
                value = row.get(key)
                if isinstance(value, int) and (last is None or value > last):
                    last = value
        last_by_signal[item["signal"]] = last

    candidates = [ts for ts in (mtime, *last_by_signal.values()) if isinstance(ts, int) and ts > 0]
    freshest = max(candidates) if candidates else None
    staleness = max(0, read_at - freshest) if freshest is not None else 0
    value = {
        "db_mtime": mtime or None,
        "last_event_at": last_by_signal.get("kanban.events"),
        "last_task_at": last_by_signal.get("kanban.tasks"),
        "last_run_at": last_by_signal.get("kanban.runs"),
    }
    reason = other_reason
    state = "ok" if freshest is not None else "empty"
    if state == "empty":
        reason = "no readable timestamps in board DB"
    return envelope(
        signal="kanban.freshness",
        value=value,
        state=state,
        source=str(db_path),
        reason=reason,
        staleness_s=staleness,
        read_at=read_at,
    )
